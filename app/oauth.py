"""Google as the owner: access tokens from the owner's refresh token (scope drive.file), for the OAuth client that issued it:
the Desktop client (ROUTER_GOOGLE_OAUTH_CLIENT; the loopback consent on a Mac) or the "TVs and Limited Input
devices" client (ROUTER_GOOGLE_DEVICE_CLIENT; the device flow). Both are client JSONs under the key `installed`.

The consent screen stays in Testing mode, so a refresh token lives 7 days. The bridge renews it and posts it to
POST /bus/google/token; it is kept in drive_state (GRANT_KEY) with its expiry and its client (none stored: desktop).
GET /bus/google/consent says when a new consent is due.

An access token is cached until MARGIN seconds before it expires, and only for the refresh token it came from. A
refused grant (`invalid_grant`: expired or revoked) raises ExpiredGrant; other failures raise OAuthError. No token,
secret or reply body reaches an error text or the log.
"""

import asyncio
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
from pydantic import AwareDatetime, BaseModel, ValidationError

from app import config, db, drive
from app.models import ConsentReason, GoogleClient

TOKEN_URI = "https://oauth2.googleapis.com/token"
MARGIN = 60.0
CLIENT_VAR = "ROUTER_GOOGLE_OAUTH_CLIENT"
DEVICE_VAR = "ROUTER_GOOGLE_DEVICE_CLIENT"
GRANT_KEY = "google_grant"
DUE_BEFORE = timedelta(hours=24)
TESTING_LIFETIME = timedelta(days=7)


class Installed(BaseModel):
    client_id: str
    client_secret: str
    token_uri: str = TOKEN_URI


class ClientFile(BaseModel):
    installed: Installed


class TokenReply(BaseModel):
    access_token: str
    expires_in: int


class TokenErrorReply(BaseModel):
    error: str = ""


class Grant(BaseModel):
    """The stored refresh token. `invalid`: Google refused it (invalid_grant) since it was stored."""

    refresh_token: str
    expires_at: AwareDatetime | None
    invalid: bool = False
    client: GoogleClient = "desktop"  # the client that issued it; a grant stored without one is desktop


class OAuthError(Exception):
    """`status`: the token endpoint's HTTP status, if it replied with an error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ExpiredGrant(OAuthError):
    """The refresh token is expired or revoked: only a new consent fixes it."""


def client() -> "Google":
    """The OAuth clients from CLIENT_VAR and DEVICE_VAR. Raises OAuthError when neither is set, or one set is not a
    client JSON."""
    desktop, device = config.optional(CLIENT_VAR), config.optional(DEVICE_VAR)
    if desktop is None and device is None:
        raise OAuthError(f"{CLIENT_VAR} and {DEVICE_VAR} are not set")
    return Google(desktop, device=device)


# The stored grant.

def grant() -> Grant | None:
    raw = db.get_state(GRANT_KEY)
    return Grant.model_validate_json(raw) if raw else None


def store(refresh_token: str, expires_in: int | None, issuer: GoogleClient = "desktop") -> Grant:
    """A new refresh token from `issuer`, valid until now + expires_in. Unknown (None) counts as TESTING_LIFETIME,
    the life of a Testing-mode token, so a consent still becomes due a day before."""
    expires_at = db.clock() + (timedelta(seconds=expires_in) if expires_in is not None else TESTING_LIFETIME)
    stored = Grant(refresh_token=refresh_token, expires_at=expires_at, client=issuer)
    db.set_state(GRANT_KEY, stored.model_dump_json())
    return stored


def mark_invalid(refresh_token: str) -> None:
    """Google refused this token. A newer one stored meanwhile stays valid."""
    with db.connect() as conn:
        conn.execute("UPDATE drive_state SET value = json_set(value, '$.invalid', json('true'))"
                     " WHERE key = ? AND json_extract(value, '$.refresh_token') = ?", (GRANT_KEY, refresh_token))


def consent_reason(stored: Grant | None, now: datetime) -> ConsentReason | None:
    """Why a new consent is due, or None. A grant whose client is not in the env cannot be refreshed: invalid."""
    if stored is None:
        return "missing"
    if stored.invalid or not config.optional(DEVICE_VAR if stored.client == "device" else CLIENT_VAR):
        return "invalid"
    if stored.expires_at is not None and stored.expires_at - now < DUE_BEFORE:
        return "expires_soon"
    return None


def _parse(name: str, client_json: str) -> Installed:
    try:
        return ClientFile.model_validate_json(client_json).installed
    except ValidationError:  # its text would quote the secret
        raise OAuthError(f"{name} is not a client JSON (key installed)") from None


class Google:
    """`client_json`: the Desktop client; `device`: the device-flow client. Each is optional; a grant is refreshed
    with the one that issued it."""

    def __init__(self, client_json: str | None, clock: Callable[[], float] = time.monotonic,
                 device: str | None = None) -> None:
        self._clients: dict[GoogleClient, Installed] = {}
        if client_json is not None:
            self._clients["desktop"] = _parse(CLIENT_VAR, client_json)
        if device is not None:
            self._clients["device"] = _parse(DEVICE_VAR, device)
        self._clock = clock
        self._token: str | None = None
        self._for: str | None = None  # the refresh token the cached access token came from
        self._expires = 0.0

    async def token(self, http: httpx.AsyncClient, refresh_token: str, issuer: GoogleClient = "desktop") -> str:
        if self._token and self._for == refresh_token and self._clock() < self._expires - MARGIN:
            return self._token
        if (c := self._clients.get(issuer)) is None:
            raise OAuthError(f"token refresh: the grant is from the {issuer} client and "
                             f"{DEVICE_VAR if issuer == 'device' else CLIENT_VAR} is not set")
        r = await http.post(c.token_uri, data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": c.client_id, "client_secret": c.client_secret})
        if r.status_code != 200:
            try:
                error = TokenErrorReply.model_validate_json(r.content).error[:100]
            except ValidationError:
                error = ""
            if error == "invalid_grant":
                raise ExpiredGrant("token refresh: invalid_grant", r.status_code)
            raise OAuthError(f"token refresh: HTTP {r.status_code} {error}".rstrip(), r.status_code)
        try:
            reply = TokenReply.model_validate_json(r.content)
        except ValidationError:
            raise OAuthError("token refresh: unexpected reply") from None
        self._token, self._for, self._expires = reply.access_token, refresh_token, self._clock() + reply.expires_in
        return self._token

    async def access(self, http: httpx.AsyncClient) -> str | None:
        """An access token from the stored grant; None without a usable one. A refused grant is marked invalid and
        raises ExpiredGrant."""
        stored = await asyncio.to_thread(grant)
        if stored is None or stored.invalid:
            return None
        try:
            return await self.token(http, stored.refresh_token, stored.client)
        except ExpiredGrant:
            await asyncio.to_thread(mark_invalid, stored.refresh_token)
            raise

    def refused(self, e: Exception) -> bool:
        """Whether retrying will not fix `e`: an OAuth error other than the token endpoint's 429 or 5xx (a refused
        grant or client, an unexpected reply), or Drive's 4xx other than 401 and 429. Drive's 401 drops the cached
        token and is passing: the next try gets a new one."""
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 401:
            self.forget()
            return False
        if isinstance(e, OAuthError):
            return e.status is None or (400 <= e.status < 500 and e.status != 429)
        return drive.permanent(e)

    def forget(self) -> None:
        """Drop the cached token (Drive refused it)."""
        self._token = None
