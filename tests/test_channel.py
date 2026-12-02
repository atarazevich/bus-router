"""Live orchestrators: the handshake, heartbeats, bye, GET /bus/live and register."""

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from fastapi.testclient import TestClient

from app import channel, db, drive, registry
from app.drive import Capabilities, Versioned
from app.models import Hello, Message, ProjectEntry, Registry, TeamEntry
from tests.conftest import BRIDGE, registered
from tests.test_bus import put
from tests.test_watcher import http_error

BEARER = {"Authorization": f"Bearer {BRIDGE}"}
T0 = datetime(2026, 11, 6, 13, 5, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.at = T0

    def __call__(self) -> datetime:
        return self.at

    def wait(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def projects() -> None:
    registered(ProjectEntry(name="router", about="The bus.", folder="/Users/o/Projects/router", teams=[]),
               ProjectEntry(name="atlas", about="Atlas.", folder="/Users/o/Projects/atlas"))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(db, "clock", c)
    return c


def hello(client: TestClient, session: str = "s1", project: str | None = "router", role: str = "orchestrator",
          name: str | None = None, cwd: str = "/Users/o/Projects/router") -> dict[str, object]:
    r = client.post("/bus/channel/hello", headers=BEARER, json={
        "session_id": session, "name": name or f"{project}-{session}", "cwd": cwd, "project": project, "role": role})
    assert r.status_code == 200, r.text
    return r.json()


def beat(client: TestClient, session: str, name: str | None = None) -> bool:
    return client.post("/bus/channel/heartbeat", headers=BEARER, json={"session_id": session, "name": name}).json()[
        "live"]


def live(client: TestClient) -> list[tuple[str, str]]:
    return [(x["project"], x["session_id"]) for x in client.get("/bus/live", headers=BEARER).json()["live"]]


def test_routes_need_the_bridge_token(client: TestClient) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}):
        assert client.get("/bus/live", headers=headers).status_code == 401
        for path in ("hello", "heartbeat", "bye", "register", "teams"):
            assert client.post(f"/bus/channel/{path}", headers=headers, json={}).status_code == 401, path


def test_online_counts_the_queue_and_shows_in_live(client: TestClient, clock: Clock) -> None:
    put("one", project="router"), put("two", project="router"), put("other", project="atlas"), put("none")
    acked = put("done", project="router")
    client.post("/bus/in/ack", headers=BEARER, json={"ids": [acked]})
    assert hello(client) == {"status": "online", "project": "router",
                             "text": "You are router, online. 2 queued messages will now arrive as channel events."}
    assert hello(client, session="s9", project="atlas", cwd="/Users/o/Projects/atlas")["text"] == (
        "You are atlas, online. 1 queued message will now arrive as channel events. Call the `teams` tool once with the"
        " teams you have set up now (an empty list if you work alone).")  # atlas has no `teams` key, router has []
    [first, _] = client.get("/bus/live", headers=BEARER).json()["live"]
    assert first == {"project": "atlas", "session_id": "s9", "name": "atlas-s9", "cwd": "/Users/o/Projects/atlas",
                     "heartbeat_at": "2026-11-06T13:05:00Z"}
    with db.connect() as conn:
        conn.execute("DELETE FROM messages")
    assert hello(client, session="s2", project="atlas", cwd="/l")["status"] == "refused"
    assert hello(client)["text"] == "You are router, online. No messages are queued."  # the same session again


def test_second_orchestrator_is_refused_and_noted_once_per_session(client: TestClient, clock: Clock) -> None:
    hello(client, name="router-main")
    clock.wait(60)
    refused = hello(client, session="s2", name="router-b", cwd="/Users/o/Projects/router")
    assert refused["status"] == "refused" and refused["project"] == "router"
    assert refused["text"].startswith(  # type: ignore[union-attr]
        'Refused: router already has a live orchestrator, session "router-main" (id s1), online since 2026-11-06'
        " 13:05 UTC.")
    [note] = outs()  # a Router note: an out message from the Router itself
    assert (note.direction, note.kind, note.project, note.title, note.description) == (
        "out", "router", None, "Second orchestrator refused: router",
        ('Session "router-b" in /Users/o/Projects/router was refused. "router-main" has been live since 2026-11-06'
         " 13:05 UTC."))
    hello(client, session="s2")
    assert len(outs()) == 1  # the same refused session: no second note
    hello(client, session="s3")
    assert len(outs()) == 2
    assert live(client) == [("router", "s1")]


