import httpx
import pytest
import respx
from icalendar import Calendar, Event

from indico_mcp import server
from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig
from indico_mcp.zoom import calendar_passcodes, public_zoom_meetings, zoom_links


def test_links_and_explicit_passcodes_are_extracted_without_host_spoofing():
    description = '<a href="https://example.zoom.us/j/123?pwd=synthetic&amp;x=1">Join</a> Passcode: example'
    assert zoom_links(description) == [
        "https://example.zoom.us/j/123?pwd=synthetic&x=1"
    ]
    assert calendar_passcodes(description) == ["example"]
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


@pytest.mark.asyncio
async def test_calendar_tool_matches_only_requested_event_and_requests_utc(monkeypatch):
    class Client:
        async def export(self, resource, **params):
            assert resource == "event/1"
            assert params["tz"] == "UTC"
            return {
                "results": [
                    {
                        "id": "1",
                        "url": "https://indico.example/event/1/",
                        "categoryId": 10,
                        "timezone": "Europe/Zurich",
                        "startDate": {
                            "date": "2026-10-25",
                            "time": "01:30:00",
                            "tz": "UTC",
                        },
                        "endDate": {
                            "date": "2026-10-25",
                            "time": "02:30:00",
                            "tz": "UTC",
                        },
                    }
                ]
            }

        async def category_calendar(self, category_id, **params):
            assert category_id == 10
            assert params["limit"] == 1000
            return make_calendar()

        async def public_videoconference_page(self, _event_id):
            msg = "unavailable"
            raise IndicoError(msg)

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    result = (await server.get_event_zoom_info(1)).model_dump(exclude_none=True)
    assert result["calendar_export_status"] == "matched"
    assert result["zoom_links"] == ["https://example.zoom.us/j/123?pwd=synthetic"]
    assert result["passcodes"] == ["example"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "denied"])
async def test_unavailable_calendar_does_not_leak_other_events(monkeypatch, failure):
    class Client:
        async def export(self, _resource, **_params):
            return {
                "results": [
                    {
                        "url": "https://indico.example/event/1/",
                        "categoryId": 10,
                        "startDate": {"date": "2026-01-01"},
                        "endDate": {"date": "2026-01-01"},
                    }
                ]
            }

        async def category_calendar(self, _category_id, **_params):
            if failure == "denied":
                raise IndicoError(failure, 403)
            return make_calendar(include_event=False)

        async def public_videoconference_page(self, _event_id):
            return "<html>login</html>"

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    result = (await server.get_event_zoom_info(1)).model_dump(exclude_none=True)
    assert result["zoom_links"] == []
    assert result["passcodes"] == []
    assert result["calendar_export_status"] == (
        "unavailable" if failure == "denied" else "not_found_within_scan_limit"
    )


@pytest.mark.asyncio
async def test_calendar_scan_finds_match_after_first_page(monkeypatch):
    class Client:
        async def export(self, _resource, **_params):
            return {
                "results": [
                    {
                        "url": "https://indico.example/event/1/",
                        "categoryId": 10,
                        "startDate": {"date": "2026-01-01"},
                        "endDate": {"date": "2026-01-01"},
                    }
                ]
            }

        async def category_calendar(self, _category_id, **params):
            return make_calendar(include_event=params["offset"] == 1000)

        async def public_videoconference_page(self, _event_id):
            return "<html></html>"

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    assert (await server.get_event_zoom_info(1)).calendar_export_status == "matched"


@respx.mock
async def test_source_requests_use_only_the_current_callers_calendar_token():
    base = "https://indico.example"
    calendar = respx.get(f"{base}/export/categ/10.ics").mock(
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
            assert await client.category_calendar(10) == make_calendar()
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
            await client.category_calendar(10)
    finally:
        await client.aclose()
