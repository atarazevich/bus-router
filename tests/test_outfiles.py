"""from-router files: names, content, the writer, the OAuth token cache and the /bus/google paths. Google is
faked with httpx.MockTransport."""

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import HTTP

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from app import bus, db, oauth, outfiles, telegram
from app.main import create_app
from app.models import FileRef, Message
from tests.conftest import BRIDGE

BEARER = {"Authorization": f"Bearer {BRIDGE}"}
SECRET = "client-SECRET-value"
REFRESH = "refresh-SECRET-token"
CLIENT = json.dumps({"installed": {"client_id": "cid.apps.googleusercontent.com", "client_secret": SECRET,
                                   "token_uri": "https://oauth2.googleapis.com/token",
                                   "redirect_uris": ["http://localhost"]}})


class Meta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    parents: list[str]
    mimeType: str
    appProperties: dict[str, str] = {}
    properties: dict[str, str] = {}  # public: a Telegram answer's to-router file


class FakeGoogle:
    """The token endpoint, files.list (the lookup by message id) and files.create. `grant` is the token endpoint's
    error, if any; `fail` holds the next upload results (an HTTP status or an exception) before successes; `lost`
    holds exceptions raised after the next creates succeeded (a reply lost on the way)."""

    def __init__(self) -> None:
        self.tokens = 0
        self.refreshed: list[str] = []  # the refresh token of each token call
        self.grant: str | None = None
        self.fail: list[int | Exception] = []
        self.uploads: list[tuple[Meta, str, str]] = []  # (metadata, content, authorization)
        self.lookups: list[str] = []  # the message id of each lookup
        self.lost: list[Exception] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url == oauth.TOKEN_URI:
            form = dict(httpx.QueryParams(request.content.decode()))
            self.refreshed.append(form.pop("refresh_token"))
            assert form == {"grant_type": "refresh_token",
                            "client_id": "cid.apps.googleusercontent.com", "client_secret": SECRET}
            if self.grant:
                return httpx.Response(400, json={"error": self.grant, "error_description": "Token has been expired"})
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"tok-{self.tokens}", "expires_in": 3599,
                                             "scope": "https://www.googleapis.com/auth/drive.file"})
        if request.method == "GET":
            return self.lookup(request)
        assert str(request.url).startswith("https://www.googleapis.com/upload/drive/v3/files?")
        assert dict(request.url.params) == {"uploadType": "multipart", "fields": "id,name"}
        if self.fail:
            result = self.fail.pop(0)
            if isinstance(result, Exception):
                raise result
            return httpx.Response(result, json={"error": {"code": result}})
        head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        meta, body = BytesParser(policy=HTTP).parsebytes(head + request.content).iter_parts()
        metadata = Meta.model_validate_json(meta.get_content())
        data = body.get_payload(decode=True)
        assert isinstance(data, bytes)
        self.uploads.append((metadata, data.decode(), request.headers["authorization"]))
        if self.lost:
            raise self.lost.pop(0)
        return httpx.Response(200, json={"id": f"file-{len(self.uploads)}", "name": metadata.name})

    def lookup(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("https://www.googleapis.com/drive/v3/files?")
        params = dict(request.url.params)
        match = re.fullmatch(r"'(\w+)' in parents and (appProperties|properties) has "
                             r"\{ key='router_message_id' and value='(\w+)' \} and trashed = false", params.pop("q"))
        assert match and params == {"fields": "files(id,name)", "pageSize": "1"}
        folder, field, message_id = match.groups()
        self.lookups.append(message_id)
        if self.fail:
            result = self.fail.pop(0)
            if isinstance(result, Exception):
                raise result
            return httpx.Response(result, json={"error": {"code": result}})
        found = [{"id": f"file-{n}", "name": m.name} for n, (m, _, _) in enumerate(self.uploads, 1)
                 if m.parents == [folder] and getattr(m, field) == {"router_message_id": message_id}]
        return httpx.Response(200, json={"files": found[:1]})


@pytest.fixture
def google() -> FakeGoogle:
    """The fake, with a refresh token stored as the Mac posts it and the writer's first start (the cut-off)."""
    oauth.store(REFRESH, 7 * 86400)
    outfiles.backfill_from()
    return FakeGoogle()


def run[T](fake: FakeGoogle, step: Callable[[httpx.AsyncClient], Awaitable[T]]) -> T:
    """Run one step with an httpx client on the fake."""
    async def go() -> T:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)) as http:
            return await step(http)
    return asyncio.run(go())


