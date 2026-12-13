"""
Typed models and normalisation helpers for Indico API responses.

The Indico export API returns deeply nested, inconsistently-keyed JSON.
These helpers flatten it into clean dicts that are easy for agents to work with.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from .errors import ErrorCategory


def _date_str(d: dict[str, Any] | str | None) -> str | None:
    """Convert an Indico {date, time, tz} dict to an ISO 8601 string.

    With a known time zone the result carries its UTC offset
    ("2024-07-22T19:00:00+02:00"), so it is unambiguous on its own. An unknown
    zone name (or none) gives the local time without an offset, as Indico
    sent it; a plain string or a date alone is returned unchanged.
    """
    if d is None:
        return None
    if isinstance(d, str):
        return d
    date = d.get("date", "")
    time = d.get("time", "")
    tz = d.get("tz", "")
    if not (date and time):
        return date or None
    try:
        local = datetime.fromisoformat(f"{date}T{time}")
    except ValueError:
        # Not ISO 8601 (a third-party Indico): pass it on rather than fail the tool.
        return f"{date}T{time}"
    if tz:
        try:
            return local.replace(tzinfo=ZoneInfo(tz)).isoformat()
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return local.isoformat()


def _person_name(p: dict[str, Any]) -> str:
    """Extract a display name from a person dict."""
    if "fullName" in p:
        full_name: str = p["fullName"]
        return full_name
    first = p.get("first_name") or p.get("firstName", "")
    last = p.get("last_name") or p.get("lastName", "")
    name = f"{first} {last}".strip()
    return name or p.get("name", "")


def normalize_note(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep note content and metadata, preserving the exported HTML unchanged."""
    note = {
        "html": raw.get("html"),
        "url": raw.get("url"),
        "modified": raw.get("modified_dt"),
    }
    return {k: v for k, v in note.items() if v is not None}


def normalize_event(
    raw: dict[str, Any],
    include_contributions: bool = False,
    include_contribution_attachments: bool = False,
    include_note: bool = False,
) -> dict[str, Any]:
    """Flatten a raw event dict from the export API."""
    event: dict[str, Any] = {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "type": raw.get("type"),
        "url": raw.get("url"),
        "start": _date_str(raw.get("startDate")),
        "end": _date_str(raw.get("endDate")),
        "timezone": raw.get("timezone"),
        "location": raw.get("location") or None,
        "room": raw.get("roomFullname") or raw.get("room") or None,
        "category": raw.get("category"),
        "category_id": raw.get("categoryId"),
        "description": raw.get("description") or None,
    }
    if include_note and raw.get("note"):
        event["note"] = normalize_note(raw["note"]) or None
    if include_contributions and "contributions" in raw:
        event["contributions"] = [
            normalize_contribution(
                c,
                include_attachments=include_contribution_attachments,
                include_note=include_note,
            )
            for c in raw["contributions"]
        ]
    return {k: v for k, v in event.items() if v is not None}


def normalize_contribution(
    raw: dict[str, Any], include_attachments: bool = False, include_note: bool = False
) -> dict[str, Any]:
    """Flatten a contribution from the export API."""
    speakers = [_person_name(p) for p in raw.get("speakers", [])]
    authors = [_person_name(p) for p in raw.get("primaryauthors", [])]
    session = raw.get("session")
    attachments: list[dict[str, Any]] = []
    if include_attachments:
        for folder in raw.get("folders", []):
            folder_title = folder.get("title", "")
            for attachment in folder.get("attachments", []):
                att = normalize_attachment(attachment)
                att["folder"] = folder_title
                attachments.append(att)

    contrib: dict[str, Any] = {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "type": raw.get("type") or None,
        "url": raw.get("url"),
        "start": _date_str(raw.get("startDate")),
        # The export API gives contribution durations in minutes.
        "duration_minutes": raw.get("duration"),
        "location": raw.get("location") or None,
        "room": raw.get("roomFullname") or raw.get("room") or None,
        "session_id": session.get("id") if isinstance(session, dict) else None,
        # Indico 3 exports the session as its title alone; older versions as a dict.
        "session_title": session.get("title")
        if isinstance(session, dict)
        else session or None,
        "track": raw.get("track"),
        "speakers": speakers or None,
        "authors": authors or None,
        "abstract": raw.get("description") or None,
        "keywords": raw.get("keywords") or None,
        "attachments": attachments or None,
    }
    if include_note and raw.get("note"):
        contrib["note"] = normalize_note(raw["note"]) or None
    return {k: v for k, v in contrib.items() if v is not None}


