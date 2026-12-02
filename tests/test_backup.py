import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app import backup, config, db
from tests.conftest import registered

DAY = datetime(2026, 11, 27, 3, tzinfo=UTC)


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "clock", lambda: DAY)


def counts(path: str | Path) -> dict[str, int]:
    with closing(sqlite3.connect(path)) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def notes() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE title = 'Router database backup failed'").fetchone()[0]


def test_backup_matches_source() -> None:
    registered("alpha")
    db.set_state("x", "1")
    asyncio.run(backup.tick())
    copy = config.backup_dir() / "router-2026-11-27.db"
    assert copy.exists()
    assert not list(config.backup_dir().glob("*.tmp"))
    assert counts(copy) == counts(config.db_path())
    assert counts(copy)["drive_state"] == 2
    assert sorted(p.name for p in config.backup_dir().iterdir()) == ["router-2026-11-27.db"]


def test_keeps_newest_14() -> None:
    folder = config.backup_dir()
    folder.mkdir()
    for d in range(1, 21):
        (folder / f"router-2026-11-{d:02d}.db").write_bytes(b"")
    (folder / "other.db").write_bytes(b"")
    asyncio.run(backup.tick())
    kept = sorted(p.name for p in folder.iterdir())
    assert kept == ["other.db"] + [f"router-2026-11-{d:02d}.db" for d in [*range(8, 21), 27]]


def test_no_second_backup_same_day(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(backup.tick())
    calls: list[date] = []
    monkeypatch.setattr(backup, "make", calls.append)
    asyncio.run(backup.tick())  # a restart, or the next hourly check
    assert calls == []


def test_one_note_per_day_across_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(src: str, dst: Path) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(backup, "_copy", full)
    asyncio.run(backup.tick())
    asyncio.run(backup.tick())
    db.init()  # a restart: the note state lives in the database
    asyncio.run(backup.tick())
    assert notes() == 1
    assert not config.backup_dir().joinpath("router-2026-11-27.db").exists()
    monkeypatch.setattr(db, "clock", lambda: datetime(2026, 11, 28, 3, tzinfo=UTC))
    asyncio.run(backup.tick())
    assert notes() == 2


def test_corrupted_copy_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    real = backup._copy

    def corrupt(src: str, dst: Path) -> None:
        real(src, dst)
        with closing(sqlite3.connect(dst)) as conn:  # the index no longer matches the table
            conn.execute("PRAGMA writable_schema = ON")
            conn.execute("UPDATE sqlite_master SET sql = 'CREATE INDEX messages_created ON messages (created_at DESC)'"
                         " WHERE name = 'messages_created'")
            conn.commit()

    with db.connect() as conn:
        conn.executemany("INSERT INTO messages (id, direction, drive_links, created_at) VALUES (?, 'in', '[]', ?)",
                         [(f"m{i:03d}", f"2026-11-{i % 27 + 1:02d}") for i in range(50)])
    monkeypatch.setattr(backup, "_copy", corrupt)
    asyncio.run(backup.tick())
    assert notes() == 1
    assert not list(config.backup_dir().iterdir())
