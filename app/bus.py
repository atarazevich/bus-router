"""The message bus per docs/api.md "Bus": tailnet paths /bus/* (bridge token).

Errors are {"error": reason} (app.main) and never echo the query. Nothing here logs a token or message text.
"""

import asyncio
import sqlite3
from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app import auth, db, last, log, oauth, outfiles, registry, telegram
from app.models import (Accepted, Acked, Consent, GoogleToken, InAck, LastPost, Message, Messages, Noted, OutPost,
                        Registry, Undelivered)

router = APIRouter()
WAIT_MAX = 60

_arrived: asyncio.Event | None = None  # set (and replaced) when an `in` message is stored
_loop: asyncio.AbstractEventLoop | None = None


def startup() -> None:
    """Called in the app's lifespan, inside its event loop."""
    global _arrived, _loop
    _arrived, _loop = asyncio.Event(), asyncio.get_running_loop()


def _wake() -> None:
    global _arrived
    if _arrived is not None:
        _arrived.set()
        _arrived = asyncio.Event()


def soon(wake: Callable[[], None]) -> None:
    """Call `wake` in the app's event loop. Safe to call from any thread."""
    if _loop is not None and not _loop.is_closed():
        _loop.call_soon_threadsafe(wake)


def notify_in() -> None:
    """Wake the /bus/in long-polls: an `in` message was stored. Safe to call from any thread."""
    soon(_wake)


def notify_out() -> None:
    """Wake the Telegram sender and the from-router writer: an `out` message was stored. In the app's event loop."""
    telegram.notify()
    outfiles.notify()

def _query(sql: str, params: tuple[object, ...] = ()) -> list[Message]:
    with db.connect() as conn:
        return [db.to_message(r) for r in conn.execute(sql, params)]


