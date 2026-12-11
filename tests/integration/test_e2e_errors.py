"""
Error categories and whoami against a real Indico instance (marked slow).

INDICO_E2E_URL selects the instance (default https://indico.cern.ch). These
tests run anonymously on purpose: they check what a caller without a token sees.
"""

import os

import pytest
from fastmcp import Client

from indico_mcp import server

E2E_URL = os.environ.get("INDICO_E2E_URL", "https://indico.cern.ch")

pytestmark = pytest.mark.slow

# Far past any event ID indico.cern.ch has issued.
BOGUS_EVENT_ID = 999_999_999


@pytest.fixture
async def anonymous(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", E2E_URL)
    async with Client(server.app) as client:
        yield client


class TestWhoamiOnIndicoWithoutAToken:
    async def test_reports_no_token_and_a_working_export_api(self, anonymous):
        result = await anonymous.call_tool("whoami", {})
        whoami = result.structured_content
        assert whoami["token_source"] == "none"
        assert whoami["export_api"] == "ok"
        assert whoami["base_url"] == E2E_URL
        assert "user_id" not in whoami
        assert "public" in whoami["next_step"]


class TestErrorCategoriesOnIndico:
    async def test_a_bogus_event_id_is_not_found(self, anonymous):
        result = await anonymous.call_tool(
            "get_event_details", {"event_id": BOGUS_EVENT_ID}, raise_on_error=False
        )
        assert result.is_error
        text = result.content[0].text
        assert text.startswith("[not_found] ")
        assert "find_events_by_title" in text

    async def test_an_empty_search_names_a_next_step(self, anonymous):
        result = await anonymous.call_tool(
            "find_events_by_title", {"title": "zzqx-no-such-event-title-zzqx"}
        )
        assert result.structured_content["items"] == []
        assert result.structured_content["note"].startswith("No ")
