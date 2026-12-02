"""Google consent core: the installed-app loopback flow with PKCE, and the device flow for a machine
without a browser; scope `drive.file` only.

Used by the bridge's weekly renewal (bridge.py) and by scripts/google_consent.py (first consent, by hand).
`consent()` opens a listener on 127.0.0.1, hands the consent URL to a callback (a Telegram card, or print),
waits for Google's redirect until a deadline, exchanges the code and returns Google's answer. `device_consent()`
asks Google for a user code, hands it to a callback and polls the token endpoint until the owner presses Allow.
Never logs or raises with the client secret, the code or a token. Stdlib only; runs on the macOS system python3 (3.9).
"""
from __future__ import annotations

import base64
import hashlib
import html
import http.server
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_URI = "https://oauth2.googleapis.com/device/code"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
SLOW_DOWN_SECONDS = 5


class ConsentError(Exception):
    """A failed consent; the message is safe to log (no secret, code or token). `reason`: Google's `error`, if any."""

    def __init__(self, message: str, reason: Optional[str] = None) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class Client:
    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str
    line: str  # the whole client JSON on one line, as ROUTER_GOOGLE_OAUTH_CLIENT holds it


@dataclass
class DeviceCode:
    """What the owner needs: the code to enter, the page to enter it on, and its lifetime in seconds."""
    user_code: str
    verification_url: str
    expires_in: int


@dataclass
class Redirect:
    code: Optional[str] = None
    error: Optional[str] = None


@dataclass
class Verdict:
    lines: List[str]
    ok: bool


def parse_client(text: str) -> Client:
    """A Desktop or "TVs and Limited Input devices" OAuth client from its JSON (the file from the Cloud console, or
    the env var); both come under the key `installed`."""
    data = json.loads(text)
    c = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(c, dict):
        raise ValueError("not a Desktop (installed) OAuth client")
    return Client(c["client_id"], c["client_secret"], c["auth_uri"], c["token_uri"],
                  json.dumps(data, separators=(",", ":")))


def pkce() -> Tuple[str, str]:
    """(verifier, S256 challenge), RFC 7636."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client: Client, redirect_uri: str, state: str, challenge: str) -> str:
    return client.auth_uri + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def read_redirect(query: str, state: str) -> Optional[Redirect]:
    """Google's answer in a redirect's query; None for a request that is not one (a favicon)."""
    q = urllib.parse.parse_qs(query)
    code, error = q.get("code", [None])[0], q.get("error", [None])[0]
    if code is None and error is None:
        return None
    if not secrets.compare_digest(q.get("state", [""])[0], state):
        return Redirect(error="state mismatch")
    return Redirect(error=error) if error else Redirect(code=code)


class Server(http.server.HTTPServer):
    state = ""
    result: Optional[Redirect] = None


class Handler(http.server.BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        r = read_redirect(urllib.parse.urlsplit(self.path).query, self.server.state)
        if r is None:
            self.answer(404, "Not found.")
            return
        if self.server.result is None:
            self.server.result = r
        self.answer(200, "Done, you can close this tab." if r.code else f"Google access failed: {r.error}.")

    def answer(self, status: int, text: str) -> None:
        body = f"<!doctype html><meta charset=utf-8><title>Router</title><p>{html.escape(text)}</p>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # the request line holds the code
        pass


def wait(server: Server, seconds: float) -> Optional[Redirect]:
    deadline = time.monotonic() + seconds
    while server.result is None:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        server.timeout = left
        server.handle_request()
    return server.result


def token_call(client: Client, fields: Dict[str, str]) -> Dict[str, object]:
    """POST to the token endpoint, with the client's id and secret."""
    return form_call(client.token_uri, {"client_id": client.client_id, "client_secret": client.client_secret,
                                        **fields})


def form_call(url: str, fields: Dict[str, str]) -> Dict[str, object]:
    """POST a form to Google. An HTTP error raises ConsentError with Google's `error` only, never the body."""
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read()).get("error")
        except (ValueError, AttributeError):
            reason = None
        reason = reason if isinstance(reason, str) else None
        raise ConsentError(f"HTTP {e.code} {reason or ''}".strip(), reason) from None
    except (OSError, ValueError) as e:
        raise ConsentError(type(e).__name__) from None


