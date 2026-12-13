"""Tool failures carry a stable category and a next step (AF guide E1, E2, E3)."""

import re
from typing import Any

import pytest
from fastmcp import Client

from indico_mcp import server
from indico_mcp.client import IndicoError

BASE = "https://indico.example"

# A category in brackets, then the message.
CATEGORISED = re.compile(r"^\[[a-z_]+\] \S")


class RaisingClient:
    """Stands in for IndicoClient; every request fails with one IndicoError."""

    request_timeout = 60

    def __init__(self, error: IndicoError) -> None:
        self.error = error

    async def export(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error

    async def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error

    async def api(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error

    async def post_form(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error

    async def download(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error


class EmptyClient:
    """Stands in for IndicoClient; Indico answers every request with no results."""

    request_timeout = 60

    async def export(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"count": 0, "results": []}

    async def get(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"categories": [], "results": [], "pages": 0, "total_count": 0}


@pytest.fixture
def stdio_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    monkeypatch.setenv("INDICO_TOKEN", "indp_test")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))


def _use(monkeypatch, fake: Any) -> None:
    monkeypatch.setattr(server, "_client", lambda _instance: fake)


# Minimal arguments for every tool that calls Indico.
INDICO_CALLS: dict[str, dict[str, Any]] = {
    "search_categories": {"query": "x"},
    "find_events_by_title": {"title": "x"},
    "browse_category": {"category_id": 1},
    "search_category_events": {"category_id": 1},
    "get_category_contributions": {"category_id": 1},
    "get_event_details": {"event_id": 1},
    "get_event_zoom_info": {"event_id": 1},
    "get_event_contributions": {"event_id": 1},
    "get_event_sessions": {"event_id": 1},
    "search_events_by_keyword": {"keyword": "x"},
    "list_category_info": {"category_id": 1},
    "list_event_attachments": {"event_id": 1},
    "download_attachment": {"download_url": f"{BASE}/f"},
    "search_rooms": {"location": "Site"},
    "discover_rooms": {"locations": ["Site"]},
    "find_available_rooms": {
        "location": "Site",
        "date": "2027-01-04",
        "from_time": "10:00",
        "to_time": "11:00",
    },
    "get_room_reservations": {
        "location": "Site",
        "from_dt": "2027-01-04T10:00",
        "to_dt": "2027-01-04T11:00",
    },
    "book_room": {
        "room_id": 1,
        "from_dt": "2027-01-04T10:00",
        "to_dt": "2027-01-04T11:00",
        "reason": "test",
    },
}


def test_every_indico_calling_tool_is_covered():
    documented = set(re.findall(r"^  (\w+)\s+—", server.__doc__, re.MULTILINE))
    no_indico_call = {
        "list_instances",
        "list_room_locations",
        "get_attachment_content",  # hidden in stdio read-write mode
        "whoami",  # a diagnostic: reports failures in its result
    }
    assert set(INDICO_CALLS) == documented - no_indico_call


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize("tool", sorted(INDICO_CALLS))
@pytest.mark.parametrize(
    "category", ["not_found", "token_rejected", "upstream_unavailable"]
)
async def test_every_tool_reports_indicos_error_with_its_category(
    monkeypatch, tool, category
):
    _use(monkeypatch, RaisingClient(IndicoError("Indico said no.", category=category)))
    async with Client(server.app) as c:
        result = await c.call_tool(tool, INDICO_CALLS[tool], raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert CATEGORISED.match(text), text
    # Rooms tools fold Indico's refusal into their own advice, keeping the category.
    assert text.startswith(f"[{category}] ")
    assert "Traceback" not in text
    assert "Error calling tool" not in text
    assert ".." not in text  # a message quoted inside another keeps one stop


@pytest.mark.usefixtures("stdio_env")
async def test_a_not_found_from_indico_names_a_lookup_tool(monkeypatch):
    _use(
        monkeypatch,
        RaisingClient(
            IndicoError("Indico has no thing (HTTP 404).", 404, category="not_found")
        ),
    )
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_event_details", {"event_id": 1}, raise_on_error=False
        )
    assert "find_events_by_title" in result.content[0].text


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize(
    "tool",
    [
        "get_event_details",
        "get_event_zoom_info",
        "get_event_contributions",
        "get_event_sessions",
        "list_event_attachments",
    ],
)
async def test_a_missing_event_is_not_found_with_a_next_step(monkeypatch, tool):
    _use(monkeypatch, EmptyClient())
    async with Client(server.app) as c:
        result = await c.call_tool(tool, {"event_id": 1}, raise_on_error=False)
    text = result.content[0].text
    assert text.startswith("[not_found] Event 1 not found")
    assert "find_events_by_title" in text


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize(
    ("tool", "args", "category"),
    [
        (
            "find_available_rooms",
            {
                "location": "S",
                "date": "2027-01-04",
                "from_time": "11:00",
                "to_time": "10:00",
            },
            "invalid_argument",
        ),
        (
            "book_room",
            {
                "room_id": 1,
                "from_dt": "2027-01-04T11:00",
                "to_dt": "2027-01-04T10:00",
                "reason": "r",
                "dry_run": True,
            },
            "invalid_argument",
        ),
        ("search_rooms", {"name_filter": "x"}, "invalid_argument"),
        ("discover_rooms", {}, "invalid_argument"),
    ],
)
async def test_argument_problems_are_categorised(monkeypatch, tool, args, category):
    _use(monkeypatch, EmptyClient())
    async with Client(server.app) as c:
        result = await c.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    assert result.content[0].text.startswith(f"[{category}] ")


@pytest.mark.usefixtures("stdio_env")
async def test_a_record_over_the_result_limit_is_too_large(monkeypatch):
    big = {
        "id": "1",
        "contributions": [{"id": 1, "title": "x" * server.MAX_RESULT_BYTES}],
    }

    class Big(EmptyClient):
        async def export(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"count": 1, "results": [big]}

    _use(monkeypatch, Big())
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_event_contributions", {"event_id": 1}, raise_on_error=False
        )
    assert result.content[0].text.startswith("[too_large] ")


# --- empty results name a next step (E2) -------------------------------------

EMPTY_LISTINGS = {
    "search_categories": {"query": "x"},
    "find_events_by_title": {"title": "x"},
    "search_category_events": {"category_id": 1},
    "get_category_contributions": {"category_id": 1},
    "search_events_by_keyword": {"keyword": "x"},
    "get_room_reservations": INDICO_CALLS["get_room_reservations"],
}


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize("tool", sorted(EMPTY_LISTINGS))
async def test_an_empty_listing_says_what_to_try_next(monkeypatch, tool):
    _use(monkeypatch, EmptyClient())
    async with Client(server.app) as c:
        result = await c.call_tool(tool, EMPTY_LISTINGS[tool])
    assert result.structured_content["items"] == []
    note = result.structured_content["note"]
    assert note.startswith("No ")
    # A next step names an argument to change or another tool to use.
    assert re.search(r"\b[a-z]+_[a-z_]+\b", note), note


async def test_a_page_past_the_end_says_where_the_listing_ends():
    fields = server._page([], 9, what="contributions", total=5)
    assert fields["note"] == (
        "No contributions at offset 9; there are 5. Pass a smaller offset."
    )


# --- an unknown instance is the caller's mistake ------------------------------

# Every tool that takes `instance`, with the rest of its minimal arguments.
INSTANCE_CALLS: dict[str, dict[str, Any]] = {
    **INDICO_CALLS,
    "whoami": {},
    "list_room_locations": {},
}


async def test_every_tool_taking_instance_is_covered(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    server.set_read_only(False)
    async with Client(server.app) as c:
        tools = await c.list_tools()
    takes_instance = {
        t.name for t in tools if "instance" in t.input_schema["properties"]
    }
    # get_attachment_content is hidden here; it is checked under --read-only below.
    assert set(INSTANCE_CALLS) == takes_instance


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize("tool", sorted(INSTANCE_CALLS))
async def test_an_unknown_instance_is_an_invalid_argument(tool):
    async with Client(server.app) as c:
        result = await c.call_tool(
            tool, {**INSTANCE_CALLS[tool], "instance": "nope"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text
    assert text.startswith("[invalid_argument] Unknown instance 'nope'"), text


@pytest.mark.usefixtures("stdio_env")
async def test_an_unknown_instance_is_an_invalid_argument_for_inline_files():
    server.set_read_only(True)
    async with Client(server.app) as c:
        result = await c.call_tool(
            "get_attachment_content",
            {"download_url": f"{BASE}/f", "instance": "nope"},
            raise_on_error=False,
        )
    assert result.content[0].text.startswith("[invalid_argument] Unknown instance")


@pytest.mark.usefixtures("stdio_env")
@pytest.mark.parametrize("contribution_id", [None, 5])
async def test_an_event_without_attachments_names_a_next_step(
    monkeypatch, contribution_id
):
    class NoFiles(EmptyClient):
        async def export(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"count": 1, "results": [{"id": "1", "contributions": []}]}

    _use(monkeypatch, NoFiles())
    args: dict[str, Any] = {"event_id": 1}
    if contribution_id is not None:
        args["contribution_id"] = contribution_id
    async with Client(server.app) as c:
        result = await c.call_tool("list_event_attachments", args)
    note = result.structured_content["note"]
    assert note.startswith("No attachments found")
    assert ("contribution_id" if contribution_id else "get_event_details") in note
