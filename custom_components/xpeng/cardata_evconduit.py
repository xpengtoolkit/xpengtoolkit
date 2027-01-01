"""Pull XPENG Data Act ZIPs from EVConduit's read-only data API.

EVConduit stores each export it fetched (or the owner uploaded) and exposes
``GET /api/v1/xpeng/export-files``: a JSON list with a short-lived signed URL per
file. The API key is only needed for the list; the signed URL needs no key, so a
23 MB transfer does not hold a credential open.

This module is deliberately thin and injectable: the HTTP opener is a parameter,
so the parsing, candidate selection and download can be tested without a network.

What it does **not** do: start an export, upload, or touch EVConduit in any other
way. The surface used here is GET-only, and the key is never logged.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

_LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://backend.evconduit.com"
EXPORT_FILES_PATH = "/api/v1/xpeng/export-files"
PAGE_LIMIT = 100
MAX_PAGES = 10

#: A measured export is ~23 MB; this leaves room for a year without letting a
#: bad response fill the disk.
MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024

REQUEST_TIMEOUT = 30
DOWNLOAD_TIMEOUT = 120

#: Stored watermark is pulled back by this much so a row written during the sync
#: is seen again. The API documents the same overlap in its sync recipe.
WATERMARK_OVERLAP_SECONDS = 300

#: Cloudflare in front of the API answers an unknown client signature with a
#: 403 (error 1010). A HomeAssistant agent is accepted; the integration passes
#: its own version, and this is the fallback for a standalone call.
DEFAULT_USER_AGENT = "HomeAssistant/2026.12.2"

#: On a first pull there is no watermark. Start a few months back rather than at
#: 1970: older rows are expired and carry no file, so scanning them is pointless.
INITIAL_LOOKBACK_DAYS = 120


class EvconduitError(RuntimeError):
    """A failed call, with enough context for the panel to explain it."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ExportFile:
    """One row from /export-files, reduced to what the importer needs."""

    id: str
    status: str | None
    origin: str | None
    data_to: str | None
    updated_at: str | None
    requested_at: str | None
    filename: str | None
    file_bytes: int | None
    file_available: bool
    download_url: str | None
    parse_error: str | None

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> "ExportFile | None":
        export_id = str(item.get("id") or "").strip()
        if not export_id:
            return None
        availability = item.get("file_available")
        return cls(
            id=export_id,
            status=(str(item.get("status")) if item.get("status") else None),
            origin=(str(item.get("origin")) if item.get("origin") else None),
            data_to=(str(item.get("data_to")) if item.get("data_to") else None),
            updated_at=(str(item.get("updated_at")) if item.get("updated_at") else None),
            requested_at=(
                str(item.get("requested_at")) if item.get("requested_at") else None
            ),
            filename=(str(item.get("filename")) if item.get("filename") else None),
            file_bytes=(
                int(item["file_bytes"])
                if isinstance(item.get("file_bytes"), (int, float))
                else None
            ),
            file_available=availability is True,
            download_url=(
                str(item.get("download_url")) if item.get("download_url") else None
            ),
            parse_error=(str(item.get("parse_error")) if item.get("parse_error") else None),
        )

    @property
    def downloadable(self) -> bool:
        return bool(self.file_available and self.download_url)

    @property
    def window_end(self) -> str | None:
        """The newest data instant, falling back to the request time."""
        return self.data_to or self.requested_at


def normalize_base(url: str | None) -> str:
    """A base origin with no trailing slash, or the default."""
    text = (url or "").strip().rstrip("/")
    if not text:
        return DEFAULT_BASE_URL
    if not text.startswith(("https://", "http://")):
        text = "https://" + text
    return text


def export_files_url(
    base: str,
    *,
    updated_since: str | None = None,
    cursor: str | None = None,
    limit: int = PAGE_LIMIT,
) -> str:
    query: dict[str, str] = {"limit": str(limit)}
    if updated_since:
        query["updated_since"] = updated_since
    if cursor:
        query["cursor"] = cursor
    return f"{normalize_base(base)}{EXPORT_FILES_PATH}?{urllib.parse.urlencode(query)}"


def _open(opener: Callable[..., Any] | None):
    return opener or urllib.request.urlopen


