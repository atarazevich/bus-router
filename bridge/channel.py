#!/usr/bin/python3
"""Router channel: a stdio MCP server that Claude Code loads as a channel.

Stdlib only; runs on the macOS system python3 (3.9). Loaded by Claude Code with the router channel flags (see README).

- MCP over stdio, one JSON-RPC message per line. Declares the `claude/channel`
  capability and the tools `reply`, `send`, `register`; its `instructions` are
  prompts/channel-instructions.md. Nothing but JSON-RPC is written to stdout.
- Start: the parent `claude` pid -> ~/.claude/sessions/<pid>.json -> sessionId, name,
  cwd. Channel events reach the session only if that `claude` was started with
  `--dangerously-load-development-channels` naming `server:router` (read from its argv; unreadable -> assume on).
  Off: no hello, heartbeat or socket, so the session is never live; the instructions and the first tool result
  say so, and the tools still work. realpath(cwd) is matched against the registry cache (every folder realpath'ed
  too): equal -> orchestrator, inside -> sender, else unknown. POST /bus/channel/hello;
  the answer's text is pushed as one event (meta kind=hello). Unreachable: one event,
  then a retry every 30 s. A `register` answered `registered` says hello again at once
  as that project's orchestrator (the registry cache may not have it yet).
- Online: listens on ~/.cache/router/channels/<session_id>.sock (0600). Each line there
  is {content, meta}; it is pushed as one `notifications/claude/channel` event, and `ok`
  is answered only after the event is written and flushed. A bus_id pushed before is
  answered `ok` without a second event. Heartbeat every 30 s with the session name
  re-read; live=false (another session took over) stops the listener and says so.
- Tool calls run in worker threads, so a slow backend never blocks the stdio loop;
  their responses may come back out of order.
- stdin EOF or SIGTERM/SIGHUP (/exit sends both): remove the socket, bye, exit.

Log: ~/Library/Logs/router-channel.log (1 MB, then .1); never message text or tokens.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import urllib.error
from collections import OrderedDict
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Tuple

import bridge
from bridge import error_reason, post_json, setting, token

ROOT = Path(__file__).resolve().parent.parent
INSTRUCTIONS_FILE = ROOT / "prompts" / "channel-instructions.md"
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
LOG_FILE = Path.home() / "Library" / "Logs" / "router-channel.log"
PROTOCOL_VERSION = "2025-06-18"
NOTIFY_METHOD = "notifications/claude/channel"
HEARTBEAT_SECONDS = 30
TIMEOUT = 10  # backend calls
REGISTER_TIMEOUT = 90  # register and teams write projects.yaml on Drive and may wait for another edit
# A failed register may have been written all the same; a repeat then answers `registered`.
REGISTER_RETRY = "Call `register` again with the same name and about; it is safe to repeat."
TEAMS_RETRY = "Call `teams` again with the same list; it is safe to repeat."
BYE_TIMEOUT = 1.5  # Claude Code ends the server soon after /exit
PUSHED_MAX = 1000  # bus_ids remembered, so a message delivered twice is shown once
CHANNELS_FLAG = "--dangerously-load-development-channels"  # given with CHANNELS_VALUE at the session's start
CHANNELS_VALUE = "server:router"
OWNER = setting("ROUTER_OWNER", "the owner")  # the owner's name, as the sessions read it
CHANNELS_OFF = ("Channel events are off in this session (Claude Code was started without the router channel flag, "
                f"e.g. after /restart), so {OWNER}'s messages cannot reach it and the Router does not count it as "
                "online. Restart this session with the router channel flags (bridge/README.md).")

log = logging.getLogger("router-channel")

_STR = {"type": "string"}
_LINKS = {"type": "array", "items": {"type": "string"}, "description": "Google Drive links"}
_KIND = {"type": "string", "enum": ["info", "action", "confirm", "conflict"], "default": "info",
         "description": (f"What you need from {OWNER}. "
                         "info: nothing, they only need to know. "
                         "action: only they can do the next step (open a link, press Allow); needs url. "
                         "confirm: a yes/no or a choice from them; they answer through voice Claude. "
                         "conflict: something does not match what was agreed, or two instructions disagree.")}
_RE = {"type": "string", "maxLength": 200,
       "description": "one short line: the meaning of the question or task this answers, not an id"}
_URL = {"type": "string", "description": f"for kind action: the link {OWNER} opens"}
_BUTTON = {"type": "string", "description": "for kind action: the button label (default Open)"}
_OUT = {"title": {"type": "string", "description": "one line: what happened"},
        "description": {"type": "string",
                        "description": "up to four short lines; required, except for kind action"},
        "context": {"type": "string", "description": "everything else: details, behind the More button"},
        "links": _LINKS, "kind": _KIND, "re": _RE, "url": _URL, "button": _BUTTON}
TOOLS = [
    {
        "name": "reply",
        "description": (f"Answer a router message (bus_id from the <channel> tag). Reaches {OWNER}'s Telegram and "
                        "from-router. Set kind by what you need from them, and re to what this answers."),
        "inputSchema": {"type": "object", "properties": dict({"bus_id": _STR}, **_OUT),
                        "required": ["bus_id", "title"]},
    },
    {
        "name": "send",
        "description": (f"Tell {OWNER} something that answers no router message. Set kind by what you need from them; "
                        "re, if it follows up on an earlier task."),
        "inputSchema": {"type": "object", "properties": _OUT, "required": ["title"]},
    },
    {
        "name": "register",
        "description": "Register this folder as a project with the router (when the router asks who you are).",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "lowercase letters, digits and -"},
                           "about": {"type": "string", "description": "one line: what the project is"}},
            "required": ["name", "about"],
        },
    },
    {
        "name": "teams",
        "description": ("Set this project's teams in projects.yaml: the list replaces them all. Call it whenever a "
                        "team is added, removed, paused or renamed; [] if you work alone. Only the project's "
                        "orchestrator."),
        "inputSchema": {
            "type": "object",
            "properties": {"teams": {"type": "array", "maxItems": 20, "items": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "the team's session name"},
                               "owns": {"type": "string", "description": "one short line: what the team owns"},
                               "status": {"type": "string", "enum": ["active", "paused"]},
                               "schedule": {"type": "string", "description": "optional, one line: when it runs"}},
                "required": ["name", "owns", "status"]}}},
            "required": ["teams"],
        },
    },
]
REQUIRED = {t["name"]: t["inputSchema"]["required"] for t in TOOLS}


# --- session and folder ------------------------------------------------------

def parent_of(pid: int) -> Tuple[int, str]:
    """(ppid, command name) of a process, via ps."""
    out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    ppid, _, comm = out.partition(" ")
    return int(ppid or 0), comm.strip()


def find_claude_pid(start: int, parent: Callable[[int], Tuple[int, str]] = parent_of) -> Tuple[Optional[int], List[int]]:
    """Walk up from `start`; return (pid of the first `claude` ancestor, the chain walked)."""
    chain, pid = [], parent(start)[0]
    while pid > 1 and len(chain) < 20:
        chain.append(pid)
        ppid, comm = parent(pid)
        if os.path.basename(comm) == "claude":
            return pid, chain
        pid = ppid
    return None, chain


def claude_argv(pid: Optional[int]) -> Optional[List[str]]:
    """The argv of the `claude` process, split on whitespace (enough to find a flag and its value); None if unread."""
    if pid is None:
        return None
    try:
        out = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=2).stdout
    except Exception:  # a timeout too: unread
        return None
    return out.split() or None


def channels_on(argv: List[str]) -> bool:
    """Whether CHANNELS_FLAG names CHANNELS_VALUE as a whole entry: `--flag=value`, or the arguments after `--flag`
    up to the next option; entries are split on commas and whitespace."""
    for i, arg in enumerate(argv):
        if arg.startswith(CHANNELS_FLAG + "="):
            values = [arg[len(CHANNELS_FLAG) + 1:]]
        elif arg == CHANNELS_FLAG:
            values = []
            for v in argv[i + 1:]:
                if v.startswith("-"):
                    break
                values.append(v)
        else:
            continue
        if CHANNELS_VALUE in ",".join(values).replace(" ", ",").split(","):
            return True
    return False


def read_session(pid: Optional[int]) -> Dict[str, str]:
    """sessionId, name, cwd from ~/.claude/sessions/<pid>.json (never the .key file)."""
    try:
        data = json.loads((SESSIONS_DIR / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return {}
    return {k: data[k] for k in ("sessionId", "name", "cwd") if isinstance(data.get(k), str)}


def match_folder(cwd: str, projects: List[Dict[str, Any]]) -> Tuple[str, Optional[str]]:
    """(role, project) of a folder, both sides realpath'ed: a project's folder -> orchestrator; inside one (the
    deepest, if nested) -> sender; else ("unknown", None)."""
    here = os.path.realpath(cwd)
    inside: Optional[Tuple[str, str]] = None
    for p in projects:
        folder, name = p.get("folder"), p.get("name")
        if not (isinstance(folder, str) and folder and isinstance(name, str)):
            continue
        root = os.path.realpath(folder)
        if here == root:
            return "orchestrator", name
        if here.startswith(root.rstrip(os.sep) + os.sep) and (inside is None or len(root) > len(inside[0])):
            inside = (root, name)
    return ("sender", inside[1]) if inside else ("unknown", None)


def load_projects() -> List[Dict[str, Any]]:
    """The registry cache the bridge writes. Raises OSError/ValueError/KeyError if missing or broken."""
    with open(bridge.REGISTRY_PATH, encoding="utf-8") as f:
        projects = json.load(f)["projects"]
    if not isinstance(projects, list):
        raise ValueError("projects is not a list")
    return [p for p in projects if isinstance(p, dict)]


class Unready(Exception):
    """Hello cannot be sent yet (no session file, no registry cache, no token)."""


# --- local socket: events in -------------------------------------------------

class _Conn(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        channel: Channel = self.server.channel  # type: ignore[attr-defined]
        for raw in self.rfile:
            try:
                ev = json.loads(raw)
                content, meta = ev["content"], ev.get("meta") or {}
                if not isinstance(content, str) or not isinstance(meta, dict):
                    raise ValueError("content must be a string, meta an object")
            except (ValueError, KeyError, TypeError) as e:
                self.wfile.write(f"error {e}\n".encode())
                continue
            if channel.push_once(content, meta):  # returns after stdout is flushed
                log.info("event pushed bus_id=%s len=%d", meta.get("bus_id"), len(content))
            self.wfile.write(b"ok\n")


class _Listener(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = False


def answers(path: Path) -> bool:
    """Whether something accepts connections on a unix socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.connect(str(path))
            return True
        except OSError:
            return False


