import http.client
import json
import os
os.environ.setdefault("ROUTER_URL", "http://router.test")  # tests never need the private settings file
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge  # noqa: E402
import google_oauth  # noqa: E402

os.environ.pop(bridge.GOOGLE_CLIENT_ENV, None)  # the renewal is off unless a test turns it on

T0 = 1_800_000_000.0  # the fake clock's start
CREATED = "2027-01-15T08:00:00+00:00"  # = T0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def msg(i, project="atlas", text="secret text", created=CREATED, **extra):
    return dict({"id": i, "direction": "in", "project": project, "text": text, "created_at": created,
                 "source_file": {"id": "f" + i, "name": f"2027-01-15_0800_{project}.md"}}, **extra)


def response(body):
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
    return resp


def wait_for(cond, timeout=5.0):
    deadline = time.time() + timeout
    while not cond():
        if time.time() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


class FakeChannel:
    """A channel socket: records each line; answers `answer`, or nothing while `hang` is set."""

    def __init__(self, path, answer="ok", hang=False):
        self.path, self.answer, self.received = path, answer, []
        self.hang = threading.Event()
        if hang:
            self.hang.set()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(8)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            try:
                with conn, conn.makefile("rw", encoding="utf-8") as f:
                    self.received.append(json.loads(f.readline()))
                    while self.hang.is_set():
                        time.sleep(0.01)
                    f.write(self.answer + "\n")
            except OSError:  # the bridge gave up waiting
                pass

    def close(self):
        self.hang.clear()
        self.srv.close()


class Event(unittest.TestCase):
    def test_text_unchanged_and_meta(self):
        m = msg("a", text="hi\n  there ✓")
        self.assertEqual(bridge.event_for(m), {"content": "hi\n  there ✓", "meta": {
            "bus_id": "a", "project": "atlas", "received_at": CREATED, "file": "2027-01-15_0800_atlas.md"}})
        self.assertNotIn("file", bridge.event_for(msg("b", source_file=None))["meta"])

    def test_an_answer_names_the_card_it_answers(self):
        m = msg("a", text="Yes", source_file=None, in_reply_to="o1", answer_to="Deploy now?", via="telegram")
        self.assertEqual(bridge.event_for(m), {"content": "Yes", "meta": {
            "bus_id": "a", "project": "atlas", "received_at": CREATED,
            "in_reply_to": "o1", "answer_to": "Deploy now?", "via": "telegram"}})
        plain = bridge.event_for(msg("b", in_reply_to=None, answer_to=None, via="telegram"))["meta"]
        self.assertFalse({"in_reply_to", "answer_to", "via"} & set(plain))

    def test_created_at(self):
        self.assertEqual(bridge.created_at(msg("a")), T0)
        self.assertEqual(bridge.created_at(msg("a", created="2027-01-15T08:00:00.000Z")), T0)

    def test_poll_keeps_in_messages(self):
        body = {"messages": [msg("a"), {"id": "o", "direction": "out"}]}
        with mock.patch.object(bridge.urllib.request, "urlopen", return_value=response(body)) as urlopen:
            self.assertEqual([m["id"] for m in bridge.poll("tok", None)], ["a"])
            bridge.poll("tok", "01B")
        urls = [c.args[0].full_url for c in urlopen.call_args_list]
        self.assertTrue(urls[0].endswith("/bus/in?wait=15"), urls[0])
        self.assertTrue(urls[1].endswith("/bus/in?wait=15&after=01B"), urls[1])


class Sockets(unittest.TestCase):
    """Bridge.step against fake channel sockets; the backend calls are mocked."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir="/tmp")  # short: a unix socket path is at most 104 bytes
        self.addCleanup(shutil.rmtree, self.dir)
        for name, value in (("SOCKET_DIR", self.dir), ("SEND_TIMEOUT", 1)):
            p = mock.patch.object(bridge, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.posts = []
        self.post_effect = None
        p = mock.patch.object(bridge, "post_json", side_effect=self.post)
        p.start()
        self.addCleanup(p.stop)
        self.clock = Clock()
        self.b = bridge.Bridge("tok", self.clock)
        self.b.projects = ["router", "atlas", "beacon"]
        self.b.live = {"atlas": {"project": "atlas", "session_id": "s-atlas"},
                       "beacon": {"project": "beacon", "session_id": "s-beacon"}}
        self.channels = []

    def post(self, path, body, token, timeout=30):
        self.posts.append((path, body))
        if self.post_effect:
            raise self.post_effect
        return {}

    def channel(self, session, **kw):
        path = os.path.join(self.dir, session + ".sock")
        if os.path.exists(path):  # a dead socket file left by dead()
            os.unlink(path)
        ch = FakeChannel(path, **kw)
        self.channels.append(ch)
        self.addCleanup(ch.close)
        return ch

    def dead(self, session):
        """A socket file on this machine that nobody listens on: connect is refused."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.bind(os.path.join(self.dir, session + ".sock"))

    def idle(self):
        wait_for(lambda: not self.b.busy)

    def paths(self):
        return [p for p, _ in self.posts]