def insert_out(conn: sqlite3.Connection, body: OutPost) -> Message:
    """Store an `out` message for Telegram (when it is on) and from-router (app.outfiles); the caller calls
    notify_out after the commit. Without a project it takes the project of the message it replies to. Raises
    sqlite3.IntegrityError when in_reply_to is not a message (foreign key)."""
    message_id = db.new_id()
    drive_file = db.dumps(body.drive_file.model_dump()) if body.drive_file else None
    conn.execute(
        "INSERT INTO messages (id, direction, project, title, description, context, drive_links, created_at,"
        " in_reply_to, tg_state, drive_file, kind, re, url, button)"
        " VALUES (?, 'out', COALESCE(?, (SELECT project FROM messages WHERE id = ?)), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (message_id, body.project, body.in_reply_to, body.title, body.description, body.context, db.dumps(body.drive_links),
         db.now(), body.in_reply_to, "pending" if telegram.enabled() else "skipped", drive_file, body.kind, body.re,
         body.url, body.button))
    return db.to_message(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


def from_router(title: str, description: str, kind: Literal["router", "not_delivered", "action"] = "router",
                project: str | None = None, in_reply_to: str | None = None, url: str | None = None,
                button: str | None = None) -> OutPost:
    """The Router's own out message. Built, not validated: posted bodies may not use the Router's kinds, and a
    description may be longer than a posted one may be."""
    return OutPost.model_construct(
        title=title, description=description, context=None, drive_links=[], project=project, in_reply_to=in_reply_to,
        drive_file=None, kind=kind, re=None, url=url, button=button)


def note_undelivered(conn: sqlite3.Connection, in_id: str, reason: str) -> Message | None:
    """Once per message: store an `out` "Not delivered: <project>" with the reason, replying to the `in` message,
    which stays queued. None when noted already or delivered; the caller calls notify_out after the commit."""
    row = conn.execute("UPDATE messages SET undelivered_at = ? WHERE id = ? AND direction = 'in'"
                       " AND delivered_at IS NULL AND undelivered_at IS NULL RETURNING project",
                       (db.now(), in_id)).fetchone()
    if row is None:
        return None
    project = row["project"]
    return insert_out(conn, from_router(f"Not delivered: {project or 'no project'}", reason, "not_delivered",
                                        project, in_id))


def bad_name(file_name: str, project: str | None, names: list[str]) -> str:
    """Why a message with no project, or one not in the registry, is not delivered. The bridge has the same texts."""
    valid = f"Valid names: {', '.join(names)}. Send the message again under one of them."
    if project is None:
        return f'The file name "{file_name}" has no project. Name the file YYYY-MM-DD_HHMM_<project>.md. {valid}'
    return f'Unknown project name "{project}". {valid}'


async def note(title: str, description: str) -> bool:
    """A Router note to the owner (kind router, no project): stored, then sent like any out message. Never raises;
    returns whether it was stored."""
    def run() -> str:
        with db.connect() as conn:
            return insert_out(conn, from_router(title, description)).id

    try:
        out_id = await asyncio.to_thread(run)
    except Exception as e:
        log.event("bus.note", ok=False, error=log.error_text(e))
        return False
    log.event("bus.note", ok=True, id=out_id)
    notify_out()
    return True


def _insert_out(body: OutPost) -> Message:
    with db.connect() as conn:
        return insert_out(conn, body)


@router.get("/bus/in", dependencies=[Depends(auth.require_bridge)])
async def bus_in(wait: Annotated[int, Query(ge=0, le=WAIT_MAX)] = 0,
                 after: Annotated[str | None, Query(max_length=200)] = None) -> Messages:
    """Undelivered `in` messages. With `after` (an id; ids are ULIDs, so they sort by time), the long-poll holds
    until one newer than it exists, then answers with all of them."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        arrived = _arrived  # taken before the query, so an insert after the query still wakes us
        messages = await asyncio.to_thread(
            _query, f"{db.WITH_ANSWER_TO} WHERE m.direction = 'in' AND m.delivered_at IS NULL ORDER BY m.rowid")
        remaining = deadline - loop.time()
        if any(after is None or m.id > after for m in messages) or remaining <= 0 or arrived is None:
            return Messages(messages=messages)
        try:
            await asyncio.wait_for(arrived.wait(), remaining)
        except TimeoutError:
            pass


@router.post("/bus/in/ack", dependencies=[Depends(auth.require_bridge)])
async def bus_in_ack(body: InAck) -> Acked:
    ids = db.dumps(body.ids)

    def run() -> int:
        with db.connect() as conn:
            n = conn.execute("UPDATE messages SET delivered_at = ? WHERE direction = 'in' AND delivered_at IS NULL"
                             " AND id IN (SELECT value FROM json_each(?))", (db.now(), ids)).rowcount
            if body.project:
                conn.execute("UPDATE messages SET project = ? WHERE direction = 'in' AND project IS NULL"
                             " AND id IN (SELECT value FROM json_each(?))", (body.project, ids))
            return n

    n = await asyncio.to_thread(run)
    log.event("bus.delivered_ack", ids=body.ids, acked=n, project=body.project)
    return Acked(acked=n)


@router.post("/bus/in/undelivered", dependencies=[Depends(auth.require_bridge)])
async def bus_in_undelivered(body: Undelivered) -> Noted:
    """Once per message: an `out` "Not delivered: <project>" with the reason. The message stays queued."""

    def run() -> Message | None:
        with db.connect() as conn:
            if conn.execute("SELECT 1 FROM messages WHERE id = ? AND direction = 'in'", (body.id,)).fetchone() is None:
                raise HTTPException(422, "id is not an in message")
            return note_undelivered(conn, body.id, body.reason)

    message = await asyncio.to_thread(run)
    log.event("bus.undelivered", id=body.id, noted=message is not None, out=message.id if message else None)
    if message:
        notify_out()
    return Noted(noted=message is not None)


@router.post("/bus/out", dependencies=[Depends(auth.require_bridge)], status_code=201)
async def bus_out(body: OutPost) -> Message:
    try:
        message = await asyncio.to_thread(_insert_out, body)
    except sqlite3.IntegrityError:
        raise HTTPException(422, "in_reply_to is not a message") from None
    log.event("bus.out", id=message.id, project=message.project, in_reply_to=message.in_reply_to, kind=message.kind,
              drive_file=message.drive_file.id if message.drive_file else None)
    notify_out()
    return message


@router.get("/bus/projects", dependencies=[Depends(auth.require_bridge)])
async def bus_projects() -> Registry:
    return await asyncio.to_thread(registry.current)


@router.post("/bus/last", dependencies=[Depends(auth.require_bridge)], status_code=202)
async def bus_last(body: LastPost) -> Accepted:
    if body.project not in await asyncio.to_thread(registry.names):
        raise HTTPException(422, "unknown project")
    queued = last.writer.put(body)
    log.event("bus.last", project=body.project, chars=len(body.text), queued=queued)
    return Accepted()


@router.post("/bus/google/token", dependencies=[Depends(auth.require_bridge)], status_code=204)
async def bus_google_token(body: GoogleToken) -> Response:
    """A new refresh token from the bridge's consent: stored with its client (the invalid flag cleared), and the writer
    woken."""
    stored = await asyncio.to_thread(oauth.store, body.refresh_token, body.expires_in, body.client)
    log.event("bus.google_token", expires_at=stored.expires_at, client=stored.client)
    outfiles.notify()
    return Response(status_code=204)


@router.get("/bus/google/consent", dependencies=[Depends(auth.require_bridge)])
async def bus_google_consent() -> Consent:
    stored = await asyncio.to_thread(oauth.grant)
    reason = oauth.consent_reason(stored, db.clock())
    return Consent(due=reason is not None, reason=reason, expires_at=stored.expires_at if stored else None)
