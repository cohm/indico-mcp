# Copyright (c) 2026 Christian Ohm. MIT License — see LICENSE file.
"""
Indico MCP Server.

Tools:
  whoami                     — the Indico user and token in use; run first when a call fails
  list_instances             — list configured instances and the default
  search_categories          — find categories by name (returns ID + breadcrumb path)
  find_events_by_title       — search event titles across the whole instance; reveals category IDs
  browse_category            — list direct subcategories of a category by ID
  search_category_events     — list events in a category, filtered by date/keyword
  get_category_contributions — contributions across the events in a category, paged
  get_event_zoom_info        — Zoom links and labelled passcodes for an event
  get_event_details          — event metadata + its first contributions (default 20)
  get_event_contributions    — flat list of contributions for an event
  get_event_sessions         — sessions with nested contributions (full agenda)
  search_events_by_keyword   — full-text search via Indico search API
  list_category_info         — metadata about a category, with subcategory names
  list_event_attachments     — list file attachments for an event or contribution
  download_attachment        — download an attachment file to disk
  get_attachment_content     — return an attachment's content inline (HTTP mode or --read-only)
  search_rooms               — find rooms by name and get their IDs (needed for book_room)
  list_room_locations        — list known room booking sites for this instance
  discover_rooms             — scan reservation history to build a local room catalogue
  find_available_rooms       — list rooms not booked in a given time window
  get_room_reservations      — list all reservations in a location within a time window
  book_room                  — create a room booking (requires write:legacy_api token scope)

Configuration (see .env.example):
  INDICO_BASE_URL / INDICO_TOKEN            — single instance
  INDICO_INSTANCES / INDICO_DEFAULT / ...   — multi-instance

Transports (--transport):
  stdio, the default, serves one user with tokens from the environment.
  http serves many users: every request carries the caller's own Indico token
  as `Authorization: Bearer`, verified against Indico before any tool runs
  (see auth.py).
"""

# FastMCP tools are module-level functions, so the whole server is one module
# whose startup state (config, clients, transport and read-only mode) lives in
# module globals set once by the lifespan and the CLI.
# pylint: disable=too-many-lines,global-statement

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import math
import os
import re
import tempfile
import urllib.parse
from contextlib import asynccontextmanager
from datetime import date as date_
from datetime import datetime as datetime_
from datetime import time as time_
from datetime import timedelta
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Annotated, Any, TypeVar
from urllib.parse import urlsplit

import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.transforms import ToolTransform
from fastmcp.tools import ToolResult
from fastmcp.tools.tool_transform import ArgTransformConfig, ToolTransformConfig
from fastmcp.utilities.types import File
from mcp.types import TextContent, ToolAnnotations
from pydantic import BaseModel, Field, NaiveDatetime
from starlette.responses import PlainTextResponse

from .auth import IndicoTokenVerifier
from .client import FileTooLargeError, IndicoClient, IndicoError
from .config import Config, InstanceConfig
from .errors import ErrorCategory, IndicoToolError
from .limits import CallerConcurrencyLimit
from .models import (
    Attachment,
    AttachmentContent,
    BookingRequest,
    BookingResult,
    Category,
    CategoryContribution,
    CategoryInfo,
    CategoryRef,
    Contribution,
    ContributionId,
    DiscoveredRooms,
    DownloadedFile,
    Event,
    EventDetails,
    EventZoomInfo,
    ExportApiStatus,
    InstanceList,
    ListResult,
    LocationRooms,
    Reservation,
    Room,
    RoomLocations,
    Session,
    SubcategorySample,
    TokenSource,
    WhoAmI,
    extract_results,
    normalize_attachment,
    normalize_contribution,
    normalize_event,
    normalize_event_header,
    normalize_reservation,
    normalize_room,
    normalize_session,
    user_full_name,
)
from .observability import (
    HEALTH_PATH,
    RequestLogMiddleware,
    ToolCallMiddleware,
    configure_logging,
)
from .zoom import calendar_passcodes, event_calendar_description, zoom_links

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Sequence

    from starlette.requests import Request
    from starlette.types import ASGIApp

# Only the working directory's .env is read: python-dotenv's default search
# starts at this module's install location, and an upward search could pick up
# an ancestor's file (e.g. ~/.env) whose INDICO_BASE_URL would decide where
# callers' tokens are sent. Variables already in the environment win
# (override=False), so a deployment's settings cannot be replaced by a file.
load_dotenv(Path.cwd() / ".env", override=False)

# ---------------------------------------------------------------------------
# Application lifecycle
# ---------------------------------------------------------------------------

# Mutable server state, not constants, despite being module-level.
# pylint: disable=invalid-name
_config: Config | None = None
_clients: dict[str, IndicoClient] = {}
# True when serving over HTTP, where each request authenticates with the
# caller's own Indico token instead of a token from the environment.
_bearer_auth: bool = False
# True under --read-only, which hides the tools that change state anywhere:
# in Indico (book_room) or on the local disk (download_attachment, discover_rooms).
_read_only: bool = False
# pylint: enable=invalid-name

# Tool tags that decide which tools a transport exposes.
# Tools that write to the server's filesystem. Fine for a local stdio server,
# but on a shared HTTP server the files land where the caller can't reach them
# and, for download_attachment(save_to=...), at any path the caller names.
LOCAL_FILES_TAG = "local-files"
# Tools offered whenever the local-files tools are hidden (HTTP mode or
# --read-only): they return content inline and write nothing to disk.
INLINE_FILES_TAG = "inline-files"
# Tools that change state in Indico; hidden by --read-only.
WRITE_TAG = "write"


# Tool annotations (AF guide A1, A2). Every tool reaches Indico, outside this
# server, so all are open-world.
def _reader(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, read_only_hint=True, open_world_hint=True)


# get_attachment_content returns the file in the MCP response (base64), where
# it lands in the model's context, so it is capped far below
# download_attachment's 100 MB on-disk limit (AF guide B1).
HTTP_MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024

# Identity is the caller's own token over HTTP, so book_room does not offer
# booked_for there (AF guide U6). Hiding it with a transform keeps one
# book_room implementation for both transports.
_HTTP_TOOL_TRANSFORM = ToolTransform(
    {
        "book_room": ToolTransformConfig(
            arguments={"booked_for": ArgTransformConfig(hide=True)}
        ),
    }
)


def _caller_token() -> str:
    """Token provider for HTTP mode: the verified caller's own Indico token.

    Raises rather than returning None, so a request with no verified caller
    fails closed instead of reaching Indico anonymously.
    """
    access = get_access_token()
    if access is None:
        msg = "no verified caller for this request; refusing to call Indico anonymously"
        raise RuntimeError(msg)
    return access.token


def _credential_hint(instance: InstanceConfig) -> str:
    """Advice appended to token errors: how this caller gets a working token.

    Over HTTP the token is the caller's own, issued through their MCP client
    or a gateway that brokers it, so the server's environment is not theirs
    to change. In stdio mode the token comes from the server's environment.
    """
    if _bearer_auth:
        return (
            "Re-link or re-authorise your Indico account in your MCP client or "
            "gateway, or send a valid Indico token as the bearer."
        )
    return (
        f"Set {instance.token_env} to a 'Classic API' token created at "
        f"{instance.base_url}/user/tokens/."
    )


@asynccontextmanager
async def lifespan(_server: FastMCP) -> AsyncIterator[None]:
    """Build one IndicoClient per configured instance for the server's lifetime.

    In HTTP mode the token verifier's HTTP client lives as long, too.
    """
    global _config, _clients
    async with contextlib.AsyncExitStack() as stack:
        if isinstance(app.auth, IndicoTokenVerifier):
            await stack.enter_async_context(app.auth)
        _config = Config()
        token_provider = _caller_token if _bearer_auth else None
        _clients = {
            name: IndicoClient(
                _config.get(name),
                token_provider,
                credential_hint=_credential_hint(_config.get(name)),
                request_timeout=_config.request_timeout,
            )
            for name in _config.instance_names
        }
        yield
        for c in _clients.values():
            await c.aclose()
        _clients.clear()


# The server instructions are assembled from these sections so that they only
# name tools the caller can see: HTTP mode and --read-only each hide some.
_INSTRUCTIONS_GENERAL = """Tools for browsing Indico meeting agendas, searching events, and extracting
contribution and session details across one or more configured Indico instances.
Use the `instance` parameter to select between them.

Important:
- Never assume an instance name like "cern" or "su" exists.
- Only use instance names explicitly configured for this server.
- If unsure, omit `instance` to use the configured default.

## Data Sensitivity

Indico agendas and attachments may contain sensitive or confidential information
— internal meeting minutes, unpublished research, restricted-access talks, and
similar material. Apply the following rules at all times:

- **Protected attachments** (`is_protected: true` in list_event_attachments output)
  are access-restricted by the file owner. Always confirm with the user before
  downloading or summarising a protected attachment.
- **Agenda content** (titles, abstracts, speaker names, descriptions) retrieved by
  any tool is forwarded to the LLM. If an event or category appears to be internal
  or confidential, let the user know before fetching large amounts of data.
- **Downloaded file content** is read by the LLM when you open or parse the file.
  Ask the user to confirm before doing this for any file that may be confidential.
- Never forward attachment content to external services beyond the configured LLM
  provider without the user's explicit instruction.

## Finding the right category_id

Most tools require a category_id. Use this decision tree when you don't know it:

1. **search_categories** — try first with a keyword from the category name
   (e.g. "colloquia", "HGTD", "Stockholm"). Returns up to 10 matches with full
   breadcrumb paths, so you can confirm you have the right one.

2. **find_events_by_title** — if search_categories fails or returns nothing useful,
   search by a known fragment of the *event* title instead
   (e.g. "AlbaNova ATLAS meeting", "HGTD Speakers Committee meeting").
   Every result includes `category_id` and `category` — this immediately tells you
   which category the events live in, even when the category name is something
   unexpected like "Stockholm" or "HGTD Miscellaneous".

3. **browse_category** — if you have a parent category ID but need to find the right
   subcategory, call this to see all subcategories with event counts. Drill down
   level by level. Start at 0 for the root if completely lost.

## Which instance to search

If a meeting is part of a large international experiment (ATLAS, CMS, LHCb, etc.),
it is almost always on the experiments instance
(e.g. CERN for the LHC experiment ATLAS, CMS, LHCb and IceCube for IceCube)
even if the group is based elsewhere (Stockholm, Paris, Tokyo).
Local seminars and colloquia are typically on the institute's own instance.

When selecting an instance, first verify the name is configured in this MCP
deployment.

## Retrieving data efficiently

- **Listing events in a known category:** search_category_events
- **Contributions across many events at once** (speaker counts, theme analysis,
  finding a recurring talk slot): get_category_contributions — one API call instead
  of one call per event. Use this whenever you need to aggregate over a meeting series.
- **Zoom meeting information:** get_event_zoom_info for the requested event.
- **Single event agenda:** get_event_details or get_event_sessions
- For very large outputs, prefer small chunks using `limit` + `offset` where available.

## When a call fails

Errors start with a category in brackets, e.g. `[not_found]`, and say what to do
next. For `[auth_required]`, `[token_rejected]`, `[insufficient_scope]` or
`[forbidden]`, call whoami to see which Indico user and token are in use.
`[upstream_unavailable]` and `[rate_limited]` are transient: retry after a pause.
Do not repeat any other failed call unchanged.

"""


_INSTRUCTIONS_FILES_HEADER = """## Downloading files

- **List attachments:** list_event_attachments — shows all files (slides, papers, minutes)
  attached to an event or contribution, with download URLs and metadata.
"""

_INSTRUCTIONS_FILES_LOCAL = """- **Download a file:** download_attachment — downloads a file given its download_url
  (from list_event_attachments) and saves it locally.
"""

_INSTRUCTIONS_FILES_INLINE = """- **Read a file:** get_attachment_content — returns a file given its download_url
  (from list_event_attachments) inline, up to 2 MB. A larger file comes back as its
  metadata and URL only; give the user the URL to open it in their browser.
"""

_INSTRUCTIONS_ROOMS_HEADER = """## Room booking

- **"What rooms are available on day X from Y to Z?"** — call find_available_rooms.
  The `location` parameter is the site name configured in Indico's room booking module.
  Omit `name_filter` to see all rooms at that location.
"""

