"""Tests for the Stop hook. Run with the macOS system python: /usr/bin/python3 hooks/test_last_message.py"""
import http.server
import io
import json
import os
os.environ.setdefault("ROUTER_URL", "http://router.test")  # tests never need the private settings file
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "last_message.py")
sys.path.insert(0, HERE)
import last_message  # noqa: E402

SID = "5f0c1d2e-0000-4000-8000-000000000001"
TOKEN = "test-hook-token"


class Server(http.server.BaseHTTPRequestHandler):
    """Records each POST; answers `status`."""

    status = 202
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Server.received.append((self.path, self.headers["Authorization"], json.loads(body)))
        self.send_response(Server.status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def line(kind, mid=None, blocks=(), sidechain=False):
    if kind == "user":
        message = {"role": "user", "content": [{"type": "tool_result", "content": "result"}]}
    else:
        message = {"id": mid, "role": "assistant", "content": list(blocks)}
    return json.dumps({"type": kind, "isSidechain": sidechain, "message": message})


def text(t):
    return {"type": "text", "text": t}


TOOL = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
THINK = {"type": "thinking", "thinking": "hmm"}


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class Hook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        for d in (".cache/router", "Library/Logs"):
            os.makedirs(os.path.join(self.home, d))
        self.live([("router", SID, "router-main"), ("atlas", "other-session-id", "atlas-orch")])
        self.log_path = os.path.join(self.home, "Library/Logs/router-last-hook.log")
        Server.received, Server.status = [], 202

    def tearDown(self):
        self.tmp.cleanup()

    def live(self, entries):
        with open(os.path.join(self.home, ".cache/router/live.json"), "w") as f:
            json.dump({"live": [{"project": p, "session_id": s, "name": n, "cwd": "/x",
                                 "heartbeat_at": "2026-11-06T10:00:00+00:00"} for p, s, n in entries]}, f)

    def run_hook(self, stdin, token=TOKEN):
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin",
               "ROUTER_URL": "http://127.0.0.1:%d/" % self.server.server_port}
        if token:
            env["ROUTER_BRIDGE_TOKEN"] = token
        out = subprocess.run([sys.executable, SCRIPT], input=stdin.encode(), capture_output=True, env=env,
                             timeout=10)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))

    def payload(self, **extra):
        return json.dumps(dict({"session_id": SID, "transcript_path": "/nonexistent", "hook_event_name": "Stop"},
                               **extra))

    def log_lines(self, wait=0.0):
        deadline = time.time() + wait
        while True:
            lines = read(self.log_path).splitlines() if os.path.exists(self.log_path) else []
            if lines or time.time() >= deadline:
                return lines
            time.sleep(0.05)

    def wait_posts(self, n=1):
        deadline = time.time() + 5
        while len(Server.received) < n and time.time() < deadline:
            time.sleep(0.05)
        return Server.received

    def test_no_match_sends_and_logs_nothing(self):
        self.live([("atlas", "other-session-id", "atlas-orch")])
        self.run_hook(self.payload(last_assistant_message="hello"))
        time.sleep(0.3)
        self.assertEqual(Server.received, [])
        self.assertFalse(os.path.exists(self.log_path))

    def test_entry_without_project_never_matches(self):
        with open(os.path.join(self.home, ".cache/router/live.json"), "w") as f:
            json.dump({"live": [{"session_id": SID, "project": None, "name": "router-main"}]}, f)
        self.run_hook(self.payload(last_assistant_message="hello"))
        time.sleep(0.3)
        self.assertEqual(Server.received, [])
        self.assertFalse(os.path.exists(self.log_path))

    def test_malformed_entry_logs_one_line(self):
        with open(os.path.join(self.home, ".cache/router/live.json"), "w") as f:
            json.dump({"live": ["x"]}, f)
        self.run_hook(self.payload(last_assistant_message="hello"))
        [entry] = self.log_lines()
        self.assertTrue(entry.endswith(" %s live: AttributeError" % SID), entry)
        self.assertEqual(Server.received, [])

    def test_unnamed_live_session_posts_its_id(self):
        self.live([("router", SID, None)])
        self.run_hook(self.payload(last_assistant_message="hello"))
        self.assertEqual(self.wait_posts()[0][2]["session"], SID)

    def test_match_posts_last_message_unchanged(self):
        message = "Done.\n\n**Bold** · ünïcode ✓\n"
        self.run_hook(self.payload(last_assistant_message=message))
        [(path, auth, body)] = self.wait_posts()
        self.assertEqual((path, auth), ("/bus/last", "Bearer " + TOKEN))
        self.assertEqual({k: body[k] for k in ("project", "session", "text")},
                         {"project": "router", "session": "router-main", "text": message})
        self.assertRegex(body["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        time.sleep(0.2)
        self.assertFalse(os.path.exists(self.log_path))

    def test_transcript_fallback(self):
        path = os.path.join(self.home, "t.jsonl")
        with open(path, "w") as f:
            f.write("\n".join([line("assistant", "m1", [text("old")]), line("user"),
                               line("assistant", "m2", [text("new")])]) + "\n")
        self.run_hook(self.payload(transcript_path=path))
        self.assertEqual(self.wait_posts()[0][2]["text"], "new")

    def test_empty_text_sends_nothing(self):
        self.run_hook(self.payload(last_assistant_message="  \n"))
        time.sleep(0.3)
        self.assertEqual(Server.received, [])

    def test_missing_live_file_logs_one_line(self):
        os.remove(os.path.join(self.home, ".cache/router/live.json"))
        self.run_hook(self.payload(last_assistant_message="secret text"))
        [entry] = self.log_lines()
        self.assertTrue(entry.endswith(" %s live: FileNotFoundError" % SID), entry)

    def test_broken_live_file_logs_one_line(self):
        with open(os.path.join(self.home, ".cache/router/live.json"), "w") as f:
            f.write("{cut")
        self.run_hook(self.payload(last_assistant_message="secret text"))
        [entry] = self.log_lines()
        self.assertTrue(entry.endswith(" %s live: JSONDecodeError" % SID), entry)

    def test_bad_stdin_logs_one_line(self):
        self.run_hook("{not json")
        [entry] = self.log_lines()
        self.assertIn("- stdin: ", entry)

    def test_payload_without_session_id_logs_one_line(self):
        self.run_hook(json.dumps({"hook_event_name": "Stop"}))
        [entry] = self.log_lines()
        self.assertTrue(entry.endswith(" - stdin: KeyError"), entry)

    def test_missing_token_logs_one_line_from_the_child(self):
        self.run_hook(self.payload(last_assistant_message="secret text"), token=None)
        [entry] = self.log_lines(wait=5)
        self.assertTrue(entry.endswith(" router-main send: ROUTER_BRIDGE_TOKEN is not set"), entry)
        self.assertEqual(Server.received, [])

    def test_token_from_zshrc_in_the_child(self):
        with open(os.path.join(self.home, ".zshrc"), "w") as f:
            f.write("# export ROUTER_BRIDGE_TOKEN=old\nexport ROUTER_BRIDGE_TOKEN=\"zsh-token\"\n")
        for token in (None, ""):
            Server.received = []
            self.run_hook(self.payload(last_assistant_message="hi"), token=token)
            self.assertEqual(self.wait_posts()[0][1], "Bearer zsh-token")
        time.sleep(0.2)
        self.assertFalse(os.path.exists(self.log_path))

    def test_parent_never_reads_zshrc(self):
        patches = {"LIVE": os.path.join(self.home, ".cache/router/live.json"), "LOG": self.log_path}
        old = {k: getattr(last_message, k) for k in patches}
        for k, v in patches.items():
            setattr(last_message, k, v)
        try:
            with mock.patch("subprocess.Popen") as popen, mock.patch.object(last_message, "zshrc_token") as token:
                last_message.hook(io.BytesIO(self.payload(last_assistant_message="x").encode()))  # match
                self.live([])
                last_message.hook(io.BytesIO(self.payload(last_assistant_message="x").encode()))  # no match
        finally:
            for k, v in old.items():
                setattr(last_message, k, v)
        self.assertEqual(popen.call_count, 1)
        token.assert_not_called()
        self.assertFalse(os.path.exists(self.log_path))

    def test_post_failure_logs_status_never_text_or_token(self):
        Server.status = 500
        self.run_hook(self.payload(last_assistant_message="secret text"))
        [entry] = self.log_lines(wait=5)
        self.assertTrue(entry.endswith(" router-main send: 500"), entry)
        self.assertNotIn("secret", entry)
        self.assertNotIn(TOKEN, entry)

    def test_backend_down_logs_one_line(self):
        env_url = "http://127.0.0.1:1/"
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "ROUTER_URL": env_url, "ROUTER_BRIDGE_TOKEN": TOKEN}
        started = time.time()
        out = subprocess.run([sys.executable, SCRIPT], input=self.payload(last_assistant_message="x").encode(),
                             capture_output=True, env=env, timeout=10)
        self.assertLess(time.time() - started, 2)  # the parent never waits on the network
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))
        [entry] = self.log_lines(wait=5)
        self.assertTrue(entry.endswith(" router-main send: ConnectionRefusedError"), entry)

    def test_no_url_logs_the_setting(self):
        """A checkout without app/private.json and no ROUTER_URL: the log names the setting."""
        repo = os.path.join(self.home, "repo")
        os.makedirs(os.path.join(repo, "hooks"))
        shutil.copytree(os.path.join(HERE, "..", "app"), os.path.join(repo, "app"),
                        ignore=shutil.ignore_patterns("private.json", "__pycache__"))
        shutil.copy(SCRIPT, os.path.join(repo, "hooks"))
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "ROUTER_BRIDGE_TOKEN": TOKEN}
        subprocess.run([sys.executable, os.path.join(repo, "hooks", "last_message.py")],
                       input=self.payload(last_assistant_message="x").encode(), env=env, timeout=10)
        [entry] = self.log_lines(wait=5)
        self.assertIn(" router-main send: ROUTER_URL is not set", entry)