def normalize_session(
    raw: dict[str, Any], include_attachments: bool = False, include_note: bool = False
) -> dict[str, Any]:
    """Flatten a session from the export API."""
    conveners = [_person_name(p) for p in raw.get("conveners", [])]
    contributions = [
        normalize_contribution(
            c, include_attachments=include_attachments, include_note=include_note
        )
        for c in raw.get("contributions", [])
    ]

    session: dict[str, Any] = {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "start": _date_str(raw.get("startDate")),
        "end": _date_str(raw.get("endDate")),
        "location": raw.get("location") or None,
        "room": raw.get("roomFullname") or raw.get("room") or None,
        "conveners": conveners or None,
        "contributions": contributions or None,
        "contribution_count": len(contributions),
    }
    if include_note and raw.get("note"):
        session["note"] = normalize_note(raw["note"]) or None
    return {k: v for k, v in session.items() if v is not None}


def normalize_event_header(raw: dict[str, Any]) -> dict[str, Any]:
    """Minimal event context (id, title, start) used to annotate category-level contributions."""
    return {
        k: v
        for k, v in {
            "event_id": raw.get("id"),
            "event_title": raw.get("title"),
            "event_start": _date_str(raw.get("startDate")),
        }.items()
        if v is not None
    }


def normalize_attachment(raw: dict[str, Any]) -> dict[str, Any]:
    """Flatten an attachment from the export API folders structure."""
    attachment: dict[str, Any] = {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "type": raw.get("type"),  # "file" or "link"
        "download_url": raw.get("download_url"),
        "description": raw.get("description") or None,
        "modified": raw.get("modified_dt"),
        "is_protected": raw.get("is_protected") or None,
    }
    # File-specific fields
    if raw.get("type") == "file":
        attachment["filename"] = raw.get("filename")
        attachment["content_type"] = raw.get("content_type")
        attachment["size_bytes"] = raw.get("size")
    # Link-specific fields
    if raw.get("type") == "link":
        attachment["link_url"] = raw.get("link_url")
    return {k: v for k, v in attachment.items() if v is not None}


def normalize_folder(raw: dict[str, Any]) -> dict[str, Any]:
    """Flatten an attachment folder from the export API."""
    attachments = [normalize_attachment(a) for a in raw.get("attachments", [])]
    folder: dict[str, Any] = {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "description": raw.get("description") or None,
        "is_default": raw.get("default_folder"),
        "is_protected": raw.get("is_protected") or None,
        "attachments": attachments or None,
    }
    return {k: v for k, v in folder.items() if v is not None}


def normalize_room(raw: dict[str, Any]) -> dict[str, Any]:
    """Flatten a room dict from /export/roomName/."""
    room: dict[str, Any] = {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "full_name": raw.get("fullName"),
        "building": raw.get("building"),
        "floor": raw.get("floor"),
        "location": raw.get("location"),
        "url": raw.get("url"),
    }
    return {k: v for k, v in room.items() if v is not None}


def normalize_reservation(raw: dict[str, Any]) -> dict[str, Any]:
    """Flatten a reservation dict from /export/reservation/."""
    room = raw.get("room", {})
    reservation: dict[str, Any] = {
        "id": raw.get("id"),
        "room_id": room.get("id") if isinstance(room, dict) else None,
        "room_name": room.get("fullName") if isinstance(room, dict) else None,
        "start": _date_str(raw.get("startDT")),
        "end": _date_str(raw.get("endDT")),
        "booked_for": raw.get("bookedForName"),
        "reason": raw.get("reason"),
        "is_confirmed": raw.get("isConfirmed"),
    }
    return {k: v for k, v in reservation.items() if v is not None}


# ---------------------------------------------------------------------------
# Tool result models: each tool's outputSchema and structuredContent (AF guide
# O1, O3). The normalize_* helpers above build the dicts these validate.
# ---------------------------------------------------------------------------

ISO_DATETIME = (
    "ISO 8601: a date and time with its UTC offset, or a date alone for "
    "events without a time."
)


def _is_none(value: object) -> bool:
    return value is None


def _optional(description: str) -> Any:
    """Return an optional result field, left out of the result when it has no value."""
    return Field(default=None, description=description, exclude_if=_is_none)


def _int_if_numeric(value: object) -> object:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return value


# A contribution's ID within its event: a number ("1502" in the export), or a
# legacy string such as "s5t3" on events imported from old Indico versions.
ContributionId = Annotated[int | str, BeforeValidator(_int_if_numeric)]


class _Result(BaseModel):
    """Base for result models: a field Indico adds is a test failure, not a leak."""

    model_config = ConfigDict(extra="forbid")


