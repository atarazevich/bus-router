"""google_oauth.py without network: cd bridge && /usr/bin/python3 -m unittest test_google_oauth"""
import base64
import hashlib
import io
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import google_oauth as gc  # noqa: E402

CLIENT = {"installed": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "SECRET-xyz",
                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}


def client() -> gc.Client:
    return gc.parse_client(json.dumps(CLIENT))


def response(data):
    r = mock.MagicMock()
    r.read.return_value = json.dumps(data).encode()
    r.__enter__.return_value = r
    return r


class ParseClient(unittest.TestCase):
    def test_installed(self):
        c = client()
        self.assertEqual((c.client_id, c.token_uri), ("cid.apps.googleusercontent.com",
                                                      "https://oauth2.googleapis.com/token"))
        self.assertEqual(json.loads(c.line), CLIENT)
        self.assertNotIn("\n", c.line)

    def test_web_client_refused(self):
        with self.assertRaises(ValueError):
            gc.parse_client(json.dumps({"web": CLIENT["installed"]}))


class Url(unittest.TestCase):
    def test_params(self):
        verifier, challenge = gc.pkce()
        url = gc.auth_url(client(), "http://localhost:5555", "st", challenge)
        base, query = url.split("?", 1)
        self.assertEqual(base, "https://accounts.google.com/o/oauth2/auth")
        q = dict(urllib.parse.parse_qsl(query))
        self.assertEqual(q, {
            "response_type": "code", "client_id": "cid.apps.googleusercontent.com",
            "redirect_uri": "http://localhost:5555", "scope": "https://www.googleapis.com/auth/drive.file",
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "false", "state": "st",
            "code_challenge": challenge, "code_challenge_method": "S256"})
        self.assertNotIn("SECRET", url)

    def test_pkce_s256(self):
        verifier, challenge = gc.pkce()
        self.assertTrue(43 <= len(verifier) <= 128)
        self.assertRegex(verifier, r"^[A-Za-z0-9_-]+$")
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, expected)
        self.assertNotEqual(gc.pkce()[0], verifier)


class State(unittest.TestCase):
    def test_code_with_state(self):
        self.assertEqual(gc.read_redirect("code=c1&state=s", "s"), gc.Redirect(code="c1"))

    def test_wrong_or_missing_state(self):
        self.assertEqual(gc.read_redirect("code=c1&state=x", "s"), gc.Redirect(error="state mismatch"))
        self.assertEqual(gc.read_redirect("code=c1", "s"), gc.Redirect(error="state mismatch"))

    def test_error(self):
        self.assertEqual(gc.read_redirect("error=access_denied&state=s", "s"), gc.Redirect(error="access_denied"))

    def test_not_a_redirect(self):
        self.assertIsNone(gc.read_redirect("", "s"))


