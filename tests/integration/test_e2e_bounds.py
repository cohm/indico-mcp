"""
Result size ceilings and paging against a real Indico instance (AF guide B1).

Marked slow, so they only run with --runslow (`pixi run test-slow`). ICHEP 2024
(event 1291157, 205 session blocks, 1265 contributions, a 3.9 MB export) and
the Conferences category are public on indico.cern.ch, and are the worst cases
the tools meet there.
"""

import json
import os
from typing import Any

import pytest
from fastmcp import Client

from indico_mcp import server

E2E_URL = os.environ.get("INDICO_E2E_URL", "https://indico.cern.ch")
E2E_TOKEN = os.environ.get("INDICO_E2E_TOKEN")

pytestmark = pytest.mark.slow

ICHEP_2024_ID = 1291157
CONFERENCES_CATEGORY_ID = 6725


@pytest.fixture
async def mcp(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", E2E_URL)
    if E2E_TOKEN:
        monkeypatch.setenv("INDICO_TOKEN", E2E_TOKEN)
    async with Client(server.app) as client:
        yield client


def _sizes(result: Any) -> tuple[int, int]:
    structured = len(json.dumps(result.structured_content).encode())
    text = sum(len(b.text.encode()) for b in result.content if b.type == "text")
    return structured, text


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_event_sessions", {"event_id": ICHEP_2024_ID, "limit": 200}),
        ("get_event_details", {"event_id": ICHEP_2024_ID, "contribution_limit": 200}),
        (
            "get_event_contributions",
            {"event_id": ICHEP_2024_ID, "limit": 200, "include_attachments": True},
        ),
        ("list_event_attachments", {"event_id": ICHEP_2024_ID, "limit": 200}),
        (
            "get_category_contributions",
            {"category_id": CONFERENCES_CATEGORY_ID, "limit": 200},
        ),
        (
            "search_category_events",
            {"category_id": CONFERENCES_CATEGORY_ID, "limit": 200},
        ),
        ("find_events_by_title", {"title": "meeting", "limit": 100}),
        ("search_events_by_keyword", {"keyword": "ICHEP", "limit": 100}),
        ("search_categories", {"query": "ATLAS"}),
        ("browse_category", {"category_id": CONFERENCES_CATEGORY_ID}),
    ],
)
async def test_worst_case_call_stays_under_the_result_budget(mcp, tool, args):
    result = await mcp.call_tool(tool, args)
    structured, text = _sizes(result)
    assert structured <= server.MAX_RESULT_BYTES
    assert text <= server.MAX_RESULT_BYTES


async def _follow(
    mcp: Any, tool: str, args: dict[str, Any], pages: int
) -> tuple[list[Any], Any]:
    """Follow next_offset for up to `pages` pages; return the items and last page."""
    items: list[Any] = []
    offset = args.get("offset", 0)
    page: Any = None
    for _ in range(pages):
        result = await mcp.call_tool(tool, {**args, "offset": offset})
        assert _sizes(result)[0] <= server.MAX_RESULT_BYTES
        page = result.structured_content
        items += page["items"]
        if page.get("next_offset") is None:
            break
        assert page["next_offset"] == offset + len(page["items"])
        offset = page["next_offset"]
    return items, page


@pytest.mark.parametrize(
    ("tool", "args", "key"),
    [
        (
            "get_event_sessions",
            {"event_id": ICHEP_2024_ID, "include_notes": False},
            "id",
        ),
        (
            "get_event_contributions",
            {"event_id": ICHEP_2024_ID, "limit": 200, "include_notes": False},
            "id",
        ),
    ],
)
async def test_paging_reaches_the_end_of_ichep_2024(mcp, tool, args, key):
    head, first_pages = await _follow(mcp, tool, args, pages=3)
    total = first_pages["total"]
    assert first_pages["truncated"] is True
    assert len({item[key] for item in head}) == len(head)

    # Jump near the end (sparing Indico a full walk of a 3.9 MB export per page)
    # and follow next_offset to the last page.
    tail, last = await _follow(mcp, tool, {**args, "offset": total - 5}, pages=5)
    assert last["truncated"] is False
    assert "next_offset" not in last
    assert len(tail) == 5