def test_same_session_re_hello_keeps_since_and_refreshes(client: TestClient, clock: Clock) -> None:
    hello(client, name="old-name")
    clock.wait(80)
    assert hello(client, name="new-name")["status"] == "online"  # a restart of the channel in the same session
    clock.wait(80)  # 160 s after the first hello, 80 s after the second: still live
    assert live(client) == [("router", "s1")]
    with db.connect() as conn:
        row = conn.execute("SELECT name, since FROM live").fetchone()
    assert (row["name"], row["since"]) == ("new-name", "2026-11-06T13:05:00.000Z")


def test_heartbeats_keep_it_live_and_silence_expires_it(client: TestClient, clock: Clock) -> None:
    hello(client)
    for _ in range(4):
        clock.wait(30)
        assert beat(client, "s1", name="renamed")
    clock.wait(channel.LIVE_SECONDS - 1)
    assert hello(client, session="s2")["status"] == "refused"
    assert live(client) == [("router", "s1")]
    clock.wait(1)  # 90 s of silence: offline
    assert live(client) == []
    assert hello(client, session="s2")["status"] == "online"
    assert not beat(client, "s1")  # taken over: no longer the live one
    assert beat(client, "s2")
    assert not beat(client, "never-said-hello")


def test_a_heartbeat_after_a_gap_revives_when_nobody_took_over(client: TestClient, clock: Clock) -> None:
    hello(client)
    clock.wait(200)  # the Mac slept
    assert live(client) == []
    assert beat(client, "s1")
    assert live(client) == [("router", "s1")]


def test_bye_frees_the_project_at_once(client: TestClient, clock: Clock) -> None:
    hello(client)
    r = client.post("/bus/channel/bye", headers=BEARER, json={"session_id": "s1"})
    assert (r.status_code, r.json()) == (200, {})
    assert live(client) == []
    assert hello(client, session="s2")["status"] == "online"
    assert not beat(client, "s1")
    assert client.post("/bus/channel/bye", headers=BEARER, json={"session_id": "s1"}).json() == {}  # harmless again
    assert live(client) == [("router", "s2")]


def test_sender_and_unknown_are_not_recorded(client: TestClient, clock: Clock) -> None:
    sender = hello(client, role="sender", cwd="/Users/o/Projects/router/.worktrees/x")
    assert (sender["status"], sender["project"]) == ("sender", "router")
    assert "`send`" in sender["text"]  # type: ignore[operator]
    for kwargs in ({"role": "unknown", "project": None}, {"project": "ghost"}, {"role": "unknown"}):
        reply = hello(client, cwd="/tmp/x", **kwargs)  # type: ignore[arg-type]
        assert (reply["status"], reply["project"], reply["text"]) == ("unknown", None, channel.UNKNOWN), kwargs
    assert channel.UNKNOWN.startswith("Who are you?") and "`register`" in channel.UNKNOWN
    assert "^[a-z0-9-]+$" in channel.UNKNOWN and "CLAUDE.md" in channel.UNKNOWN
    assert live(client) == []


def test_hello_validation(client: TestClient) -> None:
    good = {"session_id": "s1", "name": None, "cwd": "/r", "project": "router", "role": "orchestrator"}
    for bad in ({"project": None}, {"role": "sender", "project": " "}, {"role": "boss"}, {"cwd": "r"},
                {"session_id": ""}, {"x": 1}):
        r = client.post("/bus/channel/hello", headers=BEARER, json=good | bad)
        assert r.status_code == 422 and set(r.json()) == {"error"}, bad
    assert client.post("/bus/channel/hello", headers=BEARER, json=good | {"project": " Router "}).json()[
        "project"] == "router"


