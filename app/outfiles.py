"""from-router files: every `out` message written to router-inbox/from-router as the owner (docs/api.md "Out:
from-router files").

The service account cannot create files in a personal Drive, so this writer uses the owner's OAuth grant (app.oauth, scope
drive.file; the refresh token is stored by POST /bus/google/token). Every INTERVAL seconds, and when an `out` message
or a new refresh token is stored, it creates a file for each pending message (no drive_file, created on or after the
backfill cut-off), oldest first, then records its drive_file. A message posted with its own drive_file is never
pending. Each file carries the message id (appProperties), and is looked up before it is created, so a timeout
after a create or a crash before recording never makes a second file. A passing failure (429, 5xx, network) or an
access-wide refusal (401, 403, 404: token, rate limit, quota, folder) ends the tick, logged once per outage; the next
tick retries. Another 4xx is counted on the message; after MAX_REFUSALS it stays pending. Without a refresh token, or once Google
refused it (invalid_grant, marked on the stored grant), it idles until a new one is stored; GET /bus/google/consent
tells the Mac a consent is due.

The same writer makes the history file of each Telegram answer (an `in` message via telegram) in to-router, with the
same lookup and retries. That file carries the id as a public property (`properties`), which the Drive watcher reads
and skips, and it becomes the message's source_file.
"""

import asyncio
import os
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel

from app import config, db, drive, last, log, oauth, telegram
from app.models import FileRef, Message

FOLDER_ID = config.setting("ROUTER_DRIVE_FROM_ROUTER")  # router-inbox/from-router
TO_ROUTER = config.setting("ROUTER_DRIVE_TO_ROUTER")  # router-inbox/to-router: Telegram answers' history files
INTERVAL = 10.0
MAX_REFUSALS = 3
MIME = "text/markdown"
APP_KEY = "router_message_id"  # the message a file was made for: appProperties (from-router), properties (to-router)
ACCESS_WIDE = (401, 403, 404)  # token, rate limit or quota, folder not reachable: not the message's fault
SINCE_KEY = "from_router_since"  # the first start: the default backfill cut-off
BACKFILL_VAR = "ROUTER_DRIVE_BACKFILL_FROM"

_wake: asyncio.Event | None = None


class Found(BaseModel):
    files: list[FileRef] = []


class Pending(BaseModel):
    id: str
    name: str
    content: bytes
    answer: bool = False  # a Telegram answer's to-router file, not an out message's from-router file

    @property
    def folder(self) -> str:
        return TO_ROUTER if self.answer else FOLDER_ID

    @property
    def properties(self) -> str:
        """The Drive field holding APP_KEY: public in to-router, so the watcher (another app) sees it."""
        return "properties" if self.answer else "appProperties"


def name(m: Message, source_name: str | None) -> str:
    """`YYYY-MM-DD_HHMM_<project>[_action][_re-<to-router file name without extension>].md`, last.ZONE time."""
    stem = f"{m.created_at.astimezone(last.ZONE):%Y-%m-%d_%H%M}_{m.project or 'router'}"
    if m.kind == "action":
        stem += "_action"
    if source_name:
        stem += f"_re-{os.path.splitext(source_name)[0]}"
    return f"{stem}.md"


def answer_name(m: Message) -> str:
    """`YYYY-MM-DD_HHMM_<project>_telegram.md`, last.ZONE time."""
    return f"{m.created_at.astimezone(last.ZONE):%Y-%m-%d_%H%M}_{m.project or 'router'}_telegram.md"


def answer_content(m: Message) -> bytes:
    """`Via: Telegram`, `In reply to: <card title>` when there is one, a blank line, then the text unchanged."""
    lines = ["Via: Telegram"]
    if m.answer_to:
        lines.append(f"In reply to: {' '.join(m.answer_to.split())}")
    return "\n".join([*lines, "", m.text or ""]).encode()


def content(m: Message, answered: str | None, names: list[str]) -> bytes:
    """The card's source, kind and "in reply to" lines in plain text, then the fields; empty ones left out. One
    `Name: value` per field; a value's further lines are indented by two spaces, so the fields parse apart."""
    kind = m.kind or "info"
    fields = [("From", telegram.origin(m, names)), ("Kind", f"{kind} ({telegram.KINDS[kind]})"),
              ("In reply to", telegram.in_reply(m, answered)), ("Title", m.title), ("Description", m.description),
              ("Context", m.context), ("Links", ", ".join(m.drive_links)),
              ("URL", m.url if kind == "action" else None)]
    return "".join(f"{key}: {value.replace(chr(10), chr(10) + '  ')}\n" for key, value in fields if value).encode()


def backfill_from() -> str:
    """The cut-off: ROUTER_DRIVE_BACKFILL_FROM, else the writer's first start (stored on the first call)."""
    if raw := config.optional(BACKFILL_VAR):
        try:
            at = datetime.fromisoformat(raw)
            return db.iso(at if at.tzinfo else at.replace(tzinfo=UTC))
        except ValueError:
            log.event("outfiles.bad_backfill", reason=f"{BACKFILL_VAR} is not an ISO time; using the first start")
    since = db.get_state(SINCE_KEY)
    if since is None:
        since = db.now()
        db.set_state(SINCE_KEY, since)
    return since


