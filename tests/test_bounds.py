"""Every result is bounded, and paging reaches the rest (AF guide B1)."""

import itertools
import json
import random
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError

from indico_mcp import server

BASE = "https://indico.example"
ABSTRACT = "x" * 2_000  # an abstract of a typical conference talk's length


@pytest.fixture
def mcp_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    monkeypatch.setenv("INDICO_TOKEN", "indp_test")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))


def export(results: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(200, json={"count": len(results), "results": results})


def contribution(i: int) -> dict[str, Any]:
    return {"id": str(i), "title": f"Talk {i}", "description": ABSTRACT, "duration": 15}


def big_event(n_contributions: int, n_sessions: int = 0, per_session: int = 0):
    return {
        "id": "1",
        "title": "Big conference",
        "contributions": [contribution(i) for i in range(n_contributions)],
        "sessions": [
            {
                "id": s,
                "title": f"Session {s}",
                "contributions": [
                    contribution(s * per_session + i) for i in range(per_session)
                ],
            }
            for s in range(n_sessions)
        ],
    }


def size(result: Any) -> int:
    return len(json.dumps(result.structured_content).encode())


async def call(name: str, args: dict[str, Any]) -> Any:
    async with Client(server.app) as c:
        return await c.call_tool(name, args)


async def page_through(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    """Follow next_offset until the last page; return every item."""
    items: list[dict[str, Any]] = []
    offset: int | None = 0
    async with Client(server.app) as c:
        while offset is not None:
            result = await c.call_tool(name, {**args, "offset": offset})
            assert size(result) <= server.MAX_RESULT_BYTES
            page = result.structured_content
            items += page["items"]
            offset = page.get("next_offset")
            if offset is not None:
                assert page["truncated"] is True
                assert f"offset={offset}" in page["note"]
    return items


# --- the schema states the bounds --------------------------------------------

PAGED_TOOLS = {
    "find_events_by_title",
    "get_category_contributions",
    "search_category_events",
    "get_event_contributions",
    "get_event_sessions",
    "search_events_by_keyword",
    "list_event_attachments",
    "search_rooms",
    "find_available_rooms",
    "get_room_reservations",
}


@pytest.mark.parametrize("name", sorted(PAGED_TOOLS))
@pytest.mark.usefixtures("mcp_env")
async def test_listing_takes_a_bounded_limit_and_offset(name):
    async with Client(server.app) as c:
        [tool] = [t for t in await c.list_tools() if t.name == name]
    props = tool.input_schema["properties"]
    assert props["limit"]["maximum"] <= server.MAX_LIMIT
    assert props["limit"]["default"] <= props["limit"]["maximum"]
    assert props["offset"]["minimum"] == 0
    assert props["offset"]["maximum"] == server.MAX_OFFSET


# --- result size ceilings ----------------------------------------------------


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_contributions_page_is_cut_to_the_byte_budget_and_pages_to_the_end():
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=export([big_event(300)]))
    first = await call("get_event_contributions", {"event_id": 1, "limit": 200})
    assert size(first) <= server.MAX_RESULT_BYTES
    assert 0 < len(first.structured_content["items"]) < 200
    assert "result size limit" in first.structured_content["note"]

    items = await page_through("get_event_contributions", {"event_id": 1, "limit": 200})
    assert [c["id"] for c in items] == list(range(300))


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_sessions_are_paged_and_a_huge_block_is_cut():
    # Like ICHEP 2024's poster sessions: one block alone is far over the budget.
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=export([big_event(0, n_sessions=30, per_session=150)])
    )
    result = await call("get_event_sessions", {"event_id": 1})
    assert size(result) <= server.MAX_RESULT_BYTES
    [first] = result.structured_content["items"][:1]
    assert first["contribution_count"] == 150
    assert first["contributions_truncated"] is True
    assert len(first["contributions"]) < 150
    assert "get_event_contributions" in result.structured_content["note"]

    sessions = await page_through("get_event_sessions", {"event_id": 1})
    assert [s["id"] for s in sessions] == list(range(30))


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_sessions_limit_counts_blocks():
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=export([big_event(0, n_sessions=5, per_session=1)])
    )
    result = await call("get_event_sessions", {"event_id": 1, "limit": 2, "offset": 2})
    page = result.structured_content
    assert [s["id"] for s in page["items"]] == [2, 3]
    assert (page["total"], page["next_offset"]) == (5, 4)


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_event_details_caps_its_contributions():
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=export([big_event(1265)])
    )
    result = await call("get_event_details", {"event_id": 1})
    event = result.structured_content
    assert size(result) <= server.MAX_RESULT_BYTES
    assert event["contribution_count"] == 1265
    assert event["contributions_truncated"] is True
    assert len(event["contributions"]) <= 20
    assert "get_event_contributions" in event["next_step"]

    none = await call("get_event_details", {"event_id": 1, "contribution_limit": 0})
    assert "contributions" not in none.structured_content or (
        none.structured_content["contributions"] == []
    )


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_event_details_lists_every_contribution_of_a_small_event():
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=export([big_event(3)]))
    event = (await call("get_event_details", {"event_id": 1})).structured_content
    assert len(event["contributions"]) == 3
    assert "contributions_truncated" not in event
    assert "next_step" not in event


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_a_single_record_over_the_budget_is_an_error_with_a_way_past_it():
    huge = {"id": "1", "contributions": [{"id": "1", "description": "y" * 200_000}]}
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=export([huge]))
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="offset=1"):
            await c.call_tool("get_event_contributions", {"event_id": 1})


