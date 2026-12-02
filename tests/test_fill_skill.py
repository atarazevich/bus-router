"""scripts/fill_skill.py: a template filled from the settings (tests/conftest.py sets made-up ones)."""

import subprocess
import sys
from pathlib import Path

import pytest

from app import config

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fill_skill  # noqa: E402


def test_fill_skill_fills_every_placeholder() -> None:
    assert fill_skill.fill("{ROUTER_OWNER}'s Router, folder {ROUTER_DRIVE_ROOT}") == "Ada's Router, folder root_folder"
    filled = fill_skill.fill(fill_skill.SKILL.read_text())
    assert "{ROUTER_" not in filled and "{ROUTER_" in fill_skill.SKILL.read_text()


def test_fill_skill_defaults_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ROUTER_OWNER")
    monkeypatch.setattr(config, "PRIVATE", tmp_path / "absent.json")  # a checkout without private.json
    assert fill_skill.fill("{ROUTER_OWNER}'s Router") == "the owner's Router"


def test_fill_skill_takes_a_file_and_names_a_missing_setting(tmp_path: Path) -> None:
    template = tmp_path / "t.md"
    template.write_text("in {ROUTER_TIME_ZONE}")
    run = [sys.executable, str(fill_skill.ROOT / "scripts/fill_skill.py"), str(template)]
    out = subprocess.run(run, capture_output=True, text=True, env={"ROUTER_TIME_ZONE": "UTC", "PATH": "/usr/bin:/bin"})
    assert (out.returncode, out.stdout) == (0, "in UTC")
    template.write_text("{ROUTER_NOT_A_SETTING}")
    out = subprocess.run(run, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 1 and out.stderr.startswith("fill_skill: ROUTER_NOT_A_SETTING is not set")
    assert "Traceback" not in out.stderr
