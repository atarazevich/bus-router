import asyncio
import codecs
import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

from app import bus, db, outfiles, watcher
from app.drive import GOOGLE_DOC, ChangesPage, DriveFile, FilesPage, Versioned
from app.watcher import TOKEN_KEY, Watcher
from tests.conftest import BRIDGE, registered

TO_ROUTER = watcher.FOLDER_ID
ROOT_FOLDER = "root_folder"  # router-inbox (made up, as in conftest)


class FakeDrive:
    """Files with their bytes, and a changes feed: each `add` is one change, numbered from 100. Also Drive versions
    (file id -> version) and recorded overwrites (`update`), for the registry and the last-message writer."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[DriveFile, bytes]] = {}
        self.log: list[DriveFile] = []  # change n is log[n - 100]
        self.calls: list[str] = []
        self.fail_changes: Exception | None = None
        self.fail_read: dict[str, list[Exception]] = {}  # file id -> errors its next reads raise
        self.versions: dict[str, str] = {}
        self.fail_version: Exception | None = None
        self.fail_update: list[Exception] = []
        self.writes: list[tuple[str, str, float]] = []  # (file id, content, monotonic time)

    def add(self, file_id: str, name: str, body: bytes, mime: str = "text/markdown",
            parents: tuple[str, ...] = (TO_ROUTER,), properties: dict[str, str] | None = None) -> DriveFile:
        f = DriveFile(id=file_id, name=name, mime_type=mime, parents=parents, properties=properties or {})
        self.files[file_id] = (f, body)
        self.log.append(f)
        return f

    def token(self) -> str:
        return str(100 + len(self.log))

    def start_page_token(self) -> str:
        self.calls.append("start")
        return self.token()

    def list_folder(self, folder_id: str) -> list[DriveFile]:
        self.calls.append("list")
        return [f for f, _ in self.files.values() if folder_id in f.parents and not f.trashed]

    def changes(self, page_token: str) -> tuple[list[DriveFile], str]:
        self.calls.append(f"changes {page_token}")
        if self.fail_changes:
            raise self.fail_changes
        return self.log[int(page_token) - 100:], self.token()

    def _read(self, file_id: str) -> bytes:
        if self.fail_read.get(file_id):
            raise self.fail_read[file_id].pop(0)
        return self.files[file_id][1]

    def download(self, file_id: str) -> bytes:
        self.calls.append(f"download {file_id}")
        assert not self.files[file_id][0].mime_type.startswith("application/vnd.google-apps.")
        return self._read(file_id)

    def newest(self, folder_id: str, name: str) -> Versioned | None:
        """The last added (so newest) non-trashed file of that name in the folder."""
        self.calls.append(f"newest {name}")
        if self.fail_version:
            raise self.fail_version
        ids = [f.id for f in self.log if f.id in self.files]
        match = [i for i in ids if (f := self.files[i][0]).name == name and folder_id in f.parents and not f.trashed]
        return Versioned(id=match[-1], version=self.versions[match[-1]]) if match else None

    def update(self, file_id: str, data: bytes, mime_type: str) -> Versioned:
        assert mime_type == "text/markdown; charset=UTF-8"
        self.calls.append(f"update {file_id}")
        if self.fail_update:
            raise self.fail_update.pop(0)
        self.writes.append((file_id, data.decode(), time.monotonic()))
        return Versioned(id=file_id, version=str(len(self.writes)))

    def export_text(self, file_id: str) -> bytes:
        self.calls.append(f"export {file_id}")
        assert self.files[file_id][0].mime_type == GOOGLE_DOC
        return self._read(file_id)


def http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


def ins() -> list[tuple[str | None, str, dict[str, str]]]:
    with db.connect() as conn:
        rows = conn.execute("SELECT project, text, source_file FROM messages WHERE direction = 'in' ORDER BY rowid")
        return [(r["project"], r["text"], json.loads(r["source_file"])) for r in rows]


def test_project_from_name() -> None:
    cases = {
        "2026-11-06_0915_comet.md": "comet",
        "2026-11-06_0915_Atlas.txt": "atlas",
        "2026-11-06_0915_falcon": "falcon",  # a Google Doc has no extension
        "2026-11-06_0915_unknown.md": None,
        "2026-11-06_0915_UNKNOWN": None,
        "notes.md": None,
        "2026-11-06_915_atlas.md": None,
        "2026-11-06_0915_.md": None,
        "2026-11-06_0915_lo re.md": None,
        "2026-11-06_0915_" + "x" * 65 + ".md": None,
    }
    assert {name: watcher.project_of(name) for name in cases} == cases


def test_first_run_lists_existing_files_after_getting_the_start_token() -> None:
    drive = FakeDrive()
    drive.add("early-file", "2026-11-06_0255_router.md", b"made before the watcher")
    Watcher().tick(drive)
    assert drive.calls[:2] == ["start", "list"]
    assert ins() == [("router", "made before the watcher",
                      {"id": "early-file", "name": "2026-11-06_0255_router.md"})]
    assert db.get_state(TOKEN_KEY) == "101"


def test_file_created_between_start_token_and_listing_is_stored_once() -> None:
    drive = FakeDrive()
    real_list = drive.list_folder

    def list_after_new_file(folder_id: str) -> list[DriveFile]:
        drive.add("mid", "2026-11-06_1000_atlas.md", b"in between")  # after the start token, before the listing
        return real_list(folder_id)

    drive.list_folder = list_after_new_file  # type: ignore[method-assign]
    Watcher().tick(drive)
    assert [m[1] for m in ins()] == ["in between"]  # listed, and also in the feed: deduped


def test_changes_feed_ingests_text_and_google_doc() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    assert ins() == []
    body = "  Raw *markdown*\r\nkept & <unchanged>  \n"
    drive.add("md", "2026-11-06_0915_Atlas.md", body.encode())
    drive.add("doc", "2026-11-06_0916_unknown", codecs.BOM_UTF8 + "Doc text\r\nzweite Zeile ✓".encode(), GOOGLE_DOC)
    drive.add("bom", "2026-11-06_0917_beacon.txt", codecs.BOM_UTF8 + b"plain file keeps its BOM")
    drive.calls.clear()
    w.tick(drive)
    assert drive.calls == ["changes 100", "download md", "export doc", "download bom"]  # no listing again
    assert ins() == [
        ("atlas", body, {"id": "md", "name": "2026-11-06_0915_Atlas.md"}),
        (None, "Doc text\r\nzweite Zeile ✓", {"id": "doc", "name": "2026-11-06_0916_unknown"}),
        ("beacon", "﻿plain file keeps its BOM", {"id": "bom", "name": "2026-11-06_0917_beacon.txt"}),
    ]
    assert db.get_state(TOKEN_KEY) == "103"


def test_other_folders_and_types_are_ignored() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("root", "2026-11-06_0915_atlas.md", b"on the root", parents=(ROOT_FOLDER,))
    drive.add("other", "2026-11-06_0915_atlas.md", b"elsewhere", parents=("someFolder",))
    drive.add("sheet", "2026-11-06_0915_atlas", b"", "application/vnd.google-apps.spreadsheet")
    drive.add("empty", "2026-11-06_0915_atlas.md", b"  \n")
    w.tick(drive)
    Watcher().tick(drive)  # a restart lists the folder: still nothing
    assert ins() == []
    assert not any(c.endswith(("root", "other")) for c in drive.calls)
    assert db.get_state(TOKEN_KEY) == "104"


def test_router_written_files_are_skipped() -> None:
    """A Telegram answer's history file carries router_message_id: it is a message already, not a new one."""
    drive = FakeDrive()
    drive.add("tg", "2026-11-06_2105_atlas_telegram.md", b"Via: Telegram\n\nYes",
              properties={"router_message_id": "01ANSWER"})
    drive.add("voice", "2026-11-06_2106_atlas.md", b"by voice", properties={"other": "x"})
    w = Watcher()
    w.tick(drive)
    drive.add("tg2", "2026-11-06_2107_router_telegram.md", b"Via: Telegram\n\nHi",
              properties={"router_message_id": "01PLAIN"})
    w.tick(drive)
    assert ins() == [("atlas", "by voice", {"id": "voice", "name": "2026-11-06_2106_atlas.md"})]
    assert not any(c.endswith(("tg", "tg2")) for c in drive.calls)
    with db.connect() as conn:
        assert [r[0] for r in conn.execute("SELECT via FROM messages")] == ["drive"]