def fetch_page(
    base: str,
    api_key: str,
    *,
    updated_since: str | None = None,
    cursor: str | None = None,
    opener: Callable[..., Any] | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[list[ExportFile], bool, str | None]:
    """One page of export files: (items, has_more, next_cursor)."""
    if not api_key:
        raise EvconduitError("No EVConduit API key configured")
    url = export_files_url(base, updated_since=updated_since, cursor=cursor)
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "application/json",
            "User-Agent": user_agent,
        },
    )
    try:
        with _open(opener)(request, timeout=REQUEST_TIMEOUT) as response:
            body = response.read()
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = json.loads(err.read().decode("utf-8", "replace")).get("detail", "")
        except Exception:  # noqa: BLE001 - the status is the useful part
            detail = ""
        message = f"HTTP {err.code}" + (f": {detail}" if detail else "")
        raise EvconduitError(message, status=err.code) from err
    except urllib.error.URLError as err:
        raise EvconduitError(f"Connection failed: {err.reason}") from err
    except TimeoutError as err:
        raise EvconduitError("EVConduit timed out") from err

    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError as err:
        raise EvconduitError("EVConduit returned non-JSON") from err
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise EvconduitError("EVConduit response has no data list")

    items = [
        item
        for item in (ExportFile.from_item(row) for row in payload["data"] if isinstance(row, dict))
        if item is not None
    ]
    pagination = payload.get("pagination") or {}
    has_more = bool(pagination.get("has_more"))
    next_cursor = pagination.get("next_cursor")
    return items, has_more, (str(next_cursor) if next_cursor else None)


def choose(items: Iterable[ExportFile]) -> list[ExportFile]:
    """Files worth downloading: a real file and a signed URL.

    Status is deliberately not required to be ``ready``: the ZIP's availability
    is a filesystem check on EVConduit's side (``file_available``), and a parse
    error there does not make the file unreadable here. A failed export has no
    file and is skipped by ``downloadable``.
    """
    return [item for item in items if item.downloadable]


def data_to_epoch(item: ExportFile) -> int | None:
    value = item.window_end
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def download(
    url: str,
    destination: str,
    *,
    opener: Callable[..., Any] | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
) -> int:
    """Stream a signed URL to *destination*; return bytes written."""
    if not url.startswith(("https://", "http://")):
        raise EvconduitError("Download URL is not http(s)")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    total = 0
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with _open(opener)(request, timeout=DOWNLOAD_TIMEOUT) as response, open(
            destination, "wb"
        ) as handle:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise EvconduitError("Export file is larger than the 250 MB limit")
                handle.write(chunk)
    except urllib.error.HTTPError as err:
        raise EvconduitError(f"Download failed: HTTP {err.code}", status=err.code) from err
    except urllib.error.URLError as err:
        raise EvconduitError(f"Download failed: {err.reason}") from err
    if total == 0:
        raise EvconduitError("Download was empty")
    return total


def parse_utc(value: str | None) -> datetime | None:
    """Parse an API timestamp as an aware UTC instant (issue #75).

    Comparing the raw ISO strings is wrong when offsets differ or fractional
    seconds appear; the watermark is an instant, so compare instants.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def watermark_after(items: Iterable[ExportFile]) -> str | None:
    """The newest ``updated_at`` seen, minus the documented overlap."""
    stamps = [
        parsed for item in items
        if (parsed := parse_utc(item.updated_at)) is not None
    ]
    if not stamps:
        return None
    return _format_utc(
        max(stamps) - timedelta(seconds=WATERMARK_OVERLAP_SECONDS)
    )


def watermark_before(items: Iterable[ExportFile]) -> str | None:
    """A boundary just before the *oldest* row, so that row is listed again.

    Used for a downloadable file whose download/import failed (issue #75): the
    next pull starts at or before it and can retry it without moving the
    boundary past it. None when no row names a parseable time.
    """
    stamps = [
        parsed for item in items
        if (parsed := parse_utc(item.updated_at)) is not None
    ]
    if not stamps:
        return None
    return _format_utc(
        min(stamps) - timedelta(seconds=WATERMARK_OVERLAP_SECONDS)
    )