class Delivery(Sockets):
    def test_acks_right_after_each_ok(self):
        ch = self.channel("s-atlas")
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a"), msg("b")])
            self.idle()
        self.assertEqual([r["content"] for r in ch.received], ["secret text", "secret text"])
        self.assertEqual(ch.received[0]["meta"]["bus_id"], "a")
        self.assertEqual(self.posts, [("/bus/in/ack", {"ids": ["a"]}), ("/bus/in/ack", {"ids": ["b"]})])
        self.b.step([msg("a"), msg("b")])  # the poll raced the ack: neither sent nor acked again
        self.idle()
        self.assertEqual((len(ch.received), len(self.posts)), (2, 2))

    def test_failed_ack_is_retried_without_resending(self):
        ch = self.channel("s-atlas")
        self.post_effect = OSError("down")
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
            self.idle()
        self.post_effect = None
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
            self.idle()
        self.assertEqual(len(ch.received), 1)
        self.assertEqual(self.paths(), ["/bus/in/ack", "/bus/in/ack"])
        self.b.step([])  # acked: gone from the poll, gone from the state
        self.assertEqual((self.b.delivered, self.b.acked), (set(), set()))

    def test_only_the_live_sessions_socket_is_used(self):
        stale = self.channel("s-old")  # a session of atlas that is no longer live
        live = self.channel("s-atlas")
        self.b.step([msg("a")])
        self.idle()
        self.assertEqual((len(stale.received), len(live.received)), (0, 1))

    def test_not_live_is_never_tried(self):
        ch = self.channel("s-router")
        self.b.step([msg("a", project="router"), msg("b", project=None)])
        self.idle()
        self.assertEqual(ch.received, [])

    def test_socket_failure_backs_off_then_retries(self):
        self.dead("s-atlas")
        with self.assertLogs("router-bridge") as logs:
            self.b.step([msg("a")])
            self.idle()
        self.assertIn("socket error: ConnectionRefusedError", "\n".join(logs.output))
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertEqual(self.b.failed["atlas"][1], T0 + 2)
        ch = self.channel("s-atlas")
        self.clock.t = T0 + 1.9
        self.b.step([msg("a")])
        self.idle()
        self.assertEqual(ch.received, [])
        self.clock.t = T0 + 2
        self.b.step([msg("a")])
        self.idle()
        self.assertEqual(len(ch.received), 1)
        self.assertNotIn("atlas", self.b.failed)

    def test_backoff_caps_at_15_s(self):
        self.dead("s-atlas")
        with self.assertLogs("router-bridge"):
            for _ in range(6):
                self.clock.t = self.b.failed.get("atlas", (0, T0))[1]
                self.b.step([msg("a")])
                self.idle()
        self.assertEqual(self.b.failed["atlas"][1] - self.clock.t, 15)

    def test_bad_answer_is_a_failure(self):
        self.channel("s-atlas", answer="error content must be a string")
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
            self.idle()
        self.assertEqual(self.b.failed["atlas"][2], "error content must be a string")
        self.assertEqual(self.b.delivered, set())

    def test_a_hung_project_never_blocks_another(self):
        slow = self.channel("s-atlas", hang=True)
        fast = self.channel("s-beacon")
        started = time.time()
        self.b.step([msg("a"), msg("b", project="beacon")])
        wait_for(lambda: "b" in self.b.delivered, timeout=0.5)
        self.assertLess(time.time() - started, 0.5)
        self.assertEqual(len(slow.received), 1)
        self.assertIn("atlas", self.b.busy)
        self.b.step([msg("a"), msg("b", project="beacon")])  # atlas is busy: no second worker
        self.assertEqual(len(slow.received), 1)
        self.assertEqual(len(fast.received), 1)
        with self.assertLogs("router-bridge"):  # the hung one times out on its own
            self.idle()
        self.assertIn(self.b.failed["atlas"][2], ("timeout", "TimeoutError"))  # 3.9, 3.10+