def test_empty_file_is_stored_once_written() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("f", "2026-11-06_0915_atlas.md", b"")
    w.tick(drive)
    assert ins() == []
    drive.add("f", "2026-11-06_0915_atlas.md", b"now with text")  # the edit is a new change
    w.tick(drive)
    assert [m[1] for m in ins()] == ["now with text"]


def test_not_utf8_is_stored_as_a_note() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("bin", "2026-11-06_0915_atlas.md", b"\xff\xfe latin-1 \xe9")
    w.tick(drive)
    [(project, text, source)] = ins()
    assert project == "atlas" and source["id"] == "bin"
    assert "not UTF-8" in text and "2026-11-06_0915_atlas.md" in text


def test_dedupe_across_restart_and_edits() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("a", "2026-11-06_0915_atlas.md", b"first")
    w.tick(drive)
    assert db.get_state(TOKEN_KEY) == "101"
    drive.add("a", "2026-11-06_0915_atlas.md", b"edited later")  # an edit: in the feed again
    drive.add("b", "2026-11-06_0916_beacon.md", b"second")
    restarted = Watcher()
    drive.calls.clear()
    restarted.tick(drive)
    assert drive.calls == ["changes 101", "download b"]  # stored token reused, no listing; `a` never read again
    restarted.tick(drive)
    assert [m[1] for m in ins()] == ["first", "second"]
    with db.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO messages (id, direction, drive_links, created_at, source_file)"
                     " VALUES ('x', 'in', '[]', 'now', ?)", (json.dumps({"id": "a", "name": "other"}),))


