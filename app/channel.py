"""Live orchestrators per docs/api.md "Live orchestrators": /bus/channel/* and GET /bus/live (bridge token).

The channel server in each Claude Code session says hello at start, heartbeats every 30 s and says bye on a clean
exit. A project has at most one live orchestrator: the session whose last heartbeat is under LIVE_SECONDS old.
Taking a project is one conditional upsert, so of two simultaneous hellos exactly one wins. A heartbeat from the
session still recorded for its project keeps it live, also after a gap, as long as no other session took over.

Each answer's `text` is shown in that session as a channel event, so it is written for the agent there.
"""

import asyncio
import sqlite3
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from app import auth, bus, config, db, drive, log, registry
from app.models import (Accepted, Bye, Heartbeat, HeartbeatReply, Hello, HelloReply, LiveSession, LiveSessions,
                        ProjectEntry, Register, Registered, TeamsPost, TeamsReply)

router = APIRouter(dependencies=[Depends(auth.require_bridge)])
LIVE_SECONDS = 90
OWNER = config.setting("ROUTER_OWNER", "the owner")  # the owner's name, as the sessions read it
REGISTRY_URL = f"https://drive.google.com/drive/folders/{registry.FOLDER_ID}"  # router-inbox, home of projects.yaml
UNKNOWN = ("Who are you? This folder is not in the Router's registry, so no messages are delivered here. Call the "
           "`register` tool once, with:\n"
           "- name: the project's short name, lowercase letters, digits and dashes only (^[a-z0-9-]+$)\n"
           "- about: one line on what the project is\n"
           "Take both from this project's CLAUDE.md.")
TEAMS_ASK = "Call the `teams` tool once with the teams you have set up now (an empty list if you work alone)."


def _cutoff(at: datetime) -> str:
    return db.iso(at - timedelta(seconds=LIVE_SECONDS))


def _when(iso: str) -> str:
    return f"{datetime.fromisoformat(iso):%Y-%m-%d %H:%M} UTC"


def _label(name: str | None, session_id: str) -> str:
    return f'"{name}"' if name else session_id


def _claim(body: Hello, at: datetime) -> tuple[sqlite3.Row, int, bool]:
    """Make the session the project's live orchestrator unless another one is live. Returns the live row after the
    attempt (this session's if it won), the project's queued messages, and whether the refusal is new for this
    session (so the owner is told once)."""
    now = db.iso(at)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO live (project, session_id, name, cwd, since, heartbeat_at) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (project) DO UPDATE SET session_id = excluded.session_id, name = excluded.name,"
            " cwd = excluded.cwd, heartbeat_at = excluded.heartbeat_at,"
            " since = CASE WHEN live.session_id = excluded.session_id THEN live.since ELSE excluded.since END"
            " WHERE live.session_id = excluded.session_id OR live.heartbeat_at <= ?",
            (body.project, body.session_id, body.name, body.cwd, now, now, _cutoff(at)))
        row = conn.execute("SELECT * FROM live WHERE project = ?", (body.project,)).fetchone()
        queued = conn.execute("SELECT COUNT(*) FROM messages WHERE direction = 'in' AND delivered_at IS NULL"
                              " AND project = ?", (body.project,)).fetchone()[0]
        first_refusal = row["session_id"] != body.session_id and conn.execute(
            "INSERT OR IGNORE INTO drive_state (key, value) VALUES (?, ?)",
            (f"channel_refused {body.session_id}", now)).rowcount == 1
    return row, queued, first_refusal


@router.post("/bus/channel/hello")
async def hello(body: Hello, tasks: BackgroundTasks) -> HelloReply:
    entries = {p.name: p for p in (await asyncio.to_thread(registry.current)).projects}
    project = body.project
    if body.role == "sender":
        log.event("channel.hello", session_id=body.session_id, project=project, status="sender")
        return HelloReply(status="sender", project=project, text=(
            f"You may send to {OWNER} for {project} with the `send` tool. This session is not {project}'s "
            "orchestrator, so no messages are delivered here."))
    if body.role == "unknown" or project not in entries:
        log.event("channel.hello", session_id=body.session_id, project=project, status="unknown")
        return HelloReply(status="unknown", project=None, text=UNKNOWN)
    row, queued, first_refusal = await asyncio.to_thread(_claim, body, db.clock())
    if row["session_id"] == body.session_id:
        log.event("channel.hello", session_id=body.session_id, project=project, status="online", queued=queued)
        waiting = (f"{queued} queued message{'s' if queued != 1 else ''} will now arrive as channel events."
                   if queued else "No messages are queued.")
        ask = f" {TEAMS_ASK}" if entries[project].teams is None else ""
        return HelloReply(status="online", project=project, text=f"You are {project}, online. {waiting}{ask}")
    live = _label(row["name"], row["session_id"])
    log.event("channel.hello", session_id=body.session_id, project=project, status="refused",
              live_session_id=row["session_id"], noted=first_refusal)
    if first_refusal:
        tasks.add_task(bus.note, f"Second orchestrator refused: {project}",
                       f"Session {_label(body.name, body.session_id)} in {body.cwd} was refused. {live} has been live"
                       f" since {_when(row['since'])}.")
    return HelloReply(status="refused", project=project, text=(
        f"Refused: {project} already has a live orchestrator, session {live} (id {row['session_id']}), online since"
        f" {_when(row['since'])}. A project has one orchestrator, so no messages are delivered here. {OWNER} has"
        f" been told. If that session is gone, it stops counting {LIVE_SECONDS} s after its last heartbeat; then"
        " restart this session."))


