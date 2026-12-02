import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import bus, db
from app.main import create_app
from tests.conftest import BRIDGE, ROOT

BEARER = {"Authorization": f"Bearer {BRIDGE}"}


def put(text: str, project: str | None = None) -> str:
    """Store an `in` message as the Drive watcher does, and wake the long-polls."""
    message_id = db.new_id()
    with db.connect() as conn:
        conn.execute("INSERT INTO messages (id, direction, project, text, drive_links, created_at)"
                     " VALUES (?, 'in', ?, ?, '[]', ?)", (message_id, project, text, db.now()))
    bus.notify_in()
    return message_id


def out(client: TestClient, **body: object) -> dict[str, object]:
    r = client.post("/bus/out", headers=BEARER, json={"title": "Done", "description": "It works."} | body)
    assert r.status_code == 201, r.text
    return r.json()


def test_bridge_token_required(client: TestClient) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic x"}):
        r = client.get("/bus/in", headers=headers)
        assert (r.status_code, r.json()) == (401, {"error": "missing or unknown token"})
        assert r.headers["cache-control"] == "no-store"
        assert client.post("/bus/out", headers=headers, json={"title": "t", "description": "d"}).status_code == 401
        assert client.post("/bus/in/ack", headers=headers, json={"ids": []}).status_code == 401
    assert client.get("/bus/in", headers=BEARER).json() == {"messages": []}


def test_errors_never_echo_query(client: TestClient) -> None:
    secret = "SECRET-TEXT-123"
    cases = [
        client.get("/bus/in", params={"wait": secret}, headers=BEARER),
        client.get("/bus/in", params={"wait": "61"}, headers=BEARER),
        client.post("/bus/out", headers=BEARER, json={"title": secret * 30, "description": "d"}),
        client.post("/bus/out", headers=BEARER, json={"title": "t", "description": "d", "extra": secret}),
    ]
    for r in cases:
        assert r.status_code == 422, r.text
        assert set(r.json()) == {"error"}
        assert secret not in r.text and BRIDGE not in r.text


def test_in_long_poll_wakes_on_insert(client: TestClient) -> None:
    result: dict[str, object] = {}

    def poll() -> None:
        started = time.monotonic()
        result["body"] = client.get("/bus/in", params={"wait": "10"}, headers=BEARER).json()
        result["seconds"] = time.monotonic() - started

    thread = threading.Thread(target=poll)
    thread.start()
    time.sleep(0.3)
    mid = put("wake up")
    thread.join(5)
    assert not thread.is_alive()
    assert [m["id"] for m in result["body"]["messages"]] == [mid]  # type: ignore[index]
    assert result["seconds"] < 3  # type: ignore[operator]


def test_in_long_poll_times_out_empty(client: TestClient) -> None:
    started = time.monotonic()
    assert client.get("/bus/in", params={"wait": "1"}, headers=BEARER).json() == {"messages": []}
    assert 0.9 <= time.monotonic() - started < 3


def test_in_long_poll_after_holds_until_a_newer_message(client: TestClient) -> None:
    old = put("waiting for its project", project="atlas")
    started = time.monotonic()
    body = client.get("/bus/in", params={"wait": "1", "after": old}, headers=BEARER).json()
    assert 0.9 <= time.monotonic() - started < 3  # nothing newer: held, then all undelivered
    assert [m["id"] for m in body["messages"]] == [old]
    assert [m["id"] for m in client.get("/bus/in", params={"wait": "10", "after": "0"},
                                        headers=BEARER).json()["messages"]] == [old]  # older ones answer at once
    result: dict[str, object] = {}

    def poll() -> None:
        started = time.monotonic()
        result["body"] = client.get("/bus/in", params={"wait": "10", "after": old}, headers=BEARER).json()
        result["seconds"] = time.monotonic() - started

    thread = threading.Thread(target=poll)
    thread.start()
    time.sleep(0.3)
    new = put("news")
    thread.join(5)
    assert [m["id"] for m in result["body"]["messages"]] == [old, new]  # type: ignore[index]
    assert result["seconds"] < 3  # type: ignore[operator]


