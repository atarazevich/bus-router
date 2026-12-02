"""Claude Code Stop hook: posts a live orchestrator's last message to the Router (POST /bus/last).

Runs after every turn of every session on the Mac, so the path for any other session must stay fast:
stdin -> session_id in ~/.cache/router/live.json (the bridge's mirror of GET /bus/live) -> no match -> exit.
For a match, a detached child (`--send`) does the POST, so the session never waits on the network.
Always exits 0 and prints nothing; errors go, one line each, to ~/Library/Logs/router-last-hook.log
(never the message text or the token). Stdlib only; runs on the macOS system python3 (3.9).
"""
import json
import os
import sys
import time

HOME = os.path.expanduser("~")
LIVE = os.path.join(HOME, ".cache", "router", "live.json")
LOG = os.path.join(HOME, "Library", "Logs", "router-last-hook.log")
LOG_MAX = 1 << 20  # bytes; then the log moves to .1
CHUNK = 1 << 16  # transcript read size, from the end
TAIL = 8 << 20  # read at most this much of the transcript
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")  # the repo root, for app.config


def log(session, reason):
    try:
        try:
            if os.path.getsize(LOG) > LOG_MAX:
                os.replace(LOG, LOG + ".1")
        except OSError:
            pass
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), session or "-", reason))
    except Exception:
        pass


class TailLimit(Exception):
    """The transcript's last TAIL bytes hold no complete assistant line."""


def live_entry(session_id):
    """The live entry {project, session_id, name, ...} of this session, or None."""
    with open(LIVE, encoding="utf-8") as f:
        live = json.load(f)["live"]
    return next((e for e in live if e.get("session_id") == session_id), None)


def _lines_from_end(path):
    """The file's complete lines, last first, from its last TAIL bytes, read in CHUNK pieces. Each byte is joined
    once, so a huge line costs linear time. Raises TailLimit on reaching TAIL inside a line."""
    with open(path, "rb") as f:
        pos = f.seek(0, os.SEEK_END)
        limit = max(0, pos - TAIL)
        pieces = []  # the current line, its pieces last first
        while pos > limit:
            step = min(CHUNK, pos - limit)
            pos -= step
            f.seek(pos)
            parts = f.read(step).split(b"\n")
            for part in reversed(parts[1:]):
                pieces.append(part)
                yield b"".join(reversed(pieces))
                pieces = []
            pieces.append(parts[0])
        if pos > 0:
            raise TailLimit()
        yield b"".join(reversed(pieces))


def transcript_text(path):
    """The text blocks of the last assistant message (all lines sharing its message.id), joined by a blank line,
    as Claude Code shows separate text blocks. Sidechain lines are skipped. "" if the turn's end is not written
    yet (a user line comes first) or the message has no text. Raises TailLimit if the last TAIL bytes hold no
    complete assistant line."""
    target, texts = None, []
    try:
        for raw in _lines_from_end(path):
            if not raw.strip():
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict) or line.get("isSidechain") or line.get("type") not in ("assistant", "user"):
                continue
            message = line.get("message") or {}
            if line["type"] == "user":
                break
            if target is None:
                target = message.get("id") or ""
            elif (message.get("id") or "") != target:
                break
            content = message.get("content")
            blocks = content if isinstance(content, list) else []
            texts += [b["text"] for b in reversed(blocks)
                      if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    except TailLimit:
        if target is None:
            raise
    return "\n\n".join(reversed(texts))


def hook(stdin):
    """The Stop hook. Returns without waiting for the POST."""
    stage, name = "stdin", None
    try:
        payload = json.loads(stdin.read())
        name = payload["session_id"]
        stage = "live"
        entry = live_entry(name)
        if not entry or not entry.get("project"):
            return
        project, name = entry["project"], entry.get("name") or name
        stage = "transcript"
        text = payload.get("last_assistant_message")
        if not isinstance(text, str):
            text = transcript_text(payload["transcript_path"])
        if not text.strip():
            return
        stage = "spawn"
        import datetime
        import subprocess

        body = json.dumps({"project": project, "session": name, "text": text,
                           "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}).encode()
        child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--send"], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                 start_new_session=True)
        child.stdin.write(body)
        child.stdin.close()
    except Exception as e:
        log(name, "%s: %s" % (stage, type(e).__name__))


def zshrc_token():
    """ROUTER_BRIDGE_TOKEN from the last `export ROUTER_BRIDGE_TOKEN=` line of ~/.zshrc, or None: for a session
    started before the export. A quoted value ends at its closing quote; an unquoted one at the first whitespace or
    `#`. An empty value, or one with `$` or a backtick (an expansion we cannot do), gives None. Never logged."""
    import re

    pattern = re.compile(r"^\s*export\s+ROUTER_BRIDGE_TOKEN=(.*)$")
    value = None
    try:
        with open(os.path.join(HOME, ".zshrc"), encoding="utf-8", errors="replace") as f:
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


def send(stdin):
    """The detached child: POST the payload on stdin to $ROUTER_URL/bus/last."""
    session = None
    try:
        body = stdin.read()
        session = json.loads(body).get("session")
        token = os.environ.get("ROUTER_BRIDGE_TOKEN") or zshrc_token()
        if not token:
            log(session, "send: ROUTER_BRIDGE_TOKEN is not set")
            return
        import urllib.request

        sys.path.append(ROOT)
        from app.config import setting  # env, else app/private.json, as the bridge

        url = setting("ROUTER_URL").rstrip("/") + "/bus/last"
        request = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # no system proxy lookup
        with opener.open(request, timeout=3) as response:
            if response.status != 202:
                log(session, "send: %d" % response.status)
    except RuntimeError as e:  # a missing setting: its name
        log(session, "send: %s" % e)
    except Exception as e:  # an HTTPError's status, else the type of a URLError's cause or of the error
        log(session, "send: %s" % (getattr(e, "code", None) or type(getattr(e, "reason", e)).__name__))


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--send"]:
            send(sys.stdin.buffer)
        else:
            hook(sys.stdin.buffer)
    except BaseException:
        pass
    sys.exit(0)