T = TypeVar("T", bound=BaseModel)


class ListResult(_Result, Generic[T]):
    """The envelope every listing tool returns."""

    items: list[T] = Field(description="The records on this page.")
    total: int | None = _optional(
        "How many records match in all, when Indico reports it."
    )
    offset: int = Field(default=0, description="Index of the first record returned.")
    truncated: bool = Field(
        description="True when more records match than were returned."
    )
    next_offset: int | None = _optional(
        "Pass as `offset` to get the next page; absent on the last page."
    )
    note: str | None = _optional(
        "Why the result is truncated or empty, and how to continue."
    )


class Note(_Result):
    """Built-in minutes of an event, contribution or session block."""

    html: str | None = _optional("The minutes, as the HTML Indico stores.")
    url: str | None = _optional("Link to the minutes in Indico.")
    modified: str | None = _optional("Last change, ISO 8601.")


class Attachment(_Result):
    """A file or link attached to an event, contribution or subcontribution."""

    id: int
    title: str | None = _optional("Attachment title.")
    type: Literal["file", "link"] | None = _optional("A file or a link.")
    download_url: str | None = _optional(
        "The file's URL; pass it as `download_url` to fetch the file."
    )
    description: str | None = _optional("Description.")
    modified: str | None = _optional("Last change, ISO 8601.")
    is_protected: bool | None = _optional(
        "True when access is restricted; confirm with the user before reading it."
    )
    filename: str | None = _optional("File name (files only).")
    content_type: str | None = _optional("MIME type (files only).")
    size_bytes: int | None = _optional("File size in bytes (files only).")
    link_url: str | None = _optional("Target URL (links only).")
    folder: str | None = _optional("Title of the folder holding it.")
    event_id: int | None = _optional("Event it belongs to.")
    contribution_id: ContributionId | None = _optional("Contribution it belongs to.")
    contribution_title: str | None = _optional("Title of that contribution.")
    subcontribution_id: ContributionId | None = _optional(
        "Subcontribution it belongs to."
    )
    subcontribution_title: str | None = _optional("Title of that subcontribution.")


class Contribution(_Result):
    """A talk or other contribution in an event."""

    id: ContributionId = Field(
        description="Contribution ID within its event: a number, or a legacy string."
    )
    title: str | None = _optional("Title.")
    type: str | None = _optional("Contribution type, e.g. 'Plenary talk'.")
    url: str | None = _optional("Link to the contribution in Indico.")
    start: str | None = _optional(f"Start time. {ISO_DATETIME}")
    duration_minutes: int | None = _optional("Scheduled length in minutes.")
    location: str | None = _optional("Location.")
    room: str | None = _optional("Room.")
    session_id: int | None = _optional("Session ID (older Indico versions only).")
    session_title: str | None = _optional("Session it is scheduled in.")
    track: str | None = _optional("Track.")
    speakers: list[str] | None = _optional("Speaker names.")
    authors: list[str] | None = _optional("Primary author names.")
    abstract: str | None = _optional("Abstract or description.")
    keywords: list[str] | None = _optional("Keywords.")
    attachments: list[Attachment] | None = _optional(
        "Attached files and links, when requested."
    )
    note: Note | None = _optional("Built-in minutes, when requested.")


class CategoryContribution(Contribution):
    """A contribution with the event it belongs to."""

    event_id: int | None = _optional("Event ID; pass to get_event_details.")
    event_title: str | None = _optional("Event title.")
    event_start: str | None = _optional(f"Event start. {ISO_DATETIME}")


class ZoomMeeting(_Result):
    """A Zoom room as displayed on the event's public videoconference page."""

    scope: str = Field(description="Event, session, contribution, or unknown.")
    linked_title: str | None = _optional("Title of the associated agenda item.")
    name: str | None = _optional("Displayed room name.")
    join_url: str | None = _optional("Displayed Zoom join URL.")
    passcode: str | None = _optional("Passcode explicitly shown for this room.")


CalendarExportStatus = (
    Literal["matched", "event_not_uniquely_found", "invalid_calendar"] | ErrorCategory
)
PublicPageStatus = Literal["recognized", "no_recognized_zoom"] | ErrorCategory


