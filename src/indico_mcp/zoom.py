"""Extract Zoom metadata from Indico descriptions and calendar entries."""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlparse

from icalendar import Calendar


def zoom_links(description: str | None) -> list[str]:
    """Return Zoom join links explicitly present in exported event text/HTML."""
    if not isinstance(description, str):
        return []
    links: dict[str, None] = {}
    for match in re.findall(r'https?://[^\s<>"\']+', unescape(description)):
        url = match.rstrip(".,;:!?)")
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            continue
        if host == "zoom.us" or host.endswith(".zoom.us"):
            links[url] = None
    return list(links)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def calendar_passcodes(description: str | None) -> list[str]:
    """Extract explicitly labelled passcodes; do not infer them from Zoom URL tokens."""
    parser = _TextExtractor()
    parser.feed(description or "")
    text = " ".join(parser.parts)
    return list(
        dict.fromkeys(
            re.findall(r"(?i)\b(?:passcode|password)\s*:\s*([^\s<>,;]+)", text)
        )
    )


def event_calendar_description(ics: bytes, uid: str) -> str | None:
    """Return only the requested event's description, rejecting ambiguous UIDs."""
    matches = [
        component
        for component in Calendar.from_ical(ics).walk("VEVENT")
        if str(component.get("UID", "")) == uid
    ]
    if len(matches) != 1:
        return None
    return str(matches[0].get("DESCRIPTION", ""))
