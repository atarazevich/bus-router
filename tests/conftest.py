import os
from collections.abc import Iterator
from pathlib import Path

import pytest

# Made-up settings, before the app reads them at import: the tests never use the private defaults (app/private.json).
os.environ.update(ROUTER_DRIVE_ROOT="root_folder", ROUTER_DRIVE_TO_ROUTER="to_router_folder",
                  ROUTER_DRIVE_FROM_ROUTER="from_router_folder", ROUTER_DRIVE_LAST="last_folder",
                  ROUTER_TIME_ZONE="America/New_York", ROUTER_OWNER="Ada", ROUTER_URL="http://127.0.0.1:9")

from fastapi.testclient import TestClient

from app import db, registry
from app.main import create_app
from app.models import ProjectEntry

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = "test-bus-bridge"


def registered(*projects: str | ProjectEntry) -> None:
    """Seed the last good registry list; a bare name gets a placeholder about and folder."""
    db.set_state(registry.GOOD_KEY, registry.Stored(file_id="y", version="1", projects=[
        p if isinstance(p, ProjectEntry) else ProjectEntry(name=p, about="a", folder=f"/{p}")
        for p in projects]).model_dump_json())


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUTER_DB", str(tmp_path / "router.db"))
    monkeypatch.setenv("ROUTER_BRIDGE_TOKEN", BRIDGE)
    monkeypatch.delenv("ROUTER_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ROUTER_TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("ROUTER_TELEGRAM_GROUP_ID", raising=False)
    monkeypatch.delenv("ROUTER_GOOGLE_OAUTH_CLIENT", raising=False)  # the shell may hold the real clients
    monkeypatch.delenv("ROUTER_GOOGLE_DEVICE_CLIENT", raising=False)
    monkeypatch.setattr(registry, "_bad_seen", None)  # a fresh process
    db.init()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(background=False)) as c:
        yield c