class EventZoomInfo(_Result):
    """Meeting details and lookup status for one Indico event."""

    id: int = Field(description="Indico event ID.")
    title: str | None = _optional("Event title.")
    url: str | None = _optional("Indico event URL.")
    zoom_links: list[str] = Field(
        description="Unscoped links from the event description and calendar."
    )
    passcodes: list[str] = Field(description="Explicitly labelled, unscoped passcodes.")
    calendar_export_status: CalendarExportStatus = Field(
        description="Whether the requested event was matched in the calendar."
    )
    public_videoconferences: list[ZoomMeeting] = Field(
        description="Zoom rooms on the public page, with their associations."
    )
    public_page_status: PublicPageStatus = Field(
        description="Whether Zoom rooms were recognized on the public page."
    )


class Event(_Result):
    """An Indico event (meeting, lecture or conference)."""

    id: int = Field(description="Event ID; pass to get_event_details and similar.")
    title: str | None = _optional("Title.")
    type: str | None = _optional("Event type, e.g. 'meeting' or 'conference'.")
    url: str | None = _optional("Link to the event in Indico.")
    start: str | None = _optional(f"Start. {ISO_DATETIME}")
    end: str | None = _optional(f"End. {ISO_DATETIME}")
    timezone: str | None = _optional("The event's own time zone (IANA name).")
    location: str | None = _optional("Location.")
    room: str | None = _optional("Room.")
    category: str | None = _optional("Title of the category holding the event.")
    category_id: int | None = _optional(
        "Category ID; pass to search_category_events or get_category_contributions."
    )
    description: str | None = _optional("Description (HTML).")
    note: Note | None = _optional("Built-in minutes, when requested.")


class EventDetails(Event):
    """An event with its contributions."""

    contributions: list[Contribution] = Field(
        default_factory=list,
        description="The event's first contributions, up to `contribution_limit`.",
    )
    contribution_count: int | None = _optional("How many contributions the event has.")
    contributions_truncated: bool | None = _optional(
        "True when `contributions` does not list them all."
    )
    next_step: str | None = _optional("How to get the contributions not listed.")


class Session(_Result):
    """A session block of an event, with its contributions."""

    id: int = Field(description="Session block ID.")
    title: str | None = _optional("Title.")
    start: str | None = _optional(f"Start. {ISO_DATETIME}")
    end: str | None = _optional(f"End. {ISO_DATETIME}")
    location: str | None = _optional("Location.")
    room: str | None = _optional("Room.")
    conveners: list[str] | None = _optional("Convener names.")
    contributions: list[Contribution] | None = _optional("Contributions in this block.")
    contribution_count: int | None = _optional("How many contributions the block has.")
    contributions_truncated: bool | None = _optional(
        "True when `contributions` lists only the first of them, to stay under the "
        "result size limit; get_event_contributions pages through them all."
    )
    note: Note | None = _optional("Built-in minutes, when requested.")


class Category(_Result):
    """A category found by name."""

    id: int = Field(description="Category ID.")
    title: str | None = _optional("Title.")
    path: str | None = _optional("Breadcrumb path from the root, ' > '-separated.")
    has_events: bool | None = _optional("True when it holds events directly.")
    has_children: bool | None = _optional("True when it has subcategories.")
    event_count: int | None = _optional("Events in it and all its subcategories.")
    is_protected: bool | None = _optional("True when access is restricted.")


class SubcategorySample(_Result):
    """A subcategory seen among a category's events."""

    id: int = Field(description="Category ID.")
    title: str | None = _optional("Title.")
    sampled_event_count: int = Field(
        description="Events from this category in the sampled batch."
    )


class CategoryRef(_Result):
    """A category's ID and title."""

    id: int = Field(description="Category ID.")
    title: str | None = _optional("Title.")


class CategoryInfo(_Result):
    """Result of list_category_info."""

    id: int = Field(description="Category ID.")
    title: str | None = _optional("Title.")
    parent_id: int | None = _optional("Parent category ID; absent for the root.")
    subcategories: list[CategoryRef] | None = _optional("Direct subcategories.")
    event_count: int | None = _optional(
        "Events in the category, when only the export API answered."
    )
    event_count_is_lower_bound: bool | None = _optional(
        "True when visible events were found past the ones read to count them."
    )
    note: str | None = _optional("What is missing and where to look instead.")


class InstanceList(_Result):
    """Result of list_instances."""

    default: str = Field(description="Instance used when `instance` is omitted.")
    instances: list[str] = Field(description="Names accepted by `instance`.")


def user_full_name(user: dict[str, Any]) -> str | None:
    """Return the user's name as /api/user/ gives it, or None when it gives none."""
    parts = [user.get("first_name"), user.get("last_name")]
    return " ".join(str(p) for p in parts if p) or None


TokenSource = Literal["bearer", "environment", "none"]
# unavailable: a failure a retry may fix (Indico down or rate-limiting);
# forbidden and error: lasting failures, which next_step quotes.
ExportApiStatus = Literal[
    "ok", "insufficient_scope", "token_rejected", "forbidden", "unavailable", "error"
]


