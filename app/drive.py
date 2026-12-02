"""Google Drive: the service account from ROUTER_DRIVE_SA_JSON (scope drive). Drive's sharing limits it: viewer on
router-inbox, writer on router-inbox/last and on the current projects.yaml only. It reads, and overwrites files in
last/ and projects.yaml (update); it never creates, moves, renames or deletes a file. create() makes a file as
the owner instead, with an access token from the owner's OAuth grant (app.oauth)."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from functools import cache

import httpx
import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from pydantic import BaseModel, ConfigDict, Field

from app import config, log
from app.models import FileRef

SCOPES = ["https://www.googleapis.com/auth/drive"]
API = "https://www.googleapis.com/drive/v3"
FILES_URL = f"{API}/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
GOOGLE_NATIVE = "application/vnd.google-apps."  # Docs, Sheets, folders: no bytes to download
GOOGLE_DOC = "application/vnd.google-apps.document"
FILE_FIELDS = "id, name, mimeType, parents, trashed, properties"


class DriveFile(BaseModel):
    """A file as the Drive API returns it (other fields ignored)."""

    model_config = ConfigDict(frozen=True, validate_by_name=True)
    id: str
    name: str = ""
    mime_type: str = Field("", alias="mimeType")
    parents: tuple[str, ...] = ()
    trashed: bool = False
    properties: dict[str, str] = Field(default_factory=dict)  # public file properties (key router_message_id)


class Capabilities(BaseModel):
    canEdit: bool = False


class Versioned(BaseModel):
    """A file's id with its Drive version (a number that grows with every change), its type and whether the service
    account may overwrite it."""

    model_config = ConfigDict(coerce_numbers_to_str=True)
    id: str
    version: str
    mimeType: str = ""
    capabilities: Capabilities = Capabilities()


class VersionedPage(BaseModel):
    files: list[Versioned] = []


class Change(BaseModel):
    file: DriveFile | None = None  # none for a removed file


class FilesPage(BaseModel):
    files: list[DriveFile] = []
    nextPageToken: str | None = None


class ChangesPage(BaseModel):
    changes: list[Change] = []
    nextPageToken: str | None = None
    newStartPageToken: str | None = None


class GoogleDrive:
    def __init__(self, sa_json: str) -> None:
        creds = service_account.Credentials.from_service_account_info(json.loads(sa_json), scopes=SCOPES)
        self._session = AuthorizedSession(creds)

    def _get(self, url: str, params: dict[str, str]) -> requests.Response:
        r = self._session.get(url, params={**params, "supportsAllDrives": "true"}, timeout=60)
        log.event("drive.call", ok=r.ok, status=r.status_code, url=url, alt=params.get("alt"))
        r.raise_for_status()
        return r

    def list_folder(self, folder_id: str) -> list[DriveFile]:
        """The folder's files, oldest first, Google Docs included."""
        params = {"q": f"'{folder_id}' in parents and trashed = false",
                  "fields": f"nextPageToken, files({FILE_FIELDS})", "orderBy": "createdTime", "pageSize": "1000",
                  "includeItemsFromAllDrives": "true"}
        files: list[DriveFile] = []
        while True:
            page = FilesPage.model_validate_json(self._get(FILES_URL, params).content)
            files += page.files
            if not page.nextPageToken:
                return files
            params["pageToken"] = page.nextPageToken

    def start_page_token(self) -> str:
        return str(self._get(f"{API}/changes/startPageToken", {}).json()["startPageToken"])

    def changes(self, page_token: str) -> tuple[list[DriveFile], str]:
        """The files changed since page_token, anywhere the account sees, and the token to continue from."""
        params = {"pageToken": page_token, "includeRemoved": "false", "includeItemsFromAllDrives": "true",
                  "pageSize": "1000", "spaces": "drive",
                  "fields": f"nextPageToken, newStartPageToken, changes(file({FILE_FIELDS}))"}
        files: list[DriveFile] = []
        while True:
            page = ChangesPage.model_validate_json(self._get(f"{API}/changes", params).content)
            files += [c.file for c in page.changes if c.file]
            if page.newStartPageToken:
                return files, page.newStartPageToken
            if not page.nextPageToken:
                raise ValueError("changes page has neither nextPageToken nor newStartPageToken")
            params["pageToken"] = page.nextPageToken

    def newest(self, folder_id: str, name: str) -> Versioned | None:
        """The most recently modified non-trashed file with this name directly in the folder, or None.
        `name` is a constant of ours: it is put in the query unescaped."""
        params = {"q": f"'{folder_id}' in parents and name = '{name}' and trashed = false",
                  "orderBy": "modifiedTime desc", "pageSize": "1",
                  "fields": "files(id, version, modifiedTime, mimeType, capabilities/canEdit)",
                  "includeItemsFromAllDrives": "true"}
        files = VersionedPage.model_validate_json(self._get(FILES_URL, params).content).files
        return files[0] if files else None

    def update(self, file_id: str, data: bytes, mime_type: str) -> Versioned:
        """Overwrite the file's content in place (media upload); Drive keeps the old revision. Returns the new
        version."""
        r = self._session.patch(f"{UPLOAD_URL}/{file_id}", params={
            "uploadType": "media", "supportsAllDrives": "true", "fields": "id, version"},
            data=data, headers={"Content-Type": mime_type}, timeout=60)
        log.event("drive.call", ok=r.ok, status=r.status_code, url=UPLOAD_URL, method="PATCH")
        r.raise_for_status()
        return Versioned.model_validate_json(r.content)

    def download(self, file_id: str) -> bytes:
        return self._get(f"{FILES_URL}/{file_id}", {"alt": "media"}).content

    def export_text(self, file_id: str) -> bytes:
        """A Google Doc as text/plain."""
        return self._get(f"{FILES_URL}/{file_id}/export", {"mimeType": "text/plain"}).content