# --- get_category_contributions counts contributions, not events --------------


def category_events(request: httpx.Request) -> httpx.Response:
    # 120 events with 3 contributions each, served in the requested batch.
    offset = int(request.url.params.get("offset", 0))
    limit = int(request.url.params["limit"])
    events: list[dict[str, Any]] = [
        {
            "id": str(e),
            "title": f"Meeting {e}",
            "contributions": [{"id": str(e * 10 + i), "title": "T"} for i in range(3)],
        }
        for e in range(offset, min(offset + limit, 120))
    ]
    return export(events)


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_contributions_limit_counts_contributions():
    route = respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=category_events)

    result = await call("get_category_contributions", {"category_id": 5, "limit": 10})

    page = result.structured_content
    assert len(page["items"]) == 10
    assert (page["truncated"], page["next_offset"]) == (True, 10)
    # Only as many events as needed were read: one batch.
    assert route.call_count == 1

    nxt = await call(
        "get_category_contributions", {"category_id": 5, "limit": 10, "offset": 10}
    )
    assert nxt.structured_content["items"][0]["event_id"] == 3


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_contributions_page_through_every_event():
    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=category_events)
    items = await page_through(
        "get_category_contributions", {"category_id": 5, "limit": 200}
    )
    assert len(items) == 360
    assert len({(c["event_id"], c["id"]) for c in items}) == 360


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_contributions_cap_the_events_read_per_call():
    def endless(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        # Events without contributions: nothing to collect, so only the cap stops it.
        return export(
            [{"id": str(e), "contributions": []} for e in range(offset, offset + limit)]
        )

    route = respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=endless)
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_category_contributions", {"category_id": 5}, raise_on_error=False
        )
    # The batches, then one single-event probe for whether any events follow.
    assert route.call_count == server._MAX_CATEGORY_EVENT_BATCHES + 1
    assert result.is_error or "date range" in result.structured_content["note"]


