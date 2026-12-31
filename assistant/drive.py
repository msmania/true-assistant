"""Read-only Google Drive access through a service account.

The service account sees only the files and folders shared with its email
address, so sharing a folder is how the person decides what the agent can
read. Folders from any number of Google accounts can be shared with the same
service account; listings show each file's owner. Nothing here can change Drive.
"""

import asyncio
import base64
import csv
import datetime
import io
import json
import re
from pathlib import Path

from claude_agent_sdk import create_sdk_mcp_server, tool

API = "https://www.googleapis.com/drive/v3/files"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,modifiedTime,size,webViewLink,owners(emailAddress)"
MAX_TEXT = 150_000  # characters returned inline before the rest is cut
MAX_DOWNLOAD = 25 * 1024 * 1024

# Google's own formats have no bytes to download; export them as text.
EXPORTS = {
    "application/vnd.google-apps.document": ("text/markdown", "Markdown"),
    "application/vnd.google-apps.presentation": ("text/plain", "plain text"),
}
# Drive's CSV export has only the first tab, so fetch a workbook and convert it.
SHEET = "application/vnd.google-apps.spreadsheet"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TEXT_TYPES = re.compile(r"^(text/|application/(json|xml|x-yaml|javascript)$)")


class DriveError(Exception):
    pass


def load_key(value: str) -> dict:
    """Parse the service account key: raw JSON, or base64 of it."""
    value = value.strip()
    if not value.startswith("{"):
        value = base64.b64decode(value).decode("utf-8")
    return json.loads(value)


class Drive:
    def __init__(self, session, downloads: Path | None):
        self._http = session
        self._downloads = downloads

    @classmethod
    def from_key(cls, key: str, downloads: Path | None) -> "Drive":
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(load_key(key), scopes=SCOPES)
        return cls(AuthorizedSession(creds), downloads)

    def _get(self, url: str, **params):
        r = self._http.get(url, params={"supportsAllDrives": "true", **params}, timeout=60)
        if r.status_code == 404:
            raise DriveError("not found, or not shared with the assistant")
        if r.status_code >= 400:
            raise DriveError(f"Drive returned {r.status_code}: {r.text[:300]}")
        return r

    def _list(self, q: str) -> list[dict]:
        r = self._get(
            API,
            q=f"({q}) and trashed = false",
            fields=f"files({FIELDS})",
            pageSize="50",
            orderBy="modifiedTime desc",
            includeItemsFromAllDrives="true",
        )
        return r.json().get("files", [])

    def search(self, text: str) -> list[dict]:
        t = text.replace("\\", "\\\\").replace("'", "\\'")
        return self._list(f"name contains '{t}' or fullText contains '{t}'")

    def list(self, folder_id: str | None) -> list[dict]:
        if folder_id:
            f = folder_id.replace("\\", "\\\\").replace("'", "\\'")
            return self._list(f"'{f}' in parents")
        return self._list("sharedWithMe = true")

    def read(self, file_id: str) -> str:
        meta = self._get(f"{API}/{file_id}", fields=FIELDS).json()
        name, mime = meta["name"], meta["mimeType"]
        owner = ", ".join(o.get("emailAddress", "?") for o in meta.get("owners", [])) or "shared drive"
        header = (
            f"# {name}\n{meta.get('webViewLink', '')}\n"
            f"modified {meta.get('modifiedTime', '?')}, owner {owner}\n\n"
        )
        if mime == FOLDER:
            return header + "This is a folder. List it with drive_list."
        if mime == SHEET:
            body = self._get(f"{API}/{file_id}/export", mimeType=XLSX).content
            return header + _tabs_as_csv(body)
        if mime in EXPORTS:
            export_mime, label = EXPORTS[mime]
            text = self._get(f"{API}/{file_id}/export", mimeType=export_mime).text
            return header + f"(exported as {label})\n\n" + _clip(text)
        if int(meta.get("size") or 0) > MAX_DOWNLOAD:
            return header + "Too large to fetch (over 25 MB). Open the link instead."
        body = self._get(f"{API}/{file_id}", alt="media").content
        if _TEXT_TYPES.match(mime):
            return header + _clip(body.decode("utf-8", errors="replace"))
        # PDFs, images, Office files: save a copy the agent can open itself.
        if self._downloads is None:
            return header + f"Not a text file ({mime}), and read-only mode cannot save a copy to open."
        self._downloads.mkdir(parents=True, exist_ok=True)
        path = self._downloads / re.sub(r"[^\w.\- ]", "_", name)
        path.write_bytes(body)
        return header + f"Not a text file ({mime}). Saved a copy to {path}; read it from there."


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[cut: {len(text) - limit} more characters not shown]"


def _tabs_as_csv(workbook: bytes) -> str:
    """Every tab of an exported Google Sheet as CSV, with formulas as values."""
    from openpyxl import load_workbook

    tabs = load_workbook(io.BytesIO(workbook), data_only=True).worksheets
    parts = [f"(exported as CSV, {len(tabs)} tab(s): {', '.join(t.title for t in tabs)})"]
    for tab in tabs:
        rows = [[_cell(v) for v in row] for row in tab.iter_rows(values_only=True)]
        # Formatted but empty cells count as used, so drop them from the end.
        for row in rows:
            while row and row[-1] == "":
                row.pop()
        while rows and not rows[-1]:
            rows.pop()
        out = io.StringIO()
        csv.writer(out, lineterminator="\n").writerows(rows)
        # An equal share for each tab, so a long one cannot push out the others.
        parts.append(f"## Tab: {tab.title}\n{_clip(out.getvalue(), MAX_TEXT // len(tabs))}")
    return "\n\n".join(parts)


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime.datetime) and value.time() == datetime.time():
        return value.date().isoformat()  # a date-only cell also arrives as a datetime
    return str(value)


def _row(f: dict) -> str:
    kind = "folder" if f["mimeType"] == FOLDER else f["mimeType"].rsplit(".", 1)[-1].rsplit("/", 1)[-1]
    # Folders can be shared from several Google accounts; show whose each is.
    owner = ", ".join(o.get("emailAddress", "?") for o in f.get("owners", [])) or "shared drive"
    return (
        f"- {f['name']} [{kind}] id={f['id']} "
        f"modified={f.get('modifiedTime', '?')[:10]} owner={owner}"
    )


def _text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def build_server(drive: Drive):
    """Expose Drive to the agent as an in-process MCP server."""

    async def call(fn, *args) -> dict:
        try:
            out = await asyncio.to_thread(fn, *args)
        except DriveError as e:
            return _text(str(e), True)
        if isinstance(out, list):
            out = "\n".join(_row(f) for f in out) or "(nothing found)"
        return _text(out)

    @tool(
        "drive_search",
        "Search the Google Drive files shared with the assistant, by file name "
        "or content. Returns names and ids.",
        {"text": str},
    )
    async def drive_search(args):
        return await call(drive.search, args["text"])

    @tool(
        "drive_list",
        "List a Drive folder's contents by folder id. With an empty folder_id, "
        "list the top-level files and folders shared with the assistant.",
        {"folder_id": str},
    )
    async def drive_list(args):
        return await call(drive.list, args.get("folder_id") or None)

    @tool(
        "drive_read",
        "Read one Drive file by id. Google Docs come back as Markdown, Sheets "
        "as CSV with every tab, text files as text; other files are saved into the workspace.",
        {"file_id": str},
    )
    async def drive_read(args):
        return await call(drive.read, args["file_id"])

    return create_sdk_mcp_server("drive", tools=[drive_search, drive_list, drive_read])
