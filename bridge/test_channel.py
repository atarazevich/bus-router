import http.server
import io
import json
import os
os.environ.setdefault("ROUTER_URL", "http://router.test")  # tests never need the private settings file
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["ROUTER_OWNER"] = "Ada"  # made up: the tests never use the private default
import bridge  # noqa: E402
import channel  # noqa: E402
from bridge import send_event  # noqa: E402

SID = "5f0c1d2e-0000-4000-8000-000000000001"
PID = 4242


def rpc(ch, lines, expect=None):
    """Serve the lines; wait for `expect` answers (tool calls answer from threads), sorted by id."""
    ch.serve_stdio(io.StringIO("".join(json.dumps(m) + "\n" for m in lines)))
    expect = expect or sum("id" in m for m in lines)
    deadline = time.time() + 5
    while len(ch.out.getvalue().splitlines()) < expect and time.time() < deadline:
        time.sleep(0.01)
    return sorted((json.loads(l) for l in ch.out.getvalue().splitlines()), key=lambda m: str(m.get("id")))


def fake_claude(test, folder, cwd, env, *claude_args):
    """channel.py under a fake `claude` (bash via a symlink in `folder`) whose argv ends with `claude_args`. Killed
    after 20 s, so a readline never hangs."""
    claude = os.path.join(folder, "claude")
    os.symlink("/bin/bash", claude)  # a copy would be killed: bash is a platform binary
    # `; exit` keeps bash as the parent instead of exec'ing python; the args after the script land in its argv
    proc = subprocess.Popen([claude, "-c", "/usr/bin/python3 %s; exit $?" % os.path.join(HERE, "channel.py"),
                             "claude", *claude_args], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    timer = threading.Timer(20, proc.kill)
    timer.start()
    test.addCleanup(proc.kill)
    test.addCleanup(timer.cancel)
    return proc


class Out(io.StringIO):
    """stdout that keeps what was flushed, so a test sees only complete writes."""

    def __init__(self):
        super().__init__()
        self.flushed = ""

    def flush(self):
        self.flushed = self.getvalue()

    def events(self):
        return [json.loads(l)["params"] for l in self.flushed.splitlines()
                if json.loads(l).get("method") == channel.NOTIFY_METHOD]


class Framing(unittest.TestCase):
    def test_initialize_tools_and_errors(self):
        ch = channel.Channel(io.StringIO(), "RULES")
        out = rpc(ch, [
            {"jsonrpc": "2.0", "id": 0, "method": "server/discover"},
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}},
            {"jsonrpc": "2.0", "id": 4, "method": "bogus"},
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        ])
        self.assertEqual([m["id"] for m in out], [0, 1, 2, 3, 4, 5])
        self.assertEqual(out[0]["error"]["code"], -32601)
        init = out[1]["result"]
        self.assertEqual(init["instructions"], "RULES")
        self.assertEqual(init["capabilities"], {"experimental": {"claude/channel": {}}, "tools": {}})
        self.assertTrue(ch.initialized.is_set())
        tools = {t["name"]: t["inputSchema"] for t in out[2]["result"]["tools"]}
        self.assertEqual(list(tools), ["reply", "send", "register", "teams"])
        self.assertEqual(tools["teams"]["properties"]["teams"]["items"]["required"], ["name", "owns", "status"])
        self.assertEqual(set(tools["send"]["properties"]), {"title", "description", "context", "links", "kind", "re",
                                                            "url", "button"})
        self.assertEqual(tools["reply"]["properties"]["kind"]["enum"], ["info", "action", "confirm", "conflict"])
        self.assertEqual(tools["reply"]["properties"]["kind"]["default"], "info")
        self.assertEqual(tools["send"]["properties"]["re"]["maxLength"], 200)
        self.assertEqual(out[3]["error"]["code"], -32602)
        self.assertEqual(out[4]["error"]["code"], -32601)
        self.assertEqual(out[5]["result"], {})

    def test_tool_before_start_and_missing_args_explain(self):
        ch = channel.Channel(io.StringIO(), "")
        out = rpc(ch, [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "send", "arguments": {"title": "T", "description": "D"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reply", "arguments": {}}},
        ])
        self.assertTrue(out[0]["result"]["isError"])
        self.assertIn("still starting", out[0]["result"]["content"][0]["text"])
        self.assertEqual(out[1]["result"]["content"][0]["text"], "Missing: bus_id, title.")

    def test_a_slow_tool_never_blocks_the_loop(self):
        ch = channel.Channel(Out(), "")
        release = threading.Event()
        real = ch.call_tool
        ch.call_tool = lambda name, args: (release.wait(5), real(name, args))[1]
        thread = threading.Thread(target=ch.serve_stdio, args=(io.StringIO("".join(json.dumps(m) + "\n" for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "send", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"}])),))
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())  # the loop went on while the tool waits
        self.assertEqual([json.loads(l)["id"] for l in ch.out.flushed.splitlines()], [2])
        release.set()
        deadline = time.time() + 5
        while len(ch.out.flushed.splitlines()) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual([json.loads(l)["id"] for l in ch.out.flushed.splitlines()], [2, 1])  # out of order

    def test_parse_error(self):
        ch = channel.Channel(io.StringIO(), "")
        ch.serve_stdio(io.StringIO("not json\n"))
        self.assertEqual(json.loads(ch.out.getvalue())["error"]["code"], -32700)

    def test_notify_drops_none_meta(self):
        ch = channel.Channel(io.StringIO(), "")
        ch.notify("hi\nthere", {"bus_id": "01X", "n": 3, "none": None})
        msg = json.loads(ch.out.getvalue())
        self.assertEqual(msg["method"], "notifications/claude/channel")
        self.assertEqual(msg["params"], {"content": "hi\nthere", "meta": {"bus_id": "01X", "n": "3"}})

    @unittest.skipUnless(os.path.exists(os.path.join(HERE, "..", "prompts", "channel-instructions.md")),
                         "no prompts/ in this copy")
    def test_instructions_are_the_repo_prompt(self):
        with open(os.path.join(HERE, "..", "prompts", "channel-instructions.md"), encoding="utf-8") as f:
            self.assertEqual(channel.read_instructions(), f.read().replace("{ROUTER_OWNER}", channel.OWNER))


class Session(unittest.TestCase):
    def test_walks_up_to_claude(self):
        procs = {100: (90, "python3"), 90: (80, "/bin/zsh"), 80: (1, "claude")}
        self.assertEqual(channel.find_claude_pid(100, procs.__getitem__), (80, [90, 80]))

    def test_no_claude(self):
        procs = {100: (90, "python3"), 90: (1, "launchd")}
        self.assertEqual(channel.find_claude_pid(100, procs.__getitem__), (None, [90]))


class Folders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.real = os.path.realpath(self.tmp)
        for d in ("ssd/comet/sub", "projects/router/wt/12", "projects/router2", "projects/router/inner/x", "other"):
            os.makedirs(os.path.join(self.real, d))
        os.symlink(os.path.join(self.real, "ssd/comet"), os.path.join(self.real, "projects/comet"))
        self.projects = [
            {"name": "comet", "folder": os.path.join(self.real, "projects/comet")},  # behind a symlink
            {"name": "router", "folder": os.path.join(self.tmp, "projects/router") + "/"},
            {"name": "inner", "folder": os.path.join(self.real, "projects/router/inner")},
            {"name": "nofolder", "folder": None},
            {"name": "empty", "folder": ""},
        ]

    def role(self, rel):
        return channel.match_folder(os.path.join(self.tmp, rel), self.projects)

    def test_roles(self):
        self.assertEqual(self.role("projects/router"), ("orchestrator", "router"))
        self.assertEqual(self.role("projects/router/wt/12"), ("sender", "router"))
        self.assertEqual(self.role("projects/router2"), ("unknown", None))  # a name prefix is not inside
        self.assertEqual(self.role("other"), ("unknown", None))
        self.assertEqual(self.role("projects"), ("unknown", None))

    def test_symlinks_on_both_sides(self):
        self.assertEqual(self.role("ssd/comet"), ("orchestrator", "comet"))
        self.assertEqual(self.role("projects/comet"), ("orchestrator", "comet"))
        self.assertEqual(self.role("projects/comet/sub"), ("sender", "comet"))

    def test_nested_projects(self):
        self.assertEqual(self.role("projects/router/inner"), ("orchestrator", "inner"))
        self.assertEqual(self.role("projects/router/inner/x"), ("sender", "inner"))


class Backend(http.server.BaseHTTPRequestHandler):
    """A fake Router: records each POST, answers from `answers` (path -> (status, body))."""

    answers = {}
    received = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Backend.received.append((self.path, self.headers["Authorization"], body))
        status, answer = Backend.answers.get(self.path, (404, {"error": "not found"}))
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def hello_answer(status, project="router", text=None):
    return 200, {"status": status, "project": project, "text": text or f"You are {project}, {status}"}


class BackendCase(unittest.TestCase):
    """A fake backend, a registry with one project, and a session file for PID."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir="/tmp")  # short: a unix socket path is at most 104 bytes
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project_dir = os.path.join(self.tmp, "router")
        os.makedirs(os.path.join(self.project_dir, "wt"))
        os.makedirs(os.path.join(self.tmp, "sessions"))
        os.makedirs(os.path.join(self.tmp, "elsewhere"))
        registry = os.path.join(self.tmp, "projects.json")
        with open(registry, "w") as f:
            json.dump({"projects": [{"name": "router", "about": "a", "folder": self.project_dir}]}, f)
        patches = [
            mock.patch.object(bridge, "ROUTER_URL", "http://127.0.0.1:%d" % self.server.server_port),
            mock.patch.object(bridge, "REGISTRY_PATH", registry),
            mock.patch.object(bridge, "SOCKET_DIR", os.path.join(self.tmp, "ch")),
            mock.patch.object(channel, "SESSIONS_DIR", Path(self.tmp, "sessions")),
            mock.patch.dict(os.environ, {"ROUTER_BRIDGE_TOKEN": "tok", "HOME": self.tmp}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        Backend.received = []
        Backend.answers = {"/bus/channel/hello": hello_answer("online"), "/bus/channel/heartbeat": (200, {"live": True}),
                           "/bus/channel/bye": (200, {}), "/bus/out": (201, {"id": "01OUT"}),
                           "/bus/channel/register": (200, {"status": "action", "project": None,
                                                           "text": "Ada has been asked."})}
        self.out = Out()
        self.ch = channel.Channel(self.out, "", PID)
        self.addCleanup(self.ch.unlisten)
        self.session(self.project_dir, "auto-name-123")

    def session(self, cwd, name):
        with open(os.path.join(self.tmp, "sessions", "%d.json" % PID), "w") as f:
            json.dump({"pid": PID, "sessionId": SID, "name": name, "cwd": cwd}, f)

    def sock(self, session=SID):
        return Path(self.tmp, "ch", session + ".sock")

    def posts(self, path=None):
        return [b for p, _, b in Backend.received if path is None or p == path]

    def tool(self, tool, **args):
        self.ch.answer_tool(9, tool, args)
        r = json.loads(self.out.flushed.splitlines()[-1])["result"]
        return r["content"][0]["text"], r["isError"]

class Handshake(BackendCase):
    def test_orchestrator_goes_online_and_takes_deliveries(self):
        with self.assertLogs("router-channel"):
            self.assertTrue(self.ch.hello())
        self.assertEqual(Backend.received[0][1], "Bearer tok")
        self.assertEqual(self.posts(), [{"session_id": SID, "name": "auto-name-123", "cwd": os.path.realpath(
            self.project_dir), "project": "router", "role": "orchestrator"}])
        self.assertEqual(self.out.events(), [{"content": "You are router, online",
                                              "meta": {"kind": "hello", "status": "online", "project": "router"}}])
        self.assertEqual(oct(self.sock().stat().st_mode & 0o777), "0o600")
        with self.assertLogs("router-channel"):
            answer = send_event(str(self.sock()), "line one\nline two ✓", {"bus_id": "01A", "file": "f.md"})
        self.assertEqual(answer, "ok")
        self.assertEqual(self.out.events()[-1], {"content": "line one\nline two ✓",
                                                 "meta": {"bus_id": "01A", "file": "f.md"}})
        self.assertTrue(send_event(str(self.sock()), "x", "notadict").startswith("error"))  # type: ignore[arg-type]

    def test_a_bus_id_is_pushed_once(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
            for _ in range(2):  # a late ok, or a bridge restart before its ack
                self.assertEqual(send_event(str(self.sock()), "once", {"bus_id": "01A"}), "ok")
            self.assertEqual(send_event(str(self.sock()), "other", {"bus_id": "01B"}), "ok")
        self.assertEqual([e["content"] for e in self.out.events()[1:]], ["once", "other"])

    def test_pushed_ids_are_bounded(self):
        with mock.patch.object(channel, "PUSHED_MAX", 2):
            for i in ("a", "b", "c", "a"):
                self.ch.push_once(i, {"bus_id": i})
        self.assertEqual([e["content"] for e in self.out.events()], ["a", "b", "c", "a"])  # "a" was forgotten

    def test_ok_only_after_the_flush(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
        flushed_before_ok = []
        real = self.out.flush
        self.out.flush = lambda: (time.sleep(0.2), real(), flushed_before_ok.append(self.out.flushed))
        with self.assertLogs("router-channel"):
            self.assertEqual(send_event(str(self.sock()), "late", {}), "ok")
        self.assertIn('"content":"late"', flushed_before_ok[-1])

    def test_sender_can_send_but_takes_no_deliveries(self):
        self.session(os.path.join(self.project_dir, "wt"), "router-wt")
        Backend.answers["/bus/channel/hello"] = hello_answer("sender")
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertEqual(self.posts()[0]["role"], "sender")
        self.assertFalse(self.sock().exists())
        self.assertEqual(self.tool("send", title="T", description="D"), ("Sent to Ada (message 01OUT).", False))
        self.assertEqual(self.posts("/bus/out"), [{"title": "T", "description": "D", "project": "router"}])
        text, failed = self.tool("register", name="x", about="y")
        self.assertTrue(failed)
        self.assertIn("already belongs to the project router", text)
        self.assertEqual(self.posts("/bus/channel/register"), [])

    def test_orchestrator_sets_teams_a_sender_cannot(self):
        Backend.answers["/bus/channel/teams"] = (200, {"status": "updated", "text": "projects.yaml now lists ..."})
        with self.assertLogs("router-channel"):
            self.ch.hello()
            team = {"name": "atlas-backend", "owns": "app/", "status": "active"}
            self.assertEqual(self.tool("teams", teams=[team]), ("projects.yaml now lists ...", False))
            self.assertEqual(self.tool("teams", teams=[]), ("projects.yaml now lists ...", False))  # [] is not missing
            self.assertEqual(self.tool("teams"), ("Missing: teams.", True))
        self.assertEqual(self.posts("/bus/channel/teams"), [{"session_id": SID, "project": "router", "teams": [team]},
                                                            {"session_id": SID, "project": "router", "teams": []}])
        with self.assertLogs("router-channel"):
            self.assertEqual(self.tool("teams", teams='[{"name": "x"}]'), ("teams must be a JSON array of objects.",
                                                                           True))
            Backend.answers["/bus/channel/teams"] = (409, {"error": "not the live orchestrator of router"})
            self.assertEqual(self.tool("teams", teams=[]), (
                "The router refused it (HTTP 409): not the live orchestrator of router. Nothing was sent.", True))
            Backend.answers["/bus/channel/teams"] = (503, {"error": "refused: 403"})
            self.assertEqual(self.tool("teams", teams=[]), (
                "The router refused it (HTTP 503): refused: 403. " + channel.TEAMS_RETRY, True))
        self.assertEqual(len(self.posts("/bus/channel/teams")), 4)  # the string was not sent

        Backend.received = []
        self.session(os.path.join(self.project_dir, "wt"), "router-wt")
        Backend.answers["/bus/channel/hello"] = hello_answer("sender")
        with self.assertLogs("router-channel"):
            self.ch.hello()
            text, failed = self.tool("teams", teams=[])
        self.assertTrue(failed)
        self.assertIn("Only the project's orchestrator", text)
        self.assertEqual(self.posts("/bus/channel/teams"), [])

    def test_unknown_folder_registers_and_cannot_send(self):
        self.session(os.path.join(self.tmp, "elsewhere"), "x")
        Backend.answers["/bus/channel/hello"] = hello_answer("unknown", None, "Who are you? name: … about: …")
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertEqual({k: self.posts()[0][k] for k in ("project", "role")}, {"project": None, "role": "unknown"})
        self.assertEqual(self.out.events()[0]["meta"], {"kind": "hello", "status": "unknown"})
        text, failed = self.tool("reply", bus_id="01A", title="T", description="D")
        self.assertTrue(failed)
        self.assertIn("Register it first", text)
        self.assertEqual(self.tool("register", name="newp", about="A new one"), ("Ada has been asked.", False))
        self.assertEqual(self.posts("/bus/channel/register"), [{"session_id": SID, "name": "newp", "about": "A new one",
                                                                "folder": os.path.realpath(self.tmp + "/elsewhere")}])
        self.assertEqual((self.ch.status, len(self.posts("/bus/channel/hello"))), ("unknown", 1))  # no second hello

    def test_registered_says_hello_again_and_goes_online(self):
        folder = os.path.realpath(os.path.join(self.tmp, "elsewhere"))
        self.session(folder, "x")
        Backend.answers["/bus/channel/hello"] = hello_answer("unknown", None, "Who are you?")
        with self.assertLogs("router-channel"):
            self.ch.hello()
        Backend.answers["/bus/channel/register"] = (200, {"status": "registered", "project": "newp",
                                                          "text": "Registered as newp. You are going online now."})
        Backend.answers["/bus/channel/hello"] = hello_answer("online", "newp")
        with self.assertLogs("router-channel"):
            self.assertEqual(self.tool("register", name="newp", about="A new one"),
                             ("Registered as newp. You are going online now.", False))
        self.assertEqual(self.posts("/bus/channel/hello")[1], {"session_id": SID, "name": "x", "cwd": folder,
                                                               "project": "newp", "role": "orchestrator"})
        self.assertEqual(self.out.events()[-1], {"content": "You are newp, online",
                                                 "meta": {"kind": "hello", "status": "online", "project": "newp"}})
        self.assertEqual((self.ch.status, self.ch.role, self.ch.project), ("online", "orchestrator", "newp"))
        self.assertTrue(self.sock().exists())
        self.assertEqual(self.tool("send", title="T", description="D"), ("Sent to Ada (message 01OUT).", False))
        self.assertEqual(self.posts("/bus/out")[-1]["project"], "newp")

    def test_register_waits_long_and_a_failure_says_repeat(self):
        self.session(os.path.join(self.tmp, "elsewhere"), "x")
        Backend.answers["/bus/channel/hello"] = hello_answer("unknown", None)
        with self.assertLogs("router-channel"):
            self.ch.hello()
        timeouts = []
        real = channel.post_json
        with mock.patch.object(channel, "post_json", lambda p, b, t, timeout: timeouts.append(timeout) or real(
                p, b, t, timeout)):
            Backend.answers["/bus/channel/register"] = (503, {"error": "try again in a minute"})
            text, failed = self.tool("register", name="newp", about="A")
        self.assertEqual(timeouts, [channel.REGISTER_TIMEOUT])
        self.assertTrue(failed)
        self.assertEqual(text, "The router refused it (HTTP 503): try again in a minute. " + channel.REGISTER_RETRY)
        with mock.patch.object(channel, "post_json", side_effect=TimeoutError("timed out")):
            text, failed = self.tool("register", name="newp", about="A")
        self.assertTrue(failed and text.endswith(channel.REGISTER_RETRY) and "Nothing was sent" not in text)

    def test_hellos_run_one_at_a_time(self):
        spans = []
        real = channel.post_json

        def slow(path, body, tok, timeout):
            start = time.monotonic()
            time.sleep(0.2)
            answer = real(path, body, tok, timeout)
            spans.append((start, time.monotonic()))
            return answer

        with mock.patch.object(channel, "post_json", slow), self.assertLogs("router-channel"):
            threads = [threading.Thread(target=self.ch.hello) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        (a0, a1), (b0, _) = sorted(spans)
        self.assertGreaterEqual(b0, a1)  # the second hello starts after the first one (and its listen) ended
        self.assertTrue(self.sock().exists() and self.ch.status == "online")

    def test_registered_hello_failure_is_retried_by_the_connector(self):
        self.session(os.path.join(self.tmp, "elsewhere"), "x")
        Backend.answers["/bus/channel/hello"] = hello_answer("unknown", None)
        with self.assertLogs("router-channel"):
            self.ch.hello()
        Backend.answers["/bus/channel/register"] = (200, {"status": "registered", "project": "newp", "text": "ok"})
        Backend.answers["/bus/channel/hello"] = (503, {"error": "down"})
        with self.assertLogs("router-channel"):
            self.assertEqual(self.tool("register", name="newp", about="A"), ("ok", False))
        self.assertIsNone(self.ch.status)  # the connector's next round says hello again
        Backend.answers["/bus/channel/hello"] = hello_answer("online", "newp")
        with self.assertLogs("router-channel"):
            self.assertTrue(self.ch.hello())
        self.assertEqual(self.posts("/bus/channel/hello")[-1]["project"], "newp")

    def test_backend_says_unknown_for_a_stale_cache(self):
        Backend.answers["/bus/channel/hello"] = hello_answer("unknown", None)
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertEqual(self.ch.role, "unknown")
        self.assertFalse(self.tool("register", name="router", about="a")[1])

    def test_refused_takes_no_deliveries(self):
        Backend.answers["/bus/channel/hello"] = hello_answer("refused", text="router already has a live orchestrator")
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertFalse(self.sock().exists())
        self.assertEqual(self.out.events()[0]["meta"]["status"], "refused")
        with mock.patch.object(self.ch.stop, "wait"):
            self.ch.initialized.set()
            self.ch.run()  # returns: nothing more to do
        self.assertEqual(len(self.posts()), 1)

    def test_reply_body_and_backend_errors(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertFalse(self.tool("reply", bus_id="01A", title="T", description="D", links=["https://d/1"],
                                   kind="action", url="https://x", button="Allow", re="Allow the deploy?")[1])
        self.assertEqual(self.posts("/bus/out")[-1], {
            "title": "T", "description": "D", "kind": "action", "url": "https://x", "button": "Allow",
            "re": "Allow the deploy?", "drive_links": ["https://d/1"], "in_reply_to": "01A"})  # the message's project
        self.assertFalse(self.tool("send", title="T", description="D", kind="confirm", re="Which port?")[1])
        self.assertEqual(self.posts("/bus/out")[-1], {
            "title": "T", "description": "D", "kind": "confirm", "re": "Which port?", "project": "router"})
        Backend.answers["/bus/out"] = (422, {"detail": "url is required for kind action"})
        self.assertEqual(self.tool("reply", bus_id="01A", title="T", description="D", kind="action"), (
            "The router refused it (HTTP 422): url is required for kind action. Nothing was sent.", True))
        with mock.patch.object(bridge, "ROUTER_URL", "http://127.0.0.1:1"):
            text, failed = self.tool("send", title="T", description="D")
        self.assertTrue(failed)
        self.assertIn("unreachable", text)

    def test_unreachable_at_start_one_event_then_retry(self):
        with mock.patch.object(bridge, "ROUTER_URL", "http://127.0.0.1:1"), self.assertLogs("router-channel"):
            self.assertFalse(self.ch.hello())
            self.assertFalse(self.ch.hello())
        [event] = self.out.events()
        self.assertEqual(event["meta"]["status"], "unreachable")
        self.assertIn("retries every 30 s", event["content"])
        with self.assertLogs("router-channel"):
            self.assertTrue(self.ch.hello())
        self.assertEqual(self.out.events()[-1]["meta"]["status"], "online")

    def test_missing_registry_cache_is_not_ready(self):
        os.remove(bridge.REGISTRY_PATH)
        with self.assertLogs("router-channel"):
            self.assertFalse(self.ch.hello())
        self.assertIn("no registry cache", self.out.events()[0]["content"])
        self.assertEqual(self.posts(), [])

    def test_heartbeat_rereads_the_name(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.session(self.project_dir, "router-orchestrator")
        self.ch.heartbeat()
        self.assertEqual(self.posts("/bus/channel/heartbeat"), [{"session_id": SID, "name": "router-orchestrator"}])

    def test_heartbeat_not_live_stops_listening_and_says_so(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
        Backend.answers["/bus/channel/heartbeat"] = (200, {"live": False})
        with self.assertLogs("router-channel"):
            self.ch.heartbeat()
        self.assertFalse(self.sock().exists())
        self.assertEqual(self.ch.status, "offline")
        event = self.out.events()[-1]
        self.assertEqual(event["meta"], {"kind": "offline", "status": "offline", "project": "router"})
        self.assertIn("no longer the live orchestrator", event["content"])
        self.assertEqual(len(self.posts("/bus/channel/hello")), 1)

    def test_heartbeat_failure_keeps_listening(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
        with mock.patch.object(bridge, "ROUTER_URL", "http://127.0.0.1:1"), self.assertLogs("router-channel"):
            self.ch.heartbeat()
        self.assertTrue(self.sock().exists())
        self.assertEqual(self.ch.status, "online")

    def test_close_says_bye_and_removes_the_socket(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
            self.ch.close()
        self.assertEqual(self.posts("/bus/channel/bye"), [{"session_id": SID}])
        self.assertFalse(self.sock().exists())

    def test_close_runs_once(self):
        with self.assertLogs("router-channel"):
            self.ch.hello()
            self.assertTrue(self.ch.close())
        self.assertFalse(self.ch.close())  # EOF and a signal both arrive
        self.assertEqual(len(self.posts("/bus/channel/bye")), 1)

    def test_stale_socket_is_replaced_a_live_one_is_not(self):
        self.sock().parent.mkdir(parents=True)
        import socket
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.sock()))
        stale.close()  # the file stays; nothing answers
        with self.assertLogs("router-channel"):
            self.ch.hello()
        self.assertIsNotNone(self.ch.listener)
        other = channel.Channel(Out(), "", PID)
        other.project, other.session, other.status = "router", {"sessionId": SID}, "online"
        with self.assertLogs("router-channel"):
            other.listen()
        self.assertIsNone(other.listener)
        self.assertEqual(other.out.events()[0]["meta"]["status"], "no_socket")
        self.assertEqual((self.posts("/bus/channel/bye"), other.status), ([{"session_id": SID}], "offline"))
        other.unlisten()
        self.assertTrue(self.sock().exists())  # the live one is left alone


class Channels(BackendCase):
    """A session whose `claude` was started without the channel flag drops every event: no hello, never live."""

    def test_flag_parsing(self):
        on = [["claude", "-n", "x", channel.CHANNELS_FLAG, "server:router", "--allowedTools=a"],
              ["claude", channel.CHANNELS_FLAG + "=server:router"],
              ["claude", channel.CHANNELS_FLAG, "server:other,server:router"],
              ["claude", channel.CHANNELS_FLAG, "server:other", "server:router", "-n", "x"]]
        off = [["claude", "-n", "x"], ["claude", "--channels", "server:router"],
               ["claude", channel.CHANNELS_FLAG, "server:other", "-n", "server:router"],
               ["claude", channel.CHANNELS_FLAG + "=server:other", "server:router"],
               ["claude", channel.CHANNELS_FLAG, "server:router-dev,server:x"]]
        self.assertEqual([channel.channels_on(a) for a in on], [True] * 4)
        self.assertEqual([channel.channels_on(a) for a in off], [False] * 5)

    def test_argv_read_from_ps_or_none(self):
        self.assertIsNone(channel.claude_argv(None))
        self.assertTrue(channel.claude_argv(os.getpid()))
        for error in (OSError("no ps"), subprocess.TimeoutExpired("ps", 2)):
            with mock.patch.object(channel.subprocess, "run", side_effect=error):
                self.assertIsNone(channel.claude_argv(os.getpid()))

    def test_off_no_hello_tools_work_first_result_says_so(self):
        ch = channel.Channel(self.out, "RULES", PID, channels=False)
        init = rpc(ch, [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}])[0]["result"]
        self.assertEqual(init["instructions"], channel.CHANNELS_OFF + "\n\nRULES")
        with self.assertLogs("router-channel"):
            ch.run()  # matches the folder and returns
        self.assertEqual((ch.role, ch.project, ch.status), ("orchestrator", "router", None))
        self.assertEqual((Backend.received, self.out.events()), ([], []))
        self.ch = ch
        self.assertEqual(self.tool("send", title="T", description="D"),
                         (channel.CHANNELS_OFF + "\n\nSent to Ada (message 01OUT).", False))
        self.assertEqual(self.tool("reply", bus_id="01A", title="T", description="D"),
                         ("Sent to Ada (message 01OUT).", False))
        self.assertEqual(len(self.posts("/bus/out")), 2)
        self.assertEqual(self.posts("/bus/channel/hello"), [])
        self.assertFalse(self.sock().exists())
        ch.close()
        self.assertEqual(self.posts("/bus/channel/bye"), [])

    def test_off_registered_takes_the_project_without_hello(self):
        self.session(os.path.join(self.tmp, "elsewhere"), "x")
        ch = self.ch = channel.Channel(self.out, "", PID, channels=False)
        ch.match()
        Backend.answers["/bus/channel/register"] = (200, {"status": "registered", "project": "newp", "text": "ok"})
        with self.assertLogs("router-channel"):
            self.assertEqual(self.tool("register", name="newp", about="A"), (channel.CHANNELS_OFF + "\n\nok", False))
        self.assertEqual((ch.role, ch.project), ("orchestrator", "newp"))
        self.assertEqual(self.posts("/bus/channel/hello"), [])

    def test_off_and_not_matched_posts_nothing(self):
        os.remove(bridge.REGISTRY_PATH)
        ch = self.ch = channel.Channel(self.out, "", PID, channels=False)
        with self.assertRaises(channel.Unready):
            ch.match()
        text, failed = self.tool("send", title="T", description="D")
        self.assertTrue(failed)
        self.assertIn("not matched to a project yet", text)
        self.assertEqual(Backend.received, [])

    def test_on_by_default(self):
        self.assertEqual((self.ch.channels, self.ch.instructions), (True, ""))
        self.ch.match()
        with self.assertLogs("router-channel"):
            self.assertEqual(self.tool("send", title="T", description="D"), ("Sent to Ada (message 01OUT).", False))


class Signal(BackendCase):
    """channel.py as Claude Code runs it: a child of a process named `claude` (bash, via a symlink), ended by
    SIGTERM."""

    def start(self, *claude_args):
        """channel.py under a fake `claude` whose argv ends with `claude_args`; initialize answered."""
        os.makedirs(os.path.join(self.tmp, ".cache/router"))
        shutil.copy(bridge.REGISTRY_PATH, os.path.join(self.tmp, ".cache/router/projects.json"))
        env = {"HOME": self.tmp, "PATH": "/usr/bin:/bin", "ROUTER_BRIDGE_TOKEN": "tok", "ROUTER_URL": bridge.ROUTER_URL,
               "ROUTER_OWNER": "Ada"}
        proc = fake_claude(self, self.tmp, self.project_dir, env, *claude_args)
        sessions = os.path.join(self.tmp, ".claude/sessions")
        os.makedirs(sessions)
        with open(os.path.join(sessions, "%d.json" % proc.pid), "w") as f:
            json.dump({"pid": proc.pid, "sessionId": SID, "name": "router-orchestrator", "cwd": self.project_dir}, f)
        proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
                         b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()
        init = json.loads(proc.stdout.readline())
        self.assertEqual(init["id"], 1)
        return proc, init["result"]

    def test_without_the_flag_it_never_says_hello(self):
        proc, init = self.start("-n", "router-orchestrator")
        self.assertTrue(init["instructions"].startswith(channel.CHANNELS_OFF))
        logfile = Path(self.tmp, "Library/Logs/router-channel.log")
        deadline = time.time() + 5
        while "role=orchestrator" not in (logfile.read_text() if logfile.exists() else "") and time.time() < deadline:
            time.sleep(0.01)  # the folder is matched right after initialized
        self.assertIn("role=orchestrator", logfile.read_text())
        for i in (2, 3):
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
                "name": "send", "arguments": {"title": "T", "description": "D"}}}) + "\n").encode())
            proc.stdin.flush()
            text = json.loads(proc.stdout.readline())["result"]["content"][0]["text"]
            self.assertEqual(text.startswith(channel.CHANNELS_OFF), i == 2, text)
            self.assertTrue(text.endswith("Sent to Ada (message 01OUT)."), text)
        proc.stdin.close()
        proc.wait(10)
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(self.posts("/bus/channel/hello"), [])
        self.assertEqual(len(self.posts("/bus/out")), 2)
        self.assertFalse(Path(self.tmp, ".cache/router/channels", SID + ".sock").exists())
        self.assertIn("channels off", logfile.read_text())

    def test_sigterm_removes_the_socket_and_says_bye(self):
        proc, _ = self.start(channel.CHANNELS_FLAG, "server:router")
        event = json.loads(proc.stdout.readline())["params"]
        self.assertEqual(event["meta"]["status"], "online", event)
        sock = Path(self.tmp, ".cache/router/channels", SID + ".sock")
        deadline = time.time() + 5
        while not sock.exists() and time.time() < deadline:  # it listens right after pushing the event
            time.sleep(0.01)
        self.assertTrue(sock.exists())
        child = int(subprocess.run(["pgrep", "-P", str(proc.pid)], capture_output=True, text=True).stdout.split()[0])
        os.kill(child, signal.SIGTERM)  # stdin stays open: the signal alone must close it
        proc.wait(10)
        self.assertFalse(sock.exists())
        self.assertEqual(self.posts("/bus/channel/bye"), [{"session_id": SID}])
        proc.stdin.close()
        proc.stdout.close()
        self.assertEqual(proc.stderr.read(), b"")
        proc.stderr.close()


class Main(unittest.TestCase):
    def test_stdout_is_json_rpc_only_and_eof_exits(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "ROUTER_URL": "http://127.0.0.1:1", "ROUTER_OWNER": "Ada"}
            lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"}]
            # under a `claude` with the flag: else an ancestor claude (the one running the tests) decides
            proc = fake_claude(self, home, None, env, channel.CHANNELS_FLAG, channel.CHANNELS_VALUE)
            proc.stdin.write("".join(json.dumps(l) + "\n" for l in lines).encode())
            proc.stdin.flush()
            first = json.loads(proc.stdout.readline())
            event = json.loads(proc.stdout.readline())  # no session file: it says it cannot connect
            proc.stdin.close()
            proc.wait(timeout=10)
            rest, err = proc.stdout.read(), proc.stderr.read()
            proc.stdout.close()
            proc.stderr.close()
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(first["id"], 1)
            self.assertEqual(event["params"]["meta"]["status"], "unreachable")
            self.assertEqual(rest, b"")
            self.assertEqual(err, b"")
            self.assertTrue(os.path.exists(os.path.join(home, "Library/Logs/router-channel.log")))


if __name__ == "__main__":
    unittest.main()