# --- events -------------------------------------------------------------------


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_search_category_events_pages_with_offset():
    route = respx.get(f"{BASE}/export/categ/5.json").mock(
        return_value=export([{"id": str(i)} for i in range(11)])
    )
    result = await call(
        "search_category_events", {"category_id": 5, "limit": 10, "offset": 20}
    )
    page = result.structured_content
    assert len(page["items"]) == 10
    assert (page["truncated"], page["next_offset"]) == (True, 30)
    params = route.calls.last.request.url.params
    # One more than the limit, to tell a full last page from a truncated one.
    assert (params["limit"], params["offset"]) == ("11", "20")


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_events_by_title_pages_with_offset():
    search = respx.get(f"{BASE}/export/event/search/ICHEP.json").mock(
        return_value=export([{"id": i} for i in range(3, 0, -1)])
    )
    respx.get(f"{BASE}/export/event/3-2-1.json").mock(
        return_value=export([{"id": str(i), "title": "ICHEP"} for i in (1, 2, 3)])
    )
    result = await call(
        "find_events_by_title", {"title": "ICHEP", "limit": 2, "offset": 4}
    )
    page = result.structured_content
    assert [e["id"] for e in page["items"]] == [3, 2]
    assert (page["truncated"], page["next_offset"]) == (True, 6)
    params = search.calls.last.request.url.params
    assert (params["limit"], params["offset"]) == ("3", "4")


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_search_events_by_keyword_reports_total_and_pages_with_offset():
    def search_page(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        hits = [{"event_id": (page - 1) * 10 + i + 1} for i in range(10)]
        return httpx.Response(200, json={"pages": 9, "total": 83, "results": hits})

    search = respx.get(f"{BASE}/search/api/search").mock(side_effect=search_page)
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        side_effect=lambda request: export(
            [
                {"id": i, "title": "E"}
                for i in request.url.path.split("/")[-1]
                .removesuffix(".json")
                .split("-")
            ]
        )
    )
    result = await call(
        "search_events_by_keyword", {"keyword": "x", "limit": 5, "offset": 25}
    )
    page = result.structured_content
    assert [e["id"] for e in page["items"]] == [26, 27, 28, 29, 30]
    assert (page["total"], page["truncated"], page["next_offset"]) == (83, True, 30)
    # Page 3 holds hits 21-30; no earlier page is fetched.
    assert [c.request.url.params["page"] for c in search.calls] == ["3"]


# --- rooms ----------------------------------------------------------------------


def reservation(i: int, room: int) -> dict[str, Any]:
    return {"id": i, "room": {"id": room, "fullName": f"Room {room:03d}"}}


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_room_reservations_page_upstream():
    route = respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([reservation(i, i) for i in range(6)])
    )
    result = await call(
        "get_room_reservations",
        {
            "location": "CERN",
            "from_dt": "2026-01-02T08:00",
            "to_dt": "2026-01-02T18:00",
            "limit": 5,
            "offset": 10,
        },
    )
    page = result.structured_content
    assert len(page["items"]) == 5
    assert (page["truncated"], page["next_offset"]) == (True, 15)
    params = route.calls.last.request.url.params
    assert (params["limit"], params["offset"]) == ("6", "10")


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_room_history_scans_are_capped_upstream():
    route = respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([reservation(i, i % 300) for i in range(900)])
    )
    result = await call("search_rooms", {"location": "CERN", "limit": 50})
    page = result.structured_content
    assert len(page["items"]) == 50
    assert (page["total"], page["next_offset"]) == (300, 50)
    assert route.calls.last.request.url.params["limit"] == str(
        server._MAX_RESERVATIONS_SCANNED
    )


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_available_rooms_refuses_when_the_window_is_not_fully_read(
    monkeypatch,
):
    monkeypatch.setattr(server, "_MAX_RESERVATIONS_SCANNED", 3)
    respx.get(f"{BASE}/export/reservation/CERN.json").mock(
        return_value=export([reservation(i, i) for i in range(3)])
    )
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="shorter time window"):
            await c.call_tool(
                "find_available_rooms",
                {
                    "location": "CERN",
                    "date": "2026-01-02",
                    "from_time": "09:00",
                    "to_time": "10:00",
                },
            )