class WhoAmI(_Result):
    """Result of whoami. It never carries the token, nor any part of it (AF guide U3)."""

    instance: str = Field(description="The instance asked about.")
    base_url: str = Field(description="That instance's URL.")
    token_source: TokenSource = Field(
        description="Where the token comes from: the caller's bearer token (HTTP "
        "mode), the server's environment (stdio), or none (public content only)."
    )
    user_id: str | None = _optional("Indico user ID of the token's owner.")
    name: str | None = _optional("The token owner's name.")
    email: str | None = _optional("The token owner's email address.")
    export_api: ExportApiStatus = Field(
        description="Whether Indico's export API, which every read uses, "
        "accepts the token."
    )
    next_step: str | None = _optional("What to do when something above is wrong.")


class Room(_Result):
    """A bookable room."""

    id: int = Field(description="Numeric room ID, which booking a room needs.")
    full_name: str = Field(description="Room name as Indico shows it.")
    location: str | None = _optional("Room booking location (site) holding it.")


class Reservation(_Result):
    """A room reservation."""

    id: int = Field(description="Reservation ID.")
    room_id: int | None = _optional("Room ID.")
    room_name: str | None = _optional("Room name.")
    start: str | None = _optional(f"Start. {ISO_DATETIME}")
    end: str | None = _optional(f"End. {ISO_DATETIME}")
    booked_for: str | None = _optional("Name of the person it is booked for.")
    reason: str | None = _optional("Reason given for the booking.")
    is_confirmed: bool | None = _optional("False while the booking awaits approval.")


class RoomLocations(_Result):
    """Result of list_room_locations."""

    locations: list[str] = Field(description="Location names to pass as `location`.")
    cache_updated: str | None = _optional(
        "Date the local rooms catalogue was built (ISO 8601)."
    )
    cache_age_days: int | None = _optional("Age of that catalogue in days.")
    next_step: str | None = _optional("What to do when no locations are known.")


class LocationRooms(_Result):
    """Rooms found at one location by discover_rooms."""

    location: str = Field(description="Location name.")
    room_count: int = Field(description="Rooms found there.")


class DiscoveredRooms(_Result):
    """Result of discover_rooms."""

    cache_path: str = Field(description="Where the rooms catalogue was saved.")
    room_count: int = Field(description="Rooms found across all scanned locations.")
    locations: list[LocationRooms] = Field(description="Rooms found per location.")
    errors: list[str] = Field(
        default_factory=list, description="Locations that could not be scanned."
    )


class DownloadedFile(_Result):
    """Result of download_attachment."""

    path: str = Field(description="Local path the file was saved to.")
    filename: str = Field(description="File name.")
    content_type: str = Field(description="MIME type Indico declared.")
    size_bytes: int = Field(description="File size in bytes.")


class BookingRequest(_Result):
    """The booking book_room submits."""

    room_id: int = Field(description="Room ID.")
    start: str = Field(description="Booking start, local time at the room.")
    end: str = Field(description="Booking end, local time at the room.")
    reason: str = Field(description="Reason for the booking.")
    booked_for: str | None = _optional("Indico username it is booked for.")


class BookingResult(_Result):
    """Result of book_room."""

    dry_run: bool = Field(description="True when nothing was booked.")
    booking: BookingRequest = Field(description="What was (or would be) booked.")
    reservation_id: int | None = _optional("ID of the reservation Indico created.")
    indico_response: dict[str, Any] | None = _optional(
        "Indico's reply, when it carries no reservation ID."
    )


class AttachmentContent(BaseModel):
    """Structured result of get_attachment_content: the file's metadata.

    The content itself, when included, travels as an embedded resource next
    to this object.
    """

    filename: str
    content_type: str = Field(description="MIME type, without parameters.")
    size_bytes: int = Field(
        description=(
            "File size in bytes. When content_included is false and Indico did not "
            "declare the length, a lower bound."
        )
    )
    url: str = Field(description="The download_url the file was fetched from.")
    content_included: bool = Field(
        description="False when the file is over the inline limit and only its metadata is returned."
    )
    next_step: str | None = _optional(
        "What to do instead when the content is not included."
    )


def extract_results(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the results list out of the standard export API envelope."""
    # Some Indico instances use "result" (singular) instead of "results"
    results: list[Any] = response.get("results") or response.get("result", [])
    # Some endpoints wrap in another list
    if results and isinstance(results[0], list):
        results = results[0]
    return results