def writer() -> outfiles.Writer:
    return outfiles.Writer(oauth.Google(CLIENT), outfiles.backfill_from())


def put_in(source: str | None, text: str = "Deploy the router today, please, and tell me when it is done.") -> str:
    """An `in` message as the watcher stores it."""
    message_id = db.new_id()
    with db.connect() as conn:
        conn.execute("INSERT INTO messages (id, direction, project, text, drive_links, created_at, source_file)"
                     " VALUES (?, 'in', 'atlas', ?, '[]', ?, ?)", (
                         message_id, text, db.now(), json.dumps({"id": "src", "name": source}) if source else None))
    return message_id


def post_out(**body: object) -> str:
    with TestClient(create_app(background=False)) as c:
        r = c.post("/bus/out", headers=BEARER, json={"title": "Done", "description": "It works."} | body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def stored(message_id: str) -> Message:
    with db.connect() as conn:
        return db.to_message(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


def msg(**fields: object) -> Message:
    base: dict[str, object] = {"id": "m", "direction": "out", "project": "atlas", "text": None, "title": "T", "description": None,
            "context": None, "drive_links": [], "created_at": "2026-11-06T09:15:42Z", "delivered_at": None,
            "read_at": None, "in_reply_to": None, "source_file": None, "drive_file": None, "kind": "info",
            "re": None, "url": None, "button": None, "drive_pending": True,
            "via": None}
    return Message.model_validate(base | fields, strict=False)


# Names and content.

def test_name_forms() -> None:
    src = "2026-11-06_0915_atlas.md"
    assert outfiles.name(msg(), None) == "2026-11-06_0415_atlas.md"
    assert outfiles.name(msg(), src) == "2026-11-06_0415_atlas_re-2026-11-06_0915_atlas.md"
    assert outfiles.name(msg(kind="action"), None) == "2026-11-06_0415_atlas_action.md"
    assert outfiles.name(msg(kind="action"), src) == "2026-11-06_0415_atlas_action_re-2026-11-06_0915_atlas.md"


def test_name_strips_any_extension_and_names_the_router() -> None:
    for source, stem in (("a.txt", "a"), ("a.md", "a"), ("a", "a"), ("v1.2_notes.docx", "v1.2_notes")):
        assert outfiles.name(msg(), source) == f"2026-11-06_0415_atlas_re-{stem}.md"
    assert outfiles.name(msg(project=None, kind="router"), None) == "2026-11-06_0415_router.md"
    assert outfiles.name(msg(kind="not_delivered"), "x.md") == "2026-11-06_0415_atlas_re-x.md"  # keeps its project


def test_name_in_the_owners_time() -> None:
    assert outfiles.name(msg(created_at="2026-07-01T23:30:00Z"), None) == "2026-07-01_1930_atlas.md"  # EDT, -4
    assert outfiles.name(msg(created_at="2026-12-31T23:59:59Z"), None) == "2026-12-31_1859_atlas.md"  # EST, -5


def test_content_lines() -> None:
    names = ["router", "atlas"]
    action = msg(kind="action", re="Open the folder?", title="Check it", context="Line 1\nLine 2\n\nLine 4",
                 drive_links=["https://a", "https://b"], url="https://drive.google.com/x", button="Open")
    assert outfiles.content(action, None, names).decode() == (
        f"From: {telegram.PALETTE[1]} atlas\nKind: action (⚡ Action needed)\nIn reply to: Open the folder?\n"
        "Title: Check it\nContext: Line 1\n  Line 2\n  \n  Line 4\nLinks: https://a, https://b\nURL: https://drive.google.com/x\n")
    info = msg(description="It works <ok>.", in_reply_to="i")
    answered = "Deploy the router today, please, and tell me when it is done; then also check the hook and the bridge."
    assert outfiles.content(info, answered, names).decode() == (
        f"From: {telegram.PALETTE[1]} atlas\nKind: info (ℹ️ For your information)\nIn reply to: {telegram.gist(answered)}\n"
        "Title: T\nDescription: It works <ok>.\n")  # plain text: nothing escaped
    note = msg(project="atlas", kind="not_delivered", description="no live orchestrator")
    assert outfiles.content(note, None, names).decode() == (
        "From: 🧭 router\nKind: not_delivered (📭 Not delivered)\nTitle: T\nDescription: no live orchestrator\n")


# The writer.

def test_reply_is_written_and_recorded(google: FakeGoogle) -> None:
    w = writer()
    in_id = put_in("2026-11-06_0915_atlas.txt")
    out_id = post_out(in_reply_to=in_id, context="ctx", drive_links=["https://l"])
    assert stored(out_id).drive_pending
    assert run(google, w.tick) == 1
    [(meta, text, auth)] = google.uploads
    m = stored(out_id)
    assert meta == Meta(name=outfiles.name(m, "2026-11-06_0915_atlas.txt"), parents=[outfiles.FOLDER_ID],
                        mimeType="text/markdown", appProperties={"router_message_id": out_id})
    assert meta.name.endswith("_atlas_re-2026-11-06_0915_atlas.md")
    assert text.startswith("From: ") and "\nIn reply to: Deploy the router today" in text
    assert text.endswith("Title: Done\nDescription: It works.\nContext: ctx\nLinks: https://l\n")
    assert auth == "Bearer tok-1"
    assert (m.drive_file and m.drive_file.model_dump(), m.drive_pending) == (
        {"id": "file-1", "name": meta.name}, False)
    assert run(google, w.tick) == 0 and len(google.uploads) == 1  # written once


def test_own_drive_file_and_no_source_file(google: FakeGoogle) -> None:
    w = writer()
    post_out(drive_file={"id": "own", "name": "mine.md"})
    loose = post_out(in_reply_to=put_in(None))
    assert run(google, w.tick) == 1
    [(meta, _, _)] = google.uploads
    assert "_re-" not in meta.name and stored(loose).drive_file is not None


def test_passing_failures_retry_oldest_first(google: FakeGoogle) -> None:
    w = writer()
    first, second = post_out(title="one"), post_out(title="two")
    for failure in (503, 429, httpx.ConnectError("down")):
        google.fail = [failure]
        with pytest.raises(httpx.HTTPError):
            run(google, w.tick)
        assert google.uploads == []  # the tick stops: nothing after the failed one
    assert run(google, w.tick) == 2
    assert [u[1].split("Title: ")[1].split("\n")[0] for u in google.uploads] == ["one", "two"]
    assert stored(first).drive_file and stored(second).drive_file


def test_refused_token_is_dropped_and_refreshed(google: FakeGoogle) -> None:
    w = writer()
    post_out()
    google.fail = [401]
    with pytest.raises(httpx.HTTPStatusError):
        run(google, w.tick)
    assert run(google, w.tick) == 1
    assert google.tokens == 2 and google.uploads[0][2] == "Bearer tok-2"


def test_refusal_counts_and_gives_up_after_three(google: FakeGoogle, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    w = writer()
    bad = post_out(title="bad")
    google.fail = [400]
    assert run(google, w.tick) == 0  # refused, but the tick goes on
    good = post_out(title="good")
    google.fail = [400]
    assert run(google, w.tick) == 1  # bad refused again, good written
    google.fail = [400]
    assert run(google, w.tick) == 0
    assert run(google, w.tick) == 0 and google.lookups.count(bad) == 3  # bad is not tried a fourth time
    assert stored(bad).drive_pending and not stored(good).drive_pending
    assert caplog.text.count('"outfiles.refused"') == 3 and '"given_up": true' in caplog.text


def test_access_wide_refusals_stop_the_tick_uncounted(google: FakeGoogle) -> None:
    w = writer()
    first = post_out(title="one")
    post_out(title="two")
    for status in (403, 404, 401, 403):
        google.fail = [status]
        with pytest.raises(httpx.HTTPStatusError):
            run(google, w.tick)
    assert google.lookups == [first] * 4 and google.uploads == []  # the tick stopped at the first message
    with db.connect() as conn:
        assert conn.execute("SELECT SUM(drive_refusals) FROM messages").fetchone()[0] == 0
    assert run(google, w.tick) == 2


def test_access_wide_outage_is_logged_once(google: FakeGoogle, monkeypatch: pytest.MonkeyPatch,
                                           caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    post_out()
    google.fail = [403, 403, 403]
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(google.handle), **kw))
    monkeypatch.setattr(outfiles, "INTERVAL", 0.01)

    async def scenario() -> None:
        task = asyncio.create_task(writer().run())
        await asyncio.sleep(0.3)
        task.cancel()

    asyncio.run(scenario())
    assert caplog.text.count('"outfiles.error"') == 1 and caplog.text.count('"outfiles.recovered"') == 1
    assert len(google.uploads) == 1


def test_lost_reply_or_crash_never_makes_a_second_file(google: FakeGoogle, monkeypatch: pytest.MonkeyPatch) -> None:
    lost = post_out(title="lost")
    google.lost = [httpx.ReadTimeout("no reply")]  # created on Drive, but the reply never came
    with pytest.raises(httpx.ReadTimeout):
        run(google, writer().tick)
    assert stored(lost).drive_pending
    assert run(google, writer().tick) == 1  # a restart: found by its message id, recorded
    assert len(google.uploads) == 1 and stored(lost).drive_file == FileRef(id="file-1", name=google.uploads[0][0].name)
    assert google.uploads[0][0].appProperties == {"router_message_id": lost}
    crashed = post_out(title="crashed")

    real, crashes = outfiles._record, [sqlite3.OperationalError("disk I/O error")]

    def crash_once(p: outfiles.Pending, ref: FileRef) -> None:
        if crashes:
            raise crashes.pop()
        real(p, ref)

    monkeypatch.setattr(outfiles, "_record", crash_once)
    with pytest.raises(sqlite3.OperationalError):
        run(google, writer().tick)
    assert run(google, writer().tick) == 1 and len(google.uploads) == 2  # found, not created again
    assert not stored(crashed).drive_pending


def test_refused_grant_idles_until_a_new_token(google: FakeGoogle, client: TestClient,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)  # the grant's client is configured: only the refusal makes it due
    w = writer()
    out_id = post_out(project="atlas")
    google.grant = "invalid_grant"
    assert run(google, w.tick) == 0
    stored_grant = oauth.grant()
    assert stored_grant is not None and stored_grant.invalid
    assert client.get("/bus/google/consent", headers=BEARER).json()["reason"] == "invalid"
    calls = len(google.refreshed)
    assert run(google, w.tick) == 0 and len(google.refreshed) == calls  # idle: Google is not asked again
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE kind = 'router'").fetchone()[0] == 0  # no note
    google.grant = None
    r = client.post("/bus/google/token", headers=BEARER, json={"refresh_token": "new-refresh", "expires_in": 604799})
    assert r.status_code == 204 and r.content == b""
    assert run(google, w.tick) == 1 and google.refreshed[-1] == "new-refresh"
    assert not stored(out_id).drive_pending
    assert client.get("/bus/google/consent", headers=BEARER).json()["due"] is False


def test_idle_without_a_token(google: FakeGoogle) -> None:
    db.set_state(oauth.GRANT_KEY, "")
    post_out()
    assert run(google, writer().tick) == 0 and google.refreshed == [] and google.uploads == []


def test_a_refusal_of_an_older_token_keeps_a_newer_one_valid() -> None:
    oauth.store("old", None)
    oauth.store("new", None)
    oauth.mark_invalid("old")
    stored_grant = oauth.grant()
    assert stored_grant is not None and (stored_grant.refresh_token, stored_grant.invalid) == ("new", False)
    oauth.mark_invalid("new")
    stored_grant = oauth.grant()
    assert stored_grant is not None and stored_grant.invalid


def test_backfill_cut_off(google: FakeGoogle, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "clock", lambda: datetime(2026, 11, 1, tzinfo=UTC))
    with db.connect() as conn:  # before the writer's first start
        conn.execute("DELETE FROM drive_state WHERE key = ?", (outfiles.SINCE_KEY,))
    old = post_out(title="old")
    assert db.get_state(outfiles.SINCE_KEY) is None  # the writer is off in this app: nothing stored
    assert outfiles.backfill_from() == "2026-11-01T00:00:00.000Z"  # the writer's first start
    monkeypatch.setattr(db, "clock", lambda: datetime(2026, 11, 6, tzinfo=UTC))
    assert outfiles.backfill_from() == "2026-11-01T00:00:00.000Z"  # kept across restarts
    with db.connect() as conn:  # a message from before this code ran
        conn.execute("UPDATE messages SET created_at = '2026-10-31T23:59:59.000Z' WHERE id = ?", (old,))
    new = post_out(title="new")
    assert run(google, writer().tick) == 1
    assert stored(old).drive_pending and not stored(new).drive_pending
    monkeypatch.setenv(outfiles.BACKFILL_VAR, "2026-10-31T00:00:00")  # naive: UTC
    assert outfiles.backfill_from() == "2026-10-31T00:00:00.000Z"
    assert run(google, writer().tick) == 1 and not stored(old).drive_pending
    monkeypatch.setenv(outfiles.BACKFILL_VAR, "yesterday")
    assert outfiles.backfill_from() == "2026-11-01T00:00:00.000Z"


def test_lifespan_off_without_the_client(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.delenv(oauth.CLIENT_VAR, raising=False)
    assert outfiles.writer() is None
    assert "from-router writer off" in caplog.text and db.get_state(outfiles.SINCE_KEY) is None
    monkeypatch.setenv(oauth.CLIENT_VAR, json.dumps({"web": {"client_secret": SECRET}}))
    assert outfiles.writer() is None
    assert "not a client JSON" in caplog.text and SECRET not in caplog.text
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)
    assert isinstance(outfiles.writer(), outfiles.Writer)  # no token yet: it starts and idles
    assert db.get_state(outfiles.SINCE_KEY) is not None  # a started writer stores the cut-off


def test_stored_out_message_wakes_the_writer() -> None:
    async def go() -> bool:
        outfiles._wake = asyncio.Event()
        await bus.note("t", "d")
        return outfiles._wake.is_set()

    try:
        assert asyncio.run(go())
    finally:
        outfiles._wake = None


# The token cache.

def test_token_is_cached_until_shortly_before_expiry(google: FakeGoogle) -> None:
    now = [1000.0]
    g = oauth.Google(CLIENT, clock=lambda: now[0])

    def token(refresh: str = REFRESH) -> Callable[[httpx.AsyncClient], Awaitable[str]]:
        return lambda http: g.token(http, refresh)

    assert run(google, token()) == "tok-1"
    now[0] += 3599 - oauth.MARGIN - 1
    assert run(google, token()) == "tok-1" and google.tokens == 1
    now[0] += 1
    assert run(google, token()) == "tok-2"
    g.forget()
    assert run(google, token()) == "tok-3"
    assert run(google, token("other")) == "tok-4"  # a new refresh token: not the cached access token
    assert google.refreshed == [REFRESH] * 3 + ["other"]


def test_token_errors_name_no_secret(google: FakeGoogle) -> None:
    g = oauth.Google(CLIENT)

    async def token(http: httpx.AsyncClient) -> str:
        return await g.token(http, REFRESH)

    google.grant = "invalid_grant"
    with pytest.raises(oauth.ExpiredGrant) as expired:
        run(google, token)
    google.grant = "invalid_client"
    with pytest.raises(oauth.OAuthError) as other:
        run(google, token)
    assert not isinstance(other.value, oauth.ExpiredGrant)
    assert str(other.value) == "token refresh: HTTP 400 invalid_client"
    for e in (expired.value, other.value):
        assert SECRET not in str(e) and REFRESH not in str(e)
    with pytest.raises(oauth.OAuthError) as bad:
        oauth.Google(json.dumps({"installed": {"client_id": "x"}, "secret": SECRET}))
    assert SECRET not in str(bad.value)


def test_a_grant_is_refreshed_with_the_client_that_issued_it(google: FakeGoogle, monkeypatch: pytest.MonkeyPatch,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    seen: list[str] = []
    device = json.dumps({"installed": {"client_id": "dev.apps.googleusercontent.com", "client_secret": "device-SECRET"}})

    def handle(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        seen.append(f"{form['client_id']} {form['client_secret']}")
        return httpx.Response(200, json={"access_token": f"tok-{len(seen)}", "expires_in": 3599})

    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)
    monkeypatch.setenv(oauth.DEVICE_VAR, device)
    google.handle = handle  # type: ignore[method-assign]
    assert oauth.grant() == oauth.Grant(refresh_token=REFRESH, expires_at=oauth.grant().expires_at, client="desktop")
    assert run(google, oauth.client().access) == "tok-1"
    oauth.store("device-refresh", 7 * 86400, "device")
    assert oauth.grant().client == "device"
    assert run(google, oauth.client().access) == "tok-2"
    db.set_state(oauth.GRANT_KEY, json.dumps({"refresh_token": "old", "expires_at": None}))  # stored without a client
    assert oauth.grant().client == "desktop"
    assert run(google, oauth.client().access) == "tok-3"
    assert seen == [f"cid.apps.googleusercontent.com {SECRET}", "dev.apps.googleusercontent.com device-SECRET",
                    f"cid.apps.googleusercontent.com {SECRET}"]
    monkeypatch.delenv(oauth.CLIENT_VAR)  # only the device client: a desktop grant cannot be refreshed
    oauth.store("desk", None)
    with pytest.raises(oauth.OAuthError) as missing:
        run(google, oauth.client().access)
    assert str(missing.value) == ("token refresh: the grant is from the desktop client and "
                                  "ROUTER_GOOGLE_OAUTH_CLIENT is not set")
    with pytest.raises(oauth.OAuthError) as bad:
        oauth.Google(None, device=json.dumps({"installed": {"client_id": "x"}, "secret": "device-SECRET"}))
    assert "device-SECRET" not in str(bad.value)



def test_consent_is_due_when_the_grants_client_is_not_configured(client: TestClient,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)
    oauth.store(REFRESH, 7 * 86400, "device")
    assert client.get("/bus/google/consent", headers=BEARER).json()["reason"] == "invalid"  # no device client
    monkeypatch.setenv(oauth.DEVICE_VAR, CLIENT)
    assert client.get("/bus/google/consent", headers=BEARER).json()["due"] is False
    oauth.store(REFRESH, 7 * 86400)  # desktop, and no desktop client
    monkeypatch.delenv(oauth.CLIENT_VAR)
    consent = client.get("/bus/google/consent", headers=BEARER).json()
    assert (consent["due"], consent["reason"]) == (True, "invalid")


# /bus/google.

def test_google_paths_need_the_bridge_token(client: TestClient) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}):
        assert client.get("/bus/google/consent", headers=headers).status_code == 401
        assert client.post("/bus/google/token", headers=headers, json={"refresh_token": "r"}).status_code == 401
    assert oauth.grant() is None


def test_token_is_stored_and_never_logged(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                          caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)
    monkeypatch.setattr(db, "clock", lambda: datetime(2026, 11, 6, 12, tzinfo=UTC))
    r = client.post("/bus/google/token", headers=BEARER, json={"refresh_token": REFRESH, "expires_in": 604799})
    assert r.status_code == 204
    assert oauth.grant() == oauth.Grant(refresh_token=REFRESH,
                                        expires_at=datetime(2026, 11, 13, 11, 59, 59, tzinfo=UTC))
    assert client.get("/bus/google/consent", headers=BEARER).json() == {
        "due": False, "reason": None, "expires_at": "2026-11-13T11:59:59Z"}
    assert client.post("/bus/google/token", headers=BEARER, json={"refresh_token": "other-SECRET"}).status_code == 204
    assert oauth.grant() == oauth.Grant(refresh_token="other-SECRET",  # unknown expiry: a Testing token's 7 days
                                        expires_at=datetime(2026, 11, 13, 12, tzinfo=UTC))
    assert client.get("/bus/google/consent", headers=BEARER).json() == {
        "due": False, "reason": None, "expires_at": "2026-11-13T12:00:00Z"}
    for bad in ({"refresh_token": ""}, {"refresh_token": "x" * 2049}, {"refresh_token": "r", "expires_in": -1},
                {"refresh_token": "r", "expires_in": "60"}, {"refresh_token": "r", "extra": 1}, {}):
        r = client.post("/bus/google/token", headers=BEARER, json=bad)
        assert r.status_code == 422, bad
    assert client.post("/bus/google/token", headers=BEARER, json={"refresh_token": "x" * 2048}).status_code == 204
    assert oauth.grant().client == "desktop"  # without `client`: desktop
    assert client.post("/bus/google/token", headers=BEARER,
                       json={"refresh_token": "dev-SECRET", "client": "device"}).status_code == 204
    assert oauth.grant().client == "device" and oauth.grant().refresh_token == "dev-SECRET"
    assert client.post("/bus/google/token", headers=BEARER,
                       json={"refresh_token": "r", "client": "web"}).status_code == 422
    assert "SECRET" not in caplog.text


def test_consent_due_at_each_boundary(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)
    monkeypatch.setattr(db, "clock", lambda: now)
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)

    def consent() -> dict[str, object]:
        return client.get("/bus/google/consent", headers=BEARER).json()

    assert consent() == {"due": True, "reason": "missing", "expires_at": None}
    oauth.store(REFRESH, 24 * 3600)  # exactly 24 h left: not yet
    assert consent() == {"due": False, "reason": None, "expires_at": "2026-11-07T12:00:00Z"}
    oauth.store(REFRESH, 24 * 3600 - 1)  # a second less: due
    assert consent() == {"due": True, "reason": "expires_soon", "expires_at": "2026-11-07T11:59:59Z"}
    oauth.store(REFRESH, 0)  # expired
    assert consent()["reason"] == "expires_soon"
    oauth.store(REFRESH, 7 * 86400)
    oauth.mark_invalid(REFRESH)
    assert consent() == {"due": True, "reason": "invalid", "expires_at": "2026-11-13T12:00:00Z"}
    client.post("/bus/google/token", headers=BEARER, json={"refresh_token": "fresh", "expires_in": 7 * 86400})
    assert consent()["due"] is False  # a new token clears the flag