# --- review fixes: no pager loops, no repeats, no backend mixing ---------------


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_events_by_title_errors_with_a_way_past_an_oversized_event():
    respx.get(f"{BASE}/export/event/search/big.json").mock(
        return_value=export([{"id": 1}, {"id": 2}])
    )
    respx.get(f"{BASE}/export/event/1-2.json").mock(
        return_value=export(
            [
                {"id": "1", "title": "t", "description": "x" * 60_000},
                {"id": "2", "title": "u"},
            ]
        )
    )
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="offset=1"):
            await c.call_tool("find_events_by_title", {"title": "big", "limit": 5})


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_events_by_title_continues_after_an_event_the_export_dropped():
    # Title hits 10, 9, 8; event 9 is not exported (deleted or protected).
    respx.get(f"{BASE}/export/event/search/t.json").mock(
        return_value=export([{"id": 10}, {"id": 9}, {"id": 8}])
    )
    respx.get(f"{BASE}/export/event/10-9-8.json").mock(
        return_value=export([{"id": "10", "title": "a"}, {"id": "8", "title": "c"}])
    )
    result = await call("find_events_by_title", {"title": "t", "limit": 2})
    page = result.structured_content
    assert [e["id"] for e in page["items"]] == [10, 8]
    # Event 8 is title hit 2, so the next page starts after it.
    assert (page["truncated"], page["next_offset"]) == (True, 3)
    assert "offset=3" in page["note"]


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_find_events_by_title_dated_window_says_how_to_continue():
    hits = [{"id": i} for i in range(server._DATE_FILTER_WINDOW, 0, -1)]
    respx.get(f"{BASE}/export/event/search/t.json").mock(return_value=export(hits))
    # The date filter keeps only the first two hits.
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        return_value=export(
            [{"id": str(server._DATE_FILTER_WINDOW - i), "title": "a"} for i in (0, 1)]
        )
    )
    result = await call(
        "find_events_by_title", {"title": "t", "from_date": "2024-01-01", "limit": 5}
    )
    page = result.structured_content
    assert len(page["items"]) == 2
    # Every hit in the window was checked, so the next page starts after it.
    assert page["next_offset"] == server._DATE_FILTER_WINDOW
    assert "most recent" in page["note"]
    assert f"offset={server._DATE_FILTER_WINDOW}" in page["note"]


