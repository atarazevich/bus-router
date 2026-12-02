"""google_consent.py without network: /usr/bin/python3 -m unittest discover -s scripts -p 'test_google*'
The flow itself is tested in bridge/test_google_oauth.py."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("ROUTER_URL", "http://router.test")  # tests never need the private settings file
import google_consent as gc  # noqa: E402
import google_oauth  # noqa: E402  (bridge/, put on the path by google_consent)

CLIENT = {"installed": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "SECRET-xyz",
                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}
LINE = json.dumps(CLIENT, separators=(",", ":"))
SECRETS = ("SECRET-xyz", "CODE-1", "1//refresh", "acc-tok", "bus-tok")


class Env(unittest.TestCase):
    def test_client_only_and_mode(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "google.env")
            with open(path, "w") as f:  # an existing, wider file is narrowed
                f.write("old")
            os.chmod(path, 0o644)
            gc.write_env(path, LINE)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path) as f:
                lines = f.read().splitlines()
        self.assertEqual(lines, [f"ROUTER_GOOGLE_OAUTH_CLIENT='{LINE}'"])
        self.assertEqual(json.loads(lines[0].split("=", 1)[1][1:-1]), CLIENT)

    def test_rejects_quote(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                gc.write_env(os.path.join(d, "e"), "it's")


def response(data):
    r = mock.MagicMock()
    r.read.return_value = json.dumps(data).encode()
    r.__enter__.return_value = r
    return r


class Main(unittest.TestCase):
    """The whole run with urlopen and the bus mocked and the redirect faked."""

    def run_main(self, token_answers, args=("--post",), redirect=google_oauth.Redirect(code="CODE-1"), post=None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        d = td.name
        cpath, out = os.path.join(d, "client.json"), os.path.join(d, "google.env")
        with open(cpath, "w") as f:
            json.dump(CLIENT, f)
        calls = []

        def urlopen(req, timeout=None):
            calls.append(urllib.parse.parse_qs(req.data.decode()))
            a = token_answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return response(a)

        stdout, stderr = io.StringIO(), io.StringIO()
        post = post or mock.Mock(return_value={"id": "m1"})
        argv = [cpath] + [out if a == "OUT" else a for a in args]
        with mock.patch.object(google_oauth.urllib.request, "urlopen", urlopen), \
                mock.patch.object(google_oauth, "wait", return_value=redirect), \
                mock.patch.object(gc, "post_json", post), \
                mock.patch.object(gc, "bridge_token", return_value="bus-tok"), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = gc.main(argv)
        text = stdout.getvalue() + stderr.getvalue()
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        if os.path.exists(out):
            with open(out) as f:
                self.assertNotIn("1//refresh", f.read())
        return code, text, calls, out, post

    def posts(self, post):
        return [c[0][0] for c in post.call_args_list]

    def test_post_testing(self):
        code, text, calls, out, post = self.run_main(
            [{"refresh_token": "1//refresh", "access_token": "acc-tok", "scope": google_oauth.SCOPE,
              "refresh_token_expires_in": 604799}, {"access_token": "acc-tok"}])
        self.assertEqual(code, gc.OK)
        self.assertFalse(os.path.exists(out))
        self.assertIn("refresh grant: works", text)
        self.assertIn("token sent to the backend", text)
        self.assertEqual(calls[1]["grant_type"], ["refresh_token"])
        self.assertEqual(self.posts(post), ["/bus/out", "/bus/google/token"])
        card = post.call_args_list[0][0][1]
        self.assertEqual({k: card[k] for k in ("kind", "project", "button")},
                         {"kind": "action", "project": None, "button": "Allow Google access"})
        self.assertTrue(card["url"].startswith("https://accounts.google.com/o/oauth2/auth?"))
        self.assertEqual(post.call_args_list[1][0][1], {"refresh_token": "1//refresh", "expires_in": 604799})

    def test_post_production_sends_null_expiry(self):
        code, _, _, _, post = self.run_main(
            [{"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}, {"access_token": "acc-tok"}])
        self.assertEqual(code, gc.OK)
        self.assertEqual(post.call_args_list[1][0][1], {"refresh_token": "1//refresh", "expires_in": None})

    def test_out_and_post(self):
        code, _, _, out, post = self.run_main(
            [{"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}, {"access_token": "acc-tok"}],
            args=("--post", "--out", "OUT"))
        self.assertEqual(code, gc.OK)
        with open(out) as f:
            self.assertEqual(f.read(), f"ROUTER_GOOGLE_OAUTH_CLIENT='{LINE}'\n")
        self.assertEqual(self.posts(post), ["/bus/out", "/bus/google/token"])

    def test_out_only_runs_no_consent(self):
        code, _, calls, out, post = self.run_main([], args=("--out", "OUT"))
        self.assertEqual(code, gc.OK)
        self.assertTrue(os.path.exists(out))
        self.assertEqual((calls, post.call_count), ([], 0))

    def test_neither_is_usage_error(self):
        with self.assertRaises(SystemExit) as cm, redirect_stderr(io.StringIO()):
            self.run_main([], args=())
        self.assertEqual(cm.exception.code, 2)

    def test_print_url_only(self):
        code, text, _, _, post = self.run_main(
            [{"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}, {"access_token": "acc-tok"}],
            args=("--post", "--print-url-only"))
        self.assertEqual(code, gc.OK)
        self.assertIn("https://accounts.google.com/o/oauth2/auth?", text)
        self.assertEqual(self.posts(post), ["/bus/google/token"])

    def test_access_denied(self):
        code, text, calls, _, post = self.run_main([], redirect=google_oauth.Redirect(error="access_denied"))
        self.assertEqual(code, gc.ERROR)
        self.assertIn("consent denied", text)
        self.assertEqual(calls, [])
        self.assertEqual(self.posts(post), ["/bus/out"])

    def test_timeout_posts_no_token(self):
        code, text, _, _, post = self.run_main([], redirect=None)
        self.assertEqual(code, gc.ERROR)
        self.assertIn("no answer from Google in time", text)
        self.assertEqual(self.posts(post), ["/bus/out"])

    def test_no_drive_file_posts_no_token(self):
        code, _, _, _, post = self.run_main([{"refresh_token": "1//refresh", "scope": "openid"}])
        self.assertEqual(code, gc.ERROR)
        self.assertEqual(self.posts(post), ["/bus/out"])

    def test_refresh_fails(self):
        code, text, _, _, post = self.run_main(
            [{"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}, urllib.error.URLError("down")])
        self.assertEqual(code, gc.ERROR)
        self.assertIn("refresh grant failed: URLError", text)
        self.assertEqual(self.posts(post), ["/bus/out"])

    def test_card_post_fails(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b'{"error":"bad token"}'))
        code, text, calls, _, _ = self.run_main([], post=mock.Mock(side_effect=err))
        self.assertEqual(code, gc.ERROR)
        self.assertIn("posting the card failed: HTTP 401 bad token", text)
        self.assertEqual(calls, [])

    def test_token_post_fails(self):
        err = urllib.error.HTTPError("u", 503, "Unavailable", {}, io.BytesIO(b'{"error":"down"}'))
        post = mock.Mock(side_effect=[{"id": "m1"}, err])
        code, text, _, _, _ = self.run_main(
            [{"refresh_token": "1//refresh", "scope": google_oauth.SCOPE}, {"access_token": "acc-tok"}], post=post)
        self.assertEqual(code, gc.ERROR)
        self.assertIn("posting the token failed: HTTP 503 down", text)


if __name__ == "__main__":
    unittest.main()
