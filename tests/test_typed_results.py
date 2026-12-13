"""Typed tool results: structuredContent, its text block, units and the envelope."""

import json
from pathlib import Path
from typing import Any

import httpx2
import httpx2_respx as respx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from indico_mcp import server

BASE = "https://indico.example"


@pytest.fixture
def mcp_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    monkeypatch.setenv("INDICO_TOKEN", "indp_test")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    return tmp_path


def export(results: list[dict[str, Any]], **extra: Any) -> httpx2.Response:
    return httpx2.Response(
        200, json={"count": len(results), "results": results, **extra}
    )


ICHEP_LIKE_EVENT = {
    "id": "1291157",
    "title": "ICHEP 2024",
    "type": "conference",
    "startDate": {"date": "2024-07-17", "time": "08:00:00", "tz": "Europe/Zurich"},
    "endDate": {"date": "2024-07-24", "time": "23:00:00", "tz": "Europe/Zurich"},
    "timezone": "Europe/Prague",
    "room": "",
    "roomFullname": "",
    "location": "Prague",
    "categoryId": 6725,
    "category": "Conferences",
    "url": "https://indico.example/event/1291157/",
    "contributions": [
        {
            "id": "1502",
            "db_id": 5958406,
            "title": "Conference Summary",
            "type": "Plenary talk",
            "url": "https://indico.example/event/1291157/contributions/5958406/",
            "startDate": {
                "date": "2024-07-24",
                "time": "16:45:00",
                "tz": "Europe/Zurich",
            },
            "duration": 45,
            "room": "Congress Hall",
            "roomFullname": "Congress Hall",
            "location": "",
            "session": "Plenary session",
            "speakers": [{"fullName": "Kado, Marumi"}],
            "folders": [
                {
                    "title": None,
                    "attachments": [
                        {
                            "id": 5123335,
                            "type": "file",
                            "title": "ICHEP-Summary.pdf",
                            "filename": "ICHEP-Summary.pdf",
                            "content_type": "application/pdf",
                            "size": 39273674,
                            "download_url": "https://indico.example/f/5123335",
                        }
                    ],
                }
            ],
        }
    ],
}


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_event_details_are_typed_with_iso_times_and_units():
    respx.get(f"{BASE}/export/event/1291157.json").mock(
        return_value=export([ICHEP_LIKE_EVENT])
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_event_details", {"event_id": 1291157, "include_attachments": True}
        )

    event = result.structured_content
    assert event["id"] == 1291157
    assert event["start"] == "2024-07-17T08:00:00+02:00"
    assert event["timezone"] == "Europe/Prague"
    # Empty strings from Indico are left out, not sent as "".
    assert "room" not in event
    [contribution] = event["contributions"]
    assert contribution["id"] == 1502
    assert contribution["duration_minutes"] == 45
    assert contribution["session_title"] == "Plenary session"
    assert "session_id" not in contribution
    assert contribution["start"] == "2024-07-24T16:45:00+02:00"
    assert contribution["attachments"][0]["size_bytes"] == 39273674
    # O2: the text block carries the same information.
    assert json.loads(result.content[0].text) == event


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_listing_text_block_matches_structured_content():
    respx.get(f"{BASE}/export/event/1291157.json").mock(
        return_value=export([ICHEP_LIKE_EVENT])
    )
    async with Client(server.app) as c:
        result = await c.call_tool("get_event_contributions", {"event_id": 1291157})

    assert result.structured_content == {
        "items": [
            {
                "id": 1502,
                "title": "Conference Summary",
                "type": "Plenary talk",
                "url": "https://indico.example/event/1291157/contributions/5958406/",
                "start": "2024-07-24T16:45:00+02:00",
                "duration_minutes": 45,
                "room": "Congress Hall",
                "session_title": "Plenary session",
                "speakers": ["Kado, Marumi"],
            }
        ],
        "total": 1,
        "offset": 0,
        "truncated": False,
    }
    assert json.loads(result.content[0].text) == result.structured_content


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_attachments_filter_matches_the_exported_string_contribution_id():
    respx.get(f"{BASE}/export/event/1291157.json").mock(
        return_value=export([ICHEP_LIKE_EVENT])
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "list_event_attachments", {"event_id": 1291157, "contribution_id": 1502}
        )

    [attachment] = result.structured_content["items"]
    assert attachment["contribution_id"] == 1502
    assert attachment["size_bytes"] == 39273674
    assert result.structured_content["total"] == 1


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_search_categories_reports_the_total_and_truncation():
    respx.get(f"{BASE}/category/search").mock(
        return_value=httpx2.Response(
            200,
            json={
                "categories": [
                    {
                        "id": 14230,
                        "title": "ATLAS",
                        "path": [
                            {"id": 0, "title": "Home"},
                            {"id": 14230, "title": "ATLAS"},
                        ],
                        "deep_event_count": 18,
                    }
                ],
                "total_count": 131,
                "success": True,
            },
        )
    )
    async with Client(server.app) as c:
        result = await c.call_tool("search_categories", {"query": "ATLAS"})

    data = result.structured_content
    assert data["items"] == [
        {"id": 14230, "title": "ATLAS", "path": "Home > ATLAS", "event_count": 18}
    ]
    assert (data["total"], data["truncated"]) == (131, True)
    assert "more specific query" in data["note"]


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_search_category_events_announces_a_full_page():
    respx.get(f"{BASE}/export/categ/6725.json").mock(
        return_value=export([{"id": str(i), "title": f"E{i}"} for i in range(2)])
    )
    async with Client(server.app) as c:
        full = await c.call_tool(
            "search_category_events", {"category_id": 6725, "limit": 1}
        )
        partial = await c.call_tool(
            "search_category_events", {"category_id": 6725, "limit": 3}
        )

    assert full.structured_content["truncated"] is True
    assert "Pass offset=1" in full.structured_content["note"]
    assert partial.structured_content["truncated"] is False
    assert partial.structured_content["total"] == 2


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_dates_are_sent_to_indico_as_iso_dates():
    route = respx.get(f"{BASE}/export/categ/6725.json").mock(return_value=export([]))
    async with Client(server.app) as c:
        await c.call_tool(
            "search_category_events",
            {"category_id": 6725, "from_date": "2024-07-01", "to_date": "2024-07-31"},
        )
        with pytest.raises(ToolError):
            await c.call_tool(
                "search_category_events", {"category_id": 6725, "from_date": "July"}
            )

    params = route.calls.last.request.url.params
    assert (params["from"], params["to"]) == ("2024-07-01", "2024-07-31")
    assert route.call_count == 1