class Remote(Sockets):
    """A live session whose socket is on another machine: another bridge delivers it."""

    def test_missing_socket_is_skipped_logged_once_and_noted_at_5_min(self):
        with mock.patch.object(bridge, "send_event") as send, self.assertLogs("router-bridge") as logs:
            for t in (0, 15, 30):
                self.clock.t = T0 + t
                self.b.step([msg("a")])
            self.assertFalse(self.b.busy)
            self.assertEqual((self.posts, self.b.failed), ([], {}))  # no ack, no note yet, no backoff
            self.clock.t = T0 + 300
            self.b.step([msg("a")])
            self.b.step([msg("a")])
        send.assert_not_called()
        self.assertEqual(self.posts, [("/bus/in/undelivered", {
            "id": "a", "reason": "atlas's session is on another machine and was not delivered from there."})])
        skips = [line for line in logs.output if "skip" in line]
        self.assertEqual(len(skips), 1)
        self.assertIn("skip atlas: session s-atlas is not on this machine", skips[0])
        self.assertNotIn("socket error", "\n".join(logs.output))

    def test_a_new_session_logs_the_skip_again(self):
        with self.assertLogs("router-bridge") as logs:
            self.b.step([msg("a")])
            self.b.live["atlas"] = {"project": "atlas", "session_id": "s-atlas2"}
            self.b.step([msg("a")])
            self.b.step([msg("a")])
        self.assertEqual(sum("skip atlas" in line for line in logs.output), 2)

    def test_offline_and_back_with_the_same_session_logs_the_skip_again(self):
        with self.assertLogs("router-bridge") as logs:
            self.b.step([msg("a")])
            entry = self.b.live.pop("atlas")  # went offline
            self.b.step([msg("a")])
            self.assertNotIn("atlas", self.b.remote)
            self.b.live["atlas"] = entry  # back, same session id
            self.b.step([msg("a")])
        self.assertEqual(sum("skip atlas" in line for line in logs.output), 2)

    def test_a_skip_clears_an_old_failure(self):
        self.b.failed["atlas"] = (5, T0 + 15, "refused")  # from before the session moved away
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
        self.assertNotIn("atlas", self.b.failed)

    def test_delivers_once_the_socket_appears(self):
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
        ch = self.channel("s-atlas")
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
            self.idle()
        self.assertEqual(len(ch.received), 1)
        self.assertEqual(self.posts, [("/bus/in/ack", {"ids": ["a"]})])
        self.assertNotIn("atlas", self.b.remote)

    def test_a_skipped_project_does_not_hold_fast_polling(self):
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
        self.assertFalse(self.b.waiting())


class Undelivered(Sockets):
    def notes(self):
        return [b for p, b in self.posts if p == "/bus/in/undelivered"]

    def test_noted_once_at_5_min_with_the_reason(self):
        queue = [msg("a", project=None), msg("b", project="nope"), msg("c", project="router"), msg("d"),
                 msg("e", project="beacon")]  # beacon's socket is not on this machine
        self.dead("s-atlas")
        with self.assertLogs("router-bridge"):
            self.clock.t = T0 + 299
            self.b.step(queue)
            self.idle()
            self.assertEqual(self.notes(), [])
            self.clock.t = T0 + 300
            self.b.step(queue)
            self.idle()
        self.assertEqual(self.notes(), [
            {"id": "a", "reason": 'The file name "2027-01-15_0800_None.md" has no project. Name the file'
                                  " YYYY-MM-DD_HHMM_<project>.md. Valid names: router, atlas, beacon. Send the message"
                                  " again under one of them."},
            {"id": "b", "reason": 'Unknown project name "nope". Valid names: router, atlas, beacon. Send the message'
                                  " again under one of them."},
            {"id": "c", "reason": "router has no live orchestrator; the message waits and is delivered when it"
                                  " comes online."},
            {"id": "d", "reason": "atlas's orchestrator did not take the message (ConnectionRefusedError); the"
                                  " bridge keeps trying."},
            {"id": "e", "reason": "beacon's session is on another machine and was not delivered from there."}])
        self.clock.t = T0 + 900
        with self.assertLogs("router-bridge"):
            self.b.step(queue)
            self.idle()
        self.assertEqual(len(self.notes()), 5)

    def test_with_no_registry_list_nothing_is_unknown(self):
        self.b.failed["beacon"] = (1, 0.0, "refused")
        for projects in (None, []):
            self.b.projects = projects
            self.assertEqual(self.b.reason(msg("a", project="nope")),
                             "nope has no live orchestrator; the message waits and is delivered when it comes online.")
            self.assertEqual(self.b.reason(msg("b", project="beacon")),
                             "beacon's orchestrator did not take the message (refused); the bridge keeps trying.")
            self.assertEqual(self.b.reason(msg("c", project=None)),
                             'The file name "2027-01-15_0800_None.md" has no project. Name the file'
                             " YYYY-MM-DD_HHMM_<project>.md. Send the message again under the right project name.")

    def test_a_failed_note_is_tried_again(self):
        self.clock.t = T0 + 300
        self.post_effect = OSError("down")
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a", project=None)])
        self.post_effect = None
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a", project=None)])
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(self.b.noted, {"a"})

    def test_delivered_is_never_noted(self):
        self.channel("s-atlas")
        self.clock.t = T0 + 600
        with self.assertLogs("router-bridge"):
            self.b.step([msg("a")])
            self.idle()
            self.b.step([msg("a")])
        self.assertEqual(self.notes(), [])


class Stop(Exception):
    pass


