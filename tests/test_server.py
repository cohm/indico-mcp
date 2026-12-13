import re
import tempfile
from datetime import date
from typing import Any

import httpx2
import httpx2_respx as respx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from indico_mcp import server
from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig


class FakeClient:
    """Stands in for IndicoClient; returns a canned export response."""

    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def export(self, resource: str, **params: Any) -> dict[str, Any]:
        self.calls.append((resource, params))
        return self.response


def use_fake(monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]) -> FakeClient:
    fake = FakeClient(response)
    monkeypatch.setattr(server, "_client", lambda _instance: fake)
    return fake


async def test_server_starts_and_registers_documented_tools(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    async with Client(server.app) as c:
        registered = {t.name for t in await c.list_tools()}
        instances = await c.call_tool("list_instances", {})
    documented = set(re.findall(r"^  (\w+)\s+—", server.__doc__, re.MULTILINE))
    # stdio is the default transport; HTTP-only tools stay hidden here.
    assert registered == documented - {"get_attachment_content"}
    assert instances.structured_content == {
        "default": "default",
        "instances": ["default"],
    }


async def test_get_event_contributions_pagination(monkeypatch):
    contribs = [{"id": i, "title": f"Talk {i}"} for i in range(5)]
    use_fake(monkeypatch, {"results": [{"id": "1", "contributions": contribs}]})

    page = (await server.get_event_contributions(1, limit=2, offset=2)).model_dump(
        mode="json"
    )
    assert [c["id"] for c in page.pop("items")] == [2, 3]
    assert page == {
        "total": 5,
        "offset": 2,
        "truncated": True,
        "next_offset": 4,
        "note": "Showing 2 of 5 contributions (offset=2). Pass offset=4 to see more.",
    }

    last = await server.get_event_contributions(1, limit=2, offset=4)
    assert [c.id for c in last.items] == [4]
    assert last.truncated is False
    assert last.next_offset is None


async def test_get_event_contributions_offset_past_the_end_is_empty(monkeypatch):
    contribs = [{"id": i, "title": f"Talk {i}"} for i in range(5)]
    use_fake(monkeypatch, {"results": [{"id": "1", "contributions": contribs}]})

    page = await server.get_event_contributions(1, limit=2, offset=9)

    assert page.items == []
    assert (page.total, page.offset, page.truncated) == (5, 9, False)


async def test_get_event_details_not_found(monkeypatch):
    use_fake(monkeypatch, {"results": []})
    with pytest.raises(ToolError, match="not found"):
        await server.get_event_details(1)


async def test_get_category_contributions_annotates_event(monkeypatch):
    fake = use_fake(
        monkeypatch,
        {
            "count": 1,
            "results": [
                {
                    "id": "7",
                    "title": "Seminar",
                    "startDate": "2026-01-02",
                    "contributions": [{"id": 1, "title": "Talk"}],
                },
            ],
        },
    )
    result = await server.get_category_contributions(5, limit=200)
    assert result.model_dump(mode="json") == {
        "items": [
            {
                "id": 1,
                "title": "Talk",
                "event_id": 7,
                "event_title": "Seminar",
                "event_start": "2026-01-02",
            }
        ],
        "total": 1,
        "offset": 0,
        "truncated": False,
    }
    resource, params = fake.calls[0]
    assert resource == "categ/5"
    assert params["detail"] == "contributions"
    # Events are read in batches; limit counts contributions.
    assert (params["limit"], params["offset"]) == (server._CATEGORY_EVENT_BATCH, 0)


async def test_get_category_contributions_explains_missing_scope(monkeypatch):
    # Events without a contributions list at all: the detail was withheld.
    use_fake(monkeypatch, {"count": 3, "results": [{"id": "7"}]})
    with pytest.raises(ToolError, match="legacy_api"):
        await server.get_category_contributions(5)


async def test_get_category_contributions_of_talkless_events_is_empty(monkeypatch):
    # Events whose contribution lists are empty simply have no talks.
    use_fake(monkeypatch, {"count": 1, "results": [{"id": "7", "contributions": []}]})
    page = await server.get_category_contributions(5)
    assert page.items == []
    assert page.note is not None
    assert "no contributions" in page.note
    assert "get_event_details" in page.note


async def test_browse_category_does_not_list_the_category_itself(monkeypatch):
    use_fake(
        monkeypatch,
        {
            "count": 3,
            "results": [
                {"id": "1", "categoryId": 5, "category": "Leaf"},
                {"id": "2", "categoryId": 5, "category": "Leaf"},
                {"id": "3", "categoryId": 6, "category": "Child"},
            ],
        },
    )
    page = await server.browse_category(5)
    assert [c.id for c in page.items] == [6]


async def test_browse_category_of_a_leaf_lists_nothing(monkeypatch):
    use_fake(
        monkeypatch,
        {"count": 1, "results": [{"id": "1", "categoryId": 5, "category": "Leaf"}]},
    )
    page = await server.browse_category(5)
    assert page.items == []
    assert page.note is not None
    assert "search_category_events" in page.note


async def test_stdio_list_room_locations_without_any_gives_a_next_step(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    async with Client(server.app) as c:
        result = await c.call_tool("list_room_locations", {})
    assert result.structured_content["locations"] == []
    assert "discover_rooms" in result.structured_content["next_step"]


async def test_an_empty_rooms_cache_does_not_hide_configured_locations(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_ROOM_LOCATIONS", "Main Building")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    (tmp_path / "default_rooms.json").write_text(
        '{"instance": "default", "updated": "2026-01-01", "locations": {}}'
    )
    async with Client(server.app) as c:
        result = await c.call_tool("list_room_locations", {})
    assert result.structured_content["locations"] == ["Main Building"]


async def test_read_only_hides_book_room_and_local_file_tools(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    server.set_read_only(True)
    async with Client(server.app) as c:
        names = {t.name for t in await c.list_tools()}
        instructions = c.instructions
    # download_attachment and discover_rooms write to the local disk (AF guide P5).
    assert names.isdisjoint({"book_room", "download_attachment", "discover_rooms"})
    assert "get_event_details" in names
    # Reading a file inline writes nothing, so it stays available.
    assert "get_attachment_content" in names
    assert "get_attachment_content" in instructions
    for hidden in ("book_room", "download_attachment", "discover_rooms"):
        assert hidden not in instructions
    server.set_read_only(False)
    async with Client(server.app) as c:
        names = {t.name for t in await c.list_tools()}
    assert {"book_room", "download_attachment", "discover_rooms"} <= names


async def test_clients_get_the_configured_request_timeout(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_REQUEST_TIMEOUT", "75")
    async with Client(server.app):
        assert server._clients["default"].request_timeout == 75.0


@respx.mock
async def test_read_only_refuses_hidden_tools_by_name(monkeypatch, tmp_path):
    # Hiding is fastmcp's visibility rules, which also refuse a call by name;
    # pin it so an upgrade cannot quietly let a booking or a file write through.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    server.set_read_only(True)
    booking = respx.post("https://indico.example/api/roomBooking/bookRoom.json")
    download = respx.get("https://indico.example/event/1/attachments/2/3/f.pdf")
    target = tmp_path / "x"
    async with Client(server.app) as c:
        book = await c.call_tool(
            "book_room",
            {
                "room_id": 1,
                "from_dt": "2027-01-04T10:00",
                "to_dt": "2027-01-04T11:00",
                "reason": "test",
                "dry_run": False,
            },
            raise_on_error=False,
        )
        save = await c.call_tool(
            "download_attachment",
            {
                "download_url": "https://indico.example/event/1/attachments/2/3/f.pdf",
                "save_to": str(target),
            },
            raise_on_error=False,
        )
    for result in (book, save):
        assert result.is_error
        assert "Unknown tool" in result.content[0].text
    assert not booking.called
    assert not download.called
    assert not target.exists()


async def test_read_only_list_room_locations_gives_a_next_step(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    server.set_read_only(True)
    async with Client(server.app) as c:
        result = await c.call_tool("list_room_locations", {})
    assert result.structured_content["locations"] == []
    assert "discover_rooms" not in result.structured_content["next_step"]


async def test_stdio_book_room_keeps_booked_for(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    async with Client(server.app) as c:
        [tool] = [t for t in await c.list_tools() if t.name == "book_room"]
    assert "booked_for" in tool.input_schema["properties"]


@respx.mock
async def test_read_only_stdio_returns_attachments_inline(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_TOKEN", "indp_mine")
    url = "https://indico.example/event/1/attachments/2/3/slides.pdf"
    route = respx.get("https://indico.example/export/event/1/material/2/3.bin").mock(
        return_value=httpx2.Response(
            200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"}
        )
    )
    server.set_read_only(True)
    async with Client(server.app) as c:
        result = await c.call_tool("get_attachment_content", {"download_url": url})
    assert result.structured_content["content_included"] is True
    # Absent rather than null when there is nothing to do instead.
    assert "next_step" not in result.structured_content
    assert route.calls.last.request.headers["Authorization"] == "Bearer indp_mine"


@respx.mock
async def test_stdio_refused_token_hint_names_indico_token(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_TOKEN", "indp_revoked")
    respx.get("https://indico.example/export/event/1.json").mock(
        return_value=httpx2.Response(
            400, json={"error": "invalid_token", "error_description": "revoked"}
        )
    )
    async with Client(server.app) as c:
        with pytest.raises(ToolError) as exc:
            await c.call_tool("get_event_details", {"event_id": 1})
    message = str(exc.value)
    assert "invalid_token" in message
    assert "INDICO_TOKEN" in message
    assert "https://indico.example/user/tokens/" in message


@respx.mock
async def test_stdio_refused_token_hint_names_the_instance_token_variable(monkeypatch):
    monkeypatch.setenv("INDICO_INSTANCES", "cern")
    monkeypatch.setenv("INDICO_CERN_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_CERN_TOKEN", "indp_revoked")
    respx.get("https://indico.example/export/event/1.json").mock(
        return_value=httpx2.Response(401)
    )
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="INDICO_CERN_TOKEN"):
            await c.call_tool("get_event_details", {"event_id": 1})


@respx.mock
async def test_stdio_refused_token_hint_for_an_instance_named_default(monkeypatch):
    # A named instance reads INDICO_<NAME>_TOKEN even when its name is "default".
    monkeypatch.setenv("INDICO_INSTANCES", "default")
    monkeypatch.setenv("INDICO_DEFAULT_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_DEFAULT_TOKEN", "indp_revoked")
    respx.get("https://indico.example/export/event/1.json").mock(
        return_value=httpx2.Response(401)
    )
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="INDICO_DEFAULT_TOKEN"):
            await c.call_tool("get_event_details", {"event_id": 1})


# --- endpoints that must work on indico.cern.ch (Indico 3.3) -----------------

BASE = "https://indico.example"


@pytest.fixture
async def http_client(monkeypatch):
    """A real IndicoClient (requests intercepted by respx) used by the tools."""
    client = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None))
    monkeypatch.setattr(server, "_client", lambda _instance: client)
    yield client
    await client.aclose()


def export_result(results: list[dict[str, Any]]) -> httpx2.Response:
    return httpx2.Response(200, json={"count": len(results), "results": results})


def raw_event(event_id: int | str, title: str, category_id: int) -> dict[str, Any]:
    return {
        "id": str(event_id),
        "title": title,
        "categoryId": category_id,
        "category": f"Category {category_id}",
        "startDate": {"date": "2024-07-17", "time": "09:00:00", "tz": "UTC"},
    }


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_find_events_by_title_uses_title_search_then_event_export():
    search = respx.get(f"{BASE}/export/event/search/ICHEP%202024.json").mock(
        return_value=export_result(
            [
                {"id": 2, "title": "ICHEP 2024"},
                {"id": 1, "title": "ICHEP 2024 satellite"},
            ]
        )
    )
    # The export API returns events in its own order; the title-search order is kept.
    details = respx.get(f"{BASE}/export/event/2-1.json").mock(
        return_value=export_result(
            [raw_event(1, "ICHEP 2024 satellite", 7), raw_event(2, "ICHEP 2024", 6725)]
        )
    )

    result = await server.find_events_by_title("ICHEP 2024", limit=5)

    assert [(e.id, e.category_id) for e in result.items] == [(2, 6725), (1, 7)]
    assert result.truncated is False
    assert result.note is None
    # One match more than the limit tells a full last page from a truncated one.
    assert dict(search.calls.last.request.url.params) == {
        "limit": "6",
        "offset": "0",
        "order": "start",
        "descending": "yes",
    }
    assert dict(details.calls.last.request.url.params) == {}


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_find_events_by_title_applies_dates_via_event_export():
    # The title search ignores from/to, so it fetches a wider batch and the
    # event export (which honours from/to) drops events outside the range.
    search = respx.get(f"{BASE}/export/event/search/ICHEP.json").mock(
        return_value=export_result(
            [{"id": 3, "title": "ICHEP"}, {"id": 2, "title": "ICHEP"}]
        )
    )
    details = respx.get(f"{BASE}/export/event/3-2.json").mock(
        return_value=export_result([raw_event(2, "ICHEP", 6725)])
    )

    result = await server.find_events_by_title(
        "ICHEP",
        from_date=date(2024, 1, 1),
        to_date=date(2024, 12, 31),
        limit=1,
    )

    assert [e.id for e in result.items] == [2]
    assert result.truncated is False
    assert search.calls.last.request.url.params["limit"] == "100"
    assert dict(details.calls.last.request.url.params) == {
        "from": "2024-01-01",
        "to": "2024-12-31",
    }


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_find_events_by_title_no_matches():
    respx.get(f"{BASE}/export/event/search/nothing.json").mock(
        return_value=export_result([])
    )
    assert (await server.find_events_by_title("nothing")).items == []
    assert len(respx.calls) == 1


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_uses_search_api_pages():
    def search_page(request):
        page = request.url.params.get("page")
        hits = {
            "1": [{"event_id": 11}, {"event_id": 12}],
            "2": [{"event_id": 13}, {"event_id": 14}],
        }
        return httpx2.Response(
            200, json={"pages": 2, "total": 4, "results": hits[page]}
        )

    search = respx.get(f"{BASE}/search/api/search").mock(side_effect=search_page)
    details = respx.get(f"{BASE}/export/event/11-12-13.json").mock(
        return_value=export_result(
            [raw_event(13, "C", 3), raw_event(11, "A", 1), raw_event(12, "B", 2)]
        )
    )

    result = await server.search_events_by_keyword("higgs", limit=3)

    assert [e.id for e in result.items] == [11, 12, 13]
    # The search API reports 4 matches in all.
    assert (result.total, result.truncated, result.next_offset) == (4, True, 3)
    assert [dict(c.request.url.params) for c in search.calls] == [
        {"q": "higgs", "type": "event", "page": "1"},
        {"q": "higgs", "type": "event", "page": "2"},
    ]
    assert details.called


@respx.mock
@pytest.mark.parametrize("status", [403, 404, 405])
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_falls_back_to_title_search(status):
    # 404/405: no search API on this instance; 403: the token lacks the
    # read:everything scope (e.g. a Classic API-only token).
    respx.get(f"{BASE}/search/api/search").mock(return_value=httpx2.Response(status))
    legacy = respx.get(f"{BASE}/export/event/search/higgs.json").mock(
        return_value=export_result([{"id": "5", "title": "Higgs"}])
    )
    respx.get(f"{BASE}/export/event/5.json").mock(
        return_value=export_result([raw_event(5, "Higgs", 1)])
    )

    result = await server.search_events_by_keyword("higgs", limit=2)

    assert [e.id for e in result.items] == [5]
    assert legacy.calls.last.request.url.params["limit"] == "3"


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_fallback_enriches_rows():
    # The title search returns little more than IDs; the event export adds the
    # category, dates and the rest, as in find_events_by_title.
    respx.get(f"{BASE}/search/api/search").mock(
        return_value=httpx2.Response(403, json=INSUFFICIENT_SCOPE_403)
    )
    respx.get(f"{BASE}/export/event/search/higgs.json").mock(
        return_value=export_result(
            [{"id": "7", "title": "Higgs 7"}, {"id": "5", "title": "Higgs 5"}]
        )
    )
    details = respx.get(f"{BASE}/export/event/7-5.json").mock(
        return_value=export_result(
            [raw_event(5, "Higgs 5", 2), raw_event(7, "Higgs 7", 1)]
        )
    )

    result = await server.search_events_by_keyword("higgs", limit=5)

    assert details.called
    assert [(e.id, e.category_id, e.start) for e in result.items] == [
        (7, 1, "2024-07-17T09:00:00+00:00"),
        (5, 2, "2024-07-17T09:00:00+00:00"),
    ]


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_fallback_offsets_skip_dropped_events():
    # Event 6 is a title match the export drops (deleted or protected); offsets
    # count title matches, not events shown.
    respx.get(f"{BASE}/search/api/search").mock(return_value=httpx2.Response(405))
    legacy = respx.get(f"{BASE}/export/event/search/higgs.json").mock(
        return_value=export_result(
            [
                {"id": "7", "title": "a"},
                {"id": "6", "title": "b"},
                {"id": "5", "title": "c"},
            ]
        )
    )
    respx.get(f"{BASE}/export/event/7-6-5.json").mock(
        return_value=export_result([raw_event(5, "c", 1), raw_event(7, "a", 1)])
    )

    result = await server.search_events_by_keyword("higgs", limit=2, offset=4)

    assert [e.id for e in result.items] == [7, 5]
    # All three matches fetched were checked, so the next page starts after them.
    assert (result.truncated, result.next_offset) == (True, 7)
    assert legacy.calls.last.request.url.params["limit"] == "3"


@respx.mock
@pytest.mark.parametrize("status", [401, 500])
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_other_errors_are_raised(status):
    respx.get(f"{BASE}/search/api/search").mock(return_value=httpx2.Response(status))
    with pytest.raises(ToolError) as exc:
        await server.search_events_by_keyword("higgs")
    # Assert on the status, not the client's wording of the message.
    assert isinstance(exc.value.__cause__, IndicoError)
    assert exc.value.__cause__.status_code == status


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_uses_category_info_endpoint():
    respx.get(f"{BASE}/category/6725/info").mock(
        return_value=httpx2.Response(
            200,
            json={
                "category": {
                    "id": 6725,
                    "title": "Conferences",
                    "parent_path": [
                        {"id": 0, "title": "Home"},
                        {"id": 6741, "title": "Conferences, Workshops and Events"},
                    ],
                },
                "subcategories": [{"id": 1, "title": "Sub", "deep_event_count": 3}],
                "success": True,
            },
        )
    )

    info = await server.list_category_info(6725)
    assert info.model_dump(mode="json") == {
        "id": 6725,
        "title": "Conferences",
        "parent_id": 6741,
        "subcategories": [{"id": 1, "title": "Sub"}],
    }


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_falls_back_to_export_on_405():
    respx.get(f"{BASE}/category/6725/info").mock(return_value=httpx2.Response(405))
    respx.get(f"{BASE}/export/categ/6725.json").mock(return_value=export_result([]))

    info = await server.list_category_info(6725)

    assert info.id == 6725
    assert info.event_count == 0
    assert "not available" in (info.note or "")


# Indico's answer when a token lacks a route's scope, e.g. a Classic API-only
# token on a display route that needs read:everything.
INSUFFICIENT_SCOPE_403 = {
    "error": "insufficient_scope",
    "error_description": "The request requires higher privileges than provided "
    "by the access token.",
}


def category_export(visible: int, past_cap: list[bool]):
    """Indico's category export: `visible` events among the first read, and
    past the cap one event per entry of `past_cap`, hidden where it is False.
    Like Indico, the read past the cap applies its limit before dropping the
    hidden ones."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("offset"):
            rows = past_cap[: int(request.url.params["limit"])]
            return export_result(
                [
                    raw_event(1000 + i, "E", 6725)
                    for i, shown in enumerate(rows)
                    if shown
                ]
            )
        return export_result([raw_event(i, "E", 6725) for i in range(visible)])

    return answer


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_falls_back_to_export_on_insufficient_scope():
    respx.get(f"{BASE}/category/6725/info").mock(
        return_value=httpx2.Response(403, json=INSUFFICIENT_SCOPE_403)
    )
    export = respx.get(f"{BASE}/export/categ/6725.json").mock(
        side_effect=category_export(3, past_cap=[])
    )

    info = await server.list_category_info(6725)

    assert (info.id, info.event_count, info.event_count_is_lower_bound) == (
        6725,
        3,
        None,
    )
    assert "read:everything" in (info.note or "")
    # Indico reads limit=0 as no events and no limit as all of them, so both
    # reads are capped, in one order so they do not overlap.
    cap = str(server._CATEGORY_COUNT_CAP)
    assert [dict(c.request.url.params) for c in export.calls] == [
        {"limit": cap, "order": "id"},
        {"limit": cap, "offset": cap, "order": "id"},
    ]


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_fallback_count_past_the_cap_is_a_lower_bound():
    # Indico applies the limit before dropping hidden events, so the first read
    # can count fewer than the cap although the category holds more.
    respx.get(f"{BASE}/category/6725/info").mock(return_value=httpx2.Response(405))
    respx.get(f"{BASE}/export/categ/6725.json").mock(
        side_effect=category_export(89, past_cap=[True])
    )

    info = await server.list_category_info(6725)

    assert (info.event_count, info.event_count_is_lower_bound) == (89, True)
    assert "lower bound" in (info.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_hidden_event_past_the_cap_hides_no_lower_bound():
    # The first event past the cap is restricted; visible ones follow it.
    respx.get(f"{BASE}/category/6725/info").mock(return_value=httpx2.Response(405))
    respx.get(f"{BASE}/export/categ/6725.json").mock(
        side_effect=category_export(89, past_cap=[False, True, True])
    )

    info = await server.list_category_info(6725)

    assert info.event_count_is_lower_bound is True


@respx.mock
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize("past_cap", [[], [False]], ids=["small", "hidden_past_cap"])
async def test_list_category_info_without_lower_bound_has_no_undercount_caveat(
    past_cap,
):
    # Without the flag, visible events can be missed only when more than 200
    # exist and all 100 past the cap are restricted; that is not observable,
    # so the note does not hedge every small category with it.
    respx.get(f"{BASE}/category/6725/info").mock(return_value=httpx2.Response(405))
    respx.get(f"{BASE}/export/categ/6725.json").mock(
        side_effect=category_export(3, past_cap=past_cap)
    )

    info = await server.list_category_info(6725)

    assert (info.event_count, info.event_count_is_lower_bound) == (3, None)
    assert "can be low" not in (info.note or "")
    assert "may not exist" not in (info.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_empty_fallback_says_the_category_may_not_exist():
    # Live on indico.cern.ch, the export answers a missing category and a
    # protected one alike: 200, count 0, no results, no eventCategories.
    respx.get(f"{BASE}/category/99999999/info").mock(
        return_value=httpx2.Response(403, json=INSUFFICIENT_SCOPE_403)
    )
    respx.get(f"{BASE}/export/categ/99999999.json").mock(
        side_effect=category_export(0, past_cap=[])
    )

    info = await server.list_category_info(99999999)

    assert info.event_count == 0
    note = info.note or ""
    assert "may not exist" in note
    assert "protected" in note
    assert "search_categories" in note


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_failed_check_past_the_cap_keeps_the_count():
    respx.get(f"{BASE}/category/6725/info").mock(return_value=httpx2.Response(405))
    first = category_export(40, past_cap=[])

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("offset"):
            return httpx2.Response(500, json={"message": "Internal error"})
        response: httpx2.Response = first(request)
        return response

    respx.get(f"{BASE}/export/categ/6725.json").mock(side_effect=answer)

    info = await server.list_category_info(6725)

    assert (info.event_count, info.event_count_is_lower_bound) == (40, None)
    assert "Could not check" in (info.note or "")


@respx.mock
async def test_list_category_info_login_page_with_a_token_falls_back(monkeypatch):
    # A token Indico does not accept on the display route gets its login page
    # (HTTP 200, HTML); the client reports that as insufficient_scope, and the
    # export, which the token can use, answers instead.
    client = IndicoClient(InstanceConfig(name="default", base_url=BASE, token="indp_x"))
    monkeypatch.setattr(server, "_client", lambda _instance: client)
    respx.get(f"{BASE}/category/6733/info").mock(
        return_value=httpx2.Response(
            200, text="<html>login</html>", headers={"content-type": "text/html"}
        )
    )
    respx.get(f"{BASE}/export/categ/6733.json").mock(
        side_effect=category_export(2, past_cap=[])
    )
    try:
        info = await server.list_category_info(6733)
    finally:
        await client.aclose()

    assert (info.id, info.event_count) == (6733, 2)
    assert "read:everything" in (info.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_access_denied_page_is_an_error():
    # Indico's JSON error body for a plain refusal: no OAuth error, so no fallback.
    respx.get(f"{BASE}/category/6733/info").mock(
        return_value=httpx2.Response(
            403,
            json={
                "error": {
                    "title": "Access Denied",
                    "message": "You are not authorized to access this category.",
                    "error_uuid": None,
                }
            },
        )
    )
    with pytest.raises(
        ToolError, match="Category 6733 is protected or the token lacks access"
    ):
        await server.list_category_info(6733)
    assert len(respx.calls) == 1


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_missing_category_is_an_error():
    # On Indico 3.3 the route exists, so a 404 means the category does not.
    respx.get(f"{BASE}/category/99999999/info").mock(return_value=httpx2.Response(404))
    with pytest.raises(
        ToolError, match="Category 99999999 not found; use search_categories"
    ):
        await server.list_category_info(99999999)
    assert len(respx.calls) == 1


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_refusal_is_an_error():
    # The export fallback would report a protected category as empty.
    respx.get(f"{BASE}/category/6733/info").mock(return_value=httpx2.Response(403))
    with pytest.raises(
        ToolError, match="Category 6733 is protected or the token lacks access"
    ):
        await server.list_category_info(6733)
    assert len(respx.calls) == 1


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_list_category_info_login_page_is_an_error():
    # A protected category redirects anonymous users to the login page; the
    # export fallback would hide that, so it is surfaced instead.
    respx.get(f"{BASE}/category/6733/info").mock(
        return_value=httpx2.Response(
            200,
            text="<html>login</html>",
            headers={"content-type": "text/html"},
        )
    )
    with pytest.raises(ToolError, match="HTML"):
        await server.list_category_info(6733)


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_refused_twice_is_an_error():
    # A refusal on both endpoints must not come back as an empty result.
    respx.get(f"{BASE}/search/api/search").mock(return_value=httpx2.Response(403))
    respx.get(f"{BASE}/export/event/search/higgs.json").mock(
        return_value=httpx2.Response(403)
    )
    with pytest.raises(ToolError) as exc:
        await server.search_events_by_keyword("higgs")
    assert isinstance(exc.value.__cause__, IndicoError)
    assert exc.value.__cause__.status_code == 403


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_find_events_by_title_announces_full_date_window():
    # 100 title matches fill the window, so older matches in range may be missing.
    respx.get(f"{BASE}/export/event/search/meeting.json").mock(
        return_value=export_result(
            [{"id": i, "title": "meeting"} for i in range(100, 0, -1)]
        )
    )
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        return_value=export_result([raw_event(1, "meeting", 1)])
    )

    result = await server.find_events_by_title(
        "meeting", from_date=date(2010, 1, 1), to_date=date(2010, 12, 31)
    )

    assert [e.id for e in result.items] == [1]
    assert result.truncated is True
    assert "100 most recent" in (result.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_page_cap():
    # Pages here hold a single hit and the server claims 1000 pages; paging stops
    # at the hard cap and says so.
    search = respx.get(f"{BASE}/search/api/search").mock(
        side_effect=lambda request: httpx2.Response(
            200,
            json={
                "pages": 1000,
                "results": [{"event_id": int(request.url.params["page"])}],
            },
        )
    )
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        return_value=export_result([raw_event(i, "E", 1) for i in range(1, 11)])
    )

    result = await server.search_events_by_keyword("higgs", limit=50)

    assert search.call_count == server._MAX_SEARCH_PAGES
    assert len(result.items) == server._MAX_SEARCH_PAGES
    assert result.truncated is True
    assert "search pages" in (result.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_pages_needed_for_limit():
    # With 10 hits per page, limit=15 needs ceil(15 / 10) = 2 pages.
    search = respx.get(f"{BASE}/search/api/search").mock(
        side_effect=lambda _request: httpx2.Response(
            200,
            json={"pages": 50, "results": [{"event_id": 1}] * 10},
        )
    )
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        return_value=export_result([raw_event(1, "E", 1)])
    )

    await server.search_events_by_keyword("higgs", limit=15)

    assert search.call_count == 2


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_search_events_by_keyword_empty_pages_stop_at_cap():
    search = respx.get(f"{BASE}/search/api/search").mock(
        return_value=httpx2.Response(200, json={"pages": 1000, "results": []})
    )
    respx.get(f"{BASE}/export/event/search/higgs.json").mock(
        return_value=export_result([])
    )

    result = await server.search_events_by_keyword("higgs")

    assert search.call_count == server._MAX_SEARCH_PAGES
    assert result.items == []


async def test_no_text_names_a_classic_api_read_and_write_scope(monkeypatch):
    # Indico's scopes are "Classic API (read only)" and "Classic API (write
    # only)"; booking needs both.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    server.set_read_only(False)
    async with Client(server.app) as c:
        tools = {t.name: t for t in await c.list_tools()}
        instructions = c.instructions or ""
    texts = [instructions, *(t.description or "" for t in tools.values())]
    assert not [t for t in texts if "read and write" in t]
    booking = tools["book_room"].description or ""
    assert "write:legacy_api" in booking
    assert "read:legacy_api" in booking


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("slides.pdf", "slides.pdf"),
        # Windows path separators and drive prefixes are stripped like POSIX ones.
        ("..\\..\\evil.sh", "evil.sh"),
        ("C:evil.sh", "evil.sh"),
        # Characters Windows forbids in a file name.
        ('a<b>c:d"e|f?g*.pdf', "a_b_c_d_e_f_g_.pdf"),
        ("tab\there.pdf", "tab_here.pdf"),
        # Windows drops trailing dots and spaces, so two names would collide.
        ("notes. ", "notes"),
        # Reserved device names, with or without an extension, in any case.
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("Com1.tar.gz", "_Com1.tar.gz"),
        ("console.pdf", "console.pdf"),
        ("", "download"),
        ("..", "download"),
        ("...", "download"),
    ],
)
def test_local_file_name_is_valid_on_every_platform(name, expected):
    assert server._local_file_name(name) == expected


@respx.mock
async def test_download_attachment_saves_under_a_windows_safe_name(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    url = "https://indico.example/event/1/attachments/2/3/f"
    respx.get(url).mock(
        return_value=httpx2.Response(
            200,
            content=b"x",
            headers={"content-disposition": 'attachment; filename="Q&A: v2?.pdf"'},
        )
    )
    async with Client(server.app) as c:
        result = await c.call_tool("download_attachment", {"download_url": url})

    saved = tmp_path / "indico-mcp-downloads" / "Q&A_ v2_.pdf"
    assert result.structured_content["path"] == str(saved)
    # The caller still sees the name Indico gave the file.
    assert result.structured_content["filename"] == "Q&A: v2?.pdf"
    assert saved.read_bytes() == b"x"


@respx.mock
async def test_download_attachment_reports_an_unwritable_path(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    url = "https://indico.example/event/1/attachments/2/3/f.pdf"
    respx.get(url).mock(return_value=httpx2.Response(200, content=b"x"))
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    async with Client(server.app) as c:
        result = await c.call_tool(
            "download_attachment",
            {"download_url": url, "save_to": str(blocker / "f.pdf")},
            raise_on_error=False,
        )

    assert result.is_error
    text = result.content[0].text
    assert text.startswith("[invalid_argument] ")
    assert str(blocker / "f.pdf") in text
    assert "save_to" in text


@respx.mock
async def test_download_attachment_never_overwrites(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    url = "https://indico.example/event/1/attachments/2/3/f.pdf"
    respx.get(url).mock(return_value=httpx2.Response(200, content=b"new"))
    target = tmp_path / "f.pdf"
    target.write_bytes(b"old")
    (tmp_path / "f_1.pdf").write_bytes(b"older")
    async with Client(server.app) as c:
        result = await c.call_tool(
            "download_attachment", {"download_url": url, "save_to": str(target)}
        )

    assert result.structured_content["path"] == str(tmp_path / "f_2.pdf")
    assert (tmp_path / "f_2.pdf").read_bytes() == b"new"
    assert target.read_bytes() == b"old"


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_paging_in_indicos_order_says_ties_can_move():
    # One request per page, ordered by start time alone on Indico's side: an
    # event tied with another can land on either side of a page boundary.
    respx.get(f"{BASE}/export/categ/5.json").mock(
        return_value=export_result([raw_event(i, "E", 5) for i in range(3)])
    )
    respx.get(f"{BASE}/export/event/search/E.json").mock(
        return_value=export_result([{"id": str(i), "title": "E"} for i in range(3)])
    )
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        return_value=export_result([raw_event(i, "E", 5) for i in range(3)])
    )
    respx.get(f"{BASE}/search/api/search").mock(
        return_value=httpx2.Response(
            200,
            json={
                "pages": 1,
                "total": 3,
                "results": [{"event_id": i} for i in range(3)],
            },
        )
    )

    pages = [
        await server.search_category_events(5, limit=2),
        await server.find_events_by_title("E", limit=2),
        await server.search_events_by_keyword("E", limit=2),
    ]

    for page in pages:
        assert page.truncated is True
        assert server._INDICO_ORDER_NOTE in (page.note or "")


@respx.mock
@pytest.mark.usefixtures("http_client")
async def test_last_page_in_indicos_order_has_no_tie_note():
    respx.get(f"{BASE}/export/categ/5.json").mock(
        return_value=export_result([raw_event(1, "E", 5)])
    )
    page = await server.search_category_events(5, limit=2)
    assert page.note is None