def consent(client: Client, send_url: Callable[[str], None], seconds: float) -> Dict[str, object]:
    """The whole flow: listen, send_url(consent URL), wait up to `seconds`, exchange the code.
    Returns Google's answer, which holds a refresh_token. Raises ConsentError; send_url's own errors pass through."""
    with Server(("127.0.0.1", 0), Handler) as server:
        redirect_uri = f"http://localhost:{server.server_address[1]}"
        server.state = secrets.token_urlsafe(32)
        verifier, challenge = pkce()
        send_url(auth_url(client, redirect_uri, server.state, challenge))
        r = wait(server, seconds)
    if r is None:
        raise ConsentError("no answer from Google in time")
    if r.error:
        raise ConsentError("consent denied by the owner" if r.error == "access_denied" else f"consent failed: {r.error}")
    try:
        tokens = token_call(client, {"grant_type": "authorization_code", "code": str(r.code),
                                     "code_verifier": verifier, "redirect_uri": redirect_uri})
    except ConsentError as e:
        raise ConsentError(f"code exchange failed: {e}") from None
    return with_refresh_token(tokens)


def with_refresh_token(tokens: Dict[str, object]) -> Dict[str, object]:
    refresh_token = tokens.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ConsentError("no refresh_token in Google's answer")
    return tokens


def device_consent(client: Client, send_code: Callable[[DeviceCode], None], seconds: float,
                   sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic) -> Dict[str, object]:
    """The device flow: get a user code, send_code(it), poll the token endpoint every `interval` seconds until
    the owner allows, denies, or the code or `seconds` runs out. Returns Google's answer, as consent() does. Raises
    ConsentError; send_code's own errors pass through."""
    try:
        answer = form_call(DEVICE_URI, {"client_id": client.client_id, "scope": SCOPE})
    except ConsentError as e:
        raise ConsentError(f"device code request failed: {e}") from None
    try:
        device_code, interval = str(answer["device_code"]), int(str(answer.get("interval") or 5))
        code = DeviceCode(str(answer["user_code"]), str(answer.get("verification_url") or answer["verification_uri"]),
                          int(str(answer["expires_in"])))
    except (KeyError, TypeError, ValueError):
        raise ConsentError("unexpected device code answer") from None
    send_code(code)
    deadline = clock() + min(seconds, code.expires_in)
    while True:
        sleep(interval)
        if clock() >= deadline:
            raise ConsentError("no answer from Google in time")
        try:
            tokens = token_call(client, {"device_code": device_code, "grant_type": DEVICE_GRANT})
        except ConsentError as e:
            if e.reason == "slow_down":
                interval += SLOW_DOWN_SECONDS
            elif e.reason not in ("authorization_pending", None):  # None: no answer or no `error`; try again
                raise ConsentError(f"device flow failed: {e}") from None
            continue
        return with_refresh_token(tokens)


def expires_in(tokens: Dict[str, object]) -> Optional[int]:
    """The refresh token's lifetime in seconds (Testing: 7 days), or None (in production)."""
    v = tokens.get("refresh_token_expires_in")
    return int(v) if isinstance(v, (int, str)) and str(v).isdigit() else None


def check(tokens: Dict[str, object]) -> Verdict:
    """The grant's scope, and how long the token lives."""
    lines, ok = [], True
    scopes = set(str(tokens.get("scope", "")).split())
    if scopes == {SCOPE}:
        lines.append("scope: drive.file only")
    elif SCOPE in scopes:
        lines.append("WARNING: scope is broader than drive.file: " + " ".join(sorted(scopes)))
    else:
        lines.append("scope: drive.file NOT granted: " + (" ".join(sorted(scopes)) or "none"))
        ok = False
    seconds = expires_in(tokens)
    if seconds is not None:
        lines.append(f"consent screen in testing: the token expires in {round(seconds / 86400)} days; "
                     "the bridge renews it weekly")
    else:
        lines.append("consent screen: in production (no refresh_token_expires_in)")
    return Verdict(lines, ok)