class RunLoop(unittest.TestCase):
    def test_survives_bad_responses(self):
        with mock.patch.object(bridge, "poll", side_effect=[
            http.client.IncompleteRead(b"secret body"), http.client.LineTooLong("header"),
            json.JSONDecodeError("bad", "secret body", 0), KeyError("messages"), OSError("down"), Stop()]), \
                mock.patch.object(bridge.Bridge, "refresh"), mock.patch.object(bridge.time, "sleep"), \
                self.assertLogs("router-bridge") as logs, self.assertRaises(Stop):
            bridge.run("tok")
        self.assertEqual(sum("poll failed" in line for line in logs.output), 5)
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_polls_after_the_highest_id_seen(self):
        with mock.patch.object(bridge, "poll", side_effect=[[msg("01B"), msg("01A")], [], [msg("01A")], Stop()]) \
                as poll, mock.patch.object(bridge.Bridge, "refresh"), mock.patch.object(bridge.Bridge, "dispatch"), \
                mock.patch.object(bridge.time, "sleep") as sleep, self.assertLogs("router-bridge"), \
                self.assertRaises(Stop):
            bridge.run("tok")
        self.assertEqual([c.args[1] for c in poll.call_args_list], [None, "01B", "01B", "01B"])
        sleep.assert_not_called()  # the long-poll holds; no spin while messages wait


class Refresh(unittest.TestCase):
    def test_registry_every_60_s_live_every_30_s(self):
        clock = Clock()
        b = bridge.Bridge("tok", clock)
        answers = {"/bus/projects": [{"name": "atlas"}], "/bus/live": [{"project": "atlas", "session_id": "s"}]}
        with mock.patch.object(bridge, "mirror", side_effect=lambda tok, path, key, file: answers[path]) as mirror:
            for t in (0, 29.9, 30, 59.9, 60):
                clock.t = T0 + t
                b.refresh()
        paths = [c.args[1] for c in mirror.call_args_list]
        self.assertEqual((paths.count("/bus/projects"), paths.count("/bus/live")), (2, 3))  # 0, 60; 0, 30, 60
        self.assertEqual((b.projects, b.live), (["atlas"], {"atlas": {"project": "atlas", "session_id": "s"}}))

    def test_a_message_waiting_for_its_project_refreshes_live_every_5_s(self):
        clock = Clock()
        b = bridge.Bridge("tok", clock)
        live = []
        answers = {"/bus/projects": [{"name": "atlas"}, {"name": "beacon"}], "/bus/live": live}
        with mock.patch.object(bridge, "mirror", side_effect=lambda tok, path, key, file: answers[path]) as mirror, \
                mock.patch.object(bridge.Bridge, "dispatch"):
            b.refresh()
            b.step([msg("x", project=None), msg("y", project="nope")])  # never deliverable: no fast refresh
            self.assertFalse(b.waiting())
            self.assertEqual(b.live_due, T0 + 30)
            b.step([msg("a")])  # atlas is registered and offline
            self.assertTrue(b.waiting())
            self.assertEqual(b.live_due, T0 + 5)
            clock.t = T0 + 5
            live.append({"project": "atlas", "session_id": "s"})  # the orchestrator said hello
            b.refresh()
            self.assertIn("atlas", b.live)
            self.assertFalse(b.waiting())
            self.assertEqual(b.live_due, T0 + 35)
        self.assertEqual([c.args[1] for c in mirror.call_args_list].count("/bus/live"), 2)

    def test_poll_waits_5_s_while_a_message_waits_for_its_project(self):
        with mock.patch.object(bridge, "poll", side_effect=[[msg("a")], Stop()]) as poll, \
                mock.patch.object(bridge.Bridge, "refresh"), mock.patch.object(bridge.Bridge, "dispatch"), \
                mock.patch.object(bridge.Bridge, "note_undelivered"), self.assertLogs("router-bridge"), \
                self.assertRaises(Stop):
            bridge.run("tok")
        self.assertEqual([c.args[2] for c in poll.call_args_list], [15, 5])

    def test_a_failed_fetch_keeps_the_last_state(self):
        b = bridge.Bridge("tok", Clock())
        b.projects, b.live = ["atlas"], {"atlas": {"project": "atlas"}}
        with mock.patch.object(bridge, "mirror", return_value=None):
            b.refresh()
        self.assertEqual((b.projects, list(b.live)), (["atlas"], ["atlas"]))


