"""The data contract of docs/api.md. Strict: unknown fields are rejected."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, field_validator,
                      model_validator)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Out(BaseModel):
    """Base of API responses that are not stored models: no unknown fields, built from stored (lax) values."""

    model_config = ConfigDict(extra="forbid")


# Strict mode rejects ISO strings for datetimes in request bodies, so timestamps parse laxly.
Timestamp = Annotated[datetime, Field(strict=False)]


def encodable(value: object) -> object:
    """A lone surrogate ("\\ud800") parses from JSON but cannot be stored as UTF-8. Checks a str or a list of str."""
    for text in value if isinstance(value, list) else [value]:
        if isinstance(text, str):
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("not valid Unicode text") from None
    return value


# The bus (docs/api.md "Bus").

PROJECT_MAX = 64


def norm_project(value: str | None) -> str | None:
    """Trimmed and lowercased; empty means no project."""
    if value is None:
        return None
    value = value.strip().lower()
    if len(value) > PROJECT_MAX:
        raise ValueError(f"project is longer than {PROJECT_MAX} characters")
    return value or None


Project = Annotated[str | None, AfterValidator(norm_project)]


class BusBody(Strict):
    @field_validator("*")
    @classmethod
    def encodable(cls, value: object) -> object:
        return encodable(value)


class FileRef(Strict):
    """A Drive file: `source_file` of an `in` message (the to-router file), `drive_file` of an `out` message
    (the from-router reply file, written by the router session). `name` may be null on a drive_file.
    No limits here: stored rows must always read back (a Drive name can be any length)."""

    id: str
    name: str | None = None


class FileRefIn(BusBody):
    """`drive_file` as POST /bus/out accepts it."""

    id: str = Field(min_length=1, max_length=200)
    name: str | None = Field(default=None, max_length=500)


# Kinds of an `out` message (docs/api.md "Message"). The Router alone sets ROUTER_KINDS. The legacy `reply` is info.
Kind = Literal["info", "action", "confirm", "conflict", "not_delivered", "router"]
ROUTER_KINDS = ("not_delivered", "router")
RE_MAX = 200


def legacy_kind(value: object) -> object:
    return "info" if value == "reply" else value


def one_line(value: str | None) -> str | None:
    """Whitespace, newlines included, collapsed to single spaces; nothing left means none."""
    if value is None:
        return None
    return " ".join(value.split()) or None


class Message(Strict):
    id: str
    direction: Literal["in", "out"]
    project: str | None
    text: str | None
    title: str | None
    description: str | None
    context: str | None
    drive_links: list[str]
    created_at: Timestamp
    delivered_at: Timestamp | None
    read_at: Timestamp | None
    in_reply_to: str | None
    source_file: FileRef | None
    drive_file: FileRef | None
    kind: Annotated[Kind | None, BeforeValidator(legacy_kind)]  # out messages only
    re: str | None  # out: what this message answers, in one line
    url: str | None  # kind action
    button: str | None  # kind action
    drive_pending: bool  # an out message whose from-router file is not written yet (no drive_file)
    via: Literal["drive", "telegram"] | None  # in messages only: where it came from
    answer_to: str | None = None  # GET /bus/in: the title of the message it answers (a join, not stored)


class Messages(Out):
    messages: list[Message]


class Acked(Out):
    acked: int


class InAck(BusBody):
    """POST /bus/in/ack. `project` fills the project of those in messages that have none."""

    ids: list[str]
    project: Project = None


class OutPost(BusBody):
    """POST /bus/out: a project's message to the owner, by what it needs from the owner (kind); kind action is behind a link.
    The Router's own messages (ROUTER_KINDS) are built with model_construct, unvalidated."""

    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    context: str | None = Field(default=None, max_length=20000)
    drive_links: list[Annotated[str, Field(max_length=500)]] = Field(default_factory=list, max_length=20)
    project: Project = None
    in_reply_to: str | None = None
    drive_file: FileRefIn | None = None
    kind: Annotated[Kind, BeforeValidator(legacy_kind)] = "info"
    re: Annotated[str | None, AfterValidator(one_line)] = Field(default=None, max_length=RE_MAX)
    url: str | None = Field(default=None, max_length=2000, pattern=r"^https?://\S+$")
    button: str | None = Field(default=None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def by_kind(self) -> "OutPost":
        if self.kind in ROUTER_KINDS:
            raise ValueError(f"kind {self.kind} is set only by the Router")
        if self.kind != "action":
            if self.description is None:
                raise ValueError(f"description is required for kind {self.kind}")
            if self.url is not None or self.button is not None:
                raise ValueError("url and button are for kind action only")
        elif self.url is None:
            raise ValueError("url is required for kind action")
        else:
            self.button = self.button or "Open"
        return self


class Undelivered(BusBody):
    """POST /bus/in/undelivered: the bridge could not deliver an `in` message in time."""

    id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)


class Noted(Out):
    noted: bool


ConsentReason = Literal["missing", "expires_soon", "invalid"]
GoogleClient = Literal["desktop", "device"]  # the OAuth client that issued a refresh token: only it can refresh it


