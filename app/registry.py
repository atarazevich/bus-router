"""The project registry, router-inbox/projects.yaml (docs/api.md "Projects").

The owner's tools cannot edit a Drive file in place: each edit makes a new projects.yaml and trashes the old one, so
the id changes. Every POLL_SECONDS one files.list call finds the newest non-trashed projects.yaml directly in
router-inbox, with its id and version; an (id, version) pair not seen yet is downloaded and validated. A valid one
replaces the list in the database (with its pair), so a restart starts from the last good list. An invalid one is
ignored: the reason is logged and the owner gets one Router note per bad pair. The bad pair is stored once the note is
stored (a failed note is retried on the next poll), only to keep a restart from noting it again: within a process it
is not downloaded again, but after a restart it is validated once more, so a file the current rules accept (e.g.
after a schema change) is taken. A failed read (network, no file found) keeps
the last good list and is logged once per outage.

`add` appends a registered project to the newest projects.yaml in place (the service account has writer on it) and
makes the result the current list at once; `set_teams` replaces one entry's `teams` the same way. Reads and writes
hold one lock, so edits are serialized and the poll never stores an older list over a newer one.
"""

import asyncio
import json
import re
import threading
from collections.abc import Callable, Hashable
from typing import NamedTuple

import requests
import yaml
from pydantic import ValidationError

from app import bus, config, db, drive, log
from app.drive import GoogleDrive, Versioned
from app.models import ProjectEntry, Registry, TeamEntry

FOLDER_ID = config.setting("ROUTER_DRIVE_ROOT")  # router-inbox
NAME = "projects.yaml"
POLL_SECONDS = 60
GOOD_KEY = "registry"  # JSON {"file_id", "version", "projects"}: the last good list
BAD_KEY = "registry_bad_version"  # "<file id> <version>" of the last file found invalid (and noted)

_bad_seen: str | None = None  # the pair this process found invalid: not downloaded again
_lock = threading.Lock()  # one tick, add or set_teams at a time
PROJECTS = re.compile(r"""^(projects|"projects"|'projects') *:""")  # the top-level key
ITEM = re.compile(r"( *)- ")  # a list item and its indent


class Invalid(NamedTuple):
    """A projects.yaml version found invalid and not noted yet: `pair` is "<file id> <version>"."""

    pair: str
    text: str  # the note's description


class Stored(Registry):
    file_id: str = ""  # empty in a list stored before the registry was found by name
    version: str


class _UniqueKeys(yaml.SafeLoader):
    """safe_load that rejects a key repeated in one mapping (safe_load keeps the last, so an edit could miss one)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        seen: set[object] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):
                if key in seen:
                    raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep)


def parse(raw: bytes) -> Registry:
    """The validated list. ValueError with a short reason (never the file's content) when it is invalid."""
    try:
        data = yaml.load(raw, Loader=_UniqueKeys)  # noqa: S506 (a SafeLoader)
    except yaml.YAMLError as e:
        raise ValueError(f"not valid YAML ({getattr(e, 'problem', None) or type(e).__name__})") from None
    try:
        return Registry.model_validate(data)
    except ValidationError as e:
        raise ValueError("; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'file'}: {err['msg']}" for err in e.errors())) from None


def _stored() -> Stored | None:
    """The stored list, or None when there is none or the current rules reject it (stored under an older schema):
    then the next tick reads the file again."""
    value = db.get_state(GOOD_KEY)
    if not value:
        return None
    try:
        return Stored.model_validate_json(value)
    except ValidationError:
        log.event("registry.stored_invalid")
        return None


def names() -> set[str]:
    """The project names in the current registry."""
    return {p.name for p in current().projects}


def current() -> Registry:
    """The last good list; empty until one has been read."""
    stored = _stored()
    return Registry(projects=stored.projects if stored else [])


class Taken(ValueError):
    """The name or folder belongs to another project in the registry."""


class Present(Exception):
    """The entry's name is in the registry already, with the same folder: registered before."""


class Unchanged(Exception):
    """The project has these teams in the registry already."""


def tick(source: GoogleDrive) -> Invalid | None:
    """Read a new version, if any. Returns an invalid one not noted yet; the caller notes it, then calls noted()."""
    with _lock:
        return _tick(source)


