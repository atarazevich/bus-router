"""SQLite storage (WAL). One short-lived connection per unit of work; no ORM."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from ulid import ULID

from app import config
from app.models import Message

# live: the live orchestrator per project (app.channel).
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    project TEXT,
    text TEXT,
    title TEXT,
    description TEXT,
    context TEXT,
    drive_links TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    read_at TEXT,
    in_reply_to TEXT REFERENCES messages(id),
    tg_state TEXT CHECK (tg_state IN ('pending', 'sent', 'failed', 'skipped')),
    tg_message_id INTEGER,
    tg_attempts INTEGER NOT NULL DEFAULT 0,
    tg_next_at TEXT
);
CREATE INDEX IF NOT EXISTS messages_created ON messages (created_at);
CREATE TABLE IF NOT EXISTS drive_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live (
    project TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    name TEXT,
    cwd TEXT NOT NULL,
    since TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL
);
-- topics: each project's forum topic in the Telegram group; chat_id is the group's id.
CREATE TABLE IF NOT EXISTS topics (
    chat_id INTEGER NOT NULL,
    project TEXT NOT NULL,
    thread_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, project)
);
"""

# Columns added to an existing messages table (CREATE TABLE IF NOT EXISTS leaves an old table as it is).
MESSAGE_COLUMNS = {"source_file": "TEXT", "drive_file": "TEXT",  # JSON {id, name}
                   "kind": "TEXT", "url": "TEXT", "button": "TEXT",  # out: models.Kind (a stored reply reads as info)
                   "undelivered_at": "TEXT",  # in: when "Not delivered" was sent (once)
                   "re": "TEXT",  # out: what it answers, one line
                   "drive_refusals": "INTEGER NOT NULL DEFAULT 0",  # from-router / to-router writes Drive refused (4xx)
                   "via": "TEXT",  # in: 'drive' or 'telegram'
                   "tg_answer": "TEXT",  # out, kind confirm: 'yes' or 'no' once pressed
                   "tg_chat_id": "INTEGER"}  # the Telegram chat of tg_message_id: NULL the private chat, else the group
# tg_message_id: on an out message, its card; on an in message from Telegram, the message (or pressed card) it came
# from, unique per chat (tg_chat_id), so a re-delivered update never stores a second message. Telegram numbers
# messages per chat.
MESSAGE_PRIVATE = ("tg_state", "tg_message_id", "tg_attempts", "tg_next_at", "undelivered_at", "drive_refusals",
                   "tg_answer", "tg_chat_id")
# One `in` message per Drive file id.
SOURCE_INDEX = ("CREATE UNIQUE INDEX IF NOT EXISTS messages_source_file ON messages (json_extract(source_file, '$.id'))"
                " WHERE source_file IS NOT NULL")
TELEGRAM_INDEX = ("CREATE UNIQUE INDEX IF NOT EXISTS messages_tg_in_chat ON messages (IFNULL(tg_chat_id, 0),"
                  " tg_message_id) WHERE direction = 'in' AND tg_message_id IS NOT NULL")

# Messages with answer_to: the title of the message each one answers (models.Message.answer_to). Columns are m.*.
WITH_ANSWER_TO = "SELECT m.*, r.title AS answer_to FROM messages m LEFT JOIN messages r ON r.id = m.in_reply_to"

JSON_COLUMNS = {"drive_links", "source_file", "drive_file"}


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def clock() -> datetime:
    """Now: the one clock of the app. Tests replace it."""
    return datetime.now(UTC)


def now() -> str:
    return iso(clock())


def new_id() -> str:
    return str(ULID())


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """A connection that commits on success and rolls back on error."""
    conn = sqlite3.connect(config.db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init() -> None:
    with connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        have = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        for name, kind in MESSAGE_COLUMNS.items():
            if name not in have:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {kind}")
        if "kind" not in have:  # out messages stored before kinds were replies
            conn.execute("UPDATE messages SET kind = 'reply' WHERE direction = 'out'")
        if "via" not in have:  # every in message stored before Telegram answers came from Drive
            conn.execute("UPDATE messages SET via = 'drive' WHERE direction = 'in'")
        conn.execute(SOURCE_INDEX)
        conn.execute(TELEGRAM_INDEX)
        # An older index, unique on tg_message_id alone; replaced by TELEGRAM_INDEX.
        conn.execute("DROP INDEX IF EXISTS messages_tg_in")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def get_state(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM drive_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO drive_state (key, value) VALUES (?, ?)"
                     " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


def _row(row: sqlite3.Row, drop: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in row.keys():
        if key in drop:
            continue
        value = row[key]
        out[key] = json.loads(value) if key in JSON_COLUMNS and value is not None else value
    return out


# Row -> model. Stored values are trusted, so validation is lax (ISO strings to datetimes).

def to_message(row: sqlite3.Row) -> Message:
    data = _row(row, MESSAGE_PRIVATE)
    data["drive_pending"] = data["direction"] == "out" and data["drive_file"] is None
    return Message.model_validate(data, strict=False)