def test_token_waits_until_the_files_are_stored() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("a", "2026-11-06_0915_atlas.md", b"flaky")
    drive.add("b", "2026-11-06_0916_atlas.md", b"fine")
    drive.fail_read["a"] = [http_error(503)]
    w.tick(drive)
    assert [m[1] for m in ins()] == ["fine"] and db.get_state(TOKEN_KEY) == "100"
    w.tick(drive)
    assert [m[1] for m in ins()] == ["fine", "flaky"] and db.get_state(TOKEN_KEY) == "102"


def test_permanently_unreadable_file_becomes_a_note_so_the_feed_moves_on() -> None:
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("bad", "2026-11-06_0915_atlas.md", b"never readable")
    drive.fail_read["bad"] = [http_error(403), http_error(503), http_error(404), http_error(403)]
    for _ in range(watcher.READ_ATTEMPTS + 1):  # the 503 does not count
        w.tick(drive)
    [(_, text, _)] = ins()
    assert "cannot be read" in text and "403" in text and db.get_state(TOKEN_KEY) == "101"


def test_transient_errors_are_retried_without_end(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("f", "2026-11-06_0915_atlas.md", b"made it")
    drive.fail_read["f"] = [http_error(429), http_error(500), OSError("network"), http_error(503)] * 5
    for _ in range(20):
        w.tick(drive)
        assert ins() == [] and db.get_state(TOKEN_KEY) == "100"
    w.tick(drive)
    assert [m[1] for m in ins()] == ["made it"] and db.get_state(TOKEN_KEY) == "101"
    assert caplog.text.count('"watcher.read_retrying"') == 1 and caplog.text.count('"watcher.read_recovered"') == 1
    assert '"watcher.read_failed"' not in caplog.text


def test_feed_error_falls_back_to_listing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    drive = FakeDrive()
    w = Watcher()
    w.tick(drive)
    drive.add("a", "2026-11-06_0915_atlas.md", b"while the feed is down")
    drive.fail_changes = RuntimeError("410 Gone")
    sleeps = 0

    async def runs() -> None:
        monkeypatch.setattr(watcher.drive, "client", lambda: drive)

        async def sleep(_: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                drive.fail_changes = None
            if sleeps == 3:
                raise asyncio.CancelledError

        monkeypatch.setattr(watcher.asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await watcher.run()

    drive.calls.clear()
    asyncio.run(runs())
    # tick 1: the feed fails, the token is dropped; tick 2: start token, listing (stores `a`), the feed fails again;
    # tick 3: start token, listing, and the feed works.
    assert drive.calls[:4] == ["changes 100", "start", "list", "download a"]
    assert [m[1] for m in ins()] == ["while the feed is down"]
    assert db.get_state(TOKEN_KEY) == "101"
    assert caplog.text.count('"watcher.error"') == 1 and caplog.text.count('"watcher.recovered"') == 1


def test_long_drive_name_still_reads_back(client: TestClient) -> None:
    drive = FakeDrive()
    name = "2026-11-06_0915_atlas " + "x" * 600 + ".md"
    drive.add("long", name, b"long name")
    Watcher().tick(drive)
    r = client.get("/bus/in", headers={"Authorization": f"Bearer {BRIDGE}"})
    assert r.status_code == 200
    [m] = r.json()["messages"]
    assert m["source_file"] == {"id": "long", "name": name} and m["project"] is None


def test_insert_wakes_the_long_poll() -> None:
    woken: list[bool] = []

    async def run() -> None:
        bus.startup()
        arrived = bus._arrived
        assert arrived is not None
        drive = FakeDrive()
        drive.add("a", "2026-11-06_0915_atlas.md", b"wake")
        await asyncio.to_thread(Watcher().tick, drive)
        await asyncio.wait_for(arrived.wait(), 2)
        woken.append(True)

    asyncio.run(run())
    assert woken == [True]


def test_old_messages_table_gains_the_new_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE messages (id TEXT PRIMARY KEY, direction TEXT NOT NULL, project TEXT, text TEXT, title TEXT,
            description TEXT, context TEXT, drive_links TEXT NOT NULL, created_at TEXT NOT NULL, delivered_at TEXT,
            read_at TEXT, in_reply_to TEXT REFERENCES messages(id), tg_state TEXT, tg_message_id INTEGER,
            tg_attempts INTEGER NOT NULL DEFAULT 0, tg_next_at TEXT);
        INSERT INTO messages (id, direction, text, drive_links, created_at)
            VALUES ('old', 'in', 'kept', '[]', '2026-11-01T00:00:00.000Z');
        INSERT INTO messages (id, direction, title, drive_links, created_at)
            VALUES ('reply', 'out', 'Done', '[]', '2026-11-01T00:00:01.000Z');
    """)
    old.commit()
    old.close()
    monkeypatch.setenv("ROUTER_DB", str(path))
    db.init()
    db.init()  # twice: the guard holds
    with db.connect() as conn:
        m = db.to_message(conn.execute("SELECT * FROM messages WHERE id = 'old'").fetchone())
    assert (m.text, m.source_file, m.drive_file, m.via) == ("kept", None, None, "drive")  # every old in came from Drive
    with db.connect() as conn:
        out = db.to_message(conn.execute("SELECT * FROM messages WHERE id = 'reply'").fetchone())
        conn.execute("UPDATE messages SET via = 'telegram' WHERE id = 'old'")
    assert out.via is None
    db.init()  # a later start leaves via alone
    with db.connect() as conn:
        assert conn.execute("SELECT via FROM messages WHERE id = 'old'").fetchone()[0] == "telegram"


def test_drive_responses_parse() -> None:
    page = ChangesPage.model_validate_json(json.dumps({"newStartPageToken": "7", "changes": [
        {"fileId": "x", "removed": False, "file": {"id": "x", "name": "n.md", "mimeType": "text/plain",
                                                     "parents": [TO_ROUTER], "trashed": False, "kind": "drive#file",
                                                     "properties": {"router_message_id": "01A"}}},
        {"fileId": "gone", "removed": True}]}))
    assert [c.file for c in page.changes] == [
        DriveFile(id="x", name="n.md", mime_type="text/plain", parents=(TO_ROUTER,),
                  properties={"router_message_id": "01A"}), None]
    assert FilesPage.model_validate_json('{"files": []}').nextPageToken is None


NAMES = ("router", "comet", "beacon-app", "atlas", "ember")
VALID = "Valid names: router, comet, beacon-app, atlas, ember. Send the message again under one of them."


def notes() -> list[tuple[str, str, str | None, str, str]]:
    with db.connect() as conn:
        return [(r["title"], r["description"], r["project"], r["in_reply_to"], r["kind"]) for r in conn.execute(
            "SELECT * FROM messages WHERE direction = 'out' ORDER BY rowid")]


def in_ids() -> list[str]:
    with db.connect() as conn:
        return [r[0] for r in conn.execute("SELECT id FROM messages WHERE direction = 'in' ORDER BY rowid")]


def test_a_bad_name_is_noted_at_once_and_stays_queued(client: TestClient) -> None:
    registered(*NAMES)
    drive = FakeDrive()
    drive.add("a", "2026-11-07_0632_comet_run.md", b"run it")
    drive.add("b", "2026-11-07_0633_unknown.md", b"who")
    drive.add("c", "notes.md", b"what")
    drive.add("d", "2026-11-07_0634_comet.md", b"fine")
    w = Watcher()
    w.tick(drive)
    a, b, c, _ = in_ids()
    assert notes() == [
        ("Not delivered: comet_run", f'Unknown project name "comet_run". {VALID}', "comet_run",
         a, "not_delivered"),
        ("Not delivered: no project", 'The file name "2026-11-07_0633_unknown.md" has no project. Name the file'
         f" YYYY-MM-DD_HHMM_<project>.md. {VALID}", None, b, "not_delivered"),
        ("Not delivered: no project", 'The file name "notes.md" has no project. Name the file'
         f" YYYY-MM-DD_HHMM_<project>.md. {VALID}", None, c, "not_delivered")]
    watcher.store(drive.files["a"][0], "again")  # a file stored already: no second message, no second note
    w.ingest(drive, drive.list_folder(TO_ROUTER))
    r = client.post("/bus/in/undelivered", headers={"Authorization": f"Bearer {BRIDGE}"}, json={"id": a, "reason": "r"})
    assert r.json() == {"noted": False}
    assert len(notes()) == 3
    queued = client.get("/bus/in", headers={"Authorization": f"Bearer {BRIDGE}"}).json()["messages"]
    assert len(queued) == 4  # not acked
    names = [p.name for p in outfiles._pending("")]
    assert sum(n.endswith("_re-2026-11-07_0632_comet_run.md") for n in names) == 1, names


def test_no_note_before_the_registry_is_read() -> None:
    drive = FakeDrive()
    drive.add("a", "2026-11-07_0632_comet_run.md", b"run it")
    drive.add("b", "notes.md", b"what")
    Watcher().tick(drive)
    assert len(in_ids()) == 2 and notes() == []


def test_the_note_wakes_the_senders(monkeypatch: pytest.MonkeyPatch) -> None:
    registered(*NAMES)
    woken: list[str] = []
    monkeypatch.setattr(bus, "notify_out", lambda: woken.append("out"))

    async def run() -> None:
        bus.startup()
        drive = FakeDrive()
        drive.add("a", "2026-11-07_0632_atlas.md", b"known")
        drive.add("b", "2026-11-07_0633_nope.md", b"unknown")
        await asyncio.to_thread(Watcher().tick, drive)
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert woken == ["out"] and [n[0] for n in notes()] == ["Not delivered: nope"]