def _tick(source: GoogleDrive) -> Invalid | None:
    found = source.newest(FOLDER_ID, NAME)  # before the download: a later edit shows up as a newer pair
    if found is None:
        raise FileNotFoundError(f"no {NAME} in router-inbox")
    global _bad_seen
    pair = f"{found.id} {found.version}"
    stored = _stored()
    if stored and (stored.file_id, stored.version) == (found.id, found.version) or _bad_seen == pair:
        return None
    try:
        registry = parse(source.download(found.id))
    except ValueError as e:
        _bad_seen = pair
        noted = db.get_state(BAD_KEY) == pair  # noted before a restart: no second note
        log.event("registry.invalid", file_id=found.id, version=found.version, reason=str(e), noted=noted)
        if noted:
            return None
        return Invalid(pair, f"File {found.id}, version {found.version}: {e}. The Router keeps the last good list.")
    _store(found, registry.projects)
    return None


def noted(pair: str) -> None:
    """The note for this invalid pair is stored: no second one, also after a restart."""
    db.set_state(BAD_KEY, pair)


def forget(pair: str) -> None:
    """The note could not be stored: the next tick reads the pair again and returns it once more."""
    global _bad_seen
    with _lock:
        if _bad_seen == pair:
            _bad_seen = None


def _store(found: Versioned, projects: list[ProjectEntry]) -> None:
    db.set_state(GOOD_KEY, Stored(file_id=found.id, version=found.version, projects=projects).model_dump_json())
    log.event("registry.updated", file_id=found.id, version=found.version, projects=[p.name for p in projects])


def _q(value: str) -> str:
    """A JSON string is a YAML double-quoted scalar."""
    return json.dumps(value, ensure_ascii=False)


def entry_yaml(entry: ProjectEntry, indent: str = "  ") -> str:
    """The projects.yaml item, every value quoted."""
    return (f"{indent}- name: {_q(entry.name)}\n{indent}  about: {_q(entry.about)}\n"
            f"{indent}  folder: {_q(entry.folder)}\n")


def teams_yaml(teams: list[TeamEntry], indent: str) -> str:
    """An entry's `teams` key at the entry's key indent, every value quoted."""
    if not teams:
        return f"{indent}teams: []\n"
    lines = [f"{indent}teams:\n"]
    for team in teams:
        lines += [f"{indent}  {'  ' if i else '- '}{k}: {_q(v)}\n"
                  for i, (k, v) in enumerate(team.model_dump().items())]
    return "".join(lines)


def _filler(line: str) -> bool:
    return not line.strip() or line.lstrip().startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _items(lines: list[str]) -> tuple[str, list[int]]:
    """The indent of the `projects:` list's items and the line numbers where they start; ("  ", []) when none."""
    item: str | None = None
    starts: list[int] = []
    inside = False
    for i, line in enumerate(lines):
        if not inside:
            inside = bool(PROJECTS.match(line))
        elif item is None:
            if match := ITEM.match(line):
                item = match.group(1)
                starts.append(i)
        elif line.startswith(item + "- "):
            starts.append(i)
    return ("  " if item is None else item), starts


TEAMS_KEY = r"""(teams|"teams"|'teams') *:"""


def with_teams(text: str, index: int, teams: list[TeamEntry]) -> str | None:
    """The text with the index-th project's `teams` block removed and the new one added at the end of that entry;
    None when the items cannot be found. The caller checks the result parses as intended."""
    lines = text.splitlines(keepends=True)
    item, starts = _items(lines)
    if index >= len(starts):
        return None
    start = starts[index]
    stop = starts[index + 1] if index + 1 < len(starts) else len(lines)
    key = " " * len(re.match(r" *- +", lines[start]).group())  # type: ignore[union-attr]
    end = start + 1  # after the entry's last line of content
    for i in range(start + 1, stop):
        if not _filler(lines[i]):
            if _indent(lines[i]) <= len(item):
                break
            end = i + 1
    for i in range(start + 1, end):
        if re.match(key + TEAMS_KEY, lines[i]):
            last = i + 1
            for j in range(i + 1, end):
                if _filler(lines[j]):
                    continue
                if _indent(lines[j]) <= len(key) and not lines[j].startswith(key + "- "):
                    break
                last = j + 1
            del lines[i:last]
            end -= last - i
            break
    if not lines[end - 1].endswith("\n"):  # the entry ends the file
        lines[end - 1] += "\n"
    lines.insert(end, teams_yaml(teams, key))
    return "".join(lines)


