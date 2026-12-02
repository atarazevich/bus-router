"""Settings, read from the environment at call time so tests can override them.

`setting` falls back to app/private.json: the owner's own ids, addresses and names. It is not in the
repository: copy app/private.example.json to it and fill it in, or set the env
vars. Stdlib only: the bridge, the hook and the scripts import
this too.
"""

from __future__ import annotations  # the bridge and the hook import this on the Mac's python3.9

import json
import os
from pathlib import Path

PRIVATE = Path(__file__).with_name("private.json")


def db_path() -> str:
    return os.environ.get("ROUTER_DB", "/data/router.db")


def backup_dir() -> Path:
    """The daily database backups (app.backup): a folder next to the database file."""
    return Path(db_path()).parent / "backups"


def required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def optional(name: str) -> str | None:
    return os.environ.get(name) or None


class MissingSetting(RuntimeError):
    """A setting with no value in the env or app/private.json; its text names it."""


def setting(name: str, default: str | None = None) -> str:
    """The env var, else its private default, else `default`, else an error naming it."""
    value = os.environ.get(name) or (json.loads(PRIVATE.read_text()).get(name) if PRIVATE.exists() else None) or default
    if not value:
        raise MissingSetting(f"{name} is not set: export it, or set it in app/private.json (see app/private.example.json)")
    return value