_INSTRUCTIONS_ROOMS_SEARCH_LOCAL = """- **Find a room by name** — call search_rooms. If a rooms cache exists (built by
  discover_rooms), `location` can be omitted and all locations are searched at once.
"""

_INSTRUCTIONS_ROOMS_SEARCH = """- **Find a room by name** — call search_rooms with the `location` it is in.
"""

_INSTRUCTIONS_ROOMS_RESERVATIONS = """- **Browse existing reservations:** get_room_reservations
"""

_INSTRUCTIONS_ROOMS_BOOK = """- **Book a room:** book_room — requires a token with the 'Classic API (write only)'
  scope (write:legacy_api) as well as 'Classic API (read only)' (read:legacy_api).
  Bookings must start and end on the same day.
"""

_INSTRUCTIONS_ROOMS_BOOKED_FOR = """  Some instances require the `booked_for` username to be provided explicitly.
"""

_INSTRUCTIONS_LOCATIONS_HEADER = """
## Room location names

The `location` parameter (e.g. "AlbaNova", "Albano Building 3") must match a site
name configured in Indico's room booking module exactly. If you don't know the names:

"""

_INSTRUCTIONS_LOCATIONS_LOCAL = """1. Call list_room_locations — if a rooms cache exists it returns all known locations.
2. Call discover_rooms — scans reservation history across configured locations and
   saves a local catalogue (~/.indico_mcp/{instance}_rooms.json). Offer to run this
   whenever a room operation is requested and no cache file exists.
3. If discover_rooms finds nothing, ask the user: "What is the exact site/location
   name for this room in the Indico room booking interface?" and save the answer to
   memory so it doesn't need to be asked again.
"""

_INSTRUCTIONS_LOCATIONS = """1. Call list_room_locations — it returns the locations configured for this server.
2. If it returns none, ask the user: "What is the exact site/location name for this
   room in the Indico room booking interface?" and pass that as `location`.
"""


def _instructions(*, http: bool, read_only: bool) -> str:
    """Server instructions naming only the tools this configuration exposes."""
    local_files = not http and not read_only
    parts = [_INSTRUCTIONS_GENERAL, _INSTRUCTIONS_FILES_HEADER]
    parts.append(
        _INSTRUCTIONS_FILES_LOCAL if local_files else _INSTRUCTIONS_FILES_INLINE
    )
    parts += ["\n", _INSTRUCTIONS_ROOMS_HEADER]
    parts.append(
        _INSTRUCTIONS_ROOMS_SEARCH_LOCAL if local_files else _INSTRUCTIONS_ROOMS_SEARCH
    )
    parts.append(_INSTRUCTIONS_ROOMS_RESERVATIONS)
    if not read_only:
        parts.append(_INSTRUCTIONS_ROOMS_BOOK)
        # booked_for is not offered over HTTP (identity is the caller's token).
        if not http:
            parts.append(_INSTRUCTIONS_ROOMS_BOOKED_FOR)
    parts += [
        _INSTRUCTIONS_LOCATIONS_HEADER,
        _INSTRUCTIONS_LOCATIONS_LOCAL if local_files else _INSTRUCTIONS_LOCATIONS,
    ]
    return "".join(parts)


app = FastMCP(
    "indico",
    instructions=_instructions(http=False, read_only=False),
    lifespan=lifespan,
    # Every tool calls Indico, so bounding tool calls bounds load on it (AF guide B3).
    # The tool.call log line is written outside the bound, so refusals are logged.
    middleware=[ToolCallMiddleware(), CallerConcurrencyLimit()],
)


@app.custom_route(HEALTH_PATH, methods=["GET"])
async def healthz(_request: Request) -> PlainTextResponse:
    """Answer liveness probes without authentication."""
    return PlainTextResponse("ok")


def configure_http_mode(config: Config, cache_ttl_seconds: float = 60.0) -> None:
    """
    Require every HTTP request to carry the caller's own Indico token.

    Serving exactly one instance with no token in the environment is enforced:
    a caller's token is only valid at the instance that issued it, and an
    environment token would be handed to every caller.

    Also swaps the tools that write to the server's filesystem for their
    HTTP-safe counterparts.
    """
    global _bearer_auth
    if _bearer_auth:
        msg = "HTTP mode is already configured"
        raise RuntimeError(msg)
    if len(config.instance_names) != 1:
        msg = (
            "HTTP mode serves exactly one Indico instance; "
            f"configured: {', '.join(config.instance_names)}. "
            "Run one server per instance."
        )
        raise ValueError(msg)
    instance = config.get()
    if instance.token:
        msg = (
            "HTTP mode authenticates each caller with their own token; "
            "unset INDICO_TOKEN (or INDICO_<NAME>_TOKEN) so no shared token is served."
        )
        raise ValueError(msg)
    app.auth = IndicoTokenVerifier(
        instance.base_url, cache_ttl_seconds=cache_ttl_seconds
    )
    app.add_transform(_HTTP_TOOL_TRANSFORM)
    _bearer_auth = True
    _apply_mode()


def http_app() -> ASGIApp:
    """Return the stateless streamable-HTTP app, as `--transport http` serves it.

    RequestLogMiddleware wraps the whole app rather than joining fastmcp's
    middleware list, which runs inside the authentication middleware: the
    request id must be bound before the token check logs (AF guide L1).
    """
    # Stateless: no per-session server state, so any replica can serve any request.
    return RequestLogMiddleware(app.http_app(stateless_http=True))


def set_read_only(read_only: bool) -> None:
    """Hide (or restore) the tools that change state in Indico or on local disk."""
    global _read_only
    _read_only = read_only
    _apply_mode()


def _local_files_enabled() -> bool:
    return not _bearer_auth and not _read_only


def _apply_mode() -> None:
    """Expose the tools, and instructions, for the current transport and --read-only."""
    for tag, enabled in (
        (LOCAL_FILES_TAG, _local_files_enabled()),
        (INLINE_FILES_TAG, not _local_files_enabled()),
        (WRITE_TAG, not _read_only),
    ):
        if enabled:
            app.enable(tags={tag})
        else:
            app.disable(tags={tag})
    app.instructions = _instructions(http=_bearer_auth, read_only=_read_only)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _enc(s: str) -> str:
    """Percent-encode a string for safe use as a URL path segment."""
    return urllib.parse.quote(s, safe="")