def test_reply_without_project_takes_the_messages(client: TestClient) -> None:
    mid = put("question", project="atlas")
    assert out(client, in_reply_to=mid)["project"] == "atlas"
    assert out(client, in_reply_to=mid, project="beacon")["project"] == "beacon"  # a given project wins
    assert out(client)["project"] is None


def test_in_ack_sets_delivered_and_fills_project(client: TestClient) -> None:
    a, b = put("no project"), put("has one", project="beacon")
    assert [m["id"] for m in client.get("/bus/in", headers=BEARER).json()["messages"]] == [a, b]
    r = client.post("/bus/in/ack", headers=BEARER, json={"ids": [a, b, "nope"], "project": " Atlas "})
    assert r.json() == {"acked": 2}
    assert client.post("/bus/in/ack", headers=BEARER, json={"ids": [a]}).json() == {"acked": 0}
    assert client.get("/bus/in", headers=BEARER).json() == {"messages": []}
    with db.connect() as conn:
        rows = {r["id"]: r for r in conn.execute("SELECT id, project, delivered_at FROM messages")}
    assert rows[a]["project"] == "atlas" and rows[a]["delivered_at"]
    assert rows[b]["project"] == "beacon"


def test_out_validates_in_reply_to(client: TestClient) -> None:
    r = client.post("/bus/out", headers=BEARER, json={"title": "t", "description": "d", "in_reply_to": "nope"})
    assert (r.status_code, r.json()) == (422, {"error": "in_reply_to is not a message"})
    mid = put("question")
    m = out(client, in_reply_to=mid, context="ctx", project=" Atlas ", drive_links=["https://drive.google.com/x"])
    assert (m["direction"], m["in_reply_to"], m["context"], m["text"], m["drive_links"], m["project"]) == (
        "out", mid, "ctx", None, ["https://drive.google.com/x"], "atlas")
    with db.connect() as conn:
        assert conn.execute("SELECT tg_state FROM messages WHERE id = ?", (m["id"],)).fetchone()[0] == "skipped"


def test_framework_errors_are_bus_errors(client: TestClient) -> None:
    for r, status in ((client.get("/bus/nothing", headers=BEARER, params={"q": "SECRETQ"}), 404),
                      (client.get("/bus/out", headers=BEARER, params={"q": "SECRETQ"}), 405)):
        assert r.status_code == status
        assert set(r.json()) == {"error"} and "SECRETQ" not in r.text
        assert r.headers["cache-control"] == "no-store"


def test_server_error_is_a_bus_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object) -> list[object]:
        raise RuntimeError("SECRETQ")

    monkeypatch.setattr(bus, "_query", boom)
    with TestClient(create_app(background=False), raise_server_exceptions=False) as c:
        r = c.get("/bus/in", headers=BEARER)
    assert (r.status_code, r.json()) == (500, {"error": "internal error"})
    assert r.headers["cache-control"] == "no-store"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_logs_hold_no_token_or_query(tmp_path: Path) -> None:
    """A real uvicorn with its access log on: access lines carry the path only."""
    port = free_port()
    env = os.environ | {"ROUTER_DB": str(tmp_path / "live.db"), "ROUTER_BRIDGE_TOKEN": BRIDGE,
                        "ROUTER_TELEGRAM_BOT_TOKEN": "bot-secret", "PYTHONUNBUFFERED": "1"}
    env.pop("ROUTER_TELEGRAM_CHAT_ID", None)
    env.pop("ROUTER_DRIVE_SA_JSON", None)
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                             "--port", str(port)], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        assert httpx.get(f"{base}/bus/in", params={"wait": "0", "r": "CACHEBUST"}, headers=BEARER).status_code == 200
        assert httpx.get(f"{base}/bus/in", headers={"Authorization": "Bearer WRONGTOKEN"}).status_code == 401
    finally:
        proc.terminate()
        output = proc.communicate(timeout=10)[0]
    assert '"GET /bus/in HTTP/1.1" 200' in output
    for leak in (BRIDGE, "WRONGTOKEN", "CACHEBUST", "wait=", "bot-secret"):
        assert leak not in output, leak


