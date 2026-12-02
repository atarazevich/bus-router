import io
import json
import os
os.environ.setdefault("ROUTER_URL", "http://router.test")  # tests never need the private settings file
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bus  # noqa: E402


class Parse(unittest.TestCase):
    def test_ack(self):
        self.assertEqual(bus.request_for(["ack", "a", "b", "--project", "atlas"]),
                         ("/bus/in/ack", {"ids": ["a", "b"], "project": "atlas"}))
        self.assertEqual(bus.request_for(["ack", "a"]), ("/bus/in/ack", {"ids": ["a"], "project": None}))

    def test_out(self):
        self.assertEqual(
            bus.request_for(["out", "--project", "atlas", "--reply-to", "01X", "--title", "T",
                             "--description", "D", "--context", "C", "--link", "u1", "--link", "u2"]),
            ("/bus/out", {"title": "T", "description": "D", "context": "C", "drive_links": ["u1", "u2"],
                          "project": "atlas", "in_reply_to": "01X"}))
        self.assertEqual(
            bus.request_for(["out", "--title", "T", "--description", "D"])[1],
            {"title": "T", "description": "D", "context": None, "drive_links": [],
             "project": None, "in_reply_to": None})

    def test_out_kind_re_url_button(self):
        body = bus.request_for(["out", "--title=T", "--kind=action", "--re=Open the folder?",
                                "--url=https://drive.google.com/x", "--button=Open folder"])[1]
        self.assertEqual(body, {"title": "T", "description": None, "context": None, "drive_links": [],
                                "project": None, "in_reply_to": None, "kind": "action", "re": "Open the folder?",
                                "url": "https://drive.google.com/x", "button": "Open folder"})
        for kind in ("info", "confirm", "conflict"):
            self.assertEqual(bus.request_for(["out", "--title=T", "--description=D", f"--kind={kind}"])[1]["kind"], kind)
        plain = bus.request_for(["out", "--title=T", "--description=D"])[1]
        self.assertFalse({"kind", "re", "url", "button"} & set(plain))  # the Router's defaults apply
        for kind in ("router", "not_delivered", "reply"):  # the Router's own kinds are not offered
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_:
                bus.request_for(["out", "--title=T", "--description=D", f"--kind={kind}"])
            self.assertEqual(exit_.exception.code, 2)

    def test_out_drive_file(self):
        base = ["out", "--title=T", "--description=D"]
        named = bus.request_for(base + ["--drive-file-id=1abc", "--drive-file-name=2026-11-06_0915_atlas_re-x.md"])
        self.assertEqual(named[1]["drive_file"], {"id": "1abc", "name": "2026-11-06_0915_atlas_re-x.md"})
        unnamed = bus.request_for(base + ["--drive-file-id=1abc"])
        self.assertEqual(unnamed[1]["drive_file"], {"id": "1abc", "name": None})
        self.assertNotIn("drive_file", bus.request_for(base)[1])
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_:
            bus.request_for(base + ["--drive-file-name=x.md"])
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("needs --drive-file-id", err.getvalue())

    def test_reply(self):
        self.assertEqual(
            bus.request_for(["reply", "--to=01IN", "--title=T", "--description=D", "--context=C", "--link=u1",
                             "--link=u2", "--re=Ship it?"]),
            ("/bus/out", {"title": "T", "description": "D", "context": "C", "drive_links": ["u1", "u2"],
                          "in_reply_to": "01IN", "re": "Ship it?"}))  # no project: the Router takes the in message's
        action = bus.request_for(["reply", "--to=01IN", "--title=T", "--kind=action", "--url=https://x.y/z",
                                  "--button=Open"])[1]
        self.assertEqual(action, {"title": "T", "description": None, "context": None, "drive_links": [],
                                  "in_reply_to": "01IN", "kind": "action", "url": "https://x.y/z", "button": "Open"})
        for argv in (["reply", "--title=T", "--description=D"], ["reply", "--to=01IN", "--description=D"],
                     ["reply", "--to=01IN", "--title=T", "--project=atlas"],
                     ["reply", "--to=01IN", "--title=T", "--kind=router"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_:
                bus.request_for(argv)
            self.assertEqual(exit_.exception.code, 2, argv)

    def test_dash_value_with_equals(self):
        self.assertEqual(bus.request_for(["out", "--title=T", "--description=-5% drop"])[1]["description"], "-5% drop")


def http_error(code, body):
    return urllib.error.HTTPError("http://x/bus/out", code, "Err", {}, io.BytesIO(json.dumps(body).encode()))


class Main(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()  # never the real ~/.zshrc
        self.addCleanup(self.home.cleanup)

    def zshrc(self, text):
        with open(os.path.join(self.home.name, ".zshrc"), "w") as f:
            f.write(text)

    def call(self, argv, post_effect, token="tok-secret"):
        out, err = io.StringIO(), io.StringIO()
        env = {"HOME": self.home.name}
        if token is not None:
            env["ROUTER_BRIDGE_TOKEN"] = token
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(bus, "post", side_effect=[post_effect]) as post, \
             redirect_stdout(out), redirect_stderr(err):
            rc = bus.main(argv)
        self.assertNotIn("tok-secret", out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue(), post

    def test_ack_prints_count(self):
        rc, out, _, post = self.call(["ack", "a"], {"acked": 1})
        self.assertEqual((rc, out), (0, "1\n"))
        post.assert_called_once_with("/bus/in/ack", {"ids": ["a"], "project": None}, "tok-secret")

    def test_out_prints_id_only(self):
        rc, out, _, _ = self.call(["out", "--title", "T", "--description", "D"], {"id": "01Y", "title": "T"})
        self.assertEqual((rc, out), (0, "01Y\n"))

    def test_reply_prints_id_only(self):
        rc, out, _, post = self.call(["reply", "--to=01IN", "--title=T", "--description=D"], {"id": "01Z"})
        self.assertEqual((rc, out), (0, "01Z\n"))
        post.assert_called_once_with("/bus/out", {"title": "T", "description": "D", "context": None,
                                                  "drive_links": [], "in_reply_to": "01IN"}, "tok-secret")

    def test_error_field(self):
        rc, out, err, _ = self.call(["ack", "a"], http_error(403, {"error": "forbidden"}))
        self.assertEqual((rc, out, err), (1, "", "bus: HTTP 403: forbidden\n"))

    def test_422_detail(self):
        detail = [{"loc": ["body", "in_reply_to"], "msg": "unknown message"}]
        rc, _, err, _ = self.call(["out", "--title", "T", "--description", "D", "--reply-to", "zz"],
                                  http_error(422, {"detail": detail}))
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 422", err)
        self.assertIn("unknown message", err)

    def test_network_error(self):
        rc, _, err, _ = self.call(["ack", "a"], urllib.error.URLError("refused"))
        self.assertEqual(rc, 1)
        self.assertIn("URLError", err)

    def test_missing_token(self):
        rc, out, err, post = self.call(["ack", "a"], {"acked": 1}, token=None)
        self.assertEqual(rc, 1)
        self.assertIn("ROUTER_BRIDGE_TOKEN is not set", err)
        post.assert_not_called()

    def test_token_from_zshrc_when_env_lacks_it(self):
        self.zshrc("export PATH=x\nexport ROUTER_BRIDGE_TOKEN='tok-secret'\n")
        for token in (None, ""):
            rc, _, _, post = self.call(["ack", "a"], {"acked": 1}, token=token)
            self.assertEqual(rc, 0)
            post.assert_called_once_with("/bus/in/ack", {"ids": ["a"], "project": None}, "tok-secret")

    def test_env_token_wins_over_zshrc(self):
        self.zshrc("export ROUTER_BRIDGE_TOKEN=other\n")
        _, _, _, post = self.call(["ack", "a"], {"acked": 1})
        self.assertEqual(post.call_args.args[2], "tok-secret")


if __name__ == "__main__":
    unittest.main()
