"""
End-to-end tests against a real Indico instance, through the MCP server.

Marked slow, so they only run with --runslow (`pixi run test-slow`).
INDICO_E2E_URL selects the instance (default https://indico.cern.ch) and
INDICO_E2E_TOKEN, if set, is used. The expected data (ICHEP 2024, the Conferences
category) is public on indico.cern.ch, so no token is needed there.
"""

import os
import re

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from indico_mcp import server
from indico_mcp.client import IndicoClient
from indico_mcp.config import InstanceConfig

# Read at import time: the autouse clean_indico_env fixture removes INDICO_*
# variables before each test runs.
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


@pytest.fixture
async def indico():
    """A real client for the instance, for the paths a public request cannot reach."""
    client = IndicoClient(
        InstanceConfig(name="default", base_url=E2E_URL, token=E2E_TOKEN)
    )
    yield client
    await client.aclose()


async def test_event_zoom_info(mcp):
    # Keep meeting details out of pytest's --showlocals on assertion failures.
    async def lookup_structure() -> tuple[int, str, str, bool, bool]:
        result = await mcp.call_tool("get_event_zoom_info", {"event_id": 1752967})
        info = result.structured_content
        return (
            info["id"],
            info["calendar_export_status"],
            info["public_page_status"],
            any(isinstance(url, str) for url in info["zoom_links"]),
            any("scope" in room for room in info["public_videoconferences"]),
        )

    assert await lookup_structure() == (1752967, "matched", "recognized", True, True)


class TestFindEventsByTitleOnIndico:
    async def test_reveals_category_of_ichep_2024(self, mcp):
        result = await mcp.call_tool(
            "find_events_by_title", {"title": "ICHEP 2024", "limit": 5}
        )
        events = {e["id"]: e for e in result.structured_content["items"]}
        assert events[ICHEP_2024_ID]["category_id"] == CONFERENCES_CATEGORY_ID

    async def test_date_filter(self, mcp):
        result = await mcp.call_tool(
            "find_events_by_title",
            {
                "title": "ICHEP",
                "from_date": "2024-01-01",
                "to_date": "2024-12-31",
                "limit": 10,
            },
        )
        events = result.structured_content["items"]
        assert ICHEP_2024_ID in {e["id"] for e in events}
        assert all(e["start"].startswith("2024-") for e in events)

    async def test_full_date_window_is_announced(self, mcp):
        # "meeting" matches far more than 100 titles, so a 2010 range cannot be covered.
        result = await mcp.call_tool(
            "find_events_by_title",
            {
                "title": "meeting",
                "from_date": "2010-01-01",
                "to_date": "2010-12-31",
            },
        )
        assert result.structured_content["truncated"] is True
        assert "100 most recent" in result.structured_content["note"]


class TestSearchEventsByKeywordOnIndico:
    async def test_returns_events_with_categories(self, mcp):
        result = await mcp.call_tool(
            "search_events_by_keyword", {"keyword": "ICHEP 2024", "limit": 3}
        )
        events = result.structured_content["items"]
        assert 1 <= len(events) <= 3
        assert all("category_id" in e for e in events)

    async def test_title_search_fallback_matches_find_events_by_title(
        self, mcp, indico
    ):
        # The fallback runs when the search API refuses the token, which an
        # anonymous request never triggers, so the shared helper is called directly.
        fallback = await server._title_search(
            indico, "ICHEP 2024", limit=5, offset=0, empty_hint=""
        )
        result = await mcp.call_tool(
            "find_events_by_title", {"title": "ICHEP 2024", "limit": 5}
        )
        assert fallback.model_dump(mode="json", exclude_none=True) == (
            result.structured_content
        )
        events = {e.id: e for e in fallback.items}
        assert events[ICHEP_2024_ID].category_id == CONFERENCES_CATEGORY_ID


class TestListCategoryInfoOnIndico:
    async def test_conferences_category(self, mcp):
        result = await mcp.call_tool(
            "list_category_info", {"category_id": CONFERENCES_CATEGORY_ID}
        )
        info = result.structured_content
        assert info["id"] == CONFERENCES_CATEGORY_ID
        assert info["title"] == "Conferences"
        assert info["parent_id"] == 6741

    async def test_root_has_subcategories(self, mcp):
        result = await mcp.call_tool("list_category_info", {"category_id": 0})
        info = result.structured_content
        assert info["id"] == 0
        assert "parent_id" not in info
        assert info["subcategories"]

    async def test_missing_category_is_an_error(self, mcp):
        with pytest.raises(ToolError, match="Category 99999999 not found"):
            await mcp.call_tool("list_category_info", {"category_id": 99999999})

    async def test_category_export_limits_rows_before_access_checks(self, indico):
        # What the export fallback relies on: limit=0 reads no events, and the
        # limit applies before hidden events are dropped, so Conferences (with
        # thousands of events, some protected) can count fewer than the cap and
        # the read past the cap finds more.
        resource = f"categ/{CONFERENCES_CATEGORY_ID}"
        cap = server._CATEGORY_COUNT_CAP
        assert (await indico.export(resource, limit=0))["count"] == 0
        first = await indico.export(resource, limit=cap, order="id")
        past_cap = await indico.export(resource, limit=cap, offset=cap, order="id")
        assert 0 < first["count"] <= cap
        assert 0 < past_cap["count"] <= cap


ISO_WITH_OFFSET = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")


class TestTypedResultsOnIndico:
    async def test_ichep_contributions_page_is_typed_and_paged(self, mcp):
        result = await mcp.call_tool(
            "get_event_contributions",
            {"event_id": ICHEP_2024_ID, "limit": 5, "include_notes": False},
        )
        page = result.structured_content
        assert len(page["items"]) == 5
        assert page["total"] > 1000
        assert (page["truncated"], page["next_offset"]) == (True, 5)
        for contribution in page["items"]:
            assert isinstance(contribution["id"], int)
            assert ISO_WITH_OFFSET.match(contribution["start"])
            assert isinstance(contribution["duration_minutes"], int)

    async def test_attachments_of_one_contribution(self, mcp):
        # Contribution 1502 is the ICHEP 2024 conference summary.
        result = await mcp.call_tool(
            "list_event_attachments",
            {"event_id": ICHEP_2024_ID, "contribution_id": 1502},
        )
        items = result.structured_content["items"]
        assert items
        assert all(a["contribution_id"] == 1502 for a in items)
        assert all(a["size_bytes"] > 0 for a in items if a["type"] == "file")

    async def test_category_search_reports_its_total(self, mcp):
        result = await mcp.call_tool("search_categories", {"query": "ATLAS"})
        data = result.structured_content
        assert data["total"] > len(data["items"])
        assert data["truncated"] is True

    async def test_category_contributions_of_old_events(self, mcp):
        # The oldest Conferences events, imported from early Indico versions,
        # carry legacy contribution IDs such as "s5t3".
        result = await mcp.call_tool(
            "get_category_contributions",
            {"category_id": CONFERENCES_CATEGORY_ID, "limit": 20},
        )
        items = result.structured_content["items"]
        assert items
        assert all(isinstance(c["id"], int | str) for c in items)