class Caches(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = os.path.join(self.tmp.name, "cache", "router")
        self.paths = {"REGISTRY_PATH": os.path.join(folder, "projects.json"),
                      "LIVE_PATH": os.path.join(folder, "live.json")}
        for name, value in self.paths.items():
            p = mock.patch.object(bridge, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, name, effect):
        path, key = {"REGISTRY_PATH": ("/bus/projects", "projects"), "LIVE_PATH": ("/bus/live", "live")}[name]
        with mock.patch.object(bridge.urllib.request, "urlopen", side_effect=[effect]) as urlopen:
            result = bridge.mirror("tok", path, key, self.paths[name])
        return urlopen, result

    def stored(self, name):
        with open(self.paths[name], encoding="utf-8") as f:
            return json.load(f)

    def test_registry_written_atomically_and_folder_created(self):
        projects = [{"name": "router", "about": "Bus ✓", "folder": "/r"}, {"name": "atlas", "about": "L", "folder": None}]
        urlopen, result = self.fetch("REGISTRY_PATH", response({"projects": projects}))
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("/bus/projects"))
        self.assertEqual(urlopen.call_args.kwargs["timeout"], bridge.FETCH_TIMEOUT)
        self.assertEqual((self.stored("REGISTRY_PATH"), result), ({"projects": projects}, projects))
        self.assertEqual(os.listdir(os.path.dirname(self.paths["REGISTRY_PATH"])), ["projects.json"])

    def test_live_mirrored_atomically(self):
        live = [{"project": "atlas", "session_id": "s1", "name": "atlas-orchestrator", "cwd": "/l",
                 "heartbeat_at": CREATED}]
        urlopen, result = self.fetch("LIVE_PATH", response({"live": live}))
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("/bus/live"))
        self.assertEqual((self.stored("LIVE_PATH"), result), ({"live": live}, live))
        self.assertEqual(os.listdir(os.path.dirname(self.paths["LIVE_PATH"])), ["live.json"])

    def test_tmp_file_is_synced_before_the_rename(self):
        for name, body in (("REGISTRY_PATH", {"projects": []}), ("LIVE_PATH", {"live": []})):
            order = []
            with mock.patch.object(bridge.os, "fsync", side_effect=lambda fd: order.append("fsync")), \
                    mock.patch.object(bridge.os, "replace", side_effect=lambda a, b: order.append("replace")):
                self.fetch(name, response(body))
            self.assertEqual(order, ["fsync", "replace"])

    def test_failure_keeps_the_old_file_and_logs(self):
        for name, key in (("REGISTRY_PATH", "projects"), ("LIVE_PATH", "live")):
            self.fetch(name, response({key: []}))
            for effect in (OSError("down"), response(b"not json"), response({key: {}}), response(b"{}")):
                with self.assertLogs("router-bridge") as logs:
                    _, result = self.fetch(name, effect)
                self.assertIsNone(result)
                self.assertIn("fetch failed", logs.output[0])
                self.assertEqual(self.stored(name), {key: []})


ZSHRC_CASES = [
    (None, None),  # no file
    ("export PATH=/bin\n", None),
    ("export ROUTER_BRIDGE_TOKEN=plain\n", "plain"),
    ("  export   ROUTER_BRIDGE_TOKEN='single'  \n", "single"),
    ('export ROUTER_BRIDGE_TOKEN="double"\n', "double"),
    ("export ROUTER_BRIDGE_TOKEN=\"'nested'\"\n", "'nested'"),  # one level only
    ("export ROUTER_BRIDGE_TOKEN='quoted' # rotated\n", "quoted"),
    ('export ROUTER_BRIDGE_TOKEN="a b"x\n', "a b"),  # up to the closing quote
    ("export ROUTER_BRIDGE_TOKEN='unclosed\n", None),
    ("export ROUTER_BRIDGE_TOKEN='mismatch\"\n", None),
    ("export ROUTER_BRIDGE_TOKEN=bare # rotated\n", "bare"),
    ("export ROUTER_BRIDGE_TOKEN=bare#note\n", "bare"),
    ("export ROUTER_BRIDGE_TOKEN=bare\tmore\n", "bare"),
    ("export ROUTER_BRIDGE_TOKEN=$(security find-generic-password -w)\n", None),
    ('export ROUTER_BRIDGE_TOKEN="$OTHER"\n', None),
    ("export ROUTER_BRIDGE_TOKEN=`cat ~/.token`\n", None),
    ("export ROUTER_BRIDGE_TOKEN='lit$eral'\n", None),
    ("export ROUTER_BRIDGE_TOKEN=first\nexport ROUTER_BRIDGE_TOKEN=last\n", "last"),
    ("export ROUTER_BRIDGE_TOKEN=kept\n# export ROUTER_BRIDGE_TOKEN=commented\n", "kept"),
    ("  #export ROUTER_BRIDGE_TOKEN=commented\n", None),
    ("export ROUTER_BRIDGE_TOKEN=\n", None),
    ("export ROUTER_BRIDGE_TOKEN= spaced\n", None),
    ("export ROUTER_BRIDGE_TOKEN=''\n", None),
    ("export ROUTER_BRIDGE_TOKEN=# empty\n", None),
    ("ROUTER_BRIDGE_TOKEN=no-export\nexport OTHER_ROUTER_BRIDGE_TOKEN=x\n", None),
]


def zshrc_token_in(home, text, func):
    """func() with HOME=home and ~/.zshrc holding text (no file for None)."""
    path = os.path.join(home, ".zshrc")
    if os.path.exists(path):
        os.remove(path)
    if text is not None:
        with open(path, "w") as f:
            f.write(text)
    with mock.patch.dict(os.environ, {"HOME": home}):
        return func()


class ZshrcToken(unittest.TestCase):
    def test_cases(self):
        with tempfile.TemporaryDirectory() as home:
            for text, expected in ZSHRC_CASES:
                self.assertEqual(zshrc_token_in(home, text, bridge.zshrc_token), expected, text)