def test_out_drive_file_round_trip(client: TestClient) -> None:
    mid = put("question")
    m = out(client, in_reply_to=mid, drive_file={"id": "1reply", "name": "2026-11-06_0920_atlas_re-x.md"})
    assert m["drive_file"] == {"id": "1reply", "name": "2026-11-06_0920_atlas_re-x.md"} and m["source_file"] is None
    assert out(client, drive_file={"id": "1noname"})["drive_file"] == {"id": "1noname", "name": None}
    assert out(client)["drive_file"] is None
    for bad in ({"name": "x.md"}, {"id": ""}, {"id": "1", "name": "x", "url": "u"}, "1reply"):
        r = client.post("/bus/out", headers=BEARER, json={"title": "t", "description": "d", "drive_file": bad})
        assert r.status_code == 422 and set(r.json()) == {"error"}, bad
    with db.connect() as conn:
        stored = conn.execute("SELECT drive_file FROM messages WHERE id = ?", (m["id"],)).fetchone()[0]
    assert stored == '{"id": "1reply", "name": "2026-11-06_0920_atlas_re-x.md"}'
    [listed] = [x for x in client.get("/bus/in", headers=BEARER).json()["messages"] if x["id"] == mid]
    assert listed["source_file"] is None and listed["drive_file"] is None


def test_out_kinds(client: TestClient) -> None:
    info = out(client)
    assert (info["kind"], info["re"], info["url"], info["button"], info["drive_pending"]) == (
        "info", None, None, None, True)
    assert out(client, kind="reply")["kind"] == "info"  # the legacy kind
    for kind in ("confirm", "conflict"):
        assert out(client, kind=kind, re="Deploy the bridge?")["kind"] == kind
    assert out(client, re="r" * 200)["re"] == "r" * 200
    assert out(client, re="  Ship\n the  bridge?\t")["re"] == "Ship the bridge?"  # one line
    assert out(client, re=" \n ")["re"] is None  # nothing left: none, so the card falls back
    action = out(client, kind="action", url="https://drive.google.com/drive/folders/x", description=None)
    assert (action["kind"], action["url"], action["button"], action["description"]) == (
        "action", "https://drive.google.com/drive/folders/x", "Open", None)
    assert out(client, kind="action", url="http://x.test/a?b=c", button="Approve")["button"] == "Approve"
    assert out(client, drive_file={"id": "1f"})["drive_pending"] is False
    bad = [
        {"kind": "action"},  # no url
        {"kind": "action", "url": "ftp://x.test/a"},
        {"kind": "action", "url": "javascript:alert(1)"},
        {"kind": "action", "url": "https://x.test/" + "a" * 2000},
        {"kind": "action", "url": "https://x.test/a b"},
        {"kind": "action", "url": "https://x.test", "button": "b" * 41},
        {"kind": "action", "url": "https://x.test", "button": ""},
        {"kind": "info", "url": "https://x.test"},  # url and button belong to actions
        {"kind": "reply", "url": "https://x.test"},
        {"button": "Open"},
        {"kind": "note"},
        {"kind": None},
        {"description": None},  # an info needs its description
        {"kind": "confirm", "description": None},
        {"re": "r" * 201},
        {"re": 1},
    ]
    for body in bad:
        r = client.post("/bus/out", headers=BEARER, json={"title": "t", "description": "d"} | body)
        assert r.status_code == 422 and set(r.json()) == {"error"}, body
    r = client.post("/bus/out", headers=BEARER, json={"title": "t"})
    assert r.status_code == 422 and "description is required for kind info" in r.json()["error"]


@pytest.mark.parametrize("kind", ["not_delivered", "router"])
def test_router_kinds_are_not_accepted(client: TestClient, kind: str) -> None:
    r = client.post("/bus/out", headers=BEARER, json={"title": "t", "description": "d", "kind": kind})
    assert r.status_code == 422 and f"kind {kind} is set only by the Router" in r.json()["error"]
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_in_messages_have_no_kind(client: TestClient) -> None:
    put("hi", project="atlas")
    [m] = client.get("/bus/in", headers=BEARER).json()["messages"]
    assert (m["kind"], m["url"], m["button"], m["drive_pending"]) == (None, None, None, False)
    assert "undelivered_at" not in m and "tg_state" not in m