@pytest.mark.usefixtures("mcp_env")
async def test_limit_out_of_bounds_is_refused_by_the_schema():
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_event_contributions",
            {"event_id": 1, "limit": 100_000},
            raise_on_error=False,
        )
    assert result.is_error


RESERVATION = {
    "id": 8,
    "room": {"id": 58, "fullName": "503/1-001 - Council Chamber"},
    "startDT": {"date": "2026-01-02", "time": "10:00:00", "tz": "Europe/Zurich"},
    "endDT": {"date": "2026-01-02", "time": "11:00:00", "tz": "Europe/Zurich"},
    "bookedForName": "Jane Doe",
    "reason": "Meeting",
    "isConfirmed": True,
}


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_room_reservations_are_typed_and_sent_in_indicos_format():
    route = respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([RESERVATION])
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_room_reservations",
            {
                "location": "CERN",
                "from_dt": "2026-01-02T08:00",
                "to_dt": "2026-01-02T18:00",
            },
        )

    [reservation] = result.structured_content["items"]
    assert reservation["start"] == "2026-01-02T10:00:00+01:00"
    assert reservation["room_id"] == 58
    params = route.calls.last.request.url.params
    assert (params["from"], params["to"]) == ("2026-01-02T08:00", "2026-01-02T18:00")


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_room_tools_refuse_a_datetime_with_an_offset():
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_room_reservations",
            {
                "location": "CERN",
                "from_dt": "2026-01-02T08:00+01:00",
                "to_dt": "2026-01-02T18:00",
            },
            raise_on_error=False,
        )
    assert result.is_error
    assert not respx.calls


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_available_rooms_lists_free_rooms():
    busy = {**RESERVATION, "room": {"id": 59, "fullName": "B - Busy"}}

    def reservations(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("cancelled") == "no":
            return export([busy])  # the requested window
        return export([RESERVATION, busy])  # the room history

    route = respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        side_effect=reservations
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "find_available_rooms",
            {
                "location": "CERN",
                "date": "2026-01-02",
                "from_time": "09:00",
                "to_time": "10:30",
            },
        )

    assert result.structured_content["items"] == [
        {"id": 58, "full_name": "503/1-001 - Council Chamber"}
    ]
    window = [c.request for c in route.calls if "cancelled" in c.request.url.params]
    assert window[0].url.params["from"] == "2026-01-02T09:00"
    assert window[0].url.params["to"] == "2026-01-02T10:30"


@pytest.mark.usefixtures("mcp_env")
async def test_find_available_rooms_refuses_a_backwards_window():
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="must be earlier"):
            await c.call_tool(
                "find_available_rooms",
                {
                    "location": "CERN",
                    "date": "2026-01-02",
                    "from_time": "11:00",
                    "to_time": "10:00",
                },
            )


@pytest.mark.usefixtures("mcp_env")
async def test_book_room_dry_run_returns_the_booking():
    async with Client(server.app) as c:
        result = await c.call_tool(
            "book_room",
            {
                "room_id": 58,
                "from_dt": "2026-01-02T10:00",
                "to_dt": "2026-01-02T11:00",
                "reason": "Meeting",
                "dry_run": True,
            },
        )
    assert result.structured_content == {
        "dry_run": True,
        "booking": {
            "room_id": 58,
            "start": "2026-01-02T10:00",
            "end": "2026-01-02T11:00",
            "reason": "Meeting",
        },
    }


