import asyncio

import httpx
import pytest
import respx
from fastmcp import Client as MCPClient
from icalendar import Calendar, Event

from indico_mcp import server
from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig
from indico_mcp.errors import IndicoToolError
from indico_mcp.zoom import calendar_passcodes, public_zoom_meetings, zoom_links


def test_links_and_explicit_passcodes_are_extracted_without_host_spoofing():
    description = '<a href="https://example.zoom.us/j/123?pwd=synthetic&amp;x=1">Join</a> Passcode: example'
    assert zoom_links(description) == [
        "https://example.zoom.us/j/123?pwd=synthetic&x=1"
    ]
    assert calendar_passcodes(description) == ["example"]
    assert zoom_links(None) == []
    assert not zoom_links("https://zoom.us.evil.example/j/1 https://[bad")
    assert not calendar_passcodes("https://zoom.us/j/1?pwd=synthetic")


def make_calendar(include_event: bool = True) -> bytes:
    calendar = Calendar()
    event = Event()
    event.add(
        "url",
        "https://indico.example/event/1/"
        if include_event
        else "https://indico.example/event/2/",
    )
    event.add(
        "description",
        "Zoom: https://example.zoom.us/j/123?pwd=synthetic\nPasscode: example",
    )
    calendar.add_component(event)
    return bytes(calendar.to_ical())


def test_public_page_retains_scope_and_only_visible_passcodes():
    html = """<div class="vc-room-list">
      <div class="event-service-association-title">Synthetic event<span class="event-service-association-subtitle">Event</span></div>
      <ind-vc-room-segment><div class="vc-room-name">Main</div><ind-vc-zoom-join-button></ind-vc-zoom-join-button>
        <div class="item"><div class="header">Passcode</div>alpha</div>
        <input name="vc-room-url-1" value="https://example.zoom.us/j/1?pwd=synthetic"></ind-vc-room-segment>
      <div class="event-service-association-title">Synthetic session<span class="event-service-association-subtitle">Session</span></div>
      <ind-vc-room-segment><div class="vc-room-name">Session room</div><ind-vc-zoom-join-button></ind-vc-zoom-join-button>
        <input name="vc-room-url-2" value="https://example.zoom.us/j/2"></ind-vc-room-segment>
      <ind-vc-room-segment><input name="vc-room-url-3" value="https://example.zoom.us/j/3"></ind-vc-room-segment>
    </div>"""
    meetings = public_zoom_meetings(html)
    assert len(meetings) == 2
    assert meetings[0]["scope"] == "event"
    assert meetings[0]["passcode"] == "alpha"
    assert meetings[0]["join_url"].endswith("?pwd=synthetic")
    assert meetings[1]["scope"] == "session"
    assert meetings[1]["linked_title"] == "Synthetic session"
    assert "passcode" not in meetings[1]


def test_incomplete_room_card_omits_missing_details_and_unrelated_fields():
    html = """<div class="vc-room-list">
      <div class="event-service-association-title"></div>
      <ind-vc-room-segment>
        <ind-vc-zoom-join-button></ind-vc-zoom-join-button>
        <div class="item"><div class="header">Meeting ID</div>123</div>
        <div class="item"><div class="header">Passcode</div>  </div>
      </ind-vc-room-segment>
    </div>"""
    assert public_zoom_meetings(html) == [{"scope": "unknown"}]


def test_links_preserve_first_occurrence_order():
    links = [f"https://zoom.us/j/{n}" for n in range(1000)]
    assert zoom_links(" ".join(links + links)) == links


@pytest.fixture
async def zoom_client(monkeypatch):
    client = IndicoClient(InstanceConfig("test", "https://indico.example", "synthetic"))
    monkeypatch.setattr(server, "_client", lambda _instance: client)
    with respx.mock(base_url="https://indico.example") as mock:
        mock.get("/export/event/1.json").respond(
            json={"results": [{"url": "https://indico.example/event/1/"}]}
        )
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
        json={"results": [{"url": f"{base}/event/1/"}]},
        headers={"Set-Cookie": "session=synthetic; Path=/"},
    )
    calendar = respx.get(f"{base}/export/event/1.ics", headers=auth).respond(
        content=make_calendar(), headers={"Content-Type": "text/calendar"}
    )
    page = respx.get(f"{base}/event/1/videoconference/").respond(403)
    async with MCPClient(server.app) as client:
        result = await client.call_tool("get_event_zoom_info", {"event_id": 1})
    assert event.call_count == calendar.call_count == page.call_count == 1
    assert "Authorization" not in page.calls.last.request.headers
    assert "Cookie" not in page.calls.last.request.headers
    info = result.structured_content
    assert info["calendar_export_status"] == "matched"
    assert info["zoom_links"] == ["https://example.zoom.us/j/123?pwd=synthetic"]
    assert info["passcodes"] == ["example"]
    assert info["public_page_status"] == "auth_required"