GOOGLE_CLIENT = json.dumps({"installed": {"client_id": "cid", "client_secret": "SECRET-xyz", "auth_uri": "https://a/auth",
                                          "token_uri": "https://a/token"}})


class GoogleRenewal(unittest.TestCase):
    """The weekly consent with the backend, the bus and the consent flow mocked; the card time in a temp folder."""

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.path = os.path.join(d, "router", "google.json")
        self.clock = Clock()
        self.state = {"due": True, "reason": "expires_soon", "expires_at": "2027-01-16T08:00:00Z"}
        self.posts = []
        self.release = threading.Event()
        self.outcome = {"refresh_token": "1//refresh", "scope": google_oauth.SCOPE, "refresh_token_expires_in": 604799}
        for target, value in ((os.environ, {bridge.GOOGLE_CLIENT_ENV: GOOGLE_CLIENT}),):
            p = mock.patch.dict(target, value)
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(bridge.GOOGLE_DEVICE_ENV, None)  # restored by the patch above
        for name, value in (("get_json", mock.Mock(side_effect=lambda tok, path, timeout: dict(self.state))),
                            ("post_json", mock.Mock(side_effect=self.post))):
            p = mock.patch.object(bridge, name, value)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        p = mock.patch.object(bridge.google_oauth, "consent", side_effect=self.consent)
        self.flow = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.release.set)

    def post(self, path, body, token, timeout=30):
        self.posts.append((path, body))
        return {"id": "m%d" % len(self.posts)} if path == "/bus/out" else None

    def consent(self, client, send_url, seconds):
        self.assertEqual(seconds, 23 * 3600)
        self.assertEqual(client.client_id, "cid")
        send_url("https://a/auth?x=1")
        self.release.wait(5)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def renewal(self):
        return bridge.GoogleRenewal("tok", self.clock, self.path)

    def finish(self, r):
        self.release.set()
        r.thread.join(5)
        self.assertFalse(r.thread.is_alive())

    def paths(self):
        return [p for p, _ in self.posts]

    def test_due_sends_one_card_and_runs_one_thread(self):
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            wait_for(lambda: self.posts)
            thread = r.thread
            r.check()  # still waiting for Google: no second flow
            self.assertIs(r.thread, thread)
            self.finish(r)
        self.assertEqual(self.flow.call_count, 1)
        self.assertEqual(self.paths(), ["/bus/out", "/bus/google/token"])
        self.assertEqual(self.posts[0][1], {
            "kind": "action", "project": None, "title": "Renew Google access for the Router (weekly)",
            "description": "Open it on this Mac and press Allow. Google access for the Router lasts a week "
                           "while the app is in testing.",
            "button": "Allow Google access", "url": "https://a/auth?x=1", "re": "Google access expires within a day"})
        self.assertEqual(self.posts[1][1], {"refresh_token": "1//refresh", "expires_in": 604799,
                                            "client": "desktop"})
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"card_at": T0})
        text = "\n".join(logs.output)
        for secret in ("1//refresh", "SECRET-xyz", "a/auth"):
            self.assertNotIn(secret, text)
        self.assertIn("card m1 sent", text)
        self.assertIn("token sent", text)

    def test_re_by_reason(self):
        self.assertEqual(bridge.google_card("u", "invalid")["re"], "Google access stopped working")
        self.assertEqual(bridge.google_card("u", "missing")["re"], "Google access is not set up")
        self.assertEqual(bridge.google_card("u", None)["re"], "Google access expires within a day")

    def test_not_due_does_nothing(self):
        self.state = {"due": False, "reason": None, "expires_at": "2027-01-20T08:00:00Z"}
        r = self.renewal()
        r.check()
        self.assertEqual((r.thread, self.posts, self.flow.call_count), (None, [], 0))
        self.assertEqual(self.get_json.call_args[0][1], "/bus/google/consent")

    def test_a_card_at_most_once_a_day_across_restarts(self):
        r = self.renewal()
        with self.assertLogs("router-bridge"):
            r.check()
            wait_for(lambda: self.posts)
            self.finish(r)
        self.posts.clear()
        for t in (60, 3600, 24 * 3600 - 1):  # a restarted bridge: a new GoogleRenewal on the same file
            self.clock.t = T0 + t
            self.renewal().check()
        self.assertEqual((self.posts, self.flow.call_count), ([], 1))
        self.clock.t = T0 + 24 * 3600
        r = self.renewal()
        with self.assertLogs("router-bridge"):
            r.check()
            self.finish(r)
        self.assertEqual(self.paths(), ["/bus/out", "/bus/google/token"])

    def test_restart_during_a_wait_sends_a_fresh_card_at_once(self):
        old = self.renewal()
        with self.assertLogs("router-bridge"):
            old.check()
            wait_for(lambda: os.path.exists(self.path))
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved, {"card_at": T0, "wait": {"started_at": T0, "deadline": T0 + 23 * 3600}})
        self.outcome = google_oauth.ConsentError("killed")
        self.finish(old)
        bridge.write_json(self.path, saved)  # a killed process clears nothing: the file as it was mid-wait
        self.release.clear()
        self.outcome = {"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}
        self.clock.t = T0 + 3600  # the bridge restarted: a new GoogleRenewal, the old listener gone
        new = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            new.check()
            wait_for(lambda: len(self.posts) == 2)
            self.finish(new)
        self.assertIn("(after a restart)", "\n".join(logs.output))
        self.assertEqual(self.paths(), ["/bus/out", "/bus/out", "/bus/google/token"])
        self.assertTrue(self.posts[1][1]["description"].startswith("The previous link no longer works"))
        self.assertFalse(self.posts[0][1]["description"].startswith("The previous link"))
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"card_at": T0 + 3600})  # the wait is cleared once it ends

    def test_a_wait_past_its_deadline_keeps_the_day_limit(self):
        bridge.write_json(self.path, {"card_at": T0, "wait": {"started_at": T0, "deadline": T0 + 23 * 3600}})
        self.clock.t = T0 + 23 * 3600 + 60  # down until after the deadline: it timed out, no restart cut it
        r = self.renewal()
        r.check()
        self.assertEqual((self.posts, r.thread), ([], None))
        self.clock.t = T0 + 24 * 3600
        with self.assertLogs("router-bridge"):
            r.check()
            self.finish(r)
        self.assertFalse(self.posts[0][1]["description"].startswith("The previous link"))

    def test_timeout_posts_no_token_and_cards_again_after_a_day(self):
        self.outcome = google_oauth.ConsentError("no answer from Google in time")
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            self.finish(r)
        self.assertEqual(self.paths(), ["/bus/out"])
        self.assertIn("no answer from Google in time", "\n".join(logs.output))
        self.clock.t = T0 + 23 * 3600
        r.check()
        self.assertEqual(self.paths(), ["/bus/out"])
        self.clock.t = T0 + 24 * 3600
        with self.assertLogs("router-bridge"):
            r.check()
            self.finish(r)
        self.assertEqual(self.paths(), ["/bus/out", "/bus/out"])

    def test_no_drive_file_posts_no_token(self):
        self.outcome = {"refresh_token": "1//refresh", "scope": "openid"}
        r = self.renewal()
        with self.assertLogs("router-bridge"):
            r.check()
            self.finish(r)
        self.assertEqual(self.paths(), ["/bus/out"])

    def test_failed_card_is_tried_again_next_check(self):
        self.post_json.side_effect = OSError("down")
        self.flow.side_effect = lambda client, send_url, seconds: send_url("u")
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            r.thread.join(5)
        self.assertIn("google renewal failed: OSError", "\n".join(logs.output))
        self.assertFalse(os.path.exists(self.path))
        with self.assertLogs("router-bridge"):
            r.check()
            r.thread.join(5)
        self.assertEqual(self.flow.call_count, 2)

    def test_missing_client_skips_and_logs_once(self):
        os.environ.pop(bridge.GOOGLE_CLIENT_ENV)
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            r.check()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("ROUTER_GOOGLE_OAUTH_CLIENT is missing", logs.output[0])
        self.assertEqual((self.get_json.call_count, r.thread), (0, None))

    def test_backend_down_is_logged_not_raised(self):
        self.get_json.side_effect = OSError("refused")
        with self.assertLogs("router-bridge") as logs:
            self.renewal().check()
        self.assertIn("google consent check failed: OSError", logs.output[0])

    def test_bridge_checks_next_to_the_registry_and_survives_a_crash(self):
        b = bridge.Bridge("tok", self.clock)
        with mock.patch.object(bridge, "mirror", return_value=[]), \
                mock.patch.object(b.google, "check", side_effect=RuntimeError("boom")) as check, \
                self.assertLogs("router-bridge"):
            for t in (0, 30, 60):
                self.clock.t = T0 + t
                b.refresh()
        self.assertEqual(check.call_count, 2)

    def test_invalid_device_client_falls_back_to_loopback(self):
        os.environ[bridge.GOOGLE_DEVICE_ENV] = '{"web": {"client_id": "x", "client_secret": "s"}}'
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            self.finish(r)
        self.assertEqual(self.flow.call_count, 1)
        self.assertEqual(self.posts[1][1], {"refresh_token": "1//refresh", "expires_in": 604799,
                                            "client": "desktop"})
        self.assertIn("ROUTER_GOOGLE_DEVICE_CLIENT is not an OAuth client JSON", "\n".join(logs.output))


