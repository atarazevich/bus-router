from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import VERSION, config


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"ok": True, "version": VERSION}


def test_unknown_paths_are_404(client: TestClient) -> None:
    for path in ("/nope", "/api/x", "/"):
        assert client.get(path).status_code == 404, path


def test_setting_env_then_private_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private = tmp_path / "private.json"
    private.write_text('{"ROUTER_X": "private"}')
    monkeypatch.setattr(config, "PRIVATE", private)
    monkeypatch.delenv("ROUTER_X", raising=False)
    assert config.setting("ROUTER_X") == "private"
    monkeypatch.setenv("ROUTER_X", "env")
    assert config.setting("ROUTER_X") == "env"
    with pytest.raises(RuntimeError, match="ROUTER_Y is not set"):
        config.setting("ROUTER_Y")
    assert config.setting("ROUTER_Y", "public") == "public" and config.setting("ROUTER_X", "public") == "env"
    monkeypatch.setattr(config, "PRIVATE", tmp_path / "absent.json")  # a checkout without private.json
    with pytest.raises(RuntimeError, match="ROUTER_Y is not set"):
        config.setting("ROUTER_Y")
