#!/usr/bin/env python3
"""Mac bridge: long-polls the Router bus and delivers each `in` message to the live
orchestrator of its project, through that session's router channel.

- Delivery: for a message whose project has a live orchestrator (GET /bus/live), the
  bridge connects to ~/.cache/router/channels/<session_id>.sock of that session, sends
  one JSON line {content, meta}, and waits for `ok` (the channel writes it once the
  event is in the session). On `ok` it acks (POST /bus/in/ack). Otherwise it retries,
  backing off to 15 s. A session whose socket is not on this machine is skipped (another machine's bridge
  delivers it): no connect, no ack, no backoff, one log line per skip state. Each project has its own worker thread, so one slow session
  never holds up another.
- Polling: GET /bus/in?wait=15&after=<highest id seen> holds until a newer message
  arrives, so a queue waiting for an offline project is re-checked every 15 s, not spun on.
- Not delivered: once a message is 5 min old (created_at) and still undelivered, it
  posts POST /bus/in/undelivered once, with the reason. The message stays queued.
- Caches for the Mac: the registry (GET /bus/projects, at most every 60 s) in
  ~/.cache/router/projects.json, read by the channel, and live state
  (GET /bus/live, every 30 s; every 5 s, with a 5 s poll, while a message waits for its
  project to come online) in ~/.cache/router/live.json, read by the Stop hook and the
  delivery. A delivered message is acked right after the channel's `ok`. Both are written atomically; a failed fetch keeps the old file.
- Google renewal: next to the registry fetch it asks GET /bus/google/consent; when due, a daemon thread
  sends a ⚡ card (at most one a day; at once after a restart cut a wait short), waits up to 23 h on localhost
  for Google's answer (the card time and the wait kept in ~/.cache/router/google.json) and posts the new refresh token (POST /bus/google/token). See GoogleRenewal.
  With ROUTER_GOOGLE_DEVICE_CLIENT (a machine without a browser) it uses the device flow instead: a card with a
  code, at most one every 6 h while consent stays due, and the token posted with client device.

Stdlib only; runs on the macOS system python3 (3.9).
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import google_oauth

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))  # the repo root, after bridge/
from app.config import setting  # noqa: E402  (stdlib only; env, else app/private.json)

ROUTER_URL = setting("ROUTER_URL").rstrip("/")
CACHE_DIR = os.path.expanduser("~/.cache/router")
REGISTRY_PATH = os.path.join(CACHE_DIR, "projects.json")
LIVE_PATH = os.path.join(CACHE_DIR, "live.json")
SOCKET_DIR = os.path.join(CACHE_DIR, "channels")
WAIT_SECONDS = 15  # long-poll, held until a newer message (after=); so queued messages are re-checked every 15 s
MAX_BACKOFF_SECONDS = 60  # poll failures
RETRY_MAX_SECONDS = 15  # a project whose socket failed: 2, 4, 8, 15, 15 ...
REGISTRY_SECONDS = 60
LIVE_SECONDS = 30
OFFLINE_RETRY_SECONDS = 5  # while a message waits for its project to come online: poll and refresh live this often
FETCH_TIMEOUT = 5  # short: a cache fetch must never hold up delivery
SEND_TIMEOUT = 10  # for the channel's `ok`
UNDELIVERED_SECONDS = 300
# {"card_at": last card, "wait": {started_at, deadline}} (loopback), {"card_at", "device_cards", "failed_at"} (device)
GOOGLE_PATH = os.path.join(CACHE_DIR, "google.json")
GOOGLE_CLIENT_ENV = "ROUTER_GOOGLE_OAUTH_CLIENT"
GOOGLE_DEVICE_ENV = "ROUTER_GOOGLE_DEVICE_CLIENT"
GOOGLE_WAIT_SECONDS = 23 * 3600
GOOGLE_CARD_SECONDS = 24 * 3600  # loopback: at most one card per day, across restarts
GOOGLE_DEVICE_CARD_SECONDS = 6 * 3600  # device flow: a code lives about 30 min, so a new card at most every 6 h
GOOGLE_RETRY_SECONDS = 600  # device flow: after a card that failed to post, the next try
GOOGLE_RE = {"missing": "Google access is not set up", "invalid": "Google access stopped working"}
GOOGLE_RE_SOON = "Google access expires within a day"

log = logging.getLogger("router-bridge")

Message = Dict[str, Any]  # as GET /bus/in returns it


def zshrc_token() -> Optional[str]:
    """ROUTER_BRIDGE_TOKEN from the last `export ROUTER_BRIDGE_TOKEN=` line of ~/.zshrc, or None: for a session
    started before the export. A quoted value ends at its closing quote; an unquoted one at the first whitespace or
    `#`. An empty value, or one with `$` or a backtick (an expansion we cannot do), gives None. Never logged."""
    pattern = re.compile(r"^\s*export\s+ROUTER_BRIDGE_TOKEN=(.*)$")
    value = None
    try:
        with open(os.path.join(os.path.expanduser("~"), ".zshrc"), encoding="utf-8", errors="replace") as f:
            for line in f:
                m = pattern.match(line)
                if m:
                    value = m.group(1)
    except OSError:
        return None
    if value is None:
        return None
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        value = value[1:end] if end > 0 else ""
    else:
        value = re.match(r"[^\s#]*", value).group(0)
    return None if not value or "$" in value or "`" in value else value


def token() -> Optional[str]:
    """ROUTER_BRIDGE_TOKEN from env, else from ~/.zshrc (a session started before the export)."""
    return os.environ.get("ROUTER_BRIDGE_TOKEN") or zshrc_token()


def get_json(token: str, path: str, timeout: float) -> Any:
    req = urllib.request.Request(f"{ROUTER_URL}{path}", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def post_json(path: str, body: Dict[str, Any], token: str, timeout: float = 30) -> Any:
    req = urllib.request.Request(
        ROUTER_URL + path,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        return json.loads(data) if data else None  # a 204 has no body


def error_reason(e: urllib.error.HTTPError) -> str:
    """The server's `error` (or a 422's `detail`), else the HTTP reason."""
    try:
        data = json.loads(e.read())
        reason: object = data.get("error") or data.get("detail")
    except (ValueError, AttributeError):
        reason = None
    if reason is None:
        return e.reason or ""
    return reason if isinstance(reason, str) else json.dumps(reason)


def write_json(path: str, data: Any) -> None:
    """Write via a synced tmp file in the same folder, then rename, so a reader never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def send_event(path: str, content: str, meta: Dict[str, str], timeout: float = SEND_TIMEOUT) -> str:
    """Write one {content, meta} line to a channel socket; return its one-line answer ("ok" once written)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall((json.dumps({"content": content, "meta": meta}, ensure_ascii=False) + "\n").encode())
        with s.makefile("r", encoding="utf-8") as f:
            return f.readline().strip()


def event_for(m: Message) -> Dict[str, Any]:
    """The channel event for an `in` message: the text unchanged; meta bus_id, project, file, received_at, and for an
    answer to a message (a Telegram answer to a card) in_reply_to, answer_to (that card's title) and via."""
    meta = {"bus_id": m["id"], "project": m["project"], "received_at": m["created_at"]}
    source = m.get("source_file")
    if isinstance(source, dict) and source.get("name"):
        meta["file"] = source["name"]
    if m.get("in_reply_to"):
        meta.update({k: m[k] for k in ("in_reply_to", "answer_to", "via") if m.get(k)})
    return {"content": m.get("text") or "", "meta": meta}


def created_at(m: Message) -> float:
    return datetime.fromisoformat(m["created_at"].replace("Z", "+00:00")).timestamp()


def failure(e: Exception) -> str:
    """A short reason, never the payload: an HTTP status, else the error's type."""
    return str(getattr(e, "code", None) or type(e).__name__)


def poll(token: str, after: Optional[str], wait: int = WAIT_SECONDS) -> List[Message]:
    """Undelivered in messages; held up to `wait` seconds until one newer than `after` exists."""
    query = f"/bus/in?wait={wait}" + (f"&after={after}" if after else "")
    data = get_json(token, query, wait + 15)
    return [m for m in data["messages"] if m.get("direction", "in") == "in"]


def mirror(token: str, path: str, key: str, file: str) -> Optional[List[Dict[str, Any]]]:
    """Write GET `path`'s `key` list to `file` and return it; None (logged, old file kept) on failure."""
    try:
        items = get_json(token, path, FETCH_TIMEOUT)[key]
        if not isinstance(items, list):
            raise TypeError(f"{key} is not a list")
        write_json(file, {key: items})
        return items
    except Exception as e:
        log.warning("%s fetch failed: %s; keeping the old file", path, failure(e))
        return None


def google_card(url: str, reason: Optional[str], again: bool = False, description: Optional[str] = None,
                button: str = "Allow Google access") -> Dict[str, Any]:
    """The renewal card; by default the loopback one, where `again` (a restart cut a wait short) says the last
    card's link is dead."""
    if description is None:
        description = (("The previous link no longer works (the bridge restarted); use this one. " if again else "")
                       + "Open it on this Mac and press Allow. Google access for the Router lasts a week "
                       "while the app is in testing.")
    return {
        "kind": "action",
        "project": None,
        "title": "Renew Google access for the Router (weekly)",
        "description": description,
        "button": button,
        "url": url,
        "re": GOOGLE_RE.get(reason or "", GOOGLE_RE_SOON),
    }


def google_device_card(code: google_oauth.DeviceCode, reason: Optional[str], repeat: bool) -> Dict[str, Any]:
    """The device-flow card; `repeat` when an earlier device card went out while consent stayed due."""
    return google_card(code.verification_url, reason, button="Open Google", description=(
        ("This card replaces the earlier one; its code no longer works. " if repeat else "")
        + f"Open the link on any device, the phone is fine. Enter the code {code.user_code} and press Allow. "
        f"The code works for about {max(1, round(code.expires_in / 60))} minutes; if you miss it, a new card comes."))


class GoogleRenewal:
    """The weekly Google consent. `check` runs every 60 s on the main loop; when the backend says a
    consent is due and none runs, a daemon thread sends the card, waits for Google and posts the new refresh token.
    With GOOGLE_DEVICE_ENV the device flow: a card with a code at most every 6 h, the token posted with client
    device. Else with GOOGLE_CLIENT_ENV the loopback flow: a card at most once a day, the wait up to 23 h on
    localhost. Nothing here raises into delivery, and nothing logs a secret."""

    def __init__(self, token: str, now: Callable[[], float] = time.time, path: str = GOOGLE_PATH):
        self.token, self.now, self.path = token, now, path
        self.thread: Optional[threading.Thread] = None
        self.warned: Set[str] = set()

    def load(self) -> Dict[str, Any]:
        """The state file; {} if unreadable."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def saved(self) -> Tuple[float, Optional[float]]:
        """(the last card's time, the deadline of a wait that was running) from the file; (0, None) if unreadable."""
        data = self.load()
        try:
            card_at, deadline = data.get("card_at"), (data.get("wait") or {}).get("deadline")
        except AttributeError:
            return 0.0, None
        return (float(card_at) if isinstance(card_at, (int, float)) else 0.0,
                float(deadline) if isinstance(deadline, (int, float)) else None)

    def save(self, data: Dict[str, Any]) -> None:
        try:
            write_json(self.path, data)
        except OSError as e:
            log.warning("google renewal: saving the state failed: %s", failure(e))

    def note(self, text: str, *args: Any) -> None:
        if text not in self.warned:
            log.info(text, *args)
            self.warned.add(text)

    def client(self) -> Optional[Tuple[bool, google_oauth.Client]]:
        """(whether it is the device client, the client); None: renewal off."""
        if os.environ.get(GOOGLE_DEVICE_ENV):
            try:
                return True, google_oauth.parse_client(os.environ[GOOGLE_DEVICE_ENV])
            except (ValueError, KeyError, TypeError):
                self.note("google renewal: %s is not an OAuth client JSON (key installed); ignored", GOOGLE_DEVICE_ENV)
        try:
            return False, google_oauth.parse_client(os.environ.get(GOOGLE_CLIENT_ENV) or "")
        except (ValueError, KeyError, TypeError):
            self.note("google renewal off: %s is not set and %s is missing or not a Desktop OAuth client",
                      GOOGLE_DEVICE_ENV, GOOGLE_CLIENT_ENV)
            return None

    def check(self) -> None:
        found = self.client()
        if found is None or (self.thread is not None and self.thread.is_alive()):
            return
        device, client = found
        try:
            state = get_json(self.token, "/bus/google/consent", FETCH_TIMEOUT)
            due, reason = bool(state["due"]), state.get("reason")
        except Exception as e:
            log.warning("google consent check failed: %s", failure(e))
            return
        if not due:
            data = self.load()
            if "device_cards" in data:  # this due period is over: the next card is no repeat
                data.pop("device_cards")
                self.save(data)
            return
        card_at, deadline = self.saved()
        if device:  # a code lives about 30 min; a restart does not resend, so restarts never spam cards
            again = False
            failed_at = self.load().get("failed_at")
            if self.now() - card_at < GOOGLE_DEVICE_CARD_SECONDS or (
                    isinstance(failed_at, (int, float)) and self.now() - failed_at < GOOGLE_RETRY_SECONDS):
                return
        else:
            # A wait no thread of ours runs and whose deadline is ahead was cut short by a restart: its link is dead,
            # so a new card goes at once. Otherwise (it timed out, or none ran) at most one card a day.
            again = deadline is not None and self.now() < deadline
            if not again and self.now() - card_at < GOOGLE_CARD_SECONDS:
                return
        self.thread = threading.Thread(target=self.renew, args=(client, reason, again, device), daemon=True)
        self.thread.start()
        log.info("google renewal started: %s%s", reason, " (after a restart)" if again else "")

    def renew(self, client: google_oauth.Client, reason: Optional[str], again: bool = False,
              device: bool = False) -> None:
        try:
            if device:
                tokens = google_oauth.device_consent(client, lambda code: self.send_device_card(code, reason),
                                                     GOOGLE_WAIT_SECONDS)
            else:
                tokens = google_oauth.consent(client, lambda url: self.send_card(url, reason, again),
                                              GOOGLE_WAIT_SECONDS)
            if not google_oauth.check(tokens).ok:
                log.warning("google renewal: drive.file not granted; token not sent")
                return
            post_json("/bus/google/token", {"refresh_token": tokens["refresh_token"],
                                            "expires_in": google_oauth.expires_in(tokens),
                                            "client": "device" if device else "desktop"}, self.token)
            log.info("google renewal: token sent")
        except google_oauth.ConsentError as e:
            log.warning("google renewal: %s", e)
        except Exception as e:
            log.warning("google renewal failed: %s", failure(e))
        finally:  # the wait is over: only a restart leaves it in the file
            card_at, deadline = self.saved()
            if deadline is not None:
                self.save({"card_at": card_at})

    def send_card(self, url: str, reason: Optional[str], again: bool) -> None:
        answer = post_json("/bus/out", google_card(url, reason, again), self.token, timeout=FETCH_TIMEOUT)
        now = self.now()
        self.save({"card_at": now, "wait": {"started_at": now, "deadline": now + GOOGLE_WAIT_SECONDS}})
        log.info("google renewal: card %s sent", (answer or {}).get("id"))

    def send_device_card(self, code: google_oauth.DeviceCode, reason: Optional[str]) -> None:
        data = self.load()
        cards = data.get("device_cards")
        cards = cards if isinstance(cards, int) else 0
        try:
            answer = post_json("/bus/out", google_device_card(code, reason, cards > 0), self.token,
                               timeout=FETCH_TIMEOUT)
        except Exception:  # no new device code from Google for a while: every check would ask for one
            self.save({**data, "failed_at": self.now()})
            raise
        self.save({"card_at": self.now(), "device_cards": cards + 1})
        log.info("google renewal: device card %s sent", (answer or {}).get("id"))


class Bridge:
    """Delivery state for one run. `step` is called with every poll's messages; workers report back under `lock`."""

    def __init__(self, token: str, now: Callable[[], float] = time.time):
        self.token, self.now = token, now
        self.lock = threading.Lock()
        self.queue: Dict[str, Message] = {}  # undelivered as of the last poll, oldest first
        self.after: Optional[str] = None  # the highest id seen
        self.delivered: Set[str] = set()  # written to a session: never sent again
        self.acked: Set[str] = set()
        self.noted: Set[str] = set()  # undelivered reported
        self.busy: Set[str] = set()  # projects with a worker running
        self.failed: Dict[str, Tuple[int, float, str]] = {}  # project -> (failures in a row, next try, reason)
        self.projects: Optional[List[str]] = None  # registry names in projects.yaml order; None until fetched
        self.live: Dict[str, Dict[str, Any]] = {}  # project -> its live entry
        self.remote: Dict[str, str] = {}  # project -> its live session id, whose socket is not on this machine
        self.registry_due = self.live_due = 0.0
        self.google = GoogleRenewal(token, now)

    def refresh(self) -> None:
        now = self.now()
        if now >= self.registry_due:
            projects = mirror(self.token, "/bus/projects", "projects", REGISTRY_PATH)
            if projects is not None:
                self.projects = [p.get("name") for p in projects]
            self.registry_due = now + REGISTRY_SECONDS
            try:
                self.google.check()
            except Exception as e:  # never into delivery
                log.warning("google check failed: %s", failure(e))
        if now >= self.live_due:
            live = mirror(self.token, "/bus/live", "live", LIVE_PATH)
            if live is not None:
                self.live = {e["project"]: e for e in live}
            self.live_due = now + (OFFLINE_RETRY_SECONDS if self.waiting() else LIVE_SECONDS)

    def waiting(self) -> bool:
        """Whether a queued message waits for a registered project to come online."""
        with self.lock:
            return any(p and p not in self.live and (self.projects is None or p in self.projects)
                       for p in (m.get("project") for m in self.queue.values()))

    def step(self, messages: List[Message]) -> None:
        with self.lock:
            self.queue = {m["id"]: m for m in messages}
            for ids in (self.delivered, self.acked, self.noted):
                ids.intersection_update(self.queue)
        self.after = max([self.after or "", *self.queue]) or None
        if self.waiting():  # a new orchestrator gets its queue within seconds, not at the next 30 s mirror
            self.live_due = min(self.live_due, self.now() + OFFLINE_RETRY_SECONDS)
        self.ack()
        self.dispatch()
        self.note_undelivered()

    def ack(self) -> None:
        """Ack every delivered message not acked yet; a failure is retried at the next step."""
        with self.lock:
            ids = sorted(self.delivered - self.acked)
        if not ids:
            return
        try:
            post_json("/bus/in/ack", {"ids": ids}, self.token, timeout=FETCH_TIMEOUT)
        except Exception as e:  # stays in `delivered`: acked again later, never sent again
            log.warning("ack failed: %s", failure(e))
            return
        with self.lock:
            self.acked.update(ids)
        log.info("acked %s", ",".join(ids))

    def dispatch(self) -> None:
        now = self.now()
        by_project: Dict[str, List[Message]] = {}
        with self.lock:
            for p in set(self.remote) - set(self.live):  # gone offline: its return logs the skip again
                del self.remote[p]
            for i, m in self.queue.items():
                p = m.get("project")
                if p and p in self.live and i not in self.delivered:
                    by_project.setdefault(p, []).append(m)
            for p, msgs in by_project.items():
                session = self.live[p]["session_id"]
                path = os.path.join(SOCKET_DIR, f"{session}.sock")
                if not os.path.exists(path):  # another machine's bridge delivers it: no connect, no ack, no backoff
                    if self.remote.get(p) != session:
                        log.info("skip %s: session %s is not on this machine", p, session)
                        self.remote[p] = session
                    self.failed.pop(p, None)  # a later local failure starts its backoff afresh
                    continue
                self.remote.pop(p, None)
                if p in self.busy or now < self.failed.get(p, (0, 0.0, ""))[1]:
                    continue
                self.busy.add(p)
                threading.Thread(target=self.deliver, args=(p, path, msgs), daemon=True).start()

    def deliver(self, project: str, path: str, msgs: List[Message]) -> None:
        """Worker: send a project's messages in order to its live session's socket; stop at the first failure."""
        try:
            for m in msgs:
                ev = event_for(m)
                try:
                    answer = send_event(path, ev["content"], ev["meta"], SEND_TIMEOUT)
                    if answer != "ok":
                        raise OSError(answer[:80] or "no answer")
                except Exception as e:
                    reason = str(e) if type(e) is OSError else type(e).__name__
                    with self.lock:
                        n = self.failed.get(project, (0, 0.0, ""))[0] + 1
                        self.failed[project] = (n, self.now() + min(2 ** n, RETRY_MAX_SECONDS), reason)
                    log.warning("deliver %s to %s failed: socket error: %s", m["id"], project, reason)
                    return
                with self.lock:
                    self.delivered.add(m["id"])
                    self.failed.pop(project, None)
                log.info("delivered %s to %s (%d chars)", m["id"], project, len(ev["content"]))
                self.ack()  # at once, not at the next step
        finally:
            with self.lock:
                self.busy.discard(project)

    def reason(self, m: Message) -> str:
        """In plain words. A bad name is noted by the backend at once; here only when it had no registry yet."""
        p = m.get("project")
        if not p or self.projects and p not in self.projects:
            return bad_name((m.get("source_file") or {}).get("name", ""), p, self.projects or [])
        if p not in self.live:
            return f"{p} has no live orchestrator; the message waits and is delivered when it comes online."
        if p in self.remote:
            return f"{p}'s session is on another machine and was not delivered from there."
        detail = self.failed.get(p, (0, 0.0, "no answer"))[2]
        return f"{p}'s orchestrator did not take the message ({detail}); the bridge keeps trying."

    def note_undelivered(self) -> None:
        now = self.now()
        with self.lock:
            due = [(i, self.reason(m)) for i, m in self.queue.items()
                   if i not in self.delivered and i not in self.noted and m.get("project") not in self.busy
                   and now - created_at(m) >= UNDELIVERED_SECONDS]
        for i, reason in due:
            try:
                post_json("/bus/in/undelivered", {"id": i, "reason": reason}, self.token, timeout=FETCH_TIMEOUT)
            except Exception as e:  # tried again next poll
                log.warning("undelivered note for %s failed: %s", i, failure(e))
                continue
            with self.lock:
                self.noted.add(i)
            log.info("not delivered %s: %s", i, reason)


def bad_name(file_name: str, project: Optional[str], names: List[str]) -> str:
    """The backend's texts (app.bus.bad_name), kept the same: the bridge is deployed on its own, stdlib only.
    With no names to list (no registry yet) the list is left out."""
    valid = (f"Valid names: {', '.join(names)}. Send the message again under one of them." if names
             else "Send the message again under the right project name.")
    if not project:
        return f'The file name "{file_name}" has no project. Name the file YYYY-MM-DD_HHMM_<project>.md. {valid}'
    return f'Unknown project name "{project}". {valid}'


def run(token: str, now: Callable[[], float] = time.time) -> None:
    bridge = Bridge(token, now)
    backoff = 1
    log.info("bridge up: %s", ROUTER_URL)
    while True:
        bridge.refresh()
        try:
            messages = poll(token, bridge.after, OFFLINE_RETRY_SECONDS if bridge.waiting() else WAIT_SECONDS)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as e:
            # HTTPError (a URLError/OSError) carries a status code; log nothing else.
            log.warning("poll failed: %s; retry in %ds", failure(e), backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
            continue
        backoff = 1
        bridge.step(messages)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    tok = token()
    if not tok:
        log.error("ROUTER_BRIDGE_TOKEN is not set; export it in ~/.zshrc")
        sys.exit(1)
    run(tok)


if __name__ == "__main__":
    main()