def _rooms_cache_path(instance_name: str) -> Path:
    cache_dir = Path(os.getenv("INDICO_ROOMS_CACHE_DIR", Path.home() / ".indico_mcp"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{instance_name}_rooms.json"


# Names Windows reserves for devices, with or without an extension.
_WINDOWS_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
# Characters Windows forbids in a file name, control characters included.
_WINDOWS_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _local_file_name(name: str) -> str:
    """Return ``name`` as a file name that is valid on Windows as well as POSIX.

    Attachment names come from Indico's Content-Disposition header, so they may
    hold characters or device names Windows refuses. The same rules apply on
    every platform, so a download lands under the same name everywhere.
    """
    # PureWindowsPath splits on both separators and drops a drive like "C:".
    name = PureWindowsPath(name).name
    name = _WINDOWS_FORBIDDEN.sub("_", name)
    # Windows silently drops trailing dots and spaces.
    name = name.rstrip(". ")
    if not name:
        return "download"
    if name.split(".", 1)[0].upper() in _WINDOWS_DEVICE_NAMES:
        name = "_" + name
    return name


def _local_today() -> date_:
    """Today's date in the server's local time zone, as date.today() gives.

    Room-booking windows are reckoned from this; it goes through an aware
    datetime only so the time zone it depends on is explicit.
    """
    return datetime_.now().astimezone().date()


def _load_rooms_cache(instance_name: str) -> dict[str, Any] | None:
    # Over HTTP the catalogue file would be shared by every caller, so room
    # tools work from configured locations and live lookups only.
    if _bearer_auth:
        return None
    path = _rooms_cache_path(instance_name)
    if not path.exists():
        return None
    try:
        cache: dict[str, Any] = json.loads(path.read_text())
    except (OSError, ValueError):
        # An unreadable or corrupt cache is treated as absent (JSONDecodeError
        # and UnicodeDecodeError are ValueErrors).
        return None
    return cache


def _client(instance: str | None) -> IndicoClient:
    if _config is None:
        msg = "Indico MCP server is not initialised — lifespan did not run"
        raise RuntimeError(msg)
    return _clients[_instance_config(instance).name]


def _instance_config(instance: str | None) -> InstanceConfig:
    """Return the named instance's configuration; an unknown name is the caller's error."""
    if _config is None:
        msg = "Indico MCP server is not initialised — lifespan did not run"
        raise RuntimeError(msg)
    try:
        return _config.get(instance)
    except ValueError as e:
        raise IndicoToolError(str(e), category="invalid_argument") from e


# Next steps for an Indico error whose message names none of its own (AF guide
# E2). The tools named here are offered in every mode.
_NEXT_STEPS: dict[ErrorCategory, str] = {
    "not_found": (
        "Check the ID or name: search_categories, find_events_by_title and "
        "search_category_events look IDs up."
    ),
}


def _forget_rejected_token() -> None:
    """Evict the caller's token from the token-check cache (HTTP mode).

    Indico refused the token during a tool call, so it was revoked after its
    check was cached. Without this the cached success would let the token pass
    until the entry expired, every call failing inside a 200; with it the next
    request is checked afresh and gets a 401, from which a gateway learns that
    the token is dead (AF guide X2).
    """
    access = get_access_token()
    if isinstance(app.auth, IndicoTokenVerifier) and access is not None:
        app.auth.forget(access.token)


def _tool_error(exc: IndicoError, message: str | None = None) -> IndicoToolError:
    """Return the tool error for a failed Indico request, keeping its category.

    ``message`` replaces the client's text when the tool can say more.
    """
    if exc.category == "token_rejected":
        _forget_rejected_token()
    text = message or str(exc)
    if message is None and (step := _NEXT_STEPS.get(exc.category)):
        text = f"{text} {step}"
    return IndicoToolError(text, category=exc.category)


def _event_not_found(event_id: int) -> IndicoToolError:
    # The export API answers an event that does not exist, and one the token
    # cannot see, alike: with no results.
    msg = (
        f"Event {event_id} not found or not accessible. Check the ID with "
        "find_events_by_title or search_category_events."
    )
    return IndicoToolError(msg, category="not_found")


def _instance_field() -> Any:
    return Field(
        default=None,
        description=(
            "Named Indico instance to query. Use only configured names. "
            "If omitted, the server default instance is used."
        ),
    )


# HTTP statuses on which search_events_by_keyword treats the search API as
# unavailable and falls back to the export API: 404/405 when the route does not
# exist (or does not accept GET) on this Indico version, and 403 when a bearer
# token lacks the read:everything scope that route requires (e.g. a Classic
# API-only token), which the export API does not need. The export title search
# returns only events the token can see, so a 403 never leaks data there.
_FALLBACK_STATUSES = frozenset({403, 404, 405})

# Hard cap on search API pages fetched per call, whatever page count the server reports.
_MAX_SEARCH_PAGES = 10
# Hits per page of Indico's search API, which it fixes server-side.
_SEARCH_PAGE_SIZE = 10

# Title matches considered by find_events_by_title when a date filter is given.
_DATE_FILTER_WINDOW = 100

# Events list_category_info's export fallback reads to count a category's
# events. Indico's category export applies limit in SQL (limit=0 reads no
# events at all, no limit reads every one), before it drops the events the
# token cannot see.
_CATEGORY_COUNT_CAP = 100

# Recent events browse_category reads to find a category's subcategories.
_BROWSE_SAMPLE = 200

# get_category_contributions reads a category's events in batches of this many,
# and at most this many batches per call (500 events).
_CATEGORY_EVENT_BATCH = 50
_MAX_CATEGORY_EVENT_BATCHES = 10

# Added to a page's note when the listing pages through Indico's own order,
# which ranks events by start time (or relevance) alone and breaks ties
# arbitrarily per request; get_category_contributions, which batches itself,
# breaks ties on event ID instead.
_INDICO_ORDER_NOTE = (
    "Indico sets this order and may break ties differently between requests, so "
    "an event can be repeated or skipped where pages meet."
)

# Reservations read from Indico per room-history scan, and for the booked rooms
# in find_available_rooms' window.
_MAX_RESERVATIONS_SCANNED = 5000


# Ceiling on one tool result's structuredContent, in bytes of JSON (AF guide
# B1). The text block carries the same JSON, so a call puts at most about twice
# this on the wire.
MAX_RESULT_BYTES = 50_000
# Kept free in the budget for the envelope's other fields and its note.
_ENVELOPE_BYTES = 1_000
# Listing bounds, stated in every listing tool's schema.
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_OFFSET = 100_000

M = TypeVar("M", bound=BaseModel)


def _limit_field(
    what: str, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT
) -> Any:
    return Field(
        default=default,
        description=f"Maximum {what} to return; fewer when the page would pass "
        f"the {MAX_RESULT_BYTES}-byte result limit.",
        ge=1,
        le=maximum,
    )


def _offset_field(what: str) -> Any:
    return Field(
        default=0,
        description=f"Number of {what} to skip: pass the previous page's next_offset.",
        ge=0,
        le=MAX_OFFSET,
    )


def _json_bytes(model: BaseModel) -> int:
    # json.dumps' default form (", " and ": " separators, non-ASCII escaped) is
    # the largest of the ways a result is measured or sent, so a page that fits
    # by it fits by all of them.
    return len(json.dumps(model.model_dump(mode="json")).encode())


def _fit(records: Sequence[BaseModel], budget: int) -> int:
    """Return how many leading records fit in `budget` bytes of JSON."""
    used = 0
    for count, record in enumerate(records):
        used += _json_bytes(record) + 1  # +1 for the separating comma
        if used > budget:
            return count
    return len(records)


def _page(
    window: list[M],
    offset: int,
    *,
    what: str,
    total: int | None = None,
    more: bool = False,
    positions: Sequence[int] | None = None,
    scanned: int | None = None,
    incomplete: bool = False,
    extra_note: str | None = None,
    skip_hint: str = "",
    empty_hint: str = "",
    indico_order: bool = False,
) -> dict[str, Any]:
    """Return the ListResult fields for `window`, the records from `offset` on.

    The window is cut to what fits in MAX_RESULT_BYTES. `more` says records
    follow the window; `total`, when known, counts them all. A truncated page
    gets a note saying how to continue, and `extra_note` is added to any note.
    An empty page without an `extra_note` gets one saying what to try next:
    `empty_hint` (AF guide E2).

    Offsets count upstream records. When the window skips some of them (an
    export that drops events), `positions` gives each window record's index
    from `offset` and `scanned` how many upstream records the whole window
    covers, so the next page starts right after the last record shown.
    `incomplete` marks a page truncated with no offset that reaches the rest.
    `indico_order` marks a listing in Indico's own order, whose ties may move
    between pages; a page with more to come says so.
    """
    kept = _fit(window, MAX_RESULT_BYTES - _ENVELOPE_BYTES)
    if positions is None:
        positions = range(len(window))
    if window and kept == 0:
        msg = (
            f"The record at offset {offset} alone is over the {MAX_RESULT_BYTES}-byte "
            f"result limit. {skip_hint}Pass offset={offset + positions[0] + 1} to "
            "skip it."
        )
        raise IndicoToolError(msg, category="too_large")
    cut = kept < len(window)
    if cut or scanned is None:
        end = offset + (positions[kept - 1] + 1 if kept else 0)
    else:
        end = offset + scanned
    has_more = cut or more or (total is not None and end < total)
    # A page that consumed nothing has nowhere further to go.
    has_more = has_more and end > offset
    notes = []
    if has_more:
        of_total = f" of {total}" if total is not None else ""
        why = " to stay under the result size limit" if cut else ""
        notes.append(
            f"Showing {kept}{of_total} {what} (offset={offset}){why}. "
            f"Pass offset={end} to see more."
        )
        if indico_order:
            notes.append(_INDICO_ORDER_NOTE)
    if extra_note:
        notes.append(extra_note)
    elif not window:
        notes.append(_empty_note(what, offset, total, empty_hint))
    return {
        "items": window[:kept],
        "total": total,
        "offset": offset,
        "truncated": has_more or incomplete,
        "next_offset": end if has_more else None,
        "note": " ".join(notes) or None,
    }


def _empty_note(what: str, offset: int, total: int | None, hint: str) -> str:
    """Say why a page is empty and what to try next."""
    if offset:
        there_are = f"; there are {total}" if total is not None else ""
        return f"No {what} at offset {offset}{there_are}. Pass a smaller offset."
    return f"No {what} found. {hint}".rstrip()


def _iso(value: date_ | None) -> str | None:
    """Format an optional date argument for the export API's from/to."""
    return value.isoformat() if value else None


async def _export_events(
    client: IndicoClient, event_ids: Sequence[int | str], **params: Any
) -> list[Event]:
    """
    Fetch full event records for event_ids via the export API, in the order given.

    Title and full-text search return little more than event IDs; the event export
    adds category, location and description. params (e.g. from/to) are passed on,
    so events outside a date range are dropped.
    """
    if not event_ids:
        return []
    data = await client.export("event/" + "-".join(str(i) for i in event_ids), **params)
    # The export API returns IDs as strings, ordered by its own sort key.
    by_id = {str(r.get("id")): r for r in extract_results(data)}
    return [
        Event.model_validate(normalize_event(by_id[str(i)]))
        for i in event_ids
        if str(i) in by_id
    ]


async def _title_search(
    client: IndicoClient,
    title: str,
    *,
    limit: int,
    offset: int,
    empty_hint: str,
    from_date: date_ | None = None,
    to_date: date_ | None = None,
) -> ListResult[Event]:
    """Return one page of the export title search, enriched by the event export.

    Shared by find_events_by_title and search_events_by_keyword's fallback, so
    both return the same records. Offsets count title matches.
    """
    encoded = urllib.parse.quote(title, safe="")
    dated = bool(from_date or to_date)
    # The title search ignores from/to, so with a date filter fetch a wider batch
    # and let the event export (which honours from/to) drop the rest. Without
    # one, a single extra match tells a full last page from a truncated one.
    window = _DATE_FILTER_WINDOW if dated else limit + 1
    try:
        data = await client.export(
            f"event/search/{encoded}",
            limit=window,
            offset=offset,
            order="start",
            descending="yes",
        )
        event_ids = [str(r["id"]) for r in extract_results(data)]
        events = await _export_events(
            client, event_ids, **{"from": _iso(from_date), "to": _iso(to_date)}
        )
    except IndicoError as e:
        raise _tool_error(e) from e

    # Offsets count title matches, some of which the export may drop (the date
    # filter, deleted or protected events), so each event keeps its match index.
    positions = [event_ids.index(str(e.id)) for e in events]
    shown = events[:limit]
    full_window = len(event_ids) >= window
    return ListResult[Event](
        **_page(
            shown,
            offset,
            what="events",
            more=len(events) > limit or full_window,
            positions=positions[:limit],
            # Past the last match shown when the limit stops the page, else past
            # every match checked.
            scanned=positions[limit - 1] + 1 if len(events) > limit else len(event_ids),
            extra_note=(
                f"Only the {_DATE_FILTER_WINDOW} most recent events matching '{title}' "
                "from this offset were checked against the date range; older matches "
                "may be missing. Use a more specific title, or continue from "
                "next_offset."
            )
            if dated and full_window
            else None,
            empty_hint=empty_hint,
            indico_order=True,
        )
    )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


async def _user_from_indico(client: IndicoClient) -> dict[str, Any]:
    """Return the token owner's ``/api/user/`` record, or {} when Indico gives none.

    Indico answers ``null`` without a token, and refuses a token without the
    read:user scope (which Classic API tokens lack); whoami still reports the
    rest, so a refusal here is no error.
    """
    try:
        user: Any = await client.api("user/")
    except (IndicoError, ValueError):  # ValueError: a reply that is not JSON
        return {}
    return user if isinstance(user, dict) else {}


@app.tool(annotations=_reader("Show the Indico identity in use"))
async def whoami(
    instance: Annotated[str | None, _instance_field()] = None,
) -> WhoAmI:
    """
    Show which Indico user this server acts as, and whether Indico accepts its token.

    Run this first when a tool fails with auth_required, token_rejected,
    insufficient_scope or forbidden, or returns less than expected. It reports
    where the token comes from (token_source), whose it is, and whether the
    export API, which every read uses, accepts it (export_api), with a
    next_step when something is wrong. It never returns the token itself.
    """
    cfg = _instance_config(instance)
    client = _client(instance)
    hint = _credential_hint(cfg)

    source: TokenSource
    access = get_access_token() if _bearer_auth else None
    if access is not None:
        # The verified identity from the token check: no second lookup.
        source = "bearer"
        user = {"id": access.subject, **access.claims}
    else:
        source = "environment" if cfg.token else "none"
        user = await _user_from_indico(client)
        user["name"] = user_full_name(user)

    export_api: ExportApiStatus = "ok"
    next_step: str | None = None
    try:
        await client.export("categ/0", limit=0)
    except IndicoError as e:
        if e.category == "token_rejected":
            _forget_rejected_token()
        if e.category == "insufficient_scope":
            export_api = "insufficient_scope"
            next_step = (
                "The token lacks the 'read:legacy_api' scope every read needs: "
                f"use a 'Classic API' token. {hint}"
            )
        elif e.category in ("token_rejected", "auth_required"):
            export_api = "token_rejected"
            next_step = f"Indico refused the token. {hint}"
        else:
            # The error's own text says whether waiting or retrying helps.
            if e.category in ("upstream_unavailable", "rate_limited"):
                export_api = "unavailable"
            elif e.category == "forbidden":
                export_api = "forbidden"
            else:
                export_api = "error"
            next_step = f"Indico's export API failed: {e}"
    if next_step is None and source == "none":
        next_step = f"No token is in use, so only public content is visible. {hint}"

    user_id = user.get("id")
    return WhoAmI(
        instance=cfg.name,
        base_url=cfg.base_url,
        token_source=source,
        user_id=str(user_id) if user_id is not None else None,
        name=user.get("name"),
        email=user.get("email"),
        export_api=export_api,
        next_step=next_step,
    )


@app.tool(
    annotations=ToolAnnotations(
        title="List Indico instances",
        read_only_hint=True,
        # Reads only this server's configuration, never Indico.
        open_world_hint=False,
    )
)
async def list_instances() -> InstanceList:
    """
    List configured Indico instances and the default instance name.

    Use this first if you are unsure which `instance` values are valid.
    """
    if _config is None:
        msg = "Indico MCP server is not initialised — lifespan did not run"
        raise RuntimeError(msg)
    return InstanceList(default=_config.default_name, instances=_config.instance_names)


@app.tool(annotations=_reader("Search categories"))
async def search_categories(
    query: Annotated[
        str, Field(description="Name or partial name of the category to search for.")
    ],
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Category]:
    """
    Search for Indico categories by name.

    Returns matching categories with their ID, title, full breadcrumb path from the root,
    and event/subcategory counts. Use this to discover the category_id needed by other tools
    when you don't already know it (e.g. 'OKC Colloquia', 'HGTD Speakers Committee').

    Returns up to 10 results. Refine the query if too many or too few results appear.
    """
    client = _client(instance)
    try:
        data = await client.get("category/search", q=query)
    except IndicoError as e:
        raise _tool_error(e) from e

    categories = [
        Category(
            id=c["id"],
            title=c.get("title"),
            path=" > ".join(p["title"] for p in c.get("path", [])),
            has_events=c.get("has_events"),
            has_children=c.get("has_children"),
            event_count=c.get("deep_event_count"),
            is_protected=c.get("is_protected"),
        )
        for c in data.get("categories", [])
    ]
    total = data.get("total_count")
    truncated = total is not None and total > len(categories)
    note = None
    if truncated:
        note = (
            f"Showing {len(categories)} of {total} matching categories; "
            "use a more specific query to narrow them."
        )
    elif not categories:
        note = (
            f"No categories match '{query}'. Try a shorter query, or "
            "find_events_by_title to find the category through one of its events."
        )
    return ListResult[Category](
        items=categories, total=total, truncated=truncated, note=note
    )


@app.tool(annotations=_reader("Find events by title"))
async def find_events_by_title(
    title: Annotated[
        str, Field(description="Event title or partial title to search for.")
    ],
    from_date: Annotated[
        date_ | None, Field(description="Start date filter (YYYY-MM-DD).")
    ] = None,
    to_date: Annotated[
        date_ | None, Field(description="End date filter (YYYY-MM-DD).")
    ] = None,
    limit: Annotated[int, _limit_field("events", default=10, maximum=100)] = 10,
    offset: Annotated[int, _offset_field("title matches")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Event]:
    """
    Search for events by title across the entire Indico instance.

    Each result includes category_id and category name, making this the most direct
    way to discover which category a meeting series belongs to when you know part of
    the event title but not the category ID.

    Example: searching 'AlbaNova ATLAS meeting' returns events whose category field
    reads 'Stockholm' with category_id=1384, immediately revealing where those
    meetings live so you can pass that ID to other tools.

    Results are the most recent matches first. With a date filter, only the 100
    most recent title matches (from `offset`) are considered; `truncated` and
    `note` say when that window was full, so older events in the range may be
    missing. `offset` counts title matches: pass the previous next_offset.
    Indico sets the order and breaks ties between events that start together
    differently per request, so such an event can be repeated or skipped where
    pages meet.
    """
    return await _title_search(
        _client(instance),
        title,
        limit=limit,
        offset=offset,
        from_date=from_date,
        to_date=to_date,
        empty_hint=f"No title matches '{title}' in the date range. Try a shorter "
        "title fragment, drop from_date/to_date, or use search_events_by_keyword.",
    )


@app.tool(annotations=_reader("Browse subcategories"))
async def browse_category(
    category_id: Annotated[
        int, Field(description="Indico category ID. Use 0 for the root.")
    ] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[SubcategorySample]:
    """
    List the direct subcategories of an Indico category, with event counts.

    Works by fetching a batch of recent events from the category and collecting the
    distinct (category_id, category_title) pairs from their metadata. This is the
    reliable fallback when the REST API is not available on an instance.

    Use this to navigate the category hierarchy: start at the root (0), pick a
    subcategory, call browse_category again on that ID, and so on until you find
    the right leaf category to pass to search_category_events or get_category_contributions.

    Note: subcategories with no events in the sampled batch may not appear.
    """
    client = _client(instance)
    try:
        # The most recent events: a bounded sample (a category export carries every
        # event's description, and 500 of them timed out on indico.cern.ch).
        data = await client.export(
            f"categ/{category_id}",
            limit=_BROWSE_SAMPLE,
            order="start",
            descending="yes",
        )
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)

    seen: dict[int, dict[str, Any]] = {}
    for event in results:
        cid = event.get("categoryId")
        ctitle = event.get("category")
        # An event directly in the category itself is no subcategory.
        if cid is None or str(cid) == str(category_id):
            continue
        if cid not in seen:
            seen[cid] = {"id": cid, "title": ctitle, "sampled_event_count": 0}
        seen[cid]["sampled_event_count"] += 1

    # Sort by most events first so the busiest subcategories appear at the top
    ranked = sorted(seen.values(), key=lambda x: -x["sampled_event_count"])
    note = (
        f"Counted from a sample of {len(results)} events; subcategories "
        "without events in the sample are not listed. list_category_info lists "
        "every direct subcategory."
    )
    if not ranked:
        note += (
            f" None of the sampled events is in a subcategory of {category_id}: "
            "search_category_events lists the category's own events."
        )
    return ListResult[SubcategorySample](
        items=[SubcategorySample.model_validate(c) for c in ranked],
        truncated=False,
        note=note,
    )


@app.tool(annotations=_reader("Get contributions across a category"))
async def get_category_contributions(
    category_id: Annotated[int, Field(description="Indico category ID.")],
    from_date: Annotated[
        date_ | None, Field(description="Start date filter (YYYY-MM-DD).")
    ] = None,
    to_date: Annotated[
        date_ | None, Field(description="End date filter (YYYY-MM-DD).")
    ] = None,
    limit: Annotated[int, _limit_field("contributions", default=100)] = 100,
    offset: Annotated[int, _offset_field("contributions")] = 0,
    include_attachments: Annotated[
        bool,
        Field(
            description="If true, include contribution attachment metadata in each result."
        ),
    ] = False,
    instance: Annotated[str | None, _instance_field()] = None,
    include_notes: Annotated[
        bool,
        Field(
            description="If true, include built-in contribution minutes. Defaults to false to keep category-wide results compact."
        ),
    ] = False,
) -> ListResult[CategoryContribution]:
    """
    Get contributions from the events in a category within an optional date range.

    Returns a flat list of contributions, each annotated with event_id, event_title, and event_start
    so you know which event each contribution belongs to.

    Built-in minutes are omitted unless include_notes is true.

    This is far more efficient than listing events and calling get_event_contributions for each one.
    Use it for: finding all talks by a speaker across a series of meetings, analysing themes across
    colloquia, counting talks matching a title pattern, or any aggregation over multiple events.

    `limit` and `offset` count contributions, in event order (start time, then
    event ID). One call reads at most 500 events; a page that needs more says
    so, and a narrower date range reaches later events.
    """
    client = _client(instance)
    # Read events in batches until offset + limit + 1 contributions are in hand
    # (the extra one tells a full last page from a truncated one), the events
    # run out, or the batch cap is reached. Each row is a raw contribution with
    # its event's header; only the returned page is normalised.
    wanted = offset + limit + 1
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    events_read = 0
    exhausted = False
    # The export orders by start time only, so events starting together can
    # come back in a different order per request; skip any already read.
    # Batches end on a change of start time (_without_trailing_tie) and ties
    # are put in event ID order, so the scan reads each event once, in the same
    # order on every call.
    seen_events: set[str] = set()
    # Start time of the first run of ties that filled a whole batch: it cannot
    # be held back, so the next batch may skip some of its events.
    crowded_start: dict[str, Any] | None = None
    # Whether any event came with a contributions list, even an empty one: an
    # export that withholds the detail leaves the key out altogether.
    detail_given = False
    for _ in range(_MAX_CATEGORY_EVENT_BATCHES):
        try:
            data = await client.export(
                f"categ/{category_id}",
                detail="contributions",
                **{
                    "from": _iso(from_date),
                    "to": _iso(to_date),
                    "limit": _CATEGORY_EVENT_BATCH,
                    "offset": events_read,
                    "order": "start",
                },
            )
        except IndicoError as e:
            raise _tool_error(e) from e
        events = extract_results(data)
        full_batch = len(events) == _CATEGORY_EVENT_BATCH
        if full_batch:
            held = _without_trailing_tie(events)
            if len(held) == len(events) and crowded_start is None:
                crowded_start = events[-1].get("startDate") or {}
            events = held
        events_read += len(events)
        for event in _ties_by_id(events):
            if str(event.get("id")) in seen_events:
                continue
            seen_events.add(str(event.get("id")))
            event_ctx = normalize_event_header(event)
            detail_given = detail_given or "contributions" in event
            rows.extend((c, event_ctx) for c in event.get("contributions", []))
        if not full_batch:
            exhausted = True
            break
        if len(rows) >= wanted:
            break
    else:
        # The cap was reached on a full batch: one more event says whether any follow.
        exhausted = not await _category_has_events(
            client, category_id, from_date, to_date, offset=events_read
        )

    if not rows and events_read > 0 and not detail_given:
        msg = (
            f"Category {category_id} has {events_read} events but no contributions were "
            "returned. The token most likely lacks the 'Classic API' (legacy_api) scope "
            "required for detail=contributions. Enable it under My Profile → Personal "
            "Tokens on the Indico instance."
        )
        raise IndicoToolError(msg, category="insufficient_scope")

    window = [
        CategoryContribution.model_validate(
            normalize_contribution(
                c, include_attachments=include_attachments, include_note=include_notes
            )
            | event_ctx
        )
        for c, event_ctx in rows[offset : offset + limit]
    ]
    # The batch cap stopped the scan: later events exist but no offset reaches them.
    capped = not exhausted and len(rows) < wanted
    notes = []
    if capped:
        notes.append(
            f"Only the first {events_read} events of the category are read per "
            "call; narrow the date range (from_date/to_date) to reach later events."
        )
    elif not rows and events_read > 0:
        notes.append(
            f"The category's {events_read} events in this date range have no "
            "contributions. get_event_details shows an event's own description "
            "and notes."
        )
    if crowded_start is not None:
        when = " ".join(
            str(crowded_start[k])
            for k in ("date", "time", "tz")
            if crowded_start.get(k)
        )
        notes.append(
            f"{_CATEGORY_EVENT_BATCH} or more events start at {when or 'one time'}, "
            "and Indico orders them differently per request, so some of them may be "
            "missing here or repeated across pages. Narrow from_date/to_date to that day and list its events "
            "with search_category_events, then read each with get_event_contributions."
        )
    return ListResult[CategoryContribution](
        **_page(
            window,
            offset,
            what="contributions",
            # A crowded run may have lost events, so no total is exact then.
            total=len(rows) if exhausted and crowded_start is None else None,
            more=len(rows) > offset + limit,
            incomplete=capped or crowded_start is not None,
            extra_note=" ".join(notes) or None,
            empty_hint="The category has no events in this date range: widen "
            "from_date/to_date, or check category_id with search_categories.",
        )
    )


def _without_trailing_tie(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the run of events at the end of a full batch that share its last start.

    The export orders by start time alone, and the run may continue past the
    batch, in another order on the next request; held back, it is read whole by
    the next batch, which starts where the run does. A run that fills the batch
    cannot be held back and is kept; the caller flags the listing as incomplete,
    as the next batch may skip some of the run's events.
    """
    last_start = events[-1].get("startDate")
    kept = len(events)
    while kept and events[kept - 1].get("startDate") == last_start:
        kept -= 1
    return events[:kept] or events


def _ties_by_id(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return events ordered by start, as given, with each run of ties by event ID."""
    return [
        event
        for _, run in itertools.groupby(events, key=lambda e: e.get("startDate"))
        for event in sorted(run, key=lambda e: int(e.get("id") or 0))
    ]


async def _category_has_events(
    client: IndicoClient,
    category_id: int,
    from_date: date_ | None,
    to_date: date_ | None,
    *,
    offset: int,
) -> bool:
    """Return whether the category has an event past the first `offset` in range."""
    try:
        data = await client.export(
            f"categ/{category_id}",
            **{
                "from": _iso(from_date),
                "to": _iso(to_date),
                "limit": 1,
                "offset": offset,
                "order": "start",
            },
        )
    except IndicoError as e:
        raise _tool_error(e) from e
    return bool(extract_results(data))


@app.tool(annotations=_reader("List events in a category"))
async def search_category_events(
    category_id: Annotated[
        int,
        Field(
            description="Indico category ID. Use 0 for the root (all public events)."
        ),
    ] = 0,
    from_date: Annotated[
        date_ | None, Field(description="Start date filter (YYYY-MM-DD).")
    ] = None,
    to_date: Annotated[
        date_ | None, Field(description="End date filter (YYYY-MM-DD).")
    ] = None,
    keyword: Annotated[
        str | None,
        Field(description="Filter event titles by this keyword (case-insensitive)."),
    ] = None,
    limit: Annotated[
        int,
        _limit_field("events"),
    ] = DEFAULT_LIMIT,
    offset: Annotated[int, _offset_field("events")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Event]:
    """
    List events in an Indico category, optionally filtered by date range and keyword.

    Returns a list of events with id, title, type, start/end times, location, and URL.
    Use get_event_details or get_event_contributions to drill into a specific event.

    Events come in start-time order as Indico sorts them, one request per page.
    Indico breaks ties between events that start together differently per
    request, so such an event can be repeated or skipped where pages meet.
    """
    client = _client(instance)
    params: dict[str, Any] = {
        "from": _iso(from_date),
        "to": _iso(to_date),
        "q": keyword,  # server-side title filter; applied before limit
        # One more than the limit, to tell a full last page from a truncated one.
        "limit": limit + 1,
        "offset": offset,
        "order": "start",
    }
    try:
        data = await client.export(f"categ/{category_id}", **params)
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    more = len(results) > limit
    window = [Event.model_validate(normalize_event(r)) for r in results[:limit]]
    return ListResult[Event](
        **_page(
            window,
            offset,
            what="events",
            total=None if more else offset + len(window),
            more=more,
            empty_hint="Widen from_date/to_date, drop keyword, or check "
            "category_id with search_categories or browse_category.",
            indico_order=True,
        )
    )


@app.tool(annotations=_reader("Get event Zoom details"))
async def get_event_zoom_info(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    instance: Annotated[str | None, _instance_field()] = None,
) -> EventZoomInfo:
    """Get available Zoom links and passcodes for one event.

    Reads the event description and its entry in the permission-filtered category
    calendar for the UTC start date. Links and explicitly labelled passcodes
    may refer to different rooms. No session or room association is inferred.
    A missing link or passcode does not establish that no meeting exists. Treat
    join URLs and passcodes as sensitive and share only as requested by the user.
    """
    client = _client(instance)
    try:
        async with asyncio.timeout(client.request_timeout):
            return await _event_zoom_info(client, event_id)
    except TimeoutError as exc:
        msg = f"Zoom lookup exceeded {client.request_timeout:g} s. Try again later."
        raise IndicoToolError(msg, category="upstream_unavailable") from exc


async def _event_zoom_info(client: IndicoClient, event_id: int) -> EventZoomInfo:
    try:
        data = await client.export(f"event/{event_id}", detail="events", tz="UTC")
    except IndicoError as e:
        raise _tool_error(e) from e
    results = extract_results(data)
    if not results:
        raise _event_not_found(event_id)
    raw = results[0]
    description = raw.get("description") or ""
    links = zoom_links(description)
    passcodes = calendar_passcodes(description)
    status: str = "missing_metadata"
    # The legacy event ICS omits Zoom plugin data. The category ICS includes it.
    try:
        category_id = int(raw["categoryId"])
        day = date_.fromisoformat(raw["startDate"]["date"]).isoformat()
        host = urlsplit(str(raw["url"])).hostname
    except (KeyError, TypeError, ValueError):
        host = None
    if host:
        uid = f"indico-event-{event_id}@{host}"
        try:
            ics = await client.category_calendar(category_id, day)
            text = await asyncio.to_thread(event_calendar_description, ics, uid)
        except IndicoError as exc:
            status = exc.category
        except ValueError:
            status = "invalid_calendar"
        else:
            if text is None:
                status = "event_not_uniquely_found"
            else:
                links = list(dict.fromkeys(links + zoom_links(text)))
                passcodes = list(dict.fromkeys(passcodes + calendar_passcodes(text)))
                status = "matched"
    result = EventZoomInfo.model_validate(
        {
            "id": event_id,
            "title": raw.get("title"),
            "url": raw.get("url"),
            "zoom_links": links,
            "passcodes": passcodes,
            "calendar_export_status": status,
        }
    )
    if _json_bytes(result) > MAX_RESULT_BYTES:
        msg = f"Zoom details exceed the result limit. Open the Indico page for event {event_id}."
        raise IndicoToolError(msg, category="too_large")
    return result


@app.tool(annotations=_reader("Get event details"))
async def get_event_details(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    include_attachments: Annotated[
        bool,
        Field(
            description="If true, include contribution attachment metadata in the event output."
        ),
    ] = False,
    instance: Annotated[str | None, _instance_field()] = None,
    include_notes: Annotated[
        bool,
        Field(
            description="Include built-in event and contribution minutes (default true). Set false to omit notes throughout the result."
        ),
    ] = True,
    contribution_limit: Annotated[
        int,
        Field(
            description="Maximum contributions to list; 0 for the event metadata alone.",
            ge=0,
            le=MAX_LIMIT,
        ),
    ] = 20,
) -> EventDetails:
    """
    Get full metadata for an event, including its first contributions.

    Returns event title, description, dates, location, built-in minutes when
    available, and up to `contribution_limit` contributions (including their
    minutes when available). `contribution_count` says how many there are in
    all; get_event_contributions pages through the rest.
    Set include_notes to false to omit both event and contribution minutes.
    """
    client = _client(instance)
    try:
        data = await client.export(f"event/{event_id}", detail="contributions")
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    if not results:
        raise _event_not_found(event_id)

    raw_contribs = results[0].get("contributions", [])
    event = EventDetails.model_validate(
        normalize_event(results[0], include_note=include_notes)
    )
    budget = MAX_RESULT_BYTES - _ENVELOPE_BYTES - _json_bytes(event)
    if budget < 0:
        msg = (
            f"Event {event_id}'s own metadata is over the {MAX_RESULT_BYTES}-byte "
            "result limit; retry with include_notes=false."
        )
        raise IndicoToolError(msg, category="too_large")
    window = [
        Contribution.model_validate(
            normalize_contribution(
                c, include_attachments=include_attachments, include_note=include_notes
            )
        )
        for c in raw_contribs[:contribution_limit]
    ]
    kept = _fit(window, budget)
    event.contributions = window[:kept]
    event.contribution_count = len(raw_contribs)
    if kept < len(raw_contribs):
        event.contributions_truncated = True
        event.next_step = (
            f"Showing {kept} of {len(raw_contribs)} contributions. Call "
            f"get_event_contributions(event_id={event_id}, offset={kept}) for the rest."
        )
    return event


@app.tool(annotations=_reader("List event contributions"))
async def get_event_contributions(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    limit: Annotated[int, _limit_field("contributions")] = DEFAULT_LIMIT,
    offset: Annotated[int, _offset_field("contributions")] = 0,
    include_attachments: Annotated[
        bool,
        Field(
            description="If true, include attachment metadata for each contribution."
        ),
    ] = False,
    instance: Annotated[str | None, _instance_field()] = None,
    include_notes: Annotated[
        bool,
        Field(
            description="Include built-in contribution minutes (default true). Set false for compact results."
        ),
    ] = True,
) -> ListResult[Contribution]:
    """
    List contributions for an event.

    Each contribution includes: title, speakers, authors, start time, duration,
    session, track, abstract/description, room, and built-in minutes when available.
    Set include_notes to false to omit minutes.

    `truncated` says when more follow; pass `next_offset` as `offset` to get them.
    """
    client = _client(instance)
    try:
        data = await client.export(f"event/{event_id}", detail="contributions")
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    if not results:
        raise _event_not_found(event_id)

    raw_contribs = results[0].get("contributions", [])
    window = [
        Contribution.model_validate(
            normalize_contribution(
                c, include_attachments=include_attachments, include_note=include_notes
            )
        )
        for c in raw_contribs[offset : offset + limit]
    ]
    return ListResult[Contribution](
        **_page(
            window,
            offset,
            what="contributions",
            total=len(raw_contribs),
            skip_hint="Retry with include_notes=false and include_attachments=false, or ",
            empty_hint="The event lists no contributions; get_event_details shows "
            "its metadata.",
        )
    )


@app.tool(annotations=_reader("Get event sessions"))
async def get_event_sessions(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    include_attachments: Annotated[
        bool,
        Field(
            description="If true, include attachment metadata for contributions inside each session."
        ),
    ] = False,
    instance: Annotated[str | None, _instance_field()] = None,
    include_notes: Annotated[
        bool,
        Field(
            description="Include built-in session-block and nested contribution minutes (default true). Set false to omit all notes."
        ),
    ] = True,
    limit: Annotated[int, _limit_field("session blocks", default=20)] = 20,
    offset: Annotated[int, _offset_field("session blocks")] = 0,
) -> ListResult[Session]:
    """
    Get the session structure for an event, with each session's contributions nested inside.

    Useful for understanding how an event agenda is organised into parallel tracks or blocks.
    Each session block includes title, conveners, times, room, built-in minutes
    when available, and its contributions (including their minutes).
    Set include_notes to false to omit notes from both blocks and contributions.

    `limit` and `offset` count session blocks. A block too large for one result
    (a poster session, say) lists only its first contributions and sets
    `contributions_truncated`; get_event_contributions pages through them all.
    """
    client = _client(instance)
    try:
        data = await client.export(f"event/{event_id}", detail="sessions")
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    if not results:
        raise _event_not_found(event_id)

    raw_sessions = results[0].get("sessions", [])
    window = [
        _fit_session(
            Session.model_validate(
                normalize_session(
                    s,
                    include_attachments=include_attachments,
                    include_note=include_notes,
                )
            )
        )
        for s in raw_sessions[offset : offset + limit]
    ]
    trimmed = any(s.contributions_truncated for s in window)
    return ListResult[Session](
        **_page(
            window,
            offset,
            what="session blocks",
            total=len(raw_sessions),
            extra_note=(
                "A block with contributions_truncated lists only its first "
                f"contributions; get_event_contributions(event_id={event_id}) pages "
                "through them all."
            )
            if trimmed
            else None,
            skip_hint="Retry with include_notes=false and include_attachments=false, or ",
            empty_hint="The event has no sessions; get_event_contributions lists "
            "its contributions.",
        )
    )


def _fit_session(session: Session) -> Session:
    """Cut a session block's contributions so the block alone fits in a result."""
    budget = MAX_RESULT_BYTES - _ENVELOPE_BYTES
    if not session.contributions or _json_bytes(session) <= budget:
        return session
    header = _json_bytes(session.model_copy(update={"contributions": None}))
    kept = _fit(session.contributions, budget - header)
    return session.model_copy(
        update={
            "contributions": session.contributions[:kept],
            "contributions_truncated": True,
        }
    )


@app.tool(annotations=_reader("Search events by keyword"))
async def search_events_by_keyword(
    keyword: Annotated[str, Field(description="Search term.")],
    limit: Annotated[int, _limit_field("events", default=20, maximum=100)] = 20,
    offset: Annotated[int, _offset_field("matches")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Event]:
    """
    Full-text search for events matching a keyword.

    Uses the Indico search API if available, otherwise falls back to the
    legacy title-search export endpoint (also when the token lacks the
    read:everything scope the search API needs), which returns the same
    records as find_events_by_title. Returns matching events
    with id, title, category, dates, and URL. `truncated` and `note` say when
    paging stopped before `limit` matches were collected; `total` counts all
    matches when the search API reports it. Indico sets the order of matches
    and may break ties differently per request, so a match can be repeated or
    skipped where pages meet.
    """
    client = _client(instance)

    # Indico's search API serves fixed pages of _SEARCH_PAGE_SIZE hits, so the
    # offset picks the first page to fetch and how many of its hits to skip.
    first_page, skip = divmod(offset, _SEARCH_PAGE_SIZE)
    wanted = skip + limit

    # Try the modern search API first. Offsets count its hits, including any
    # without an event, so hit_ids keeps a None for those.
    hit_ids: list[int | None] = []
    total: int | None = None
    more_pages = False
    hit_page_cap = False
    pages_fetched = 0
    try:
        # Search API returns {"results": [{"event_id": ..., ...}], "pages": n}, one page at a time
        page = first_page + 1
        max_pages = _MAX_SEARCH_PAGES
        while len(hit_ids) < wanted:
            data = await client.get(
                "search/api/search", q=keyword, type="event", page=page
            )
            pages_fetched += 1
            total = data.get("total")
            hits = data.get("results", [])
            hit_ids += [r.get("event_id") or None for r in hits]
            if pages_fetched == 1 and hits:
                # Pages are fixed-size, so the request needs at most ceil(wanted / page size) of them.
                max_pages = min(math.ceil(wanted / len(hits)), _MAX_SEARCH_PAGES)
            more_pages = page < data.get("pages", 0)
            if not more_pages:
                break
            if pages_fetched >= max_pages:
                hit_page_cap = len(hit_ids) < wanted
                break
            page += 1
    except IndicoError as e:
        if e.status_code not in _FALLBACK_STATUSES:
            raise _tool_error(e) from e
        # Search API not available on this instance or to this token, fall through to legacy
    else:
        # The search API answered, so its hits are the result, even when there
        # are none from this offset; the title search would mix in other events.
        window_ids = hit_ids[skip : skip + limit]
        try:
            events = await _export_events(
                client, [i for i in window_ids if i is not None]
            )
        except IndicoError as e:
            raise _tool_error(e) from e
        position = {str(i): n for n, i in reversed(list(enumerate(window_ids)))}
        return ListResult[Event](
            **_page(
                events,
                offset,
                what="events",
                total=total,
                more=hit_page_cap or more_pages or len(hit_ids) > skip + limit,
                positions=[position[str(e.id)] for e in events],
                scanned=len(window_ids),
                extra_note=(
                    f"Stopped after {pages_fetched} search pages; use a more specific "
                    "keyword, or continue from next_offset."
                )
                if hit_page_cap
                else None,
                empty_hint="Try another keyword, or find_events_by_title with a "
                "fragment of the event title.",
                indico_order=True,
            )
        )

    # Legacy: search via the export title-search endpoint
    return await _title_search(
        client,
        keyword,
        limit=limit,
        offset=offset,
        empty_hint="Try another keyword, or find_events_by_title with a "
        "fragment of the event title.",
    )


@app.tool(annotations=_reader("Get category info"))
async def list_category_info(
    category_id: Annotated[
        int, Field(description="Indico category ID. Use 0 for the root.")
    ] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> CategoryInfo:
    """
    Get metadata about an Indico category: name, parent ID, and subcategory IDs.

    Useful for navigating the category hierarchy to find the right category_id
    before using search_category_events. Where the info endpoint is missing or
    the token lacks the read:everything scope, only an event count from the
    export API is returned; it counts at most 100 events, and
    event_count_is_lower_bound says when the category has more. An empty
    count can also mean the category does not exist or the token cannot read
    it; the note says so.
    """
    client = _client(instance)
    scope_refused = False

    # Try the category info endpoint first (returns richer category data)
    try:
        # Returns {"category": {"id", "title", "parent_path": [...]}, "subcategories": [...]}
        data = await client.get(f"category/{category_id}/info")
        category = data.get("category", {})
        parent_path = category.get("parent_path") or []
        return CategoryInfo(
            id=category.get("id", category_id),
            title=category.get("title"),
            parent_id=parent_path[-1].get("id") if parent_path else None,
            subcategories=[
                CategoryRef(id=c["id"], title=c.get("title"))
                for c in data.get("subcategories", [])
            ]
            or None,
        )
    except IndicoError as e:
        # The route exists on Indico 3.x, so a 404 means the category does not, and a
        # 403 is a refusal; the export fallback would report either as an empty category.
        if e.status_code == 404:
            msg = f"Category {category_id} not found; use search_categories to find the ID."
            raise _tool_error(e, msg) from e
        # A token without the read:everything scope (e.g. a Classic API-only
        # token) is refused here whatever the category, with a 403
        # insufficient_scope or, with a token, a login page the client reports
        # the same way; the export answers it.
        scope_refused = e.category == "insufficient_scope"
        if e.status_code == 403 and not scope_refused:
            msg = (
                f"Category {category_id} is protected or the token lacks access "
                "(category info needs a token with the read:everything scope)."
            )
            raise _tool_error(e, msg) from e
        if e.status_code != 405 and not scope_refused:
            raise _tool_error(e) from e
        # 405: category info endpoint not available on this instance, fall through to export

    # Fallback: count from a capped export read. The limit applies before
    # Indico drops hidden events, so a short count does not mean the category
    # ends there; a second read of the same size past the cap tells whether it
    # holds more visible events (one hidden event there would hide them from a
    # single-event read). order=id keeps the two reads from overlapping.
    # Without the flag, visible events are missed only if more than
    # 2 x _CATEGORY_COUNT_CAP events exist and all those in the second read are
    # hidden, which no answer shows, so the note does not hedge for it.
    resource = f"categ/{category_id}"
    try:
        data = await client.export(resource, limit=_CATEGORY_COUNT_CAP, order="id")
    except IndicoError as e:
        raise _tool_error(e) from e
    count = data.get("count", 0)

    notes = []
    if scope_refused:
        notes.append(
            "Full category metadata needs a token with the read:everything scope; "
            "event_count counts only the events this token can see."
        )
    else:
        notes.append("Full category metadata not available on this instance.")

    capped = False
    try:
        past_cap = await client.export(
            resource,
            limit=_CATEGORY_COUNT_CAP,
            offset=_CATEGORY_COUNT_CAP,
            order="id",
        )
    except IndicoError as e:
        # The count is known; only whether more events follow is not.
        notes.append(
            f"Could not check for events past the first {_CATEGORY_COUNT_CAP} "
            f"({e}), so event_count may be a lower bound."
        )
    else:
        capped = past_cap.get("count", 0) > 0
        if capped:
            notes.append(
                f"Only the first {_CATEGORY_COUNT_CAP} events were read and the "
                "category has more, so event_count is a lower bound."
            )
        elif count == 0:
            # The export answers a missing category, a protected one and an
            # empty one alike: 200 with no results.
            notes.append(
                f"Indico's export answers the same for a category that does not "
                f"exist, one this token cannot read and an empty one, so category "
                f"{category_id} may not exist or may be protected. Check the ID "
                "with search_categories."
            )
    notes.append("Use search_category_events to list events.")
    return CategoryInfo(
        id=category_id,
        event_count=count,
        event_count_is_lower_bound=True if capped else None,
        note=" ".join(notes),
    )


@app.tool(annotations=_reader("List event attachments"))
async def list_event_attachments(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    contribution_id: Annotated[
        ContributionId | None,
        Field(
            description="If set, only list attachments for this contribution "
            "(its ID as the listings return it: a number, or a legacy string)."
        ),
    ] = None,
    limit: Annotated[int, _limit_field("attachments", default=MAX_LIMIT)] = MAX_LIMIT,
    offset: Annotated[int, _offset_field("attachments")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Attachment]:
    """
    List all file attachments and links for an event (or a specific contribution).

    Returns a flat list of attachments, each with: id, title, filename, content_type,
    size_bytes, download_url, and the folder/contribution/event context it belongs to.

    Use this to discover what files (slides, papers, minutes, etc.) are attached to
    an event or contribution before fetching one by its download_url.

    `truncated` says when more follow; pass `next_offset` as `offset` to get them.
    """
    client = _client(instance)
    try:
        data = await client.export(f"event/{event_id}", detail="contributions")
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    if not results:
        raise _event_not_found(event_id)

    event = results[0]
    attachments: list[dict[str, Any]] = []

    def _collect(obj: dict[str, Any], context: dict[str, Any]) -> None:
        for folder in obj.get("folders", []):
            folder_title = folder.get("title", "")
            for att in folder.get("attachments", []):
                entry = normalize_attachment(att)
                entry["folder"] = folder_title
                entry.update(context)
                attachments.append(entry)

    # Event-level attachments
    _collect(event, {"event_id": event_id})

    # Contribution-level attachments
    for contrib in event.get("contributions", []):
        cid = contrib.get("id")
        # The export API gives contribution IDs as strings ("1502").
        if contribution_id is not None and str(cid) != str(contribution_id):
            continue
        ctx = {
            "event_id": event_id,
            "contribution_id": cid,
            "contribution_title": contrib.get("title"),
        }
        _collect(contrib, ctx)

        # Subcontribution-level attachments
        for subcontrib in contrib.get("subContributions", []):
            sub_ctx = {
                **ctx,
                "subcontribution_id": subcontrib.get("id"),
                "subcontribution_title": subcontrib.get("title"),
            }
            _collect(subcontrib, sub_ctx)

    window = [
        Attachment.model_validate(a) for a in attachments[offset : offset + limit]
    ]

    note: str | None = None
    if not attachments:
        note = (
            f"No attachments found for contribution {contribution_id}. Drop "
            "contribution_id to list the whole event's attachments."
            if contribution_id
            else "No attachments found for this event. get_event_details shows "
            "the event's notes and links."
        )

    return ListResult[Attachment](
        **_page(
            window, offset, what="attachments", total=len(attachments), extra_note=note
        )
    )


@app.tool(
    tags={LOCAL_FILES_TAG},
    annotations=ToolAnnotations(
        title="Download an attachment to disk",
        read_only_hint=False,
        # Never overwrites: an existing file gets a numbered sibling instead.
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
)
async def download_attachment(
    download_url: Annotated[
        str, Field(description="The download_url from list_event_attachments output.")
    ],
    save_to: Annotated[
        str | None,
        Field(
            description="Local file path to save the file to. If not provided, saves to a temp directory."
        ),
    ] = None,
    instance: Annotated[str | None, _instance_field()] = None,
) -> DownloadedFile:
    """
    Download a file attachment from Indico and save it locally.

    Use list_event_attachments first to get the download_url for the file you want.
    Returns the local file path, filename, content type, and size.

    Files are saved to a temporary directory by default, or to a specified path.
    Maximum file size: 100 MB.

    IMPORTANT — data sensitivity: the file content will be read by the LLM if you
    open or parse it after downloading. If list_event_attachments showed
    `is_protected: true` for this attachment, or if the event appears to contain
    confidential material, confirm with the user before proceeding.
    """
    client = _client(instance)
    try:
        result = await client.download(download_url)
    except IndicoError as e:
        raise _tool_error(e) from e

    if save_to:
        dest = Path(save_to)
    else:
        tmp_dir = Path(tempfile.gettempdir()) / "indico-mcp-downloads"
        # result.filename is already reduced to a basename in the client layer;
        # this also makes it a name Windows accepts.
        dest = tmp_dir / _local_file_name(result.filename)

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Avoid overwriting: append a suffix if needed
        if dest.exists():
            stem = dest.stem
            suffix = dest.suffix
            counter = 1
            while dest.exists():
                dest = dest.with_name(f"{stem}_{counter}{suffix}")
                counter += 1

        dest.write_bytes(result.content)
    except OSError as e:
        # A bad save_to, a full disk, or a path over Windows' length limit.
        msg = (
            f"Could not write {dest}: {e.strerror or e}. Pass a different "
            "save_to, such as a short path in a writable directory."
        )
        raise IndicoToolError(msg, category="invalid_argument") from e

    return DownloadedFile(
        path=str(dest),
        filename=result.filename,
        content_type=result.content_type,
        size_bytes=result.size,
    )


@app.tool(
    tags={INLINE_FILES_TAG},
    output_schema=AttachmentContent.model_json_schema(),
    annotations=_reader("Read an attachment"),
)
async def get_attachment_content(
    download_url: Annotated[
        str, Field(description="The download_url from list_event_attachments output.")
    ],
    instance: Annotated[str | None, _instance_field()] = None,
) -> ToolResult:
    """
    Fetch a file attachment from Indico and return its content directly.

    Use list_event_attachments first to get the download_url for the file you want.
    The file is returned as an embedded resource with its MIME type, alongside its
    metadata (filename, content_type, size_bytes, url); nothing is written to disk.
    Files over 2 MB are not returned inline: the result then carries only the
    metadata, content_included=false, and a next_step with the URL for the user.

    IMPORTANT — data sensitivity: the returned content is read by the LLM. If
    list_event_attachments showed `is_protected: true` for this attachment, or if
    the event appears to contain confidential material, confirm with the user
    before calling this.
    """
    client = _client(instance)
    try:
        result = await client.download(download_url, max_size=HTTP_MAX_ATTACHMENT_BYTES)
    except FileTooLargeError as e:
        meta = AttachmentContent(
            filename=e.filename,
            content_type=_mime_type(e.content_type),
            size_bytes=e.size,
            url=download_url,
            content_included=False,
            next_step=(
                f"The file is over the {HTTP_MAX_ATTACHMENT_BYTES}-byte inline limit, "
                "so its content is not included. Give the user this URL "
                f"to open in a browser signed in to Indico: {download_url}"
            ),
        )
        return ToolResult(
            content=[TextContent(type="text", text=meta.model_dump_json())],
            structured_content=meta.model_dump(mode="json"),
        )
    except IndicoError as e:
        raise _tool_error(e) from e
    mime_type = _mime_type(result.content_type)
    meta = AttachmentContent(
        filename=result.filename,
        content_type=mime_type,
        size_bytes=result.size,
        url=download_url,
        content_included=True,
    )
    resource = File(data=result.content, name=result.filename).to_resource_content(
        mime_type=mime_type
    )
    return ToolResult(
        content=[TextContent(type="text", text=meta.model_dump_json()), resource],
        structured_content=meta.model_dump(mode="json"),
    )


def _mime_type(content_type: str) -> str:
    """Return a Content-Type header without its parameters (e.g. charset)."""
    return content_type.split(";", maxsplit=1)[0].strip() or "application/octet-stream"


# ---------------------------------------------------------------------------
# Room booking tools
# ---------------------------------------------------------------------------


@app.tool(annotations=_reader("List room booking locations"))
async def list_room_locations(
    instance: Annotated[str | None, _instance_field()] = None,
) -> RoomLocations:
    """
    List all room booking locations (sites) known for this Indico instance.

    Returns locations from the local rooms catalogue if one exists (stdio mode
    only), otherwise returns the locations configured via INDICO_*_ROOM_LOCATIONS.
    The location name is required by search_rooms, find_available_rooms,
    get_room_reservations, and room booking. If neither source has any, the
    result is an empty list with a 'next_step'.

    When reading from the catalogue the response also includes 'cache_updated'
    (ISO date the catalogue was last refreshed) and 'cache_age_days' so the
    caller can decide whether to rebuild it.
    """
    cfg = _instance_config(instance)
    instance_name = cfg.name

    cache = _load_rooms_cache(instance_name)
    # A catalogue without locations would hide the configured ones.
    if cache and cache.get("locations"):
        updated_str = cache.get("updated", "")
        age_days: int | None = None
        if updated_str:
            with contextlib.suppress(ValueError):
                age_days = (_local_today() - date_.fromisoformat(updated_str)).days
        return RoomLocations(
            locations=sorted(cache.get("locations", {}).keys()),
            cache_updated=updated_str or None,
            cache_age_days=age_days,
        )

    if cfg.room_locations:
        return RoomLocations(locations=sorted(cfg.room_locations))

    if not _local_files_enabled():
        # discover_rooms is hidden here (HTTP mode or --read-only), so it
        # cannot be the next step.
        return RoomLocations(
            locations=[],
            next_step=(
                "INDICO_ROOM_LOCATIONS is not configured on this server. Pass the site "
                "name as `location` to search_rooms, find_available_rooms or "
                "get_room_reservations; ask the user for the exact site name shown in "
                "Indico's room booking pages if you do not know it."
            ),
        )
    return RoomLocations(
        locations=[],
        next_step=(
            "No rooms catalogue and no INDICO_*_ROOM_LOCATIONS configured. Run "
            "discover_rooms with the site names shown in Indico's room booking "
            "pages (ask the user if unknown), or set room locations in the env config."
        ),
    )


@app.tool(
    tags={LOCAL_FILES_TAG},
    annotations=ToolAnnotations(
        title="Build the local rooms catalogue",
        read_only_hint=False,
        # Merges into the catalogue: other locations' entries are kept.
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def discover_rooms(
    locations: Annotated[
        list[str] | None,
        Field(
            description="Location names to scan. If omitted, uses INDICO_*_ROOM_LOCATIONS from config."
        ),
    ] = None,
    instance: Annotated[str | None, _instance_field()] = None,
) -> DiscoveredRooms:
    """
    Scan reservation history to build a room catalogue and save it locally.

    Fetches reservations across a broad time window (past 2 years + next 6 months)
    for each location to discover all rooms that have ever been booked, then saves
    the catalogue to ~/.indico_mcp/{instance}_rooms.json (override with
    INDICO_ROOMS_CACHE_DIR). After running this, search_rooms works without needing
    a location argument.

    If no locations are provided and none are configured, ask the user for the
    site/location names shown in the Indico room booking interface.
    """
    client = _client(instance)
    cfg = _instance_config(instance)
    instance_name = cfg.name

    scan_locations = locations or cfg.room_locations
    if not scan_locations:
        msg = (
            "No locations to scan. Provide a list of location names, or set "
            "INDICO_*_ROOM_LOCATIONS in the env config. Ask the user for the exact "
            "site names shown in the Indico room booking interface if unknown."
        )
        raise IndicoToolError(msg, category="invalid_argument")

    today = _local_today()
    from_dt = (today - timedelta(days=730)).isoformat() + "T00:00"
    to_dt = (today + timedelta(days=180)).isoformat() + "T23:59"

    catalogue: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    first_failure: IndicoError | None = None

    for loc in scan_locations:
        try:
            data = await client.export(
                f"reservation/{_enc(loc)}",
                **_span(from_dt, to_dt, limit=_MAX_RESERVATIONS_SCANNED),
            )
        except IndicoError as e:
            errors.append(f"{loc}: {e}")
            first_failure = first_failure or e
            continue
        if len(extract_results(data)) >= _MAX_RESERVATIONS_SCANNED:
            errors.append(
                f"{loc}: only the first {_MAX_RESERVATIONS_SCANNED} reservations were "
                "scanned; rooms booked only after them are missing"
            )

        seen: dict[int, dict[str, Any]] = {}
        for raw in extract_results(data):
            room = raw.get("room", {})
            if not isinstance(room, dict):
                continue
            rid = room.get("id")
            rname = room.get("fullName")
            if rid is not None and rname is not None and rid not in seen:
                seen[rid] = {"id": rid, "full_name": rname}

        catalogue[loc] = sorted(seen.values(), key=lambda r: r["full_name"])

    if not catalogue and first_failure is not None:
        # Nothing was scanned, so nothing is saved: an empty catalogue would
        # hide the configured locations from list_room_locations.
        msg = "No location could be scanned; nothing was saved. " + " ".join(errors)
        raise _tool_error(first_failure, msg)

    # Merge with existing cache so previous locations are preserved
    cache_path = _rooms_cache_path(instance_name)
    existing = _load_rooms_cache(instance_name) or {}
    merged_locations = {**existing.get("locations", {}), **catalogue}
    cache = {
        "instance": instance_name,
        "base_url": cfg.base_url,
        "updated": today.isoformat(),
        "locations": merged_locations,
    }
    # Write atomically: write to a temp file first, then rename into place.
    # This prevents a corrupt half-written cache if the process is interrupted.
    # replace(), not rename(): on Windows rename() refuses an existing target.
    tmp_path = cache_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(cache, indent=2))
    tmp_path.replace(cache_path)

    return DiscoveredRooms(
        cache_path=str(cache_path),
        room_count=sum(len(v) for v in catalogue.values()),
        locations=[
            LocationRooms(location=loc, room_count=len(rooms))
            for loc, rooms in catalogue.items()
        ],
        errors=errors,
    )


def _rooms_result(
    rooms: Iterable[dict[str, Any]],
    limit: int,
    offset: int,
    *,
    scan_capped: bool = False,
    empty_hint: str = "",
) -> ListResult[Room]:
    """Rooms sorted by name, one page of them in the listing envelope."""
    ranked = sorted(rooms, key=lambda r: r["full_name"])
    window = [Room.model_validate(r) for r in ranked[offset : offset + limit]]
    return ListResult[Room](
        **_page(
            window,
            offset,
            what="rooms",
            total=len(ranked),
            extra_note=(
                f"Rooms were found among the first {_MAX_RESERVATIONS_SCANNED} "
                "reservations only; pass name_filter to look a room up by name."
            )
            if scan_capped
            else None,
            empty_hint=empty_hint,
        )
    )


def _span(start: str, end: str, **params: str | int) -> dict[str, str | int]:
    """Return export parameters for a reservation time window (`from` is a keyword)."""
    return {"from": start, "to": end, **params}


def _history_capped(data: dict[str, Any]) -> bool:
    """Return whether a reservation-history scan stopped at its cap."""
    return len(extract_results(data)) >= _MAX_RESERVATIONS_SCANNED


@app.tool(annotations=_reader("Search rooms by name"))
async def search_rooms(
    name_filter: Annotated[
        str | None,
        Field(description="Substring to filter room names (case-insensitive)."),
    ] = None,
    location: Annotated[
        str | None,
        Field(
            description="Limit search to this location. If omitted, all cached locations are searched."
        ),
    ] = None,
    limit: Annotated[int, _limit_field("rooms")] = DEFAULT_LIMIT,
    offset: Annotated[int, _offset_field("rooms")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Room]:
    """
    Find rooms by name and return their numeric IDs.

    If a local rooms catalogue exists (stdio mode only), searches it across all
    locations without any API call. Falls back to scanning reservation history
    live if no cache exists, in which case `location` is required.

    Each result includes the room id (needed by find_available_rooms and to book the room),
    full_name, and location.

    Example: search_rooms("Xenon") finds all rooms with "Xenon" in the name across
    every cached location.
    """
    cfg = _instance_config(instance)
    instance_name = cfg.name

    # Fast path: use the local cache (only when location is absent or already cached)
    cache = _load_rooms_cache(instance_name)
    cached_locations = set(cache.get("locations", {}).keys()) if cache else set()
    use_cache = cache and (not location or location in cached_locations)
    if use_cache:
        results: list[dict[str, Any]] = []
        for loc, rooms in cache.get("locations", {}).items():  # type: ignore[union-attr]
            if location and loc.lower() != location.lower():
                continue
            results.extend(
                {**r, "location": loc}
                for r in rooms
                if name_filter is None or name_filter.lower() in r["full_name"].lower()
            )
        # When the requested location is definitively present in the cache, trust
        # the cache result (returning an empty list if nothing matched). Only fall
        # through to the live API when no location was specified and the cache
        # returned nothing across all stored locations.
        if results or location:
            return _rooms_result(
                results,
                limit,
                offset,
                empty_hint="None of the cached rooms matches; try a shorter "
                "name_filter, or another location.",
            )
        # location=None and cache returned nothing — fall through to live API

    # Slow path: live API scan (requires location)
    if not location:
        if not _local_files_enabled():
            msg = (
                "Pass `location`, the site name in Indico's room booking "
                "(e.g. search_rooms(location='AlbaNova')); list_room_locations shows "
                "any configured for this server."
            )
            raise IndicoToolError(msg, category="invalid_argument")
        msg = (
            "No rooms cache found. Either run discover_rooms first, or provide "
            "a location name to search live (e.g. search_rooms(location='AlbaNova'))."
        )
        raise IndicoToolError(msg, category="invalid_argument")

    client = _client(instance)

    # Primary: roomName export — searches rooms directly by name, no booking history needed.
    # Only usable when a name_filter is given (empty name segment causes a 404).
    if name_filter:
        try:
            rooms_data = await client.export(
                f"roomName/{_enc(location)}/{_enc(name_filter)}", limit=500
            )
            rooms = [
                {
                    "id": r["id"],
                    "full_name": r.get("full_name") or r.get("name", ""),
                    "location": location,
                }
                for r in (normalize_room(raw) for raw in extract_results(rooms_data))
                if r.get("id") is not None
            ]
            if rooms:
                return _rooms_result(rooms, limit, offset)
        except IndicoError:
            pass  # fall through to reservation-based scan

    # Fallback: scan reservation history — finds all rooms regardless of name,
    # but only rooms with at least one booking in the past year appear.
    today = _local_today()
    from_dt = (today - timedelta(days=365)).isoformat() + "T00:00"
    to_dt = (today + timedelta(days=90)).isoformat() + "T23:59"

    try:
        data = await client.export(
            f"reservation/{_enc(location)}",
            **_span(from_dt, to_dt, limit=_MAX_RESERVATIONS_SCANNED),
        )
    except IndicoError as e:
        raise _tool_error(e) from e

    seen: dict[int, dict[str, Any]] = {}
    for raw in extract_results(data):
        room = raw.get("room", {})
        if not isinstance(room, dict):
            continue
        room_id = room.get("id")
        room_name = room.get("fullName")
        if room_id is None or room_name is None:
            continue
        if name_filter and name_filter.lower() not in room_name.lower():
            continue
        if room_id not in seen:
            seen[room_id] = {
                "id": room_id,
                "full_name": room_name,
                "location": location,
            }

    if not seen:
        msg = f"No rooms found in location '{location}'"
        if name_filter:
            msg += f" matching '{name_filter}'"
        msg += ". The location may have no bookings in the past year, or the name may be wrong."
        raise IndicoToolError(msg, category="not_found")

    return _rooms_result(
        seen.values(), limit, offset, scan_capped=_history_capped(data)
    )


@app.tool(annotations=_reader("Find free rooms"))
async def find_available_rooms(
    location: Annotated[
        str,
        Field(description="Indico location/building name (e.g. 'AlbaNova', 'CERN')."),
    ],
    date: Annotated[date_, Field(description="Date to check (YYYY-MM-DD).")],
    from_time: Annotated[
        time_, Field(description="Start of desired window (HH:MM, 24-hour).")
    ],
    to_time: Annotated[
        time_, Field(description="End of desired window (HH:MM, 24-hour).")
    ],
    name_filter: Annotated[
        str | None,
        Field(description="Optional room name fragment to narrow the search."),
    ] = None,
    limit: Annotated[int, _limit_field("rooms")] = DEFAULT_LIMIT,
    offset: Annotated[int, _offset_field("rooms")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Room]:
    """
    List rooms that are NOT already booked in a given time window.

    Discovers known rooms from reservation history (past year + next 3 months), then
    checks which are booked in the requested window. Returns rooms with no conflict,
    each with its numeric id (needed to book the room) and full_name.

    Use name_filter to narrow to a specific room or building wing.

    Note: room discovery relies on past booking history. Rooms that have never been
    booked in the past year will not appear in the results even if they are free.
    If you believe a room is missing, try passing its name (or a fragment) via
    name_filter, which triggers an additional direct room-name lookup.
    """
    client = _client(instance)

    # The schema validates the date and time formats; the order is checked here.
    if from_time >= to_time:
        msg = (
            f"from_time ({from_time:%H:%M}) must be earlier than "
            f"to_time ({to_time:%H:%M})."
        )
        raise IndicoToolError(msg, category="invalid_argument")

    from_dt = f"{date.isoformat()}T{from_time:%H:%M}"
    to_dt = f"{date.isoformat()}T{to_time:%H:%M}"

    # Discover all known rooms from a broad reservation window, and check
    # conflicts in the specific window — two calls in parallel.
    today = _local_today()
    broad_from = (today - timedelta(days=365)).isoformat() + "T00:00"
    broad_to = (today + timedelta(days=90)).isoformat() + "T23:59"

    try:
        broad_data, window_data = await asyncio.gather(
            client.export(
                f"reservation/{_enc(location)}",
                **_span(broad_from, broad_to, limit=_MAX_RESERVATIONS_SCANNED),
            ),
            client.export(
                f"reservation/{_enc(location)}",
                **_span(
                    from_dt,
                    to_dt,
                    cancelled="no",
                    rejected="no",
                    limit=_MAX_RESERVATIONS_SCANNED,
                ),
            ),
        )
    except IndicoError as e:
        msg = (
            f"Could not fetch reservations for '{location}': {str(e).rstrip('.')}. "
            "Check the location name and that the token has the 'Classic API' scope."
        )
        raise _tool_error(e, msg) from e

    # Build room catalogue from broad history
    all_rooms: dict[int, dict[str, Any]] = {}
    for raw in extract_results(broad_data):
        room = raw.get("room", {})
        if not isinstance(room, dict):
            continue
        rid = room.get("id")
        rname = room.get("fullName")
        if rid is None or rname is None:
            continue
        if name_filter and name_filter.lower() not in rname.lower():
            continue
        if rid not in all_rooms:
            all_rooms[rid] = {"id": rid, "full_name": rname}

    if not all_rooms and name_filter:
        # Reservation history found nothing — try roomName export directly
        try:
            rooms_data = await client.export(
                f"roomName/{_enc(location)}/{_enc(name_filter)}", limit=500
            )
            for raw in extract_results(rooms_data):
                r = normalize_room(raw)
                rid = r.get("id")
                rname = r.get("full_name") or r.get("name")
                if rid is not None and rname is not None:
                    all_rooms[rid] = {"id": rid, "full_name": rname}
        except IndicoError:
            pass

    if not all_rooms:
        msg = (
            f"No rooms found in location '{location}'"
            + (f" matching '{name_filter}'" if name_filter else "")
            + ". The location may be wrong, or no reservations exist in the past year."
        )
        raise IndicoToolError(msg, category="not_found")

    # A room missing from a partly read window would be reported free.
    if _history_capped(window_data):
        msg = (
            f"More than {_MAX_RESERVATIONS_SCANNED} reservations at '{location}' "
            "overlap the window, so free rooms cannot be told apart; use a shorter "
            "time window or a name_filter."
        )
        raise IndicoToolError(msg, category="too_large")

    # Find rooms booked in the requested window
    booked_ids = {
        raw.get("room", {}).get("id")
        for raw in extract_results(window_data)
        if isinstance(raw.get("room"), dict)
    }

    return _rooms_result(
        (r for r in all_rooms.values() if r["id"] not in booked_ids),
        limit,
        offset,
        scan_capped=_history_capped(broad_data),
        empty_hint="Every known room is booked then; try another time window, "
        "or drop name_filter.",
    )


@app.tool(annotations=_reader("List room reservations"))
async def get_room_reservations(
    location: Annotated[str, Field(description="Indico location/building name.")],
    from_dt: Annotated[
        NaiveDatetime,
        Field(description="Start of window (YYYY-MM-DDTHH:MM, local time, no offset)."),
    ],
    to_dt: Annotated[
        NaiveDatetime,
        Field(description="End of window (YYYY-MM-DDTHH:MM, local time, no offset)."),
    ],
    limit: Annotated[int, _limit_field("reservations")] = DEFAULT_LIMIT,
    offset: Annotated[int, _offset_field("reservations")] = 0,
    instance: Annotated[str | None, _instance_field()] = None,
) -> ListResult[Reservation]:
    """
    List all confirmed room reservations in a location within a time window.

    Each reservation includes: room name, start/end time, who it is booked for, and reason.
    Requires a token with the 'Classic API' (legacy_api) scope.
    """
    client = _client(instance)
    try:
        data = await client.export(
            f"reservation/{_enc(location)}",
            **_span(
                f"{from_dt:%Y-%m-%dT%H:%M}",
                f"{to_dt:%Y-%m-%dT%H:%M}",
                cancelled="no",
                rejected="no",
                # One more than the limit, to tell a full last page from a truncated one.
                limit=limit + 1,
                offset=offset,
            ),
        )
    except IndicoError as e:
        raise _tool_error(e) from e

    results = extract_results(data)
    window = [
        Reservation.model_validate(normalize_reservation(r)) for r in results[:limit]
    ]
    return ListResult[Reservation](
        **_page(
            window,
            offset,
            what="reservations",
            more=len(results) > limit,
            empty_hint="Widen from_dt/to_dt, or check the location name with "
            "list_room_locations.",
        )
    )


@app.tool(
    tags={WRITE_TAG},
    annotations=ToolAnnotations(
        title="Book a room",
        read_only_hint=False,
        destructive_hint=False,
        # A repeat creates a second booking.
        idempotent_hint=False,
        open_world_hint=True,
    ),
)
async def book_room(
    room_id: Annotated[
        int,
        Field(
            description="Indico room ID (from search_rooms or find_available_rooms)."
        ),
    ],
    from_dt: Annotated[
        NaiveDatetime,
        Field(description="Booking start (YYYY-MM-DDTHH:MM, local time, no offset)."),
    ],
    to_dt: Annotated[
        NaiveDatetime,
        Field(
            description="Booking end (YYYY-MM-DDTHH:MM, local time). Must be on the same day as start."
        ),
    ],
    reason: Annotated[str, Field(description="Reason for the booking.")],
    booked_for: Annotated[
        str | None,
        Field(
            description=(
                "Indico username to book on behalf of (defaults to the token owner). "
                "Only pass this when the user has explicitly asked to book on behalf of "
                "someone else — misuse may constitute impersonation."
            )
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(
            description=(
                "When True, validate all inputs and return the booking parameters that "
                "would be submitted without actually creating the booking. "
                "Use this to confirm details with the user before committing."
            )
        ),
    ] = False,
    instance: Annotated[str | None, _instance_field()] = None,
) -> BookingResult:
    """
    Create a room booking in Indico.

    Always confirm the full details with the user before calling this tool
    with dry_run=False, as the booking is created immediately and may be
    difficult to cancel.

    IMPORTANT CONSTRAINTS:
    - The booking must start and end on the same day (Indico API limitation for
      this endpoint; recurring or multi-day bookings must be made via the web UI).
    - The token must have the 'Classic API (write only)' scope (write:legacy_api)
      in addition to 'Classic API (read only)' (read:legacy_api).
    - Booking dates can be today or in the future; exact restrictions depend on
      the Indico instance's room booking policy.

    RETRY SAFETY: this endpoint is not idempotent. Submitting the same request
    twice (e.g. after a transient network error) will create two separate bookings.
    Use dry_run=True to pre-validate before committing, and do not retry
    automatically on failure.

    IMPERSONATION: the booked_for parameter allows booking on behalf of another
    user. Only use it when the user has explicitly authorised this action. It is
    not offered over HTTP, where the token owner is always the one booking.

    Returns the booking confirmation from Indico, including the reservation ID if
    successful. When dry_run=True, returns the parameters that would have been sent
    without making any API call.
    """
    # Validate datetime inputs regardless of dry_run. The schema checks the
    # format; the order and the single day are checked here.
    start = f"{from_dt:%Y-%m-%dT%H:%M}"
    end = f"{to_dt:%Y-%m-%dT%H:%M}"
    if from_dt >= to_dt:
        msg = f"Booking start ({start}) must be before booking end ({end})."
        raise IndicoToolError(msg, category="invalid_argument")
    if from_dt.date() != to_dt.date():
        msg = (
            f"Start ({start}) and end ({end}) must be on the same day. "
            "Multi-day bookings must be created via the Indico web interface."
        )
        raise IndicoToolError(msg, category="invalid_argument")

    # Build the API payload first; the result's booking derives from it.
    api_params: dict[str, Any] = {
        "roomid": room_id,
        "from": start,
        "to": end,
        "reason": reason,
    }
    if booked_for is not None:
        api_params["username"] = booked_for

    # A user-readable summary rather than the raw API key names.
    booking = BookingRequest(
        room_id=room_id, start=start, end=end, reason=reason, booked_for=booked_for
    )
    if dry_run:
        return BookingResult(dry_run=True, booking=booking)

    client = _client(instance)
    try:
        response = await client.post_form("roomBooking/bookRoom.json", **api_params)
    except IndicoError as e:
        raise _tool_error(e) from e
    # Indico's HTTP API answers {"reservationID": ...}, inside its usual
    # {"results": ...} envelope.
    results = response.get("results")
    reservation_id = (results if isinstance(results, dict) else response).get(
        "reservationID"
    )
    return BookingResult(
        dry_run=False,
        booking=booking,
        reservation_id=reservation_id,
        # Kept whole only when it carries no reservation ID, so nothing is lost.
        indico_response=None if reservation_id is not None else response,
    )


# The default (stdio, read-write) tool set comes from the same code that
# builds every other mode.
_apply_mode()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """Run the server: the `indico-mcp` command-line entry point."""
    parser = argparse.ArgumentParser(
        prog="indico-mcp", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port")
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Hide tools that change state in Indico (book_room) or write to "
        "local disk (download_attachment, discover_rooms)",
    )
    parser.add_argument(
        "--auth-cache-ttl",
        type=float,
        default=60.0,
        help="Seconds to cache a successful token check (HTTP mode)",
    )
    args = parser.parse_args(argv)
    set_read_only(args.read_only)

    if args.transport == "stdio":
        app.run()
        return

    try:
        configure_http_mode(Config(), cache_ttl_seconds=args.auth_cache_ttl)
    except ValueError as exc:
        parser.error(str(exc))
    configure_logging()
    uvicorn.run(
        http_app(),
        host=args.host,
        port=args.port,
        # RequestLogMiddleware writes the access line, without successful health
        # probes (AF guide L3); uvicorn's own lines go through configure_logging.
        access_log=False,
        log_config=None,
        timeout_graceful_shutdown=2,
    )


if __name__ == "__main__":
    main()