class GoogleToken(BusBody):
    """POST /bus/google/token: a new refresh token from the bridge's consent; expires_in in seconds, null: unknown
    (7 days); client: the one that issued it, desktop (loopback) by default or device (device flow)."""

    refresh_token: str = Field(min_length=1, max_length=2048)
    expires_in: int | None = Field(default=None, ge=0)
    client: GoogleClient = "desktop"


class Consent(Out):
    """GET /bus/google/consent: whether the Mac should run a new consent, and why."""

    due: bool
    reason: ConsentReason | None
    expires_at: datetime | None


class Accepted(Out):
    """202: taken; the work happens in the background."""


# The registry (docs/api.md "Projects") and the last message (docs/api.md "Last message").

PROJECT_NAME = r"^[a-z0-9-]+$"


ONE_LINE = r"^[^\r\n]+$"
TEAMS_MAX = 20


class TeamEntry(BusBody):
    """One of a project's teams, as its orchestrator states it (BusBody: it also arrives in POST /bus/channel/teams)."""

    name: str = Field(max_length=64, pattern=r"^[A-Za-z0-9._-]+$")  # the team's session name
    owns: str = Field(max_length=200, pattern=ONE_LINE)
    status: Literal["active", "paused"]
    schedule: str | None = Field(default=None, max_length=100, pattern=ONE_LINE, exclude_if=lambda v: v is None)


def unique_names(teams: list[TeamEntry]) -> list[TeamEntry]:
    names = [t.name for t in teams]
    if len(set(names)) < len(names):
        raise ValueError("duplicate team name")
    return teams


Teams = Annotated[list[TeamEntry], Field(max_length=TEAMS_MAX), AfterValidator(unique_names)]


class ProjectEntry(Strict):
    """A registry item: the project, one line about it, its folder on the Mac and, once its orchestrator has said,
    its teams ([]: it works alone; absent: not said yet, and left out of the JSON)."""

    name: str = Field(min_length=1, pattern=PROJECT_NAME)
    about: str = Field(min_length=1)
    folder: str = Field(min_length=1, pattern=r"^/")  # an absolute path
    teams: Teams | None = Field(default=None, exclude_if=lambda v: v is None)


class Registry(Strict):
    projects: list[ProjectEntry]

    @model_validator(mode="after")
    def unique(self) -> "Registry":
        for key in ("name", "folder"):
            values = [getattr(p, key) for p in self.projects]
            if len(set(values)) < len(values):
                raise ValueError(f"duplicate {key}")
        return self


# Live orchestrators (docs/api.md "Live orchestrators").

SessionId = Annotated[str, Field(min_length=1, max_length=200)]
SessionName = Annotated[str | None, Field(default=None, max_length=200)]
Folder = Annotated[str, Field(min_length=1, max_length=1000, pattern=r"^/")]


class Hello(BusBody):
    """POST /bus/channel/hello: a channel server announces its session. The channel picks the role from the folder."""

    session_id: SessionId
    name: SessionName = None
    cwd: Folder
    project: Project = None
    role: Literal["orchestrator", "sender", "unknown"]

    @model_validator(mode="after")
    def has_project(self) -> "Hello":
        if self.role != "unknown" and self.project is None:
            raise ValueError(f"project is required for role {self.role}")
        return self


class HelloReply(Out):
    status: Literal["online", "refused", "sender", "unknown"]
    project: str | None
    text: str  # shown in the session as a channel event


class Heartbeat(BusBody):
    session_id: SessionId
    name: SessionName = None


class HeartbeatReply(Out):
    live: bool


class Bye(BusBody):
    session_id: SessionId


class Register(BusBody):
    """POST /bus/channel/register: an unknown folder names itself."""

    session_id: SessionId
    name: str = Field(min_length=1, max_length=PROJECT_MAX, pattern=PROJECT_NAME)
    about: str = Field(min_length=1, max_length=300, pattern=r"^[^\r\n]+$")  # one line
    folder: Folder


class Registered(Out):
    status: Literal["registered", "action"]
    project: str | None  # the name when registered
    text: str  # the tool's result in the session


class TeamsPost(BusBody):
    """POST /bus/channel/teams: the live orchestrator replaces its project's teams."""

    session_id: SessionId
    project: str = Field(min_length=1, max_length=PROJECT_MAX, pattern=PROJECT_NAME)
    teams: Teams


class TeamsReply(Out):
    status: Literal["updated", "unchanged"]
    text: str  # the tool's result in the session


class LiveSession(Out):
    project: str
    session_id: str
    name: str | None
    cwd: str
    heartbeat_at: datetime


class LiveSessions(Out):
    live: list[LiveSession]


class LastPost(BusBody):
    """POST /bus/last: an orchestrator's last message (sent by hooks/last_message.py)."""

    project: str = Field(min_length=1, max_length=PROJECT_MAX)
    session: str = Field(max_length=200)
    text: str = Field(min_length=1, max_length=1_000_000)
    at: Annotated[AwareDatetime, Field(strict=False)]