def permanent(e: Exception) -> bool:
    """A file error that retrying will not fix: an HTTP 4xx other than 429 (e.g. export refused, file gone).
    429, 5xx, network and auth errors are transient."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        status = e.response.status_code
    elif isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
    else:
        status = None
    return status is not None and 400 <= status < 500 and status != 429


async def create(http: httpx.AsyncClient, token: str, name: str, folder: str, mime: str, data: bytes,
                 properties: dict[str, dict[str, str]] | None = None) -> FileRef:
    """files.create as the owner (an OAuth access token, scope drive.file), multipart: the metadata, then the bytes.
    `properties`: extra metadata fields such as appProperties."""
    boundary = f"router-{uuid.uuid4().hex}"
    meta = json.dumps({"name": name, "parents": [folder], "mimeType": mime, **(properties or {})}, ensure_ascii=False)
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{boundary}\r\nContent-Type: {mime}; charset=UTF-8\r\n\r\n").encode() + data + \
        f"\r\n--{boundary}--\r\n".encode()
    r = await http.post(UPLOAD_URL, params={"uploadType": "multipart", "fields": "id,name"}, content=body,
                        headers={"Authorization": f"Bearer {token}",
                                 "Content-Type": f"multipart/related; boundary={boundary}"})
    log.event("drive.call", ok=r.is_success, status=r.status_code, url=UPLOAD_URL, method="POST")
    r.raise_for_status()
    return FileRef.model_validate_json(r.content)


@cache
def client() -> GoogleDrive:
    return GoogleDrive(config.required("ROUTER_DRIVE_SA_JSON"))


async def poll(name: str, seconds: float, step: Callable[[], Awaitable[None]],
               on_error: Callable[[], Awaitable[None]] | None = None) -> None:
    """Run `step` every `seconds`, for ever. An error is logged once per outage (`<name>.error`, then
    `<name>.recovered`); `on_error` runs after each failed step."""
    failing = False
    while True:
        try:
            await step()
            if failing:
                log.event(f"{name}.recovered")
                failing = False
        except Exception as e:
            if not failing:
                log.event(f"{name}.error", error=log.error_text(e))
                failing = True
            if on_error:
                await on_error()
        await asyncio.sleep(seconds)
