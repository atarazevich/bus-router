"""The daily backup of the database: SQLite's online backup to backups/router-YYYY-MM-DD.db (UTC), next to
the database. The newest KEEP are kept. A failure sends one Router note per day. Never logs the database's content
(it holds the Google refresh token)."""

import asyncio
import logging
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from app import bus, config, db, drive, log

KEEP = 14
CHECK_SECONDS = 3600  # how often the loop looks for today's backup
NAME = re.compile(r"router-\d{4}-\d{2}-\d{2}\.db")
NOTE_KEY = "backup.note_day"  # drive_state: the UTC day a failure note was last sent


def path_for(day: date) -> Path:
    return config.backup_dir() / f"router-{day.isoformat()}.db"


def _copy(src: str, dst: Path) -> None:
    with closing(sqlite3.connect(src, timeout=30)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")  # the copy is one file, with no -wal or -shm beside it


def _check(path: Path) -> None:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        raise sqlite3.DatabaseError("integrity_check failed")  # the rows are not logged: they may quote content


def prune() -> None:
    """Delete all but the newest KEEP backups; only files named like a backup."""
    for path in sorted(p for p in config.backup_dir().iterdir() if NAME.fullmatch(p.name))[:-KEEP]:
        path.unlink()


def make(day: date) -> Path:
    """Back up the database to the day's file: written under a temp name, checked, then renamed."""
    final = path_for(day)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.with_name(final.name + ".tmp")
    try:
        tmp.unlink(missing_ok=True)  # a leftover from a killed copy: backup() fails on a truncated file
        _copy(config.db_path(), tmp)
        _check(tmp)
        tmp.replace(final)
    finally:
        tmp.unlink(missing_ok=True)
    prune()
    return final


async def tick() -> None:
    """Today's backup, if it is missing. On failure: log, and one note per UTC day (the day is kept in the DB)."""
    day = db.clock().date()
    if path_for(day).exists():
        return
    try:
        final = await asyncio.to_thread(make, day)
    except Exception as e:
        log.event("backup", logging.ERROR, ok=False, error=log.error_text(e))
        if await asyncio.to_thread(db.get_state, NOTE_KEY) == day.isoformat():
            return
        if await bus.note("Router database backup failed",
                          f"Today's backup failed ({type(e).__name__}). Earlier backups are kept; it retries hourly."):
            await asyncio.to_thread(db.set_state, NOTE_KEY, day.isoformat())
        return
    log.event("backup", ok=True, file=final.name)


async def run() -> None:
    await drive.poll("backup", CHECK_SECONDS, tick)