def check_free(projects: list[ProjectEntry], entry: ProjectEntry) -> None:
    """Raises Present when the entry's name is in the list with the same folder, Taken when its name or folder
    belongs to another project."""
    if any((p.name, p.folder) == (entry.name, entry.folder) for p in projects):
        raise Present
    for key in ("name", "folder"):
        if getattr(entry, key) in {getattr(p, key) for p in projects}:
            raise Taken(f"{key} is in the registry already")


# edit(text, projects of the newest file) -> (new text, the list it must parse to), or None when it cannot be made.
Edit = Callable[[str, list[ProjectEntry]], tuple[str, list[ProjectEntry]] | None]


def _edit(source: GoogleDrive, edit: Edit, fail: str) -> Versioned | str:
    """Call with _lock held. Apply the edit to the newest projects.yaml in place, check the result parses to the list
    the edit intends, write it and make it the current list. Returns the written version, or the reason nothing was
    written (`fail` when the file cannot be read or the edit not made). Present or Unchanged from the edit make the
    file's list current and propagate; any other Drive error propagates (a passing one: the caller may retry)."""
    for _ in range(2):  # the file changed between the download and the write: once more from the fresh one
        found = source.newest(FOLDER_ID, NAME)
        if found is None:
            return f"no {NAME}"
        raw = source.download(found.id)
        try:
            old = parse(raw).projects
            text = raw.decode()
        except (ValueError, UnicodeDecodeError):
            return fail
        try:
            edited = edit(text, old)
        except (Present, Unchanged):
            _store(found, old)
            raise
        if not found.capabilities.canEdit:
            return f"not writable: {found.id}"
        if edited is None:
            return fail
        new, intended = edited
        try:
            projects = parse(new.encode()).projects
        except ValueError:
            return fail
        if projects != intended:
            return fail
        again = source.newest(FOLDER_ID, NAME)
        if again is None or (again.id, again.version) != (found.id, found.version):
            continue
        try:
            written = source.update(found.id, new.encode(), found.mimeType or "application/x-yaml")
        except requests.HTTPError as e:
            if drive.permanent(e) and e.response is not None:
                return f"refused: {e.response.status_code}"
            raise
        _store(written, projects)  # what was written, validated above: no read-back
        return written
    return "changed while writing"


def add(source: GoogleDrive, entry: ProjectEntry) -> str | None:
    """Append the entry at the end of the newest projects.yaml, keeping the rest (comments included), and make the
    written list the current one. None when added; else the reason nothing was written. Raises Present or Taken
    (check_free) for what the file has already, Present after making that list current; any other Drive error
    propagates (a passing one: the caller may retry)."""
    def append(text: str, old: list[ProjectEntry]) -> tuple[str, list[ProjectEntry]]:
        check_free(old, entry)
        return ((text if text.endswith("\n") else text + "\n") + entry_yaml(entry, _items(text.splitlines())[0]),
                [*old, entry])

    with _lock:
        written = _edit(source, append, "could not append")
    if isinstance(written, str):
        return written
    log.event("registry.added", file_id=written.id, version=written.version, project=entry.name)
    return None


def set_teams(source: GoogleDrive, project: str, teams: list[TeamEntry]) -> str | None:
    """Replace the project's `teams` in the newest projects.yaml in place (comments and every other entry kept) and
    make the written list the current one. None when written; else the reason nothing was written. Raises Unchanged
    when the newest file has these teams for the project already; any other Drive error propagates."""
    def replace(text: str, old: list[ProjectEntry]) -> tuple[str, list[ProjectEntry]] | None:
        index = next((i for i, p in enumerate(old) if p.name == project), None)
        if index is None:
            return None
        if old[index].teams == teams:
            raise Unchanged
        new = with_teams(text, index, teams)
        return None if new is None else (new, [*old[:index], old[index].model_copy(update={"teams": teams}),
                                               *old[index + 1:]])

    with _lock:
        written = _edit(source, replace, "could not edit")
    if isinstance(written, str):
        return written
    log.event("registry.teams", file_id=written.id, version=written.version, project=project,
              teams=[t.name for t in teams])
    return None


async def run() -> None:
    async def step() -> None:
        invalid = await asyncio.to_thread(tick, drive.client())
        if invalid:
            stored = await bus.note(f"{NAME} is invalid", invalid.text)
            await asyncio.to_thread(noted if stored else forget, invalid.pair)

    await drive.poll("registry", POLL_SECONDS, step)