DEVICE_CLIENT = json.dumps({"installed": {"client_id": "dev-cid", "client_secret": "SECRET-dev", "auth_uri": "https://a/auth",
                                          "token_uri": "https://a/token"}})
CODE = google_oauth.DeviceCode("ABCD-EFGH", "https://www.google.com/device", 1800)


class GoogleDeviceRenewal(GoogleRenewal):
    """The device flow: both clients set, the device one wins; device_consent mocked."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {bridge.GOOGLE_DEVICE_ENV: DEVICE_CLIENT})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(bridge.google_oauth, "device_consent", side_effect=self.device)
        self.device_flow = p.start()
        self.addCleanup(p.stop)

    def device(self, client, send_code, seconds):
        self.assertEqual((client.client_id, client.client_secret), ("dev-cid", "SECRET-dev"))
        send_code(CODE)
        self.release.wait(5)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def run_once(self, r):
        with self.assertLogs("router-bridge") as logs:
            r.check()
            self.finish(r)
        return "\n".join(logs.output)

    # The loopback tests do not apply here.
    test_due_sends_one_card_and_runs_one_thread = test_a_card_at_most_once_a_day_across_restarts = None
    test_restart_during_a_wait_sends_a_fresh_card_at_once = test_a_wait_past_its_deadline_keeps_the_day_limit = None
    test_timeout_posts_no_token_and_cards_again_after_a_day = test_failed_card_is_tried_again_next_check = None
    test_missing_client_skips_and_logs_once = test_invalid_device_client_falls_back_to_loopback = None

    def test_card_holds_the_code_and_the_token_names_the_client(self):
        text = self.run_once(self.renewal())
        self.assertEqual(self.flow.call_count, 0)  # no loopback
        self.assertEqual(self.paths(), ["/bus/out", "/bus/google/token"])
        self.assertEqual(self.posts[0][1], {
            "kind": "action", "project": None, "title": "Renew Google access for the Router (weekly)",
            "description": "Open the link on any device, the phone is fine. Enter the code ABCD-EFGH and press "
                           "Allow. The code works for about 30 minutes; if you miss it, a new card comes.",
            "button": "Open Google", "url": "https://www.google.com/device", "re": "Google access expires within a day"})
        self.assertEqual(self.posts[1][1], {"refresh_token": "1//refresh", "expires_in": 604799, "client": "device"})
        for secret in ("1//refresh", "SECRET-dev", "ABCD-EFGH"):
            self.assertNotIn(secret, text)
        self.assertIn("device card m1 sent", text)

    def test_at_most_one_card_per_6_h_across_restarts_and_repeats_say_so(self):
        self.outcome = google_oauth.ConsentError("the device code expired")
        self.run_once(self.renewal())
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"card_at": T0, "device_cards": 1})
        for t in (60, 1800, 6 * 3600 - 1):  # restarted bridges on the same file
            self.clock.t = T0 + t
            self.renewal().check()
        self.assertEqual((self.paths(), self.device_flow.call_count), (["/bus/out"], 1))
        self.clock.t = T0 + 6 * 3600
        self.release.clear()
        self.outcome = {"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}
        self.run_once(self.renewal())
        self.assertEqual(self.paths(), ["/bus/out", "/bus/out", "/bus/google/token"])
        self.assertFalse(self.posts[0][1]["description"].startswith("This card replaces"))
        self.assertTrue(self.posts[1][1]["description"].startswith(
            "This card replaces the earlier one; its code no longer works. Open the link on any device"))
        self.state = {"due": False, "reason": None, "expires_at": "2027-01-23T08:00:00Z"}
        self.renewal().check()  # the due period is over: the count is cleared, the card time kept
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"card_at": T0 + 6 * 3600})
        self.state = {"due": True, "reason": "expires_soon", "expires_at": "2027-01-23T08:00:00Z"}
        self.clock.t = T0 + 7 * 86400
        self.release.clear()
        self.run_once(self.renewal())
        self.assertFalse(self.posts[3][1]["description"].startswith("This card replaces"))

    def test_denied_posts_no_token(self):
        self.outcome = google_oauth.ConsentError("consent denied by the owner")
        text = self.run_once(self.renewal())
        self.assertEqual(self.paths(), ["/bus/out"])
        self.assertIn("consent denied by the owner", text)

    def test_a_failed_card_waits_10_min_across_restarts(self):
        self.post_json.side_effect = OSError("down")
        self.device_flow.side_effect = lambda client, send_code, seconds: send_code(CODE)
        r = self.renewal()
        with self.assertLogs("router-bridge") as logs:
            r.check()
            r.thread.join(5)
        self.assertIn("google renewal failed: OSError", "\n".join(logs.output))
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"failed_at": T0})
        for t in (60, 599):  # the same bridge, then a restarted one: no new device code yet
            self.clock.t = T0 + t
            r.check()
            self.renewal().check()
        self.assertEqual(self.device_flow.call_count, 1)
        self.post_json.side_effect = self.post
        self.clock.t = T0 + 600
        r = self.renewal()
        with self.assertLogs("router-bridge"):
            r.check()
            r.thread.join(5)
        self.assertEqual((self.device_flow.call_count, self.paths()), (2, ["/bus/out"]))
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"card_at": T0 + 600, "device_cards": 1})

    def test_minutes_follow_the_code_lifetime(self):
        card = bridge.google_device_card(google_oauth.DeviceCode("C", "u", 900), "invalid", False)
        self.assertIn("about 15 minutes", card["description"])
        self.assertEqual(card["re"], "Google access stopped working")


if __name__ == "__main__":
    unittest.main()