class Handler(unittest.TestCase):
    def setUp(self):
        self.server = gc.Server(("127.0.0.1", 0), gc.Handler)
        self.server.state = "st"
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)

    def get(self, path):
        t = threading.Thread(target=self.server.handle_request, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as resp:
                status, body = resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read().decode()
        t.join(5)
        return status, body

    def test_code(self):
        err = io.StringIO()
        with redirect_stderr(err):
            status, body = self.get("/?state=st&code=CODE-123&scope=x")
        self.assertEqual(status, 200)
        self.assertIn("Done, you can close this tab.", body)
        self.assertEqual(self.server.result, gc.Redirect(code="CODE-123"))
        self.assertNotIn("CODE-123", err.getvalue())  # no request log

    def test_access_denied(self):
        status, body = self.get("/?error=access_denied&state=st")
        self.assertEqual(status, 200)
        self.assertIn("access_denied", body)
        self.assertEqual(self.server.result, gc.Redirect(error="access_denied"))

    def test_favicon_ignored(self):
        status, _ = self.get("/favicon.ico")
        self.assertEqual(status, 404)
        self.assertIsNone(self.server.result)

    def test_wait_returns_first_answer(self):
        def browser():  # wait() serves these
            for path in ("/favicon.ico", "/?state=st&code=C"):
                try:
                    urllib.request.urlopen(self.base + path, timeout=5).close()
                except urllib.error.HTTPError:
                    pass
        t = threading.Thread(target=browser, daemon=True)
        t.start()
        self.assertEqual(gc.wait(self.server, 10), gc.Redirect(code="C"))
        t.join(5)

    def test_wait_times_out(self):
        self.assertIsNone(gc.wait(self.server, 0.2))


class Check(unittest.TestCase):
    def test_production(self):
        v = gc.check({"refresh_token": "r", "scope": gc.SCOPE})
        self.assertTrue(v.ok)
        self.assertIn("scope: drive.file only", v.lines)
        self.assertIsNone(gc.expires_in({"refresh_token": "r"}))

    def test_testing(self):
        tokens = {"refresh_token": "r", "scope": gc.SCOPE, "refresh_token_expires_in": 604799}
        v = gc.check(tokens)
        self.assertTrue(v.ok)  # Testing is the expected mode: the bridge renews weekly
        self.assertIn("consent screen in testing: the token expires in 7 days; the bridge renews it weekly", v.lines)
        self.assertEqual(gc.expires_in(tokens), 604799)

    def test_broader_scope_warns(self):
        v = gc.check({"refresh_token": "r", "scope": gc.SCOPE + " https://www.googleapis.com/auth/drive"})
        self.assertTrue(v.ok)
        self.assertTrue(v.lines[0].startswith("WARNING: scope is broader"))

    def test_no_drive_file_is_error(self):
        v = gc.check({"refresh_token": "r", "scope": "openid", "refresh_token_expires_in": 604799})
        self.assertFalse(v.ok)


class Consent(unittest.TestCase):
    """consent() with the redirect faked and urlopen mocked."""

    def run_consent(self, answers, redirect=gc.Redirect(code="CODE-1")):
        urls, calls = [], []

        def urlopen(req, timeout=None):
            calls.append(urllib.parse.parse_qs(req.data.decode()))
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return response(a)

        with mock.patch.object(gc.urllib.request, "urlopen", urlopen), mock.patch.object(gc, "wait",
                                                                                         return_value=redirect):
            try:
                return gc.consent(client(), urls.append, 1), urls, calls
            except gc.ConsentError as e:
                for secret in ("SECRET-xyz", "CODE-1"):
                    self.assertNotIn(secret, str(e))
                return e, urls, calls

    def test_ok(self):
        tokens, urls, calls = self.run_consent([{"refresh_token": "1//r", "scope": gc.SCOPE}])
        self.assertEqual(tokens["refresh_token"], "1//r")
        self.assertEqual(len(urls), 1)
        q = dict(urllib.parse.parse_qsl(urls[0].split("?", 1)[1]))
        self.assertEqual(calls[0]["grant_type"], ["authorization_code"])
        self.assertEqual(calls[0]["redirect_uri"], [q["redirect_uri"]])
        verifier = calls[0]["code_verifier"][0]
        self.assertEqual(q["code_challenge"], base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode())

    def test_timeout(self):
        e, urls, calls = self.run_consent([], redirect=None)
        self.assertEqual(str(e), "no answer from Google in time")
        self.assertEqual(calls, [])

    def test_denied(self):
        e, _, _ = self.run_consent([], redirect=gc.Redirect(error="access_denied"))
        self.assertEqual(str(e), "consent denied by the owner")

    def test_exchange_http_error_shows_only_error_field(self):
        err = urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b'{"error":"invalid_grant","x":"SECRET-xyz"}'))
        e, _, _ = self.run_consent([err])
        self.assertEqual(str(e), "code exchange failed: HTTP 400 invalid_grant")

    def test_no_refresh_token(self):
        e, _, _ = self.run_consent([{"access_token": "a"}])
        self.assertEqual(str(e), "no refresh_token in Google's answer")

    def test_listener_is_real_and_closed(self):
        """Unmocked wait: the URL's redirect_uri is served until the answer, then the port is closed."""
        urls = []

        def browser():
            q = dict(urllib.parse.parse_qsl(urls[0].split("?", 1)[1]))
            urllib.request.urlopen(f"{q['redirect_uri']}/?state={q['state']}&code=C", timeout=5).close()

        def send(url):
            urls.append(url)
            threading.Thread(target=browser, daemon=True).start()

        with mock.patch.object(gc, "token_call", return_value={"refresh_token": "1//r"}) as tc:
            self.assertEqual(gc.consent(client(), send, 10)["refresh_token"], "1//r")
        self.assertEqual(tc.call_args[0][1]["code"], "C")
        port = dict(urllib.parse.parse_qsl(urls[0].split("?", 1)[1]))["redirect_uri"].rsplit(":", 1)[1]
        with self.assertRaises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)


DEVICE = {"device_code": "DEVICE-SECRET", "user_code": "ABCD-EFGH", "verification_url": "https://www.google.com/device",
          "expires_in": 1800, "interval": 5}