def test_simultaneous_hellos_have_one_winner(clock: Clock) -> None:
    sessions = [f"s{i}" for i in range(12)]
    gate = threading.Barrier(len(sessions))
    winners: list[str] = []

    def run(session: str) -> None:
        body = Hello(session_id=session, cwd="/r", project="router", role="orchestrator")
        gate.wait()
        row, _, _ = channel._claim(body, T0)
        if row["session_id"] == session:
            winners.append(session)

    threads = [threading.Thread(target=run, args=(s,)) for s in sessions]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(winners) == 1
    with db.connect() as conn:
        assert [r["session_id"] for r in conn.execute("SELECT session_id FROM live")] == winners


# Register.

FILE = """# The Router's projects. Edit on Drive.
projects:
  - name: router   # the bus
    about: The bus.
    folder: /Users/o/Projects/router

  - name: atlas
    about: Atlas.
    folder: /Users/o/Projects/atlas
# end"""
ENTRY = ProjectEntry(name="comet", about='Comet: the "orbit" viewer.', folder="/Volumes/SSD/comet")
ENTRY_TEXT = ('  - name: "comet"\n    about: "Comet: the \\"orbit\\" viewer."\n'
              '    folder: "/Volumes/SSD/comet"\n')


class ProjectsYaml:
    """projects.yaml (id "y") on a fake Drive: found, downloaded and overwritten in place."""

    def __init__(self, text: str = FILE, can_edit: bool = True) -> None:
        self.text, self.version, self.can_edit = text, 1, can_edit
        self.writes: list[str] = []
        self.fail_update: Exception | None = None
        self.fail_newest: Exception | None = None
        self.download_delay = 0.0
        self.missing = False
        self.stale: str | None = None  # what a download returns after a write (Drive lagging), if set
        self.edits: dict[int, str] = {}  # newest() call number -> the owner's edit just before it
        self.newest_calls = 0

    def newest(self, folder_id: str, name: str) -> Versioned | None:
        assert (folder_id, name) == (registry.FOLDER_ID, "projects.yaml")
        if self.fail_newest:
            raise self.fail_newest
        self.newest_calls += 1
        if self.newest_calls in self.edits:
            self.text, self.version = self.edits[self.newest_calls], self.version + 1
        if self.missing:
            return None
        return Versioned(id="y", version=str(self.version), mimeType="application/x-yaml",
                         capabilities=Capabilities(canEdit=self.can_edit))

    def download(self, file_id: str) -> bytes:
        text = self.stale if self.stale is not None and self.writes else self.text
        time.sleep(self.download_delay)
        return text.encode()

    def update(self, file_id: str, data: bytes, mime_type: str) -> Versioned:
        assert (file_id, mime_type) == ("y", "application/x-yaml")
        if self.fail_update:
            raise self.fail_update
        self.text, self.version = data.decode(), self.version + 1
        self.writes.append(self.text)
        return Versioned(id="y", version=str(self.version))


@pytest.fixture
def drive_yaml(monkeypatch: pytest.MonkeyPatch) -> ProjectsYaml:
    source = ProjectsYaml()
    monkeypatch.setattr(drive, "client", lambda: source)
    return source


def register(client: TestClient, **body: object) -> tuple[int, dict[str, object]]:
    r = client.post("/bus/channel/register", headers=BEARER, json={
        "session_id": "s7", "name": ENTRY.name, "about": ENTRY.about, "folder": ENTRY.folder} | body)
    return r.status_code, r.json()


def outs() -> list[Message]:
    with db.connect() as conn:
        return [db.to_message(r) for r in conn.execute("SELECT * FROM messages ORDER BY id")]


REGISTERED = (200, {"status": "registered", "project": "comet",
                    "text": "Registered as comet. You are going online now."})


