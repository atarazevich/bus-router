"""The project registry, /bus/projects, /bus/last and the last-message writer."""

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime
from typing import Any

import httpx
import pytest
import requests
from fastapi.testclient import TestClient

from app import bus, db, drive, last, oauth, registry
from app.drive import GoogleDrive, Versioned
from app.models import LastPost, Message, OutPost
from tests.conftest import BRIDGE
from tests.test_outfiles import CLIENT, REFRESH, FakeGoogle, Meta
from tests.test_watcher import ROOT_FOLDER, FakeDrive, http_error

NEWEST = "newest projects.yaml"

BEARER = {"Authorization": f"Bearer {BRIDGE}"}
GOOD = b"""projects:
  - name: router
    about: The message bus.
    folder: /Users/ada/Projects/router
  - name: comet
    about: Comet.
    folder: /Users/ada/Projects/comet
"""


def set_yaml(source: FakeDrive, version: str, body: bytes, file_id: str = "yaml-1") -> None:
    """An edit of projects.yaml in place (same id), or, with a new id, a new file next to the old ones."""
    source.add(file_id, "projects.yaml", body, "application/x-yaml", parents=(ROOT_FOLDER,))
    source.versions[file_id] = version


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    source = FakeDrive()
    set_yaml(source, "1", GOOD)
    for name in ("router", "comet"):
        source.add(f"id-{name}", f"{name}.md", b"", parents=(last.FOLDER_ID,))
    monkeypatch.setattr(drive, "client", lambda: source)
    return source


def notes() -> list[tuple[str | None, str | None]]:
    """The Router notes stored so far: out messages of kind router, no project. (title, description)"""
    with db.connect() as conn:
        rows = [db.to_message(r) for r in conn.execute("SELECT * FROM messages ORDER BY rowid")]
    assert all((m.direction, m.kind, m.project) == ("out", "router", None) for m in rows)
    return [(m.title, m.description) for m in rows]


def post(project: str = "router", text: str = "Done.", at: str = "2026-11-06T13:05:00+00:00") -> LastPost:
    return LastPost(project=project, session="router-main", text=text, at=datetime.fromisoformat(at))


# Registry.

def test_registry_parses_and_rejects() -> None:
    assert [p.name for p in registry.parse(GOOD).projects] == ["router", "comet"]
    assert registry.parse(b"projects: []\n").projects == []
    bad = {
        b"projects: [": "not valid YAML",
        b"- a\n": "file: Input should be",
        b"projects: []\nextra: 1\n": "extra: Extra inputs are not permitted",
        b"projects:\n": "projects: Input should be a valid list",
        b"projects:\n  - {name: Router, about: a, folder: /r}\n": "projects.0.name: String should match pattern",
        b"projects:\n  - {name: r, about: '', folder: /r}\n": "projects.0.about: String should have at least 1",
        b"projects:\n  - {about: a, folder: /r}\n": "projects.0.name: Field required",
        b"projects:\n  - {name: r, about: a}\n": "projects.0.folder: Field required",
        b"projects:\n  - {name: r, about: a, folder: Users/x}\n": "projects.0.folder: String should match pattern",
        b"projects:\n  - {name: r, about: a, folder: ''}\n": "projects.0.folder: String should have at least 1",
        b"projects:\n  - {name: r, about: a, folder: 7}\n": "projects.0.folder: Input should be a valid string",
        b"projects:\n  - {name: r, about: a, folder: /r, orchestrator: o}\n": "projects.0.orchestrator: Extra",
        b"projects:\n  - {name: r, about: a, folder: /r, x: 1}\n": "projects.0.x: Extra inputs",
        b"projects:\n  - {name: r, about: 1, folder: /r}\n": "projects.0.about: Input should be a valid string",
        b"projects:\n  - {name: r, about: a, folder: /r}\n  - {name: r, about: b, folder: /s}\n": "duplicate name",
        b"projects:\n  - {name: r, about: a, folder: /r}\n  - {name: s, about: b, folder: /r}\n":
            "duplicate folder",
    }
    for raw, reason in bad.items():
        with pytest.raises(ValueError, match="^.*" + reason.replace("[", r"\[")):
            registry.parse(raw)


def test_good_version_is_stored_and_read_once(fake: FakeDrive) -> None:
    assert registry.current().projects == []
    assert registry.tick(fake) is None
    assert [p.name for p in registry.current().projects] == ["router", "comet"]
    fake.calls.clear()
    assert registry.tick(fake) is None
    assert fake.calls == [NEWEST]  # same file and version: no download
    set_yaml(fake, "2", b"projects: []\n")
    registry.tick(fake)
    assert registry.current().projects == []  # an empty list is valid