def http_error(code, error):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(json.dumps({"error": error}).encode()))


class DeviceConsent(unittest.TestCase):
    """device_consent() with urlopen mocked and a fake clock that sleep() advances."""

    def run_flow(self, polls, device=None, seconds=23 * 3600):
        answers = [dict(device or DEVICE)] + list(polls)
        calls, codes, sleeps, now = [], [], [], [0.0]

        def urlopen(req, timeout=None):
            calls.append((req.full_url, dict(urllib.parse.parse_qsl(req.data.decode()))))
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return response(a)

        def sleep(s):
            sleeps.append(s)
            now[0] += s

        with mock.patch.object(gc.urllib.request, "urlopen", urlopen):
            try:
                result = gc.device_consent(client(), codes.append, seconds, sleep=sleep, clock=lambda: now[0])
            except gc.ConsentError as e:
                for secret in ("SECRET-xyz", "DEVICE-SECRET"):
                    self.assertNotIn(secret, str(e))
                result = e
        return result, calls, codes, sleeps

    def test_success(self):
        tokens, calls, codes, sleeps = self.run_flow([{"refresh_token": "1//r", "scope": gc.SCOPE}])
        self.assertEqual(tokens["refresh_token"], "1//r")
        self.assertEqual(codes, [gc.DeviceCode("ABCD-EFGH", "https://www.google.com/device", 1800)])
        self.assertEqual(calls[0], ("https://oauth2.googleapis.com/device/code",
                                    {"client_id": "cid.apps.googleusercontent.com", "scope": gc.SCOPE}))
        self.assertEqual(calls[1], ("https://oauth2.googleapis.com/token", {
            "client_id": "cid.apps.googleusercontent.com", "client_secret": "SECRET-xyz",
            "device_code": "DEVICE-SECRET", "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}))
        self.assertEqual(sleeps, [5])
        self.assertTrue(gc.check(tokens).ok)

    def test_pending_then_success(self):
        tokens, calls, _, sleeps = self.run_flow([http_error(428, "authorization_pending"),
                                                  http_error(428, "authorization_pending"),
                                                  OSError("blip"),  # a passing failure: poll again
                                                  {"refresh_token": "1//r", "scope": gc.SCOPE}])
        self.assertEqual(tokens["refresh_token"], "1//r")
        self.assertEqual((len(calls), sleeps), (5, [5, 5, 5, 5]))

    def test_slow_down_adds_five_seconds(self):
        tokens, _, _, sleeps = self.run_flow([http_error(403, "slow_down"), http_error(428, "authorization_pending"),
                                              http_error(403, "slow_down"), {"refresh_token": "1//r"}])
        self.assertEqual(tokens["refresh_token"], "1//r")
        self.assertEqual(sleeps, [5, 10, 10, 15])

    def test_denied(self):
        e, calls, _, _ = self.run_flow([http_error(428, "authorization_pending"), http_error(403, "access_denied")])
        self.assertEqual((str(e), len(calls)), ("device flow failed: HTTP 403 access_denied", 3))

    def test_expired(self):
        e, _, _, _ = self.run_flow([http_error(400, "expired_token")])
        self.assertEqual(str(e), "device flow failed: HTTP 400 expired_token")

    def test_code_lifetime_bounds_the_wait(self):
        e, calls, _, sleeps = self.run_flow([http_error(428, "authorization_pending")] * 10,
                                            device=dict(DEVICE, expires_in=12))
        self.assertEqual((str(e), len(calls), sleeps), ("no answer from Google in time", 3, [5, 5, 5]))

    def test_other_error_stops(self):
        e, _, _, _ = self.run_flow([http_error(401, "invalid_client")])
        self.assertEqual(str(e), "device flow failed: HTTP 401 invalid_client")

    def test_device_code_request_fails(self):
        with mock.patch.object(gc.urllib.request, "urlopen", side_effect=http_error(400, "invalid_scope")):
            with self.assertRaises(gc.ConsentError) as e:
                gc.device_consent(client(), lambda c: None, 60, sleep=lambda s: None)
        self.assertEqual(str(e.exception), "device code request failed: HTTP 400 invalid_scope")

    def test_no_refresh_token(self):
        e, _, _, _ = self.run_flow([{"access_token": "a"}])
        self.assertEqual(str(e), "no refresh_token in Google's answer")


if __name__ == "__main__":
    unittest.main()