@pytest.mark.usefixtures("mcp_env")
async def test_book_room_refuses_a_multi_day_booking():
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="same day"):
            await c.call_tool(
                "book_room",
                {
                    "room_id": 58,
                    "from_dt": "2026-01-02T10:00",
                    "to_dt": "2026-01-03T11:00",
                    "reason": "Meeting",
                },
            )


@respx.mock
@pytest.mark.parametrize(
    ("reply", "reservation_id", "kept"),
    [
        ({"results": {"reservationID": 77}}, 77, None),
        ({"reservationID": 77}, 77, None),
        ({"results": {"unexpected": True}}, None, {"results": {"unexpected": True}}),
    ],
)
@pytest.mark.usefixtures("mcp_env")
async def test_book_room_returns_the_reservation_id(reply, reservation_id, kept):
    route = respx.post(f"{BASE}/api/roomBooking/bookRoom.json").mock(
        return_value=httpx2.Response(200, json=reply)
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "book_room",
            {
                "room_id": 58,
                "from_dt": "2026-01-02T10:00",
                "to_dt": "2026-01-02T11:00",
                "reason": "Meeting",
            },
        )
    data = result.structured_content
    assert data["dry_run"] is False
    assert data.get("reservation_id") == reservation_id
    assert data.get("indico_response") == kept
    assert b"from=2026-01-02T10%3A00" in route.calls.last.request.content


@respx.mock
async def test_discover_rooms_returns_a_typed_summary(mcp_env):
    respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([RESERVATION])
    )
    async with Client(server.app) as c:
        result = await c.call_tool("discover_rooms", {"locations": ["CERN"]})

    assert result.structured_content == {
        "cache_path": str(mcp_env / "default_rooms.json"),
        "room_count": 1,
        "locations": [{"location": "CERN", "room_count": 1}],
        "errors": [],
    }


@pytest.fixture
def windows_rename(monkeypatch):
    """Make Path.rename refuse an existing target, as it does on Windows."""
    rename = Path.rename

    def refuse_existing(self, target):
        if Path(target).exists():
            raise FileExistsError(target)
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", refuse_existing)


@respx.mock
@pytest.mark.usefixtures("windows_rename")
async def test_discover_rooms_refreshes_an_existing_cache(mcp_env):
    respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([RESERVATION])
    )
    respx.get(f"{BASE}/export/reservation/Other.json").mock(return_value=export([]))
    async with Client(server.app) as c:
        await c.call_tool("discover_rooms", {"locations": ["CERN"]})
        await c.call_tool("discover_rooms", {"locations": ["Other"]})

    cache = json.loads((mcp_env / "default_rooms.json").read_text())
    assert set(cache["locations"]) == {"CERN", "Other"}


@respx.mock
async def test_download_attachment_reports_size_in_bytes(mcp_env):
    url = f"{BASE}/event/1/attachments/2/3/slides.pdf"
    respx.get(f"{BASE}/export/event/1/material/2/3.bin").mock(
        return_value=httpx2.Response(
            200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"}
        )
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "download_attachment",
            {"download_url": url, "save_to": str(mcp_env / "out" / "slides.pdf")},
        )

    assert result.structured_content == {
        "path": str(mcp_env / "out" / "slides.pdf"),
        "filename": "slides.pdf",
        "content_type": "application/pdf",
        "size_bytes": 8,
    }


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_attachments_filter_takes_a_legacy_contribution_id():
    # Events imported from early Indico versions have contribution IDs like
    # "s5t3"; the filter takes the ID the listings return.
    respx.get(f"{BASE}/export/event/5.json").mock(
        return_value=export(
            [
                {
                    "id": "5",
                    "title": "e",
                    "contributions": [
                        {
                            "id": "s5t3",
                            "title": "c",
                            "folders": [
                                {
                                    "title": "f",
                                    "attachments": [
                                        {
                                            "id": 7,
                                            "title": "a",
                                            "type": "link",
                                            "link_url": "https://example.org/a",
                                        }
                                    ],
                                }
                            ],
                        },
                        {"id": "s5t4", "title": "d", "folders": []},
                    ],
                }
            ]
        )
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "list_event_attachments", {"event_id": 5, "contribution_id": "s5t3"}
        )

    [attachment] = result.structured_content["items"]
    assert attachment["contribution_id"] == "s5t3"


@respx.mock
async def test_discover_rooms_that_scans_nothing_saves_nothing(mcp_env):
    respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=httpx2.Response(503)
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "discover_rooms", {"locations": ["CERN"]}, raise_on_error=False
        )
    assert result.is_error
    assert result.content[0].text.startswith("[upstream_unavailable] ")
    assert "CERN" in result.content[0].text
    assert not (mcp_env / "default_rooms.json").exists()