def test_new_token_wakes_the_writer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    woken: list[bool] = []
    monkeypatch.setattr(outfiles, "notify", lambda: woken.append(True))
    client.post("/bus/google/token", headers=BEARER, json={"refresh_token": "r"})
    assert woken == [True]


# Telegram answers' history files in to-router.

def put_answer(text: str, project: str = "atlas", in_reply_to: str | None = None) -> str:
    """An `in` message as the Telegram poller stores it."""
    with db.connect() as conn:
        answer = telegram.insert_in(conn, text, project, in_reply_to, None)
    assert answer is not None
    return answer


def test_answer_name_and_content() -> None:
    answer = msg(direction="in", kind=None, text="Yes,\nship it", via="telegram", answer_to="Deploy\n now?")
    assert outfiles.answer_name(answer) == "2026-11-06_0415_atlas_telegram.md"
    assert outfiles.answer_name(msg(created_at="2026-07-01T23:30:00Z")) == "2026-07-01_1930_atlas_telegram.md"
    assert outfiles.answer_content(answer) == b"Via: Telegram\nIn reply to: Deploy now?\n\nYes,\nship it"
    assert outfiles.answer_content(msg(text="Hi", answer_to=None)) == b"Via: Telegram\n\nHi"


def test_telegram_answer_gets_a_to_router_file(google: FakeGoogle) -> None:
    card = post_out(title="Deploy now?", kind="confirm")
    answer = put_answer("Yes", in_reply_to=card)
    plain = put_answer("Hi", project="router")
    assert run(google, writer().tick) == 3
    (out_meta, _, _), (meta, text, _), (plain_meta, plain_text, _) = google.uploads
    assert out_meta.parents == [outfiles.FOLDER_ID] and out_meta.properties == {}
    assert meta == Meta(name=outfiles.answer_name(stored(answer)), parents=[outfiles.TO_ROUTER],
                        mimeType="text/markdown", properties={"router_message_id": answer})
    assert meta.name.endswith("_atlas_telegram.md") and text == "Via: Telegram\nIn reply to: Deploy now?\n\nYes"
    assert plain_meta.name.endswith("_router_telegram.md") and plain_text == "Via: Telegram\n\nHi"
    assert stored(answer).source_file == FileRef(id="file-2", name=meta.name)
    assert stored(answer).drive_file is None and not stored(answer).drive_pending
    assert run(google, writer().tick) == 0 and len(google.uploads) == 3  # written once


def test_answer_file_is_never_made_twice(google: FakeGoogle) -> None:
    answer = put_answer("No")
    google.lost = [httpx.ReadTimeout("no reply")]
    with pytest.raises(httpx.ReadTimeout):
        run(google, writer().tick)
    assert stored(answer).source_file is None
    assert run(google, writer().tick) == 1  # found by its public property, recorded
    assert len(google.uploads) == 1 and stored(answer).source_file == FileRef(id="file-1",
                                                                             name=google.uploads[0][0].name)


def test_answer_waits_for_a_token_and_drive_messages_get_no_file(google: FakeGoogle) -> None:
    put_in("2026-11-06_0915_atlas.txt")  # from Drive: it has its file
    with db.connect() as conn:
        conn.execute("DELETE FROM drive_state WHERE key = ?", (oauth.GRANT_KEY,))
    answer = put_answer("Later")
    assert run(google, writer().tick) == 0 and google.uploads == []
    oauth.store(REFRESH, 7 * 86400)
    assert run(google, writer().tick) == 1 and stored(answer).source_file is not None
