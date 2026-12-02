"""The Drive transport in: each new file in `router-inbox/to-router` becomes one `in` message.

Every POLL_SECONDS the watcher reads the Drive changes feed from the stored page token and keeps the files whose
parents include the folder. When no token is stored (the first run, or after an error dropped it) it also lists the
whole folder, getting a start token first, so nothing created before or meanwhile is missed. Files are deduped by
Drive id (a unique index), so an overlap or a later edit never stores a file twice. The page token is saved only
after the files it covers are stored. Nothing is ever written to Drive. A file the Router wrote itself (a Telegram
answer's history file, app.outfiles) carries the public property outfiles.APP_KEY and is skipped.
"""

import asyncio
import codecs
import re

from app import bus, db, drive, log, outfiles, registry
from app.drive import GOOGLE_DOC, GOOGLE_NATIVE, DriveFile, GoogleDrive
from app.models import PROJECT_MAX

FOLDER_ID = outfiles.TO_ROUTER  # router-inbox/to-router
POLL_SECONDS = 10
TOKEN_KEY = "changes_page_token"
READ_ATTEMPTS = 3  # a file that cannot be read this often is stored as a note, so the feed moves on
# YYYY-MM-DD_HHMM_<project>[.<ext>]; a Google Doc has no extension.
NAME = re.compile(r"\d{4}-\d{2}-\d{2}_\d{4}_([A-Za-z0-9_-]+?)(?:\.[A-Za-z0-9]+)?")


def project_of(name: str) -> str | None:
    """The project in the file name, lowercased; None for `unknown` or a name not in the agreed form."""
    m = NAME.fullmatch(name)
    project = m.group(1).lower() if m else None
    return None if project in (None, "unknown") or len(project) > PROJECT_MAX else project


def body_of(source: GoogleDrive, f: DriveFile) -> str | None:
    """The file's text, unchanged. None when there is nothing to store yet: empty, or not a text file or Doc.

    A Google Doc is exported as text/plain; only the UTF-8 BOM Drive puts in front of the export is removed.
    Bytes that are not UTF-8 are not shown altered: the message text says so instead."""
    if f.mime_type == GOOGLE_DOC:
        raw = source.export_text(f.id).removeprefix(codecs.BOM_UTF8)
    elif f.mime_type.startswith(GOOGLE_NATIVE):
        log.event("watcher.skipped", file_id=f.id, reason=f"unsupported type {f.mime_type}")
        return None
    else:
        raw = source.download(f.id)
    if not raw.strip():
        log.event("watcher.skipped", file_id=f.id, reason="empty")  # a later edit brings it back in the feed
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        log.event("watcher.not_utf8", file_id=f.id, bytes=len(raw))
        return f"[router: the file {f.name} is not UTF-8 text, so it is not shown here; open it in Drive]"


def store(f: DriveFile, text: str) -> None:
    """One `in` message for the file, unless its id is stored already. Wakes the /bus/in long-polls.

    A new message with no project, or one not in the registry, is noted as not delivered at once (it stays queued).
    Before the registry has been read nothing is noted here; the bridge notes it after 5 min."""
    message_id, project = db.new_id(), project_of(f.name)
    names = [p.name for p in registry.current().projects]
    noted = None
    with db.connect() as conn:
        created = conn.execute(
            "INSERT OR IGNORE INTO messages (id, direction, project, text, drive_links, created_at, source_file, via)"
            " VALUES (?, 'in', ?, ?, '[]', ?, ?, 'drive')",
            (message_id, project, text, db.now(), db.dumps({"id": f.id, "name": f.name}))).rowcount
        if created and names and project not in names:
            noted = bus.note_undelivered(conn, message_id, bus.bad_name(f.name, project, names))
    if created:
        log.event("watcher.stored", id=message_id, file_id=f.id, chars=len(text), project=project)
        bus.notify_in()
    if noted:
        log.event("watcher.undelivered", id=message_id, project=project, out=noted.id)
        bus.soon(bus.notify_out)


def _known() -> set[str]:
    with db.connect() as conn:
        return {r[0] for r in conn.execute("SELECT json_extract(source_file, '$.id') FROM messages"
                                           " WHERE source_file IS NOT NULL")}


class Watcher:
    def __init__(self) -> None:
        self.failures: dict[str, int] = {}  # file id -> permanent read errors so far
        self.retrying: set[str] = set()  # file ids in a transient read error (logged once on entry and exit)

    def ingest(self, source: GoogleDrive, files: list[DriveFile]) -> bool:
        """Store the folder's new files. False if one could not be read yet (it is retried; the token waits)."""
        known, ok = _known(), True
        for f in files:
            if f.id in known or f.trashed or FOLDER_ID not in f.parents or outfiles.APP_KEY in f.properties:
                continue
            try:
                text = body_of(source, f)
            except Exception as e:
                if not drive.permanent(e):
                    if f.id not in self.retrying:
                        self.retrying.add(f.id)
                        log.event("watcher.read_retrying", file_id=f.id, error=log.error_text(e))
                    ok = False
                    continue
                n = self.failures[f.id] = self.failures.get(f.id, 0) + 1
                log.event("watcher.read_failed", file_id=f.id, attempts=n, error=log.error_text(e))
                if n < READ_ATTEMPTS:
                    ok = False
                    continue
                text = f"[router: the file {f.name} cannot be read ({log.error_text(e)}); open it in Drive]"
            if f.id in self.retrying:
                self.retrying.discard(f.id)
                log.event("watcher.read_recovered", file_id=f.id)
            self.failures.pop(f.id, None)
            if text is not None:
                store(f, text)
                known.add(f.id)
        return ok

    def tick(self, source: GoogleDrive) -> None:
        token = db.get_state(TOKEN_KEY)
        if token is None:
            start = source.start_page_token()  # before the listing: later files come in the feed
            if not self.ingest(source, source.list_folder(FOLDER_ID)):
                return
            db.set_state(TOKEN_KEY, start)
            token = start
        files, next_token = source.changes(token)
        if self.ingest(source, files):
            db.set_state(TOKEN_KEY, next_token)


def reset() -> None:
    """After an error: drop the token (it may be invalid), so the next tick lists the folder. Lossless, since the
    listing covers every file in the folder and the dedupe drops the ones stored."""
    with db.connect() as conn:
        conn.execute("DELETE FROM drive_state WHERE key = ?", (TOKEN_KEY,))


async def run() -> None:
    watcher = Watcher()

    async def step() -> None:
        await asyncio.to_thread(watcher.tick, drive.client())

    async def on_error() -> None:
        try:
            await asyncio.to_thread(reset)
        except Exception as e:
            log.event("watcher.reset_failed", error=log.error_text(e))

    await drive.poll("watcher", POLL_SECONDS, step, on_error)