def test_register_appends_to_projects_yaml_and_is_live_at_once(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    drive_yaml.stale = FILE  # a read-back would still show the old file: the written text is stored instead
    assert register(client) == REGISTERED
    assert drive_yaml.writes == [FILE + "\n" + ENTRY_TEXT]  # comments and order kept
    stored = registry.Stored.model_validate_json(db.get_state(registry.GOOD_KEY) or "")
    assert (stored.file_id, stored.version) == ("y", "2")  # the version update returned
    assert registry.current().projects[-1] == ENTRY and registry.names() == {"router", "atlas", "comet"}
    assert hello(client, "s7", "comet", cwd=ENTRY.folder)["status"] == "online"
    [m] = outs()
    assert (m.direction, m.kind, m.title, m.description, m.project, m.url, m.button) == (
        "out", "router", "New project registered: comet",
        'Comet: the "orbit" viewer. (/Volumes/SSD/comet)', None, None, None)  # the Router is the source


def test_register_matches_the_items_indent(drive_yaml: ProjectsYaml) -> None:
    drive_yaml.text = "projects:\n- name: a\n  about: A.\n  folder: /a\n"
    assert registry.add(drive_yaml, ENTRY) is None  # type: ignore[arg-type]
    assert drive_yaml.text == "projects:\n- name: a\n  about: A.\n  folder: /a\n" + ENTRY_TEXT.replace("\n  ", "\n")[2:]


def test_register_refuses_taken_and_bad_names(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    assert register(client, name="router") == (422, {"error": "name is in the registry already"})
    assert register(client, folder="/Users/o/Projects/atlas") == (422, {"error": "folder is in the registry already"})
    drive_yaml.text = FILE + "\n" + ENTRY_TEXT.replace("/Volumes/SSD/", "/other/")  # in the file, not read yet
    assert register(client) == (422, {"error": "name is in the registry already"})
    for bad in ({"name": "Harness"}, {"name": "a b"}, {"name": "a_b"}, {"name": ""}, {"name": "a" * 65},
                {"about": ""}, {"about": "two\nlines"}, {"about": "x" * 301}, {"folder": "rel/path"},
                {"folder": ""}, {"session_id": ""}, {"orchestrator": "x"}):
        status, body = register(client, **bad)
        assert status == 422 and set(body) == {"error"}, bad
    assert drive_yaml.writes == [] and outs() == []


def test_register_again_is_registered_once(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    assert register(client) == REGISTERED
    assert register(client, session_id="s8", about="Other words.") == REGISTERED  # a retry after a lost answer
    assert len(drive_yaml.writes) == 1 and len(outs()) == 1


def test_register_of_an_entry_in_the_file_makes_it_live(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    drive_yaml.text = FILE + "\n" + ENTRY_TEXT  # written before, the answer lost, not read yet
    assert register(client) == REGISTERED
    assert drive_yaml.writes == [] and outs() == [] and "comet" in registry.names()


def test_register_starts_over_once_when_the_owner_edits_meanwhile(drive_yaml: ProjectsYaml) -> None:
    edited = FILE.replace("# end", "# end, edited")
    drive_yaml.edits = {2: edited}  # between the first download and the write
    assert registry.add(drive_yaml, ENTRY) is None  # type: ignore[arg-type]
    assert drive_yaml.writes == [edited + "\n" + ENTRY_TEXT]  # the owner's edit is kept
    drive_yaml.text, drive_yaml.writes, drive_yaml.newest_calls = FILE, [], 0
    drive_yaml.edits = {2: FILE + "\n# a", 4: FILE + "\n# b"}  # and again on the second try
    entry = ProjectEntry(name="other", about="O.", folder="/o")
    assert registry.add(drive_yaml, entry) == "changed while writing"  # type: ignore[arg-type]
    assert drive_yaml.writes == []


def action_entry(m: Message) -> list[ProjectEntry]:
    assert m.description is not None
    pasted = yaml.safe_load("projects:\n" + m.description.split("\n\n", 1)[1])  # pastes into projects.yaml as is
    return Registry.model_validate(pasted).projects


@pytest.mark.parametrize("case, reason", [("read-only", "not writable: y"), ("refused", "refused: 403"),
                                          ("flow list", "could not append"), ("missing", "no projects.yaml")])
def test_register_falls_back_to_asking_the_owner(client: TestClient, drive_yaml: ProjectsYaml, case: str,
                                               reason: str) -> None:
    if case == "read-only":
        drive_yaml.can_edit = False
    elif case == "refused":
        drive_yaml.fail_update = http_error(403)
    elif case == "missing":
        drive_yaml.missing = True
    else:
        drive_yaml.text = "projects: [{name: router, about: The bus., folder: /Users/o/Projects/router}]\n"
    status, body = register(client)
    assert (status, body["status"], body["project"]) == (200, "action", None)
    assert f"({reason})" in str(body["text"]) and "Ada has been asked" in str(body["text"])
    assert drive_yaml.writes == [] and "comet" not in registry.names()
    [m] = outs()
    assert (m.kind, m.title, m.project, m.button) == ("action", "New project: comet", None, "Open router-inbox")
    assert m.url == "https://drive.google.com/drive/folders/root_folder"
    assert m.description is not None and m.description.startswith(f"The Router could not add it ({reason}).")
    assert action_entry(m) == [ENTRY] and ENTRY_TEXT in m.description


def test_register_passing_drive_error_is_503(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    drive_yaml.fail_update = http_error(503)
    status, body = register(client)
    assert status == 503 and "try again" in str(body["error"])
    drive_yaml.fail_update, drive_yaml.fail_newest = None, http_error(429)
    assert register(client)[0] == 503
    assert outs() == [] and drive_yaml.writes == []


def test_registrations_are_serialized(drive_yaml: ProjectsYaml) -> None:
    drive_yaml.download_delay = 0.05  # without the lock, every add would read the same old file
    entries = [ProjectEntry(name=f"p{i}", about=f"P{i}.", folder=f"/p/{i}") for i in range(6)]
    gate = threading.Barrier(len(entries))

    def run(entry: ProjectEntry) -> None:
        gate.wait()
        assert registry.add(drive_yaml, entry) is None  # type: ignore[arg-type]

    threads = [threading.Thread(target=run, args=(e,)) for e in entries]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(drive_yaml.writes) == 6
    assert {p.name for p in registry.parse(drive_yaml.text.encode()).projects} == {"router", "atlas"} | {
        e.name for e in entries}
    assert registry.names() == {"router", "atlas"} | {e.name for e in entries}


# Teams.

BACKEND = TeamEntry(name="atlas-backend", owns="app/, bridge/", status="active", schedule="nightly")
UI = TeamEntry(name="atlas.ui_2", owns='ui/ ("the app")', status="paused")
BACKEND_TEXT = ('    teams:\n      - name: "atlas-backend"\n        owns: "app/, bridge/"\n        status: "active"\n'
                '        schedule: "nightly"\n')


def team_dict(**over: object) -> dict[str, object]:
    return {"name": "atlas-backend", "owns": "app/", "status": "active"} | over


def test_teams_schema() -> None:
    def entry(teams: object) -> ProjectEntry:
        return ProjectEntry.model_validate({"name": "a", "about": "A.", "folder": "/a", "teams": teams})

    assert ProjectEntry.model_validate({"name": "a", "about": "A.", "folder": "/a"}).teams is None
    assert entry([]).teams == []
    assert entry([team_dict(schedule="09:00 daily"), team_dict(name="B.c_d-1", status="paused")]).teams == [
        TeamEntry(name="atlas-backend", owns="app/", status="active", schedule="09:00 daily"),
        TeamEntry(name="B.c_d-1", owns="app/", status="paused")]
    for bad in ([team_dict(name="a b")], [team_dict(name="")], [team_dict(name="x" * 65)], [team_dict(owns="")],
                [team_dict(owns="two\nlines")], [team_dict(owns="x" * 201)], [team_dict(status="gone")],
                [team_dict(schedule="x" * 101)], [team_dict(schedule="a\nb")], [team_dict(extra="x")],
                [{"name": "x", "owns": "y"}], [team_dict(), team_dict()],
                [team_dict(name=f"t{i}") for i in range(21)], "atlas-backend", {"name": "x"}):
        with pytest.raises(ValueError):
            entry(bad)
    assert len(entry([team_dict(name=f"t{i}") for i in range(20)]).teams or []) == 20


def test_projects_omit_absent_teams(client: TestClient) -> None:
    registered(ProjectEntry(name="router", about="The bus.", folder="/r", teams=[BACKEND, UI]),
               ProjectEntry(name="atlas", about="Atlas.", folder="/l"),
               ProjectEntry(name="solo", about="Solo.", folder="/s", teams=[]))
    assert client.get("/bus/projects", headers=BEARER).json() == {"projects": [
        {"name": "router", "about": "The bus.", "folder": "/r", "teams": [
            {"name": "atlas-backend", "owns": "app/, bridge/", "status": "active", "schedule": "nightly"},
            {"name": "atlas.ui_2", "owns": 'ui/ ("the app")', "status": "paused"}]},
        {"name": "atlas", "about": "Atlas.", "folder": "/l"},
        {"name": "solo", "about": "Solo.", "folder": "/s", "teams": []}]}
    assert [p.teams for p in registry.current().projects] == [[BACKEND, UI], None, []]  # the stored list keeps them


def post_teams(client: TestClient, teams: list[TeamEntry], session: str = "s1",
               project: str = "router") -> tuple[int, dict[str, object]]:
    r = client.post("/bus/channel/teams", headers=BEARER, json={
        "session_id": session, "project": project, "teams": [t.model_dump() for t in teams]})
    return r.status_code, r.json()


def test_teams_replaced_in_place(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    hello(client)
    assert post_teams(client, [BACKEND]) == (200, {
        "status": "updated", "text": "projects.yaml now lists the teams of router: atlas-backend."})
    with_backend = FILE.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n" + BACKEND_TEXT)
    assert drive_yaml.writes == [with_backend]  # comments, blank lines and atlas kept
    assert registry.current().projects[0].teams == [BACKEND] and outs() == []  # live at once; no note, no card

    assert post_teams(client, [UI, BACKEND])[0] == 200  # the old block is replaced, not added to
    ui_text = '      - name: "atlas.ui_2"\n        owns: "ui/ (\\"the app\\")"\n        status: "paused"\n'
    assert drive_yaml.text == FILE.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n" + BACKEND_TEXT[
        :11] + ui_text + BACKEND_TEXT[11:])
    assert post_teams(client, []) == (200, {
        "status": "updated", "text": "projects.yaml now lists the teams of router: none (you work alone)."})
    assert drive_yaml.text == FILE.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n    teams: []\n")

    assert registry.add(drive_yaml, ENTRY) is None  # type: ignore[arg-type]  # a registration keeps them
    hello(client, "s9", "atlas", cwd="/Users/o/Projects/atlas")
    assert post_teams(client, [BACKEND], "s9", "atlas")[0] == 200  # the last entry, before the trailing comment
    assert [p.teams for p in registry.parse(drive_yaml.text.encode()).projects] == [[], [BACKEND], None]
    assert drive_yaml.text.endswith('/Users/o/Projects/atlas\n' + BACKEND_TEXT + "# end\n" + ENTRY_TEXT)
    assert [p.teams for p in registry.current().projects] == [[], [BACKEND], None]


def test_teams_block_in_other_shapes_is_replaced(drive_yaml: ProjectsYaml) -> None:
    drive_yaml.text = ("projects:\n- name: a\n  teams:   # who\n  - name: old\n    owns: x\n    status: active\n"
                       "  # between\n\n  - {name: older, owns: y, status: paused}\n  about: A.  # after teams\n"
                       "  folder: /a\n- name: b\n  about: B.\n  folder: /b\n")
    assert registry.set_teams(drive_yaml, "a", [UI]) is None  # type: ignore[arg-type]
    assert drive_yaml.text == ("projects:\n- name: a\n  about: A.  # after teams\n  folder: /a\n  teams:\n"
                               '    - name: "atlas.ui_2"\n      owns: "ui/ (\\"the app\\")"\n'
                               '      status: "paused"\n- name: b\n  about: B.\n  folder: /b\n')
    drive_yaml.text = "projects: [{name: a, about: A., folder: /a}]\n"  # flow style: not edited
    assert registry.set_teams(drive_yaml, "a", [BACKEND]) == "could not edit"  # type: ignore[arg-type]
    assert len(drive_yaml.writes) == 1


def test_same_teams_are_unchanged_and_not_written(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    hello(client)
    drive_yaml.text = FILE.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n" + BACKEND_TEXT)
    assert post_teams(client, [BACKEND]) == (200, {"status": "unchanged",  # the file has them, the poll not yet
                                                   "text": "projects.yaml already lists these teams for router."})
    assert drive_yaml.writes == [] and registry.current().projects[0].teams == [BACKEND]  # and that list is current
    registered(ProjectEntry(name="router", about="The bus.", folder="/Users/o/Projects/router", teams=[UI]))
    drive_yaml.text = FILE.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n    teams: []\n")
    assert post_teams(client, [UI])[1]["status"] == "updated"  # a stale stored list does not answer
    assert registry.current().projects[0].teams == [UI]


def test_duplicate_keys_are_invalid() -> None:
    for text in ("projects: []\nprojects: []\n",
                 "projects:\n- name: a\n  about: A.\n  folder: /a\n  teams: []\n  'teams': []\n",
                 "projects:\n- {name: a, about: A., folder: /a, teams: [{name: x, owns: y, status: active,"
                 " name: z}]}\n"):
        with pytest.raises(ValueError, match="duplicate key"):
            registry.parse(text.encode())
    assert registry.parse(b"projects:\n- name: a\n  about: A.\n  folder: /a\n").projects[0].name == "a"


@pytest.mark.parametrize("key", ['"teams":', "'teams':", "teams :"])
def test_a_quoted_or_spaced_teams_key_is_replaced(drive_yaml: ProjectsYaml, key: str) -> None:
    drive_yaml.text = f"projects:\n- name: a\n  about: A.\n  {key}\n  - name: old\n    owns: x\n    status: active\n" \
                      "  folder: /a\n"
    assert registry.set_teams(drive_yaml, "a", []) is None  # type: ignore[arg-type]
    assert drive_yaml.text == "projects:\n- name: a\n  about: A.\n  folder: /a\n  teams: []\n"


def test_items_are_counted_in_the_projects_list_only() -> None:
    lines = ("# - not this\nother:\n  - x\nprojects:   # here\n\n    - name: a\n      teams:\n"
             "    - name: b\n").splitlines()
    assert registry._items(lines) == ("    ", [5, 7])
    assert registry._items(["projects: []"]) == ("  ", [])


def test_teams_only_from_the_live_session(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    assert post_teams(client, [BACKEND]) == (409, {"error": "this session is not the live orchestrator of router"})
    hello(client)
    assert post_teams(client, [BACKEND], session="s2")[0] == 409
    assert post_teams(client, [BACKEND], project="atlas")[0] == 409
    assert post_teams(client, [BACKEND, BACKEND])[0] == 422
    assert drive_yaml.writes == []


def test_teams_start_over_once_when_the_file_changes(drive_yaml: ProjectsYaml) -> None:
    edited = FILE.replace("# end", "# end, edited")
    drive_yaml.edits = {2: edited}  # between the first download and the write
    assert registry.set_teams(drive_yaml, "router", [BACKEND]) is None  # type: ignore[arg-type]
    assert drive_yaml.writes == [edited.replace("/Users/o/Projects/router\n", "/Users/o/Projects/router\n" +
                                                BACKEND_TEXT)]
    drive_yaml.writes, drive_yaml.newest_calls = [], 0
    drive_yaml.edits = {2: FILE + "\n# a", 4: FILE + "\n# b"}
    assert registry.set_teams(drive_yaml, "router", [UI]) == "changed while writing"  # type: ignore[arg-type]
    assert drive_yaml.writes == []


def test_teams_failures_are_503(client: TestClient, drive_yaml: ProjectsYaml) -> None:
    hello(client)
    drive_yaml.can_edit = False
    assert post_teams(client, [BACKEND]) == (503, {"error": "not writable: y"})
    drive_yaml.can_edit, drive_yaml.fail_update = True, http_error(503)
    status, body = post_teams(client, [BACKEND])
    assert status == 503 and "try again" in str(body["error"])
    assert drive_yaml.writes == [] and outs() == [] and registry.current().projects[0].teams == []