def test_bad_version_keeps_the_last_good_and_is_noted_once(fake: FakeDrive) -> None:
    registry.tick(fake)
    set_yaml(fake, "2", b"projects:\n  - {name: Bad Name, about: a, folder: /b}\n")
    note = registry.tick(fake)
    assert note is not None and note.pair == "yaml-1 2"
    assert note.text.startswith("File yaml-1, version 2: projects.0.name")
    assert note.text.endswith(". The Router keeps the last good list.")
    assert [p.name for p in registry.current().projects] == ["router", "comet"]
    fake.calls.clear()
    assert registry.tick(fake) is None  # the same bad version in the same process: no note, no download
    assert fake.calls == [NEWEST]
    fake.versions["yaml-1"] = "3"
    assert registry.tick(fake) is not None  # a new bad version is noted
    set_yaml(fake, "4", GOOD.replace(b"Comet.", b"Comet 2."))
    assert registry.tick(fake) is None
    assert registry.current().projects[1].about == "Comet 2."


def test_still_bad_after_restart_is_validated_again_but_not_noted(
        fake: FakeDrive, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    set_yaml(fake, "2", b"projects:\n  - {name: Bad Name, about: a}\n")
    note = registry.tick(fake)
    assert note is not None
    registry.noted(note.pair)  # the note was stored
    registry._bad_seen = None  # a restart
    fake.calls.clear()
    assert registry.tick(fake) is None  # no second note
    assert fake.calls == [NEWEST, "download yaml-1"]  # but read and validated once more
    assert caplog.text.count('"registry.invalid"') == 2 and '"noted": true' in caplog.text
    assert registry.current().projects == []
    fake.calls.clear()
    assert registry.tick(fake) is None and fake.calls == [NEWEST]  # then not downloaded again


def test_bad_under_old_rules_is_taken_after_restart(fake: FakeDrive) -> None:
    set_yaml(fake, "2", GOOD)
    db.set_state(registry.BAD_KEY, "yaml-1 2")  # noted as invalid by an older schema, before the restart
    assert registry.tick(fake) is None
    assert [p.name for p in registry.current().projects] == ["router", "comet"]
    assert registry.current().projects[0].folder == "/Users/ada/Projects/router"


def test_each_edit_is_a_new_file_and_the_newest_wins(fake: FakeDrive) -> None:
    registry.tick(fake)
    del fake.files["yaml-1"]  # the owner's edit: a new file, the old one trashed
    set_yaml(fake, "1", b"projects: []\n", file_id="yaml-2")  # same version number, other id: read
    registry.tick(fake)
    assert registry.current().projects == []
    set_yaml(fake, "1", b"projects:\n  - {name: Bad, about: a, folder: /b}\n", file_id="yaml-3")
    assert registry.tick(fake) is not None  # bad; yaml-2 stays the last good list
    set_yaml(fake, "1", GOOD, file_id="yaml-4")  # an older-looking pair, but the newest file: read
    assert registry.tick(fake) is None and len(registry.current().projects) == 2
    fake.calls.clear()
    assert registry.tick(fake) is None and fake.calls == [NEWEST]


def test_list_stored_under_an_older_schema_is_read_again(fake: FakeDrive) -> None:
    old = '{"file_id": "yaml-1", "version": "1", "projects": [{"name": "r", "about": "a", "orchestrator": "o"}]}'
    db.set_state(registry.GOOD_KEY, old)  # the same pair as the file, stored before folder was required
    assert registry.current().projects == []  # not an error: no list yet
    assert registry.tick(fake) is None
    assert [p.name for p in registry.current().projects] == ["router", "comet"]


def test_list_stored_before_lookup_by_name_still_reads(fake: FakeDrive) -> None:
    db.set_state(registry.GOOD_KEY, '{"version": "1", "projects": []}')
    assert registry.current().projects == []
    registry.tick(fake)  # no file id stored: the pair differs, so it is read
    assert len(registry.current().projects) == 2


def test_poller_sends_the_note(fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    set_yaml(fake, "1", b"nope: 1\n")

    async def stop(_: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(registry.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(registry.run())
    assert notes() == [("projects.yaml is invalid", ("File yaml-1, version 1: projects: Field required; nope: Extra"
                                                     " inputs are not permitted. The Router keeps the last good list."))]


def test_failed_note_is_retried_on_the_next_poll(fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    set_yaml(fake, "1", b"nope: 1\n")
    real, failed = bus.insert_out, []

    def flaky(conn: sqlite3.Connection, body: OutPost) -> Message:
        if not failed:
            failed.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(conn, body)

    sleeps = 0

    async def sleep(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(registry.asyncio, "sleep", sleep)
    monkeypatch.setattr(bus, "insert_out", flaky)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(registry.run())
    assert failed and len(notes()) == 1  # the first insert failed; the next poll noted it
    assert db.get_state(registry.BAD_KEY) == "yaml-1 1"


def test_trashed_or_missing_file_keeps_the_last_good_list(
        fake: FakeDrive, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    registry.tick(fake)
    sleeps = 0

    async def sleep(_: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            fake.fail_version = http_error(500)
        if sleeps == 4:
            raise asyncio.CancelledError

    del fake.files["yaml-1"]  # trashed: the search finds no projects.yaml
    fake.calls.clear()
    monkeypatch.setattr(registry.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(registry.run())
    assert [p.name for p in registry.current().projects] == ["router", "comet"]
    assert fake.calls == [NEWEST] * 4 and notes() == []
    assert caplog.text.count('"registry.error"') == 1 and "no projects.yaml in router-inbox" in caplog.text


# Routes.

def test_routes_need_the_bridge_token(client: TestClient) -> None:
    body = {"project": "router", "session": "s", "text": "t", "at": "2026-11-06T13:05:00Z"}
    for headers in ({}, {"Authorization": "Bearer nope"}):
        assert client.get("/bus/projects", headers=headers).status_code == 401
        assert client.post("/bus/last", headers=headers, json=body).status_code == 401
    assert client.get("/bus/projects", headers=BEARER).json() == {"projects": []}


def test_last_validates_and_queues(client: TestClient, fake: FakeDrive) -> None:
    body = {"project": "router", "session": "router-main", "text": "Done ✓", "at": "2026-11-06T13:05:00+00:00"}
    r = client.post("/bus/last", headers=BEARER, json=body)
    assert (r.status_code, r.json()) == (422, {"error": "unknown project"})  # no registry read yet
    registry.tick(fake)
    assert client.get("/bus/projects", headers=BEARER).json()["projects"][0] == {
        "name": "router", "about": "The message bus.", "folder": "/Users/ada/Projects/router"}
    r = client.post("/bus/last", headers=BEARER, json=body)
    assert (r.status_code, r.json()) == (202, {})
    assert last.writer.pending["router"].text == "Done ✓"
    older = body | {"text": "older", "at": "2026-11-06T13:04:00+00:00"}
    assert client.post("/bus/last", headers=BEARER, json=older).status_code == 202  # accepted, then ignored
    assert last.writer.pending["router"].text == "Done ✓"
    for bad in ({"project": "atlas"}, {"at": "2026-11-06T13:05:00"}, {"text": ""}, {"session": "s" * 201},
                {"extra": 1}):
        r = client.post("/bus/last", headers=BEARER, json=body | bad)
        assert r.status_code == 422, bad
        assert "Done" not in r.text
    assert fake.writes == []  # background=False: nothing written by the request itself


# Writer.

def test_content_header_in_the_owners_time() -> None:
    assert last.content(post(text="Line 1\n\n**two**\n")).decode() == (
        "# router · router-main · 2026-11-06 08:05\n\nLine 1\n\n**two**\n")
    summer = post(at="2026-07-01T23:30:00-02:00")  # 01:30 UTC next day: EDT (-4), the day before
    assert last.content(summer).decode().startswith("# router · router-main · 2026-07-01 21:30\n\n")


def test_file_looked_up_on_every_write(fake: FakeDrive) -> None:
    w = last.Writer()
    fake.calls.clear()
    assert w.flush({"router": post(text="one")}) == {"router": last.Outcome.WRITTEN}
    del fake.files["id-router"]  # the owner replaced the file
    fake.add("id-new", "router.md", b"", parents=(last.FOLDER_ID,))
    assert w.flush({"router": post(text="two")}) == {"router": last.Outcome.WRITTEN}
    assert fake.calls == ["list", "update id-router", "list", "update id-new"]
    assert fake.writes[-1][:2] == ("id-new", "# router · router-main · 2026-11-06 08:05\n\ntwo")


def test_failures_are_classified(fake: FakeDrive) -> None:
    w = last.Writer()
    fake.fail_update = [http_error(503), http_error(429), requests.ConnectionError("down"), http_error(403),
                        http_error(404)]
    assert [w.flush({"router": post()})["router"] for _ in range(5)] == [last.Outcome.RETRY] * 3 + [
        last.Outcome.DROPPED] * 2
    del fake.files["id-router"]
    assert last.Writer().flush({"router": post()}) == {"router": last.Outcome.MISSING}


def run_writer(posts: list[tuple[float, LastPost]], until: float, google: FakeGoogle | None = None) -> None:
    """Run the writer loop (a fresh process), putting each post at its time (seconds from start), until `until`.
    `google` fakes the creates as the owner."""

    async def scenario() -> None:
        last.startup()
        if google:
            last.writer.transport = httpx.MockTransport(google.handle)
        task = asyncio.create_task(last.writer.run())
        start = time.monotonic()
        for at, p in posts:
            await asyncio.sleep(max(0.0, start + at - time.monotonic()))
            last.writer.put(p)
        await asyncio.sleep(max(0.0, start + until - time.monotonic()))
        task.cancel()

    asyncio.run(scenario())


def test_ten_fast_posts_coalesce_and_the_last_wins(fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(last, "INTERVAL", 0.3)
    run_writer([(i * 0.05, post(text=f"turn {i}")) for i in range(10)], until=1.2)
    times = [t for _, _, t in fake.writes]
    assert len(times) == 3  # at once, then after each 0.3 s rest: the newest then
    assert all(b - a >= 0.3 for a, b in zip(times, times[1:]))
    texts = [w[1].rsplit("\n", 1)[1] for w in fake.writes]
    assert texts[0] == "turn 0" and texts[-1] == "turn 9"


def test_projects_are_written_independently_and_transient_failure_retries(
        fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(last, "INTERVAL", 0.1)
    fake.fail_update = [http_error(500)]
    run_writer([(0, post(text="a")), (0, post(project="comet", text="b"))], until=0.5)
    assert sorted((f, c.rsplit("\n", 1)[1]) for f, c, _ in fake.writes) == [
        ("id-comet", "b"), ("id-router", "a")]


def test_retry_is_replaced_by_a_newer_message(fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(last, "INTERVAL", 0.2)
    fake.fail_update = [http_error(503)]
    run_writer([(0, post(text="old")), (0.05, post(text="new"))], until=0.5)
    assert [w[1].rsplit("\n", 1)[1] for w in fake.writes] == ["new"]


def test_an_older_message_never_replaces_a_newer_one(fake: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(last, "INTERVAL", 0.2)
    run_writer([(0, post(text="new", at="2026-11-06T13:06:00+00:00")),
                (0.05, post(text="old, pending is newer", at="2026-11-06T13:05:59+00:00")),
                (0.3, post(text="old, written is newer", at="2026-11-06T13:05:00+00:00")),
                (0.35, post(text="same second", at="2026-11-06T14:06:00+01:00"))], until=0.8)
    assert [w[1].rsplit("\n", 1)[1] for w in fake.writes] == ["new", "same second"]
    w = last.Writer()
    assert w.put(post(at="2026-11-06T13:06:00+00:00")) and not w.put(post(at="2026-11-06T13:05:00+00:00"))


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    """The owner's grant stored and the OAuth client set, as in production."""
    monkeypatch.setenv(oauth.CLIENT_VAR, CLIENT)
    oauth.store(REFRESH, 7 * 86400)
    return FakeGoogle()


def creates(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    events = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    return [e for e in events if e["event"] == "last.create"]


def test_missing_file_is_created_as_the_owner_then_overwritten(
        fake: FakeDrive, google: FakeGoogle, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(last, "INTERVAL", 0.05)
    del fake.files["id-router"]
    run_writer([(0, post(text="first"))], until=0.2, google=google)
    assert google.uploads == [(Meta(name="router.md", parents=[last.FOLDER_ID], mimeType="text/markdown"),
                               last.content(post(text="first")).decode(), "Bearer tok-1")]
    assert creates(caplog) == [{"event": "last.create", "project": "router", "outcome": "written", "file": "file-1",
                                "error": None}]
    assert fake.writes == [] and notes() == []
    fake.add("file-1", "router.md", b"first", parents=(last.FOLDER_ID,))  # the made file, seen by the service account
    run_writer([(0, post(text="second", at="2026-11-06T13:06:00+00:00"))], until=0.1, google=google)
    assert [w[:2] for w in fake.writes] == [("file-1", last.content(post(text="second", at="2026-11-06T13:06:00+00:00"))
                                             .decode())]
    assert len(google.uploads) == 1


@pytest.mark.parametrize("case", ["no grant", "no client", "invalid", "refused", "client refused", "drive 403"])
def test_create_refused_is_logged_not_noted_and_the_next_message_tries_again(
        case: str, fake: FakeDrive, google: FakeGoogle, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(last, "INTERVAL", 0.05)
    del fake.files["id-router"]
    if case == "no grant":
        db.set_state(oauth.GRANT_KEY, "")
    elif case == "no client":
        monkeypatch.delenv(oauth.CLIENT_VAR)
    elif case == "invalid":
        oauth.mark_invalid(REFRESH)
    elif case == "refused":
        google.grant = "invalid_grant"
    elif case == "client refused":
        google.grant = "invalid_client"  # a 400 token reply other than invalid_grant: refused, not retried
    else:
        google.fail = [403]
    for restart in range(2):  # each run is a fresh process: still no note
        run_writer([(0, post(text=str(restart), at=f"2026-11-06T13:0{restart}:00+00:00"))], until=0.2, google=google)
    # Once per message, not per tick. Drive's 403 is a one-off here, so the next message's create succeeds.
    second = "written" if case == "drive 403" else "dropped"
    assert [e["outcome"] for e in creates(caplog)] == ["dropped", second]
    assert REFRESH not in caplog.text and "tok-" not in creates(caplog)[0]["error"]
    assert notes() == [] and fake.writes == []
    assert len(google.uploads) == (case == "drive 403")
    stored = oauth.grant()
    assert stored is None or stored.invalid == (case in ("invalid", "refused"))  # as outfiles: refused is marked


def test_passing_create_failure_is_retried_on_the_next_tick(
        fake: FakeDrive, google: FakeGoogle, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(last, "INTERVAL", 0.05)
    del fake.files["id-router"]
    google.fail = [503, httpx.ConnectError("down"), 401]
    run_writer([(0, post())], until=0.5, google=google)
    assert [e["outcome"] for e in creates(caplog)] == ["retry", "retry", "retry", "written"]
    assert len(google.uploads) == 1 and notes() == []
    assert google.tokens == 2  # the 401 dropped the cached token: a new one for the next try


# Drive and Telegram calls.

class Session:
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _response(self) -> requests.Response:
        r = requests.Response()
        r.status_code, r._content = 200, json.dumps(self.body).encode()
        return r

    def get(self, url: str, **kw: Any) -> requests.Response:
        self.calls.append(("GET", url, kw))
        return self._response()

    def patch(self, url: str, **kw: Any) -> requests.Response:
        self.calls.append(("PATCH", url, kw))
        return self._response()


def drive_with(body: dict[str, Any]) -> tuple[GoogleDrive, Session]:
    source = GoogleDrive.__new__(GoogleDrive)
    session = Session(body)
    source._session = session  # type: ignore[assignment]
    return source, session


def test_drive_newest_and_update() -> None:
    source, session = drive_with({"files": [{"id": "f1", "version": 42, "modifiedTime": "2026-11-06T13:05:00Z"}]})
    assert source.newest("folder", "projects.yaml") == Versioned(id="f1", version="42")
    assert session.calls[0][2]["params"] == {
        "q": "'folder' in parents and name = 'projects.yaml' and trashed = false", "orderBy": "modifiedTime desc",
        "pageSize": "1", "fields": "files(id, version, modifiedTime, mimeType, capabilities/canEdit)",
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true"}
    assert drive_with({"files": []})[0].newest("folder", "projects.yaml") is None
    session.body = {"id": "f1", "version": 43}
    assert source.update("f1", "ü".encode(), last.MIME) == Versioned(id="f1", version="43")
    method, url, kw = session.calls[1]
    assert (method, url) == ("PATCH", "https://www.googleapis.com/upload/drive/v3/files/f1")
    assert kw["params"] == {"uploadType": "media", "supportsAllDrives": "true", "fields": "id, version"}
    assert kw["data"] == "ü".encode() and kw["headers"] == {"Content-Type": "text/markdown; charset=UTF-8"}
    assert drive.SCOPES == ["https://www.googleapis.com/auth/drive"]