@router.post("/bus/channel/heartbeat")
async def heartbeat(body: Heartbeat) -> HeartbeatReply:
    def run() -> bool:
        with db.connect() as conn:
            return conn.execute("UPDATE live SET name = ?, heartbeat_at = ? WHERE session_id = ?",
                                (body.name, db.now(), body.session_id)).rowcount > 0

    live = await asyncio.to_thread(run)
    if not live:
        log.event("channel.heartbeat", session_id=body.session_id, live=False)
    return HeartbeatReply(live=live)


@router.post("/bus/channel/bye")
async def bye(body: Bye) -> Accepted:
    def run() -> int:
        with db.connect() as conn:
            return conn.execute("DELETE FROM live WHERE session_id = ?", (body.session_id,)).rowcount

    log.event("channel.bye", session_id=body.session_id, offline=await asyncio.to_thread(run))
    return Accepted()


@router.get("/bus/live")
async def live() -> LiveSessions:
    def run() -> list[LiveSession]:
        with db.connect() as conn:
            rows = conn.execute("SELECT project, session_id, name, cwd, heartbeat_at FROM live"
                                " WHERE heartbeat_at > ? ORDER BY project", (_cutoff(db.clock()),)).fetchall()
        return [LiveSession.model_validate(dict(r)) for r in rows]

    return LiveSessions(live=await asyncio.to_thread(run))


def _busy(e: Exception) -> HTTPException:
    """Drive busy or unreachable while editing projects.yaml: the agent may try again."""
    return HTTPException(503, f"projects.yaml could not be updated now ({type(e).__name__}); try again in a minute")


@router.post("/bus/channel/teams")
async def teams(body: TeamsPost) -> TeamsReply:
    """Replace the project's teams in projects.yaml; only its live orchestrator may. The owner is not told."""
    def live_here() -> bool:
        with db.connect() as conn:
            return conn.execute("SELECT 1 FROM live WHERE project = ? AND session_id = ? AND heartbeat_at > ?",
                                (body.project, body.session_id, _cutoff(db.clock()))).fetchone() is not None

    if not await asyncio.to_thread(live_here):
        raise HTTPException(409, f"this session is not the live orchestrator of {body.project}")
    try:
        reason = await asyncio.to_thread(lambda: registry.set_teams(drive.client(), body.project, body.teams))
    except registry.Unchanged:
        log.event("channel.teams", session_id=body.session_id, project=body.project, status="unchanged")
        return TeamsReply(status="unchanged", text=f"projects.yaml already lists these teams for {body.project}.")
    except Exception as e:  # Drive busy or unreachable: the agent may try again
        log.event("channel.teams", session_id=body.session_id, project=body.project, error=log.error_text(e))
        raise _busy(e) from None
    if reason is not None:
        log.event("channel.teams", session_id=body.session_id, project=body.project, reason=reason)
        raise HTTPException(503, reason)
    log.event("channel.teams", session_id=body.session_id, project=body.project, status="updated")
    listed = ", ".join(t.name for t in body.teams) or "none (you work alone)"
    return TeamsReply(status="updated", text=f"projects.yaml now lists the teams of {body.project}: {listed}.")


def _registered(name: str) -> Registered:
    return Registered(status="registered", project=name, text=f"Registered as {name}. You are going online now.")


@router.post("/bus/channel/register")
async def register(body: Register) -> Registered:
    """Add the project to projects.yaml and tell the owner; when it cannot be written, ask the owner to add it."""
    entry = ProjectEntry(name=body.name, about=body.about, folder=body.folder)

    def add() -> str | None:
        registry.check_free(registry.current().projects, entry)  # add checks the file too
        return registry.add(drive.client(), entry)

    try:
        reason = await asyncio.to_thread(add)
    except registry.Present:  # registered before (a retry after a lost answer): no second message
        log.event("channel.register", session_id=body.session_id, project=body.name, status="present")
        return _registered(body.name)
    except registry.Taken as e:
        raise HTTPException(422, str(e)) from None
    except Exception as e:  # Drive busy or unreachable: the agent may try again
        log.event("channel.register", session_id=body.session_id, project=body.name, error=log.error_text(e))
        raise _busy(e) from None
    # From the Router, so no project: the card's source is the Router, the name is in the title.
    if reason is None:
        out = bus.from_router(f"New project registered: {body.name}", f"{body.about} ({body.folder})")
    else:
        out = bus.from_router(
            f"New project: {body.name}",
            f"The Router could not add it ({reason}). Add it to projects.yaml:\n\n{registry.entry_yaml(entry)}",
            "action", url=REGISTRY_URL, button="Open router-inbox")

    def run() -> str:
        with db.connect() as conn:
            return bus.insert_out(conn, out).id

    out_id = await asyncio.to_thread(run)
    log.event("channel.register", session_id=body.session_id, project=body.name, out=out_id, reason=reason)
    bus.notify_out()
    if reason is None:
        return _registered(body.name)
    return Registered(status="action", project=None, text=(
        f"Not registered yet: the Router could not add {body.name} to projects.yaml ({reason}). {OWNER} has been asked"
        " to add it. Once they have, restart this session to come online; until then no messages are delivered here."))
