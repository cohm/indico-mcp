"""
Typed models and normalisation helpers for Indico API responses.

The Indico export API returns deeply nested, inconsistently-keyed JSON.
These helpers flatten it into clean dicts that are easy for agents to work with.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


def _date_str(d: dict[str, Any] | str | None) -> str | None:
    """Convert Indico {date, time, tz} dict or plain string to ISO-ish string."""
    if d is None:
        return None
    if isinstance(d, str):
        return d
    date = d.get("date", "")
    time = d.get("time", "")
    tz = d.get("tz", "")
    if date and time:
        return f"{date}T{time} ({tz})" if tz else f"{date}T{time}"
    return date or None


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
        "location": raw.get("location"),
        "room": raw.get("roomFullname") or raw.get("room"),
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
        "start": _date_str(raw.get("startDate")),
        "duration": raw.get("duration"),
        "location": raw.get("location"),
        "room": raw.get("roomFullname") or raw.get("room"),
        "session_id": raw.get("session", {}).get("id")
        if isinstance(raw.get("session"), dict)
        else raw.get("session"),
        "session_title": raw.get("session", {}).get("title")
        if isinstance(raw.get("session"), dict)
        else None,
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
        "location": raw.get("location"),
        "room": raw.get("roomFullname") or raw.get("room"),
        "conveners": conveners or None,
        "contributions": contributions or None,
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
        attachment["size"] = raw.get("size")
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


class AttachmentContent(BaseModel):
    """Structured result of get_attachment_content: the file's metadata.

    The content itself, when included, travels as an embedded resource next
    to this object.
    """

    filename: str
    content_type: str = Field(description="MIME type, without parameters.")
    size: int = Field(
        description=(
            "File size in bytes. When content_included is false and Indico did not "
            "declare the length, a lower bound."
        )
    )
    url: str = Field(description="The download_url the file was fetched from.")
    content_included: bool = Field(
        description="False when the file is over the inline limit and only its metadata is returned."
    )
    next_step: str | None = Field(
        default=None, description="What to do instead when the content is not included."
    )


def extract_results(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the results list out of the standard export API envelope."""
    # Some Indico instances use "result" (singular) instead of "results"
    results: list[Any] = response.get("results") or response.get("result", [])
    # Some endpoints wrap in another list
    if results and isinstance(results[0], list):
        results = results[0]
    return results
