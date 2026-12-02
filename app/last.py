"""The last message of each registered orchestrator, written to router-inbox/last/<project>.md (docs/api.md
"Last message").

POST /bus/last puts a message here and returns. The writer keeps only the newest message per project, by `at`:
a message older than one already taken (pending, being written or written) is ignored, so a slow post of an older
turn never overwrites a newer one. It writes what is pending, then rests INTERVAL seconds, so a file is written at
most once per INTERVAL, including when messages arrive during a write. On each write the service account lists
last/, finds the file by name and overwrites it in place. It cannot create files, so a missing file is created with
the message as the owner, through the owner's OAuth grant (app.oauth, scope drive.file); the next write finds it. Without a
usable grant the create is logged and dropped; the project's next message tries again. Nothing is sent to the owner.
A write or create that fails for a passing reason is retried after the rest, unless a newer message replaced it; a
refusal is logged and dropped. Pending messages are lost on restart.
"""

import asyncio
from datetime import datetime
from enum import Enum
from zoneinfo import ZoneInfo

import httpx

from app import config, drive, log, oauth
from app.drive import GoogleDrive
from app.models import LastPost

FOLDER_ID = config.setting("ROUTER_DRIVE_LAST")  # router-inbox/last
INTERVAL = 5.0
ZONE = ZoneInfo(config.setting("ROUTER_TIME_ZONE"))  # file names and headers
MIME = "text/markdown; charset=UTF-8"


class Outcome(Enum):
    WRITTEN = "written"
    MISSING = "missing"
    RETRY = "retry"
    DROPPED = "dropped"


def content(post: LastPost) -> bytes:
    return f"# {post.project} · {post.session} · {post.at.astimezone(ZONE):%Y-%m-%d %H:%M}\n\n{post.text}".encode()


class Writer:
    def __init__(self) -> None:
        self.pending: dict[str, LastPost] = {}  # project -> newest message not written yet
        self.newest: dict[str, datetime] = {}  # project -> latest `at` taken (pending, being written or written)
        self.wake = asyncio.Event()
        self.google: oauth.Google | None = None
        self.transport: httpx.AsyncBaseTransport | None = None  # Google's HTTP transport; tests replace it

    def put(self, post: LastPost) -> bool:
        """Queue the message unless a newer one was taken already. Returns whether it was queued."""
        newest = self.newest.get(post.project)
        if newest is not None and post.at < newest:
            return False
        self.newest[post.project] = post.at
        self.pending[post.project] = post
        self.wake.set()
        return True

    @staticmethod
    def _write(source: GoogleDrive, post: LastPost) -> Outcome:
        name = f"{post.project}.md"
        found = next((f for f in source.list_folder(FOLDER_ID) if f.name == name), None)
        if found is None:
            return Outcome.MISSING
        source.update(found.id, content(post), MIME)
        return Outcome.WRITTEN

    def flush(self, batch: dict[str, LastPost]) -> dict[str, Outcome]:
        """Write each message of the batch. Runs in a thread; touches no state."""
        outcomes: dict[str, Outcome] = {}
        for project, post in batch.items():
            error = None
            try:
                outcome = self._write(drive.client(), post)
            except Exception as e:
                outcome = Outcome.DROPPED if drive.permanent(e) else Outcome.RETRY
                error = log.error_text(e)
            outcomes[project] = outcome
            log.event("last.write", project=project, outcome=outcome.value, error=error)
        return outcomes

    async def create(self, post: LastPost) -> Outcome:
        """Create the missing file with the message, as the owner. Logged; never noted."""
        file = error = None
        try:
            self.google = self.google or oauth.client()
            async with httpx.AsyncClient(timeout=60, transport=self.transport) as http:
                token = await self.google.access(http)
                if token is not None:
                    file = (await drive.create(http, token, f"{post.project}.md", FOLDER_ID, MIME.split(";")[0],
                                               content(post))).id
            outcome, error = (Outcome.WRITTEN, None) if file else (Outcome.DROPPED, "no usable Google grant")
        except Exception as e:
            refused = self.google is None or self.google.refused(e)  # no Google: the OAuth client is not usable
            outcome, error = (Outcome.DROPPED if refused else Outcome.RETRY), log.error_text(e)
        log.event("last.create", project=post.project, outcome=outcome.value, file=file, error=error)
        return outcome

    async def run(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            batch, self.pending = self.pending, {}
            outcomes = await asyncio.to_thread(self.flush, batch)
            for project, outcome in outcomes.items():
                if outcome is Outcome.MISSING:
                    outcome = await self.create(batch[project])
                if outcome is Outcome.RETRY and project not in self.pending:
                    self.pending[project] = batch[project]
                    self.wake.set()
            await asyncio.sleep(INTERVAL)


writer = Writer()


def startup() -> None:
    """A fresh writer for the app's event loop."""
    global writer
    writer = Writer()
