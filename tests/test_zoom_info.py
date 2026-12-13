import asyncio

import httpx2
import httpx2_respx as respx
import pytest
from fastmcp import Client as MCPClient
from icalendar import Calendar, Event

from indico_mcp import server
from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig
from indico_mcp.errors import IndicoToolError
from indico_mcp.zoom import calendar_passcodes, zoom_links


def test_links_and_explicit_passcodes_are_extracted_without_host_spoofing():
    description = '<a href="https://example.zoom.us/j/123?pwd=synthetic&amp;x=1">Join</a> Passcode: example'
    assert zoom_links(description) == [
        "https://example.zoom.us/j/123?pwd=synthetic&x=1"
    ]
    assert calendar_passcodes(description) == ["example"]
    assert zoom_links(None) == []
    assert not zoom_links("https://zoom.us.evil.example/j/1 https://[bad")
    assert not calendar_passcodes("https://zoom.us/j/1?pwd=synthetic")


EVENT = {
    "url": "https://indico.example/event/1/",
    "categoryId": "51",
    "startDate": {"date": "2026-12-10"},
}
CALENDAR = "/export/categ/51.ics"
UID = "indico-event-1@indico.example"


def make_calendar(*uids: str) -> bytes:
    calendar = Calendar()
    for uid in uids:
        event = Event()
        event.add("uid", uid)
        event.add(
            "description",
            "Zoom: https://example.zoom.us/j/123?pwd=synthetic\nPasscode: example"
            if uid == UID
            else "Zoom: https://example.zoom.us/j/999\nPasscode: unrelated",
        )
        calendar.add_component(event)
    return bytes(calendar.to_ical())


def test_links_preserve_first_occurrence_order():
    links = [f"https://zoom.us/j/{n}" for n in range(1000)]
    assert zoom_links(" ".join(links + links)) == links


@pytest.fixture
async def zoom_client(monkeypatch):
    client = IndicoClient(InstanceConfig("test", "https://indico.example", "synthetic"))
    monkeypatch.setattr(server, "_client", lambda _instance: client)
    with respx.mock(base_url="https://indico.example") as mock:
        mock.get("/export/event/1.json").respond(json={"results": [EVENT]})
        try:
            yield mock
        finally:
            await client.aclose()


@respx.mock
async def test_restricted_event_uses_token_only_for_exports(monkeypatch):
    base = "https://indico.example"
    monkeypatch.setenv("INDICO_BASE_URL", base)
    monkeypatch.setenv("INDICO_TOKEN", "synthetic")
    auth = {"Authorization": "Bearer synthetic"}
    event = respx.get(f"{base}/export/event/1.json", headers=auth).respond(
        json={"results": [EVENT]},
        headers={"Set-Cookie": "session=synthetic; Path=/"},
    )
    calendar = respx.get(f"{base}{CALENDAR}", headers=auth).respond(
        content=make_calendar(
            "indico-event-11@indico.example", UID, "indico-event-1@other.example"
        ),
        headers={"Content-Type": "text/calendar"},
    )
    async with MCPClient(server.app) as client:
        result = await client.call_tool("get_event_zoom_info", {"event_id": 1})
    assert event.call_count == calendar.call_count == 1
    request = calendar.calls.last.request
    assert dict(request.url.params) == {"from": "2026-12-10", "to": "2026-12-10"}
    assert "Cookie" not in request.headers
    info = result.structured_content
    assert info["calendar_export_status"] == "matched"
    assert info["zoom_links"] == ["https://example.zoom.us/j/123?pwd=synthetic"]
    assert info["passcodes"] == ["example"]


async def test_description_survives_calendar_network_error(zoom_client):
    zoom_client.get("/export/event/1.json").respond(
        json={"results": [{**EVENT, "description": "https://zoom.us/j/1"}]}
    )
    zoom_client.get(CALENDAR).mock(side_effect=httpx2.ReadTimeout)
    result = await server.get_event_zoom_info(1)
    assert result.calendar_export_status == "upstream_unavailable"
    assert result.zoom_links == ["https://zoom.us/j/1"]


async def test_missing_category_skips_calendar(zoom_client):
    zoom_client.get("/export/event/1.json").respond(
        json={"results": [{"title": "Event"}]}
    )
    result = await server.get_event_zoom_info(1)
    assert result.calendar_export_status == "missing_metadata"


async def test_oversized_zoom_result_directs_caller_to_event(zoom_client):
    zoom_client.get(CALENDAR).respond(404)
    link = "https://zoom.us/j/" + "1" * server.MAX_RESULT_BYTES
    zoom_client.get("/export/event/1.json").respond(
        json={"results": [{**EVENT, "description": link}]}
    )
    with pytest.raises(
        IndicoToolError, match="Open the Indico page for event 1"
    ) as exc:
        await server.get_event_zoom_info(1)
    assert exc.value.category == "too_large"


@pytest.mark.parametrize(
    ("code", "body", "status"),
    [
        (
            200,
            make_calendar("indico-event-11@indico.example"),
            "event_not_uniquely_found",
        ),
        (200, make_calendar(UID, UID), "event_not_uniquely_found"),
        (200, b"invalid", "invalid_calendar"),
        (200, b"x" * (512 * 1024 + 1), "too_large"),
        (401, b"", "token_rejected"),
        (503, b"", "upstream_unavailable"),
        (500, b"", "upstream_error"),
    ],
)
async def test_source_failures_are_distinct(zoom_client, code, body, status):
    zoom_client.get(CALENDAR).respond(
        code, content=body, headers={"Content-Type": "text/calendar"}
    )
    result = await server.get_event_zoom_info(1)
    assert result.zoom_links == []
    assert result.passcodes == []
    assert result.calendar_export_status == status


async def test_lookup_deadline_includes_calendar(monkeypatch):
    class Client:
        request_timeout = 0.05

        async def export(self, _resource, **_params):
            return {"results": [EVENT]}

        async def category_calendar(self, _category_id, _day):
            await asyncio.sleep(1)
            return ""

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    with pytest.raises(IndicoToolError, match="upstream_unavailable"):
        await server.get_event_zoom_info(1)


@respx.mock
async def test_source_requests_use_only_the_current_callers_calendar_token():
    base = "https://indico.example"
    calendar = respx.get(f"{base}{CALENDAR}").mock(
        return_value=httpx2.Response(
            200, headers={"Content-Type": "text/calendar"}, content=make_calendar(UID)
        )
    )
    token = "first-synthetic-token"
    client = IndicoClient(
        InstanceConfig("test", base, None), token_provider=lambda: token
    )
    try:
        for token in ("first-synthetic-token", "second-synthetic-token"):
            assert await client.category_calendar(51, "2026-12-10") == make_calendar(
                UID
            )
            assert (
                calendar.calls.last.request.headers["Authorization"]
                == f"Bearer {token}"
            )
        calendar.mock(
            return_value=httpx2.Response(
                200, headers={"Content-Type": "text/html"}, text="login"
            )
        )
        with pytest.raises(IndicoError):
            await client.category_calendar(51, "2026-12-10")
    finally:
        await client.aclose()