# --- the channel -------------------------------------------------------------

class Channel:
    def __init__(self, out: IO[str], instructions: str, claude_pid: Optional[int] = None, channels: bool = True):
        self.out = out
        self.channels = channels  # False: events would be dropped, so never say hello
        self.instructions = instructions if channels else f"{CHANNELS_OFF}\n\n{instructions}"
        self.off_told = channels  # the first tool result says CHANNELS_OFF
        self.claude_pid = claude_pid
        self.lock = threading.Lock()  # every stdout write
        self.pushed: "OrderedDict[str, None]" = OrderedDict()  # bus_ids pushed, oldest first
        self.pushed_lock = threading.Lock()
        self.initialized = threading.Event()
        self.stop = threading.Event()
        self.session: Dict[str, str] = {}
        self.folder: Optional[str] = None
        self.role: Optional[str] = None  # orchestrator | sender | unknown; None until matched
        self.project: Optional[str] = None
        self.registered: Optional[str] = None  # the project `register` made this folder; the cache may lag
        self.status: Optional[str] = None  # the hello answer; None until answered
        self.warned = False  # one event per outage at start
        self.closing = threading.Lock()  # held for good by the first close
        self.hello_lock = threading.Lock()  # hello and the listen it starts
        self.listener: Optional[_Listener] = None
        self.sock: Optional[Path] = None
        self.sock_ino: Optional[int] = None

    # stdout --------------------------------------------------------------

    def write(self, msg: dict) -> None:
        """One JSON-RPC message per line; returns after it is flushed."""
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            self.out.write(line + "\n")
            self.out.flush()

    def notify(self, content: str, meta: dict) -> None:
        clean = {str(k): str(v) for k, v in meta.items() if v is not None}
        self.write({"jsonrpc": "2.0", "method": NOTIFY_METHOD, "params": {"content": content, "meta": clean}})

    def push_once(self, content: str, meta: dict) -> bool:
        """Push a delivered message unless its bus_id was pushed already (a late ok, a bridge restart before the
        ack). True if pushed."""
        bus_id = meta.get("bus_id")
        with self.pushed_lock:
            if bus_id is not None and bus_id in self.pushed:
                log.info("event %s pushed already", bus_id)
                return False
            self.notify(content, meta)
            if bus_id is not None:
                self.pushed[bus_id] = None
                if len(self.pushed) > PUSHED_MAX:
                    self.pushed.popitem(last=False)
        return True

    # MCP -----------------------------------------------------------------

    def handle(self, msg: dict) -> Optional[dict]:
        """Answer one request; None for notifications."""
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            if method == "notifications/initialized":
                self.initialized.set()
            return None
        if method == "initialize":
            result: dict = {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
                "serverInfo": {"name": "router", "version": "1.0.0"},
                "instructions": self.instructions,
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            p = msg.get("params") or {}
            name = p.get("name")
            if name not in REQUIRED:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool: {name}"}}
            threading.Thread(target=self.answer_tool, args=(mid, name, p.get("arguments") or {}), daemon=True).start()
            return None
        elif method == "ping":
            result = {}
        else:  # server/discover (sent before initialize) included
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve_stdio(self, inp: IO[str]) -> None:
        for line in inp:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            log.info("rpc %s", msg.get("method") or f"response {msg.get('id')}")
            reply = self.handle(msg)
            if reply is not None:
                self.write(reply)

    # tools ---------------------------------------------------------------

    def answer_tool(self, mid: Any, name: str, args: Dict[str, Any]) -> None:
        """Worker: run one tool and write its response."""
        text, failed = self.call_tool(name, args)
        with self.lock:
            told, self.off_told = self.off_told, True
        if not told:
            text = f"{CHANNELS_OFF}\n\n{text}"
        log.info("tool %s: %s", name, text if failed else "ok")
        self.write({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}],
                                                             "isError": failed}})

    def call_tool(self, name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
        """(result text, is error). Never raises."""
        missing = [k for k in REQUIRED[name] if args.get(k) in (None, "")]  # teams may be []
        if missing:
            return f"Missing: {', '.join(missing)}.", True
        if self.role is None:
            return ("The router channel is still starting: this session is not matched to a project yet. "
                    "Try again shortly."), True
        if name == "teams":
            if self.role != "orchestrator":
                return ("Only the project's orchestrator (the session in the project's own folder) sets its teams; "
                        "this session is not it."), True
            if not isinstance(args["teams"], list):
                return "teams must be a JSON array of objects.", True
            return self.call("/bus/channel/teams", {
                "session_id": self.session.get("sessionId"), "project": self.project, "teams": args["teams"]},
                lambda r: str(r.get("text") or "Teams saved."), REGISTER_TIMEOUT, TEAMS_RETRY)
        if name == "register":
            if self.role != "unknown":
                return (f"This folder already belongs to the project {self.project}, so there is nothing to register. "
                        "`register` is only for a folder the router does not know."), True
            answer: Dict[str, Any] = {}

            def ok(r: Dict[str, Any]) -> str:
                answer.update(r)
                return str(r.get("text") or "Registration sent.")

            text, failed = self.call("/bus/channel/register", {
                "session_id": self.session.get("sessionId"), "name": args["name"], "about": args["about"],
                "folder": self.folder}, ok, REGISTER_TIMEOUT, REGISTER_RETRY)
            if answer.get("status") == "registered" and answer.get("project"):
                self.registered = str(answer["project"])  # this folder is now that project's folder
                if not self.channels:
                    self.role, self.project = "orchestrator", self.registered
                elif not self.hello():
                    self.status = None  # the connector retries
            return text, failed
        if self.role == "unknown":
            return ("This folder is not a registered project, so nothing can be sent from it. "
                    "Register it first with the `register` tool."), True
        body: Dict[str, Any] = {k: args.get(k) for k in ("title", "description", "context", "kind", "re", "url",
                                                         "button")}
        body["drive_links"] = args.get("links")
        if name == "reply":  # the backend takes the project of the message replied to
            body["in_reply_to"] = args["bus_id"]
        else:
            body["project"] = self.project
        body = {k: v for k, v in body.items() if v is not None}
        return self.call("/bus/out", body, lambda r: f"Sent to {OWNER} (message {r.get('id')}).")

    def call(self, path: str, body: Dict[str, Any], ok: Callable[[Dict[str, Any]], str],
             timeout: float = TIMEOUT, retry: Optional[str] = None) -> Tuple[str, bool]:
        """`retry` replaces the "nothing was sent" advice on a 5xx or network failure (a 4xx is not worth repeating)."""
        tok = token()
        if not tok:
            return "ROUTER_BRIDGE_TOKEN is not set (export it in ~/.zshrc); nothing was sent.", True
        try:
            return ok(post_json(path, body, tok, timeout)), False
        except urllib.error.HTTPError as e:
            advice = retry if retry and e.code >= 500 else "Nothing was sent."
            return f"The router refused it (HTTP {e.code}): {error_reason(e)}. {advice}", True
        except Exception as e:
            return (f"The router is unreachable ({bridge.failure(e)}). "
                    f"{retry or 'Nothing was sent; try again later.'}"), True

    # handshake -----------------------------------------------------------

    def hello(self) -> bool:
        """Match the folder and say hello; push the answer. False (after one event per outage) if not answered.
        One at a time: the connector and a `register` may both say hello."""
        with self.hello_lock:
            return self._hello()

    def match(self) -> None:
        """Read the session file and match its folder: role and project. Raises Unready."""
        self.session = read_session(self.claude_pid)
        if not self.session.get("sessionId"):
            raise Unready("its Claude Code session file is not found")
        self.folder = os.path.realpath(self.session.get("cwd") or os.getcwd())
        if self.registered:
            self.role, self.project = "orchestrator", self.registered
            return
        try:
            projects = load_projects()
        except (OSError, ValueError, KeyError) as e:
            raise Unready(f"no registry cache ({type(e).__name__}); is the bridge running?") from e
        self.role, self.project = match_folder(self.folder, projects)

    def _hello(self) -> bool:
        try:
            self.match()
            tok = token()
            if not tok:
                raise Unready("ROUTER_BRIDGE_TOKEN is not set")
            answer = post_json("/bus/channel/hello", {
                "session_id": self.session["sessionId"], "name": self.session.get("name") or "",
                "cwd": self.folder, "project": self.project, "role": self.role}, tok, TIMEOUT)
            status, text = str(answer["status"]), str(answer.get("text") or "")
        except Exception as e:
            reason = str(e) if isinstance(e, Unready) else \
                f"HTTP {e.code}: {error_reason(e)}" if isinstance(e, urllib.error.HTTPError) else bridge.failure(e)
            log.warning("hello failed: %s", reason)
            if not self.warned:
                self.warned = True
                self.notify(f"The router channel cannot connect yet: {reason}. It retries every "
                            f"{HEARTBEAT_SECONDS} s; messages wait in the router's queue meanwhile.",
                            {"kind": "hello", "status": "unreachable", "project": self.project})
            return False
        self.status = status
        self.project = answer.get("project") or self.project
        if status == "unknown":
            self.role = "unknown"
        log.info("hello %s role=%s project=%s", status, self.role, self.project)
        self.notify(text, {"kind": "hello", "status": status, "project": self.project})
        if status == "online":
            self.listen()
        return True

    def heartbeat(self) -> None:
        name = read_session(self.claude_pid).get("name") or self.session.get("name") or ""
        tok = token()
        try:
            if not tok:
                raise Unready("ROUTER_BRIDGE_TOKEN is not set")
            live = post_json("/bus/channel/heartbeat", {"session_id": self.session["sessionId"], "name": name},
                             tok, TIMEOUT).get("live")
        except Exception as e:
            log.warning("heartbeat failed: %s", e if isinstance(e, Unready) else bridge.failure(e))
            return
        if live is not False:
            return
        log.info("heartbeat: no longer live")
        self.unlisten()
        self.status = "offline"
        self.notify(f"This session is no longer the live orchestrator of {self.project}: another session took "
                    "over. Router messages now go to that session. To be the orchestrator again, exit that one "
                    "and restart this one with the router channel flags.",
                    {"kind": "offline", "status": "offline", "project": self.project})

    def run(self) -> None:
        """The connector thread: hello until answered, then heartbeat while online. An unknown folder waits: a
        `register` may bring it online. Channels off: only match the folder (until it can), for the tools."""
        self.initialized.wait()
        while not self.stop.is_set():
            if not self.channels:
                try:
                    self.match()
                    log.info("channels off: role=%s project=%s", self.role, self.project)
                    return
                except Unready as e:
                    log.warning("match failed: %s", e)
            elif self.status is None:
                self.hello()
            elif self.status == "online":
                self.heartbeat()
            elif self.status != "unknown":
                return
            self.stop.wait(HEARTBEAT_SECONDS)

    def close(self) -> bool:
        """stdin closed or a signal: remove the socket file, then bye if online. Runs once; False if another call
        already did or is doing it. Nothing here waits on the listener threads."""
        if not self.closing.acquire(blocking=False):
            return False
        self.stop.set()
        self.remove_socket()
        if self.status == "online":
            self.bye(BYE_TIMEOUT)
        return True

    def bye(self, timeout: float = 3) -> None:
        try:
            post_json("/bus/channel/bye", {"session_id": self.session["sessionId"]}, token() or "", timeout)
            log.info("bye")
        except Exception as e:
            log.warning("bye failed: %s", bridge.failure(e))

    # socket --------------------------------------------------------------

    def listen(self) -> None:
        if self.stop.is_set() or self.listener is not None:
            return
        folder = Path(bridge.SOCKET_DIR)
        path = folder / f"{self.session['sessionId']}.sock"
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            if path.exists() or path.is_symlink():
                if answers(path):
                    raise FileExistsError("another channel listens on it")
                path.unlink()  # stale: left by a crash
            old = os.umask(0o177)  # socket file created 0600
            try:
                server = _Listener(str(path), _Conn)
            finally:
                os.umask(old)
        except OSError as e:
            log.warning("listen %s failed: %s", path, e)
            self.bye()
            self.status = "offline"
            self.notify(f"The router channel could not open its socket {path}: {e}. So this session is offline "
                        f"for {self.project}: messages wait in the router's queue. Restart it with the router channel flags.",
                        {"kind": "error", "status": "no_socket", "project": self.project})
            return
        server.channel = self  # type: ignore[attr-defined]
        self.listener, self.sock, self.sock_ino = server, path, path.stat().st_ino
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        log.info("listening %s", path)

    def unlisten(self) -> None:
        server, self.listener = self.listener, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        self.remove_socket()
        log.info("stopped listening")

    def remove_socket(self) -> None:
        try:
            if self.sock and self.sock.stat().st_ino == self.sock_ino:  # never another channel's socket
                self.sock.unlink()
                log.info("socket removed")
        except OSError:
            pass


def setup_log() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(str(LOG_FILE), maxBytes=1 << 20, backupCount=1)
    handler.setFormatter(logging.Formatter(f"%(asctime)s [{os.getpid()}] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def read_instructions() -> str:
    try:
        return INSTRUCTIONS_FILE.read_text(encoding="utf-8").replace("{ROUTER_OWNER}", OWNER)
    except OSError as e:
        log.warning("instructions not read: %s", type(e).__name__)
        return ""


def main() -> None:
    setup_log()
    out, sys.stdout = sys.stdout, sys.stderr  # the real stdout carries JSON-RPC only
    claude_pid, chain = find_claude_pid(os.getpid())
    log.info("start pid=%d chain=%s claude=%s", os.getpid(), chain, claude_pid)
    argv = claude_argv(claude_pid)
    on = argv is None or channels_on(argv)
    log.info("channels %s (argv %s)", "on" if on else "off", "unreadable, assumed on" if argv is None else "read")
    channel = Channel(out, read_instructions(), claude_pid, on)

    def on_signal(signum: int, _frame: object) -> None:
        log.info("signal %d", signum)
        if channel.close():  # else the main thread is closing already and exits when done
            logging.shutdown()
            os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    threading.Thread(target=channel.run, daemon=True).start()
    try:
        channel.serve_stdio(sys.stdin)
    finally:
        log.info("stdin closed")
        channel.close()


if __name__ == "__main__":
    main()