def test_old_database_gains_the_new_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An older database: its columns are added on startup and its out messages read as info."""
    monkeypatch.setenv("ROUTER_DB", str(tmp_path / "old.db"))
    with db.connect() as conn:
        conn.executescript(db.SCHEMA)  # the base table, without any added column
        conn.execute("ALTER TABLE messages ADD COLUMN source_file TEXT")
        conn.execute("ALTER TABLE messages ADD COLUMN drive_file TEXT")
        conn.execute("INSERT INTO messages (id, direction, title, description, drive_links, created_at)"
                     " VALUES ('o1', 'out', 't', 'd', '[]', '2026-11-01T00:00:00.000Z')")
        conn.execute("INSERT INTO messages (id, direction, text, drive_links, created_at)"
                     " VALUES ('i1', 'in', 'x', '[]', '2026-11-01T00:00:00.000Z')")
    db.init()
    db.init()  # idempotent
    with db.connect() as conn:
        rows = {r["id"]: db.to_message(r) for r in conn.execute("SELECT * FROM messages")}
    assert (rows["o1"].kind, rows["o1"].re, rows["o1"].button, rows["o1"].drive_pending) == ("info", None, None, True)
    assert (rows["i1"].kind, rows["i1"].drive_pending) == (None, False)
    with db.connect() as conn:  # stored as it was: reply, read as info
        assert conn.execute("SELECT kind FROM messages WHERE id = 'o1'").fetchone()[0] == "reply"


def test_undelivered_is_noted_once_and_stays_queued(client: TestClient) -> None:
    mid, loose = put("deploy it", project="atlas"), put("no project")
    r = client.post("/bus/in/undelivered", headers=BEARER, json={"id": mid, "reason": "no live orchestrator for 5 min"})
    assert (r.status_code, r.json()) == (200, {"noted": True})
    assert client.post("/bus/in/undelivered", headers=BEARER, json={"id": mid, "reason": "again"}).json() == {
        "noted": False}
    assert client.post("/bus/in/undelivered", headers=BEARER, json={"id": loose, "reason": "r"}).json() == {
        "noted": True}
    assert [m["id"] for m in client.get("/bus/in", headers=BEARER).json()["messages"]] == [mid, loose]  # unacked
    with db.connect() as conn:
        outs = [db.to_message(r) for r in conn.execute("SELECT * FROM messages WHERE direction = 'out' ORDER BY rowid")]
    assert [(m.title, m.description, m.project, m.in_reply_to, m.kind) for m in outs] == [
        ("Not delivered: atlas", "no live orchestrator for 5 min", "atlas", mid, "not_delivered"),
        ("Not delivered: no project", "r", None, loose, "not_delivered")]


def test_undelivered_after_delivery_or_for_no_message(client: TestClient) -> None:
    mid = put("x", project="atlas")
    client.post("/bus/in/ack", headers=BEARER, json={"ids": [mid]})
    assert client.post("/bus/in/undelivered", headers=BEARER, json={"id": mid, "reason": "r"}).json() == {
        "noted": False}
    reply = out(client)
    for bad in ({"id": "nope", "reason": "r"}, {"id": reply["id"], "reason": "r"}):
        r = client.post("/bus/in/undelivered", headers=BEARER, json=bad)
        assert (r.status_code, r.json()) == (422, {"error": "id is not an in message"})
    for bad in ({"id": mid}, {"id": mid, "reason": ""}, {"id": mid, "reason": "r" * 1001},
                {"id": mid, "reason": "r", "x": 1}):
        assert client.post("/bus/in/undelivered", headers=BEARER, json=bad).status_code == 422, bad
    assert client.post("/bus/in/undelivered", json={"id": mid, "reason": "r"}).status_code == 401
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE direction = 'out'").fetchone()[0] == 1