def _pending(since: str) -> list[Pending]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM messages WHERE direction = 'out' AND drive_file IS NULL"
                            " AND drive_refusals < ? AND created_at >= ? ORDER BY created_at, rowid",
                            (MAX_REFUSALS, since)).fetchall()
        names = telegram.project_names()
        out = []
        for m in map(db.to_message, rows):
            source = None
            if m.in_reply_to:
                row = conn.execute("SELECT json_extract(source_file, '$.name') FROM messages WHERE id = ?",
                                   (m.in_reply_to,)).fetchone()
                source = row[0] if row else None
            out.append(Pending(id=m.id, name=name(m, source), content=content(m, telegram.answered(conn, m), names)))
        rows = conn.execute(f"{db.WITH_ANSWER_TO} WHERE m.direction = 'in' AND m.via = 'telegram'"
                            " AND m.source_file IS NULL"
                            " AND m.drive_refusals < ? AND m.created_at >= ? ORDER BY m.created_at, m.rowid",
                            (MAX_REFUSALS, since)).fetchall()
        out += [Pending(id=m.id, name=answer_name(m), content=answer_content(m), answer=True)
                for m in map(db.to_message, rows)]
        return out


def _record(p: Pending, ref: FileRef) -> None:
    """An out message's drive_file, or a Telegram answer's source_file."""
    column = "source_file" if p.answer else "drive_file"
    with db.connect() as conn:
        conn.execute(f"UPDATE messages SET {column} = ? WHERE id = ? AND {column} IS NULL",
                     (db.dumps(ref.model_dump()), p.id))


def _refused(message_id: str) -> int:
    with db.connect() as conn:
        return conn.execute("UPDATE messages SET drive_refusals = drive_refusals + 1 WHERE id = ?"
                            " RETURNING drive_refusals", (message_id,)).fetchone()[0]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def find(http: httpx.AsyncClient, token: str, p: Pending) -> FileRef | None:
    """The file already made for this message, if any (drive.file sees the files it created). Message ids are
    ULIDs, safe in the query."""
    q = (f"'{p.folder}' in parents and {p.properties} has {{ key='{APP_KEY}' and value='{p.id}' }}"
         " and trashed = false")
    r = await http.get(drive.FILES_URL, params={"q": q, "fields": "files(id,name)", "pageSize": "1"},
                       headers=_auth(token))
    log.event("drive.call", ok=r.is_success, status=r.status_code, url=drive.FILES_URL)
    r.raise_for_status()
    files = Found.model_validate_json(r.content).files
    return files[0] if files else None


async def create(http: httpx.AsyncClient, token: str, p: Pending) -> FileRef:
    """files.create with the message id in its properties field."""
    return await drive.create(http, token, p.name, p.folder, MIME, p.content, {p.properties: {APP_KEY: p.id}})


class Writer:
    def __init__(self, google: oauth.Google, since: str) -> None:
        self.google = google
        self.since = since

    async def tick(self, http: httpx.AsyncClient) -> int:
        """Write the pending messages. Returns how many were written. Idle without a usable refresh token; a
        refused one is marked invalid. Raises on a passing or access-wide failure."""
        written = 0
        for p in await asyncio.to_thread(_pending, self.since):
            try:
                token = await self.google.access(http)
                if token is None:
                    return written
                ref = await find(http, token, p) or await create(http, token, p)
            except oauth.ExpiredGrant as e:
                log.event("outfiles.grant_refused", error=log.error_text(e))
                return written
            except httpx.HTTPStatusError as e:
                if not self.google.refused(e) or e.response.status_code in ACCESS_WIDE:
                    raise
                refusals = await asyncio.to_thread(_refused, p.id)
                log.event("outfiles.refused", id=p.id, refusals=refusals, given_up=refusals >= MAX_REFUSALS,
                          error=log.error_text(e))
                continue
            await asyncio.to_thread(_record, p, ref)
            written += 1
            log.event("outfiles.write", id=p.id, file=ref.id)
        return written

    async def run(self) -> None:
        global _wake
        _wake = asyncio.Event()
        failing = False
        async with httpx.AsyncClient(timeout=60) as http:
            while True:
                _wake.clear()
                try:
                    await self.tick(http)
                    if failing:
                        log.event("outfiles.recovered")
                        failing = False
                except Exception as e:
                    if not failing:
                        log.event("outfiles.error", error=log.error_text(e))
                        failing = True
                try:
                    await asyncio.wait_for(_wake.wait(), INTERVAL)
                except TimeoutError:
                    pass


def notify() -> None:
    """Wake the writer: an `out` message or a refresh token was stored. Called in the app's event loop."""
    if _wake is not None:
        _wake.set()


def writer() -> Writer | None:
    """The writer for the app's lifespan; None (logged) without the OAuth client. Only a started writer stores the
    cut-off."""
    try:
        google = oauth.client()
    except oauth.OAuthError as e:
        log.event("outfiles.off", reason=f"from-router writer off: {e}")
        return None
    return Writer(google, backfill_from())