def search_api(total: int, hits_by_page: dict[int, list[Any]]):
    def respond(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        hits = [{"event_id": h} for h in hits_by_page.get(page, [])]
        pages = max(hits_by_page, default=0)
        return httpx.Response(
            200, json={"pages": pages, "total": total, "results": hits}
        )

    return respond


def export_requested_events(drop: set[str] = frozenset()):  # type: ignore[assignment]
    def respond(request: httpx.Request) -> httpx.Response:
        ids = request.url.path.split("/")[-1].removesuffix(".json").split("-")
        return export([{"id": i, "title": "E"} for i in ids if i not in drop])

    return respond


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_keyword_search_past_the_last_hit_does_not_fall_back_to_titles():
    respx.get(f"{BASE}/search/api/search").mock(
        side_effect=search_api(3, {1: [1, 2, 3]})
    )
    legacy = respx.get(f"{BASE}/export/event/search/kw.json").mock(
        return_value=export([{"id": "99", "title": "unrelated title match"}])
    )
    result = await call("search_events_by_keyword", {"keyword": "kw", "offset": 30})
    page = result.structured_content
    assert (page["items"], page["total"], page["truncated"]) == ([], 3, False)
    assert not legacy.called


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_keyword_search_with_no_hits_does_not_fall_back_to_titles():
    respx.get(f"{BASE}/search/api/search").mock(side_effect=search_api(0, {}))
    legacy = respx.get(f"{BASE}/export/event/search/kw.json").mock(
        return_value=export([{"id": "99", "title": "unrelated title match"}])
    )
    result = await call("search_events_by_keyword", {"keyword": "kw"})
    assert result.structured_content["items"] == []
    assert not legacy.called


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_keyword_search_continues_after_hits_the_export_dropped():
    # Hits 1-10 on page 1; event 2 is not exported and hit 3 has no event.
    respx.get(f"{BASE}/search/api/search").mock(
        side_effect=search_api(10, {1: [1, 2, None, 4, 5, 6, 7, 8, 9, 10]})
    )
    respx.get(url__regex=rf"{BASE}/export/event/[0-9-]+\.json").mock(
        side_effect=export_requested_events(drop={"2"})
    )
    seen: list[int] = []
    offset: int | None = 0
    while offset is not None:
        result = await call(
            "search_events_by_keyword", {"keyword": "kw", "limit": 3, "offset": offset}
        )
        page = result.structured_content
        seen += [e["id"] for e in page["items"]]
        assert page.get("next_offset") != offset
        offset = page.get("next_offset")
    assert seen == [1, 4, 5, 6, 7, 8, 9, 10]


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_of_exactly_the_events_read_is_not_reported_incomplete():
    n_events = server._CATEGORY_EVENT_BATCH * server._MAX_CATEGORY_EVENT_BATCHES

    def events(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        return export(
            [
                # One contribution in the first event, so the scan has something to show.
                {"id": str(e), "contributions": [{"id": "1"}] if e == 0 else []}
                for e in range(offset, min(offset + limit, n_events))
            ]
        )

    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=events)
    result = await call("get_category_contributions", {"category_id": 5})
    page = result.structured_content
    assert page["truncated"] is False
    assert "date range" not in (page.get("note") or "")


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_scan_skips_an_event_repeated_across_batches():
    def events(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        # Equal start times can reorder events between requests: event 49 comes
        # back again at the head of the second batch.
        ids = list(range(offset, offset + limit))
        if offset == limit:
            ids = [limit - 1, *ids[:-1]]
        return export(
            [
                {"id": str(e), "contributions": [{"id": "1"}]}
                for e in ids
                if e < limit + 10
            ]
        )

    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=events)
    items = await page_through(
        "get_category_contributions", {"category_id": 5, "limit": 200}
    )
    ids = [c["event_id"] for c in items]
    assert len(ids) == len(set(ids))


# Start times of a category's 12 events. Batches of 4 cut the run of events 3-6
# and the run of events 7-9, which start together.
TIED_STARTS = [
    "09:00",
    "10:00",
    "11:00",
    *["12:00"] * 4,
    *["13:00"] * 3,
    "14:00",
    "15:00",
]


def tied_category(request: httpx.Request) -> httpx.Response:
    """Indico's category export: ordered by start time alone, so each request
    may return events that start together in another order."""
    offset = int(request.url.params.get("offset", 0))
    limit = int(request.url.params["limit"])
    events: list[dict[str, Any]] = [
        {
            "id": str(e),
            "startDate": {"date": "2024-07-17", "time": t, "tz": "UTC"},
            "contributions": [{"id": "1", "title": f"Talk in {e}"}],
        }
        for e, t in enumerate(TIED_STARTS)
    ]
    # Seeded per request, so the tie order differs between requests yet the
    # test is deterministic.
    rng = random.Random(offset)
    ordered: list[dict[str, Any]] = []
    for _, run in itertools.groupby(events, key=lambda e: e["startDate"]["time"]):
        run_events = list(run)
        rng.shuffle(run_events)
        ordered += run_events
    return export(ordered[offset : offset + limit])


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_events_tied_across_a_batch_boundary_come_once(monkeypatch):
    monkeypatch.setattr(server, "_CATEGORY_EVENT_BATCH", 4)
    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=tied_category)

    result = await call("get_category_contributions", {"category_id": 5, "limit": 200})

    ids = [c["event_id"] for c in result.structured_content["items"]]
    # Every event exactly once, ties in event ID order.
    assert ids == list(range(len(TIED_STARTS)))


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_contribution_pages_keep_one_order_across_calls(monkeypatch):
    monkeypatch.setattr(server, "_CATEGORY_EVENT_BATCH", 4)
    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=tied_category)

    items = await page_through(
        "get_category_contributions", {"category_id": 5, "limit": 2}
    )

    assert [c["event_id"] for c in items] == list(range(len(TIED_STARTS)))


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_category_batch_of_one_start_time_still_advances(monkeypatch):
    # A run of tied events fills a whole batch, so it cannot be held back for
    # the next one; the scan takes it and moves on.
    monkeypatch.setattr(server, "_CATEGORY_EVENT_BATCH", 2)
    respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=tied_category)

    result = await call("get_category_contributions", {"category_id": 5, "limit": 200})

    ids = [c["event_id"] for c in result.structured_content["items"]]
    assert len(ids) == len(set(ids))
    assert result.structured_content["truncated"] is False


@respx.mock
@pytest.mark.usefixtures("mcp_env")
async def test_an_oversized_session_block_header_says_to_drop_notes():
    event = {
        "id": "1",
        "sessions": [{"id": 1, "title": "S", "note": {"html": "n" * 200_000}}],
    }
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=export([event]))
    async with Client(server.app) as c:
        with pytest.raises(ToolError, match="include_notes=false"):
            await c.call_tool(
                "get_event_sessions", {"event_id": 1, "include_notes": True}
            )


@pytest.mark.parametrize(
    "name",
    ["find_events_by_title", "search_events_by_keyword", "search_category_events"],
)
@pytest.mark.usefixtures("mcp_env")
async def test_event_search_limits_describe_the_byte_cut(name):
    async with Client(server.app) as c:
        [tool] = [t for t in await c.list_tools() if t.name == name]
    assert "result limit" in tool.input_schema["properties"]["limit"]["description"]