class ZshrcToken(unittest.TestCase):
    def test_same_as_the_bridge(self):
        sys.path.insert(0, os.path.join(HERE, "..", "bridge"))
        import bridge
        from test_bridge import ZSHRC_CASES, zshrc_token_in

        with tempfile.TemporaryDirectory() as home:
            with mock.patch.object(last_message, "HOME", home):
                for text, expected in ZSHRC_CASES:
                    self.assertEqual(zshrc_token_in(home, text, last_message.zshrc_token), expected, text)
                    self.assertEqual(zshrc_token_in(home, text, bridge.zshrc_token), expected, text)


class Log(unittest.TestCase):
    def test_rotates_at_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "hook.log")
            with open(path, "w") as f:
                f.write("x" * (last_message.LOG_MAX + 1))
            old, last_message.LOG = last_message.LOG, path
            try:
                last_message.log("s", "reason")
            finally:
                last_message.LOG = old
            self.assertEqual(os.path.getsize(path + ".1"), last_message.LOG_MAX + 1)
            self.assertTrue(read(path).endswith(" s reason\n"))


class Transcript(unittest.TestCase):
    def read(self, lines, chunk=7):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.jsonl")
            with open(path, "w") as f:
                f.write("\n".join(lines) + "\n")
            old, last_message.CHUNK = last_message.CHUNK, chunk  # tiny chunks: lines cross chunk borders
            try:
                return last_message.transcript_text(path)
            finally:
                last_message.CHUNK = old

    def test_multi_line_turn_with_tool_use_and_sidechain(self):
        lines = [
            line("assistant", "m1", [text("earlier turn")]),
            line("assistant", "m2", [text("before tool")]),
            line("assistant", "m2", [TOOL]),
            line("user"),
            line("assistant", "m3", [THINK]),
            line("assistant", "m3", [text("first ✓")]),
            line("assistant", "s1", [text("sidechain")], sidechain=True),
            json.dumps({"type": "system", "subtype": "x"}),
            line("assistant", "m3", [text("second"), TOOL]),
            json.dumps({"type": "system", "subtype": "stop_hook_summary"}),
            "",
        ]
        self.assertEqual(self.read(lines), "first ✓\n\nsecond")
        self.assertEqual(self.read(lines, chunk=1 << 16), "first ✓\n\nsecond")

    def test_turn_not_written_yet_gives_nothing(self):
        self.assertEqual(self.read([line("assistant", "m1", [text("old")]), line("user")]), "")

    def test_tool_use_only_and_empty_file(self):
        self.assertEqual(self.read([line("assistant", "m1", [TOOL])]), "")
        self.assertEqual(self.read([]), "")

    def test_huge_trailing_line_stops_at_the_tail(self):
        lines = [line("assistant", "m1", [text("ok")]), "x" * 5000]
        old, last_message.TAIL = last_message.TAIL, 1000
        try:
            with self.assertRaises(last_message.TailLimit):
                self.read(lines, chunk=64)
            self.assertEqual(self.read([line("assistant", "m1", [text("ok")]), "{cut"], chunk=64), "ok")
        finally:
            last_message.TAIL = old

    def test_tail_limit_in_the_hook_logs_one_line_and_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = os.path.join(tmp, "live.json")
            with open(live, "w") as f:
                json.dump({"live": [{"project": "router", "session_id": SID, "name": "router-main"}]}, f)
            transcript = os.path.join(tmp, "t.jsonl")
            with open(transcript, "w") as f:
                f.write(line("assistant", "m1", [text("old")]) + "\n" + "y" * 5000 + "\n")
            log_path = os.path.join(tmp, "hook.log")
            patches = {"LIVE": live, "LOG": log_path, "TAIL": 1000}
            old = {k: getattr(last_message, k) for k in patches}
            for k, v in patches.items():
                setattr(last_message, k, v)
            try:
                with mock.patch("subprocess.Popen") as popen:
                    last_message.hook(io.BytesIO(json.dumps({"session_id": SID, "transcript_path": transcript})
                                                 .encode()))
            finally:
                for k, v in old.items():
                    setattr(last_message, k, v)
            popen.assert_not_called()
            [entry] = read(log_path).splitlines()
            self.assertTrue(entry.endswith(" router-main transcript: TailLimit"), entry)

    def test_bad_lines_are_skipped(self):
        self.assertEqual(self.read([line("assistant", "m1", [text("ok")]), "{cut"]), "ok")


if __name__ == "__main__":
    unittest.main()