@pytest.mark.parametrize(
    ("html", "status", "scopes"),
    [
        ("<html>Login</html>", "no_recognized_zoom", []),
        (
            """<div class="vc-room-list"><ind-vc-room-segment>
            <ind-vc-zoom-join-button></ind-vc-zoom-join-button>
            </ind-vc-room-segment></div>""",
            "recognized",
            ["unknown"],
        ),
    ],
)
async def test_public_page_survives_calendar_network_error(
    zoom_client, html, status, scopes
):
    zoom_client.get("/export/event/1.ics").mock(side_effect=httpx.ReadTimeout)
    zoom_client.get("/event/1/videoconference/").respond(html=html)
    result = await server.get_event_zoom_info(1)
    assert result.calendar_export_status == "upstream_unavailable"
    assert result.public_page_status == status
    assert [room.scope for room in result.public_videoconferences] == scopes


async def test_oversized_zoom_result_directs_caller_to_event(zoom_client):
    zoom_client.get("/export/event/1.ics").respond(404)
    name = "x" * server.MAX_RESULT_BYTES
    zoom_client.get("/event/1/videoconference/").respond(
        html=f"""<div class="vc-room-list"><ind-vc-room-segment>
        <div class="vc-room-name">{name}</div>
        <ind-vc-zoom-join-button></ind-vc-zoom-join-button>
        </ind-vc-room-segment></div>"""
    )
    with pytest.raises(
        IndicoToolError, match="Open the Indico page for event 1"
    ) as exc:
        await server.get_event_zoom_info(1)
    assert exc.value.category == "too_large"


@pytest.mark.parametrize(
    ("code", "body", "status"),
    [
        (200, make_calendar(include_event=False), "event_not_uniquely_found"),
        (200, b"invalid", "invalid_calendar"),
        (200, b"x" * (512 * 1024 + 1), "too_large"),
        (401, b"", "token_rejected"),
        (503, b"", "upstream_unavailable"),
        (500, b"", "upstream_error"),
    ],
)
async def test_source_failures_are_distinct(zoom_client, code, body, status):
    zoom_client.get("/export/event/1.ics").respond(
        code, content=body, headers={"Content-Type": "text/calendar"}
    )
    zoom_client.get("/event/1/videoconference/").respond(
        text="x" * (512 * 1024 + 1), headers={"Content-Type": "text/html"}
    )
    result = await server.get_event_zoom_info(1)
    assert result.zoom_links == []
    assert result.passcodes == []
    assert result.calendar_export_status == status
    assert result.public_page_status == "too_large"


async def test_lookup_deadline_includes_public_page(monkeypatch):
    class Client:
        request_timeout = 0.05

        async def export(self, _resource, **_params):
            return {"results": [{"url": "https://indico.example/event/1/"}]}

        async def event_calendar(self, _event_id):
            return make_calendar()

        async def public_videoconference_page(self, _event_id):
            await asyncio.sleep(1)
            return ""

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    with pytest.raises(IndicoToolError, match="upstream_unavailable"):
        await server.get_event_zoom_info(1)


@respx.mock
async def test_source_requests_use_only_the_current_callers_calendar_token():
    base = "https://indico.example"
    calendar = respx.get(f"{base}/export/event/1.ics").mock(
        return_value=httpx.Response(
            200, headers={"Content-Type": "text/calendar"}, content=make_calendar()
        )
    )
    page = respx.get(f"{base}/event/1/videoconference/").mock(
        return_value=httpx.Response(
            200, headers={"Content-Type": "text/html"}, text="<html></html>"
        )
    )
    token = "first-synthetic-token"
    client = IndicoClient(
        InstanceConfig("test", base, None), token_provider=lambda: token
    )
    try:
        for token in ("first-synthetic-token", "second-synthetic-token"):
            assert await client.event_calendar(1) == make_calendar()
            assert (
                calendar.calls.last.request.headers["Authorization"]
                == f"Bearer {token}"
            )
            assert await client.public_videoconference_page(1) == "<html></html>"
            assert "Authorization" not in page.calls.last.request.headers
            assert "Cookie" not in page.calls.last.request.headers
        calendar.mock(
            return_value=httpx.Response(
                200, headers={"Content-Type": "text/html"}, text="login"
            )
        )
        with pytest.raises(IndicoError):
            await client.event_calendar(1)
    finally:
        await client.aclose()
