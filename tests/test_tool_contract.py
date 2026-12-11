"""Every tool's wire contract, read off tools/list (AF guide A1, A2, O1, S1, S2, N2)."""

import re
from typing import Any

import pytest
from fastmcp import Client

from indico_mcp import server

DOCUMENTED_TOOLS = sorted(re.findall(r"^  (\w+)\s+—", server.__doc__, re.MULTILINE))

# Tools that change state: in Indico (book_room) or on the local disk.
WRITE_TOOLS = {"book_room", "download_attachment", "discover_rooms"}

# Tools that return a list of records, all in the shared ListResult envelope.
LISTING_TOOLS = {
    "search_categories",
    "find_events_by_title",
    "browse_category",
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
ENVELOPE_FIELDS = {"items", "total", "offset", "truncated", "next_offset", "note"}

PAGING_ARGUMENTS = {"limit", "offset"}


async def _listed_tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every tool, from tools/list in the default mode and under --read-only.

    get_attachment_content is listed only when the local-file tools are
    hidden, so one listing does not show every tool.
    """
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    tools: dict[str, Any] = {}
    for read_only in (False, True):
        server.set_read_only(read_only)
        async with Client(server.app) as client:
            tools.update({t.name: t for t in await client.list_tools()})
    server.set_read_only(False)
    return tools


@pytest.fixture
async def listed_tools(monkeypatch):
    return await _listed_tools(monkeypatch)


async def test_every_documented_tool_is_listed(listed_tools):
    assert sorted(listed_tools) == DOCUMENTED_TOOLS


def test_listing_and_write_tool_sets_name_real_tools():
    assert set(DOCUMENTED_TOOLS) >= LISTING_TOOLS | WRITE_TOOLS


@pytest.mark.parametrize("name", DOCUMENTED_TOOLS)
async def test_tool_declares_annotations(listed_tools, name):
    annotations = listed_tools[name].annotations
    assert annotations is not None
    assert annotations.title
    assert annotations.read_only_hint is (name not in WRITE_TOOLS)
    # Every tool but list_instances, which reads only the server's own
    # configuration, reaches Indico, a system outside the server.
    assert annotations.open_world_hint is (name != "list_instances")
    if name in WRITE_TOOLS:
        assert annotations.destructive_hint is not None
        assert annotations.idempotent_hint is not None
    else:
        # Meaningful only on a write tool (A1).
        assert annotations.destructive_hint is None
        assert annotations.idempotent_hint is None


@pytest.mark.parametrize("name", DOCUMENTED_TOOLS)
async def test_tool_declares_an_object_output_schema(listed_tools, name):
    schema = listed_tools[name].output_schema
    assert schema is not None
    assert schema["type"] == "object"
    # No synthetic {"result": ...} wrapper around a bare list or scalar (O1).
    assert "x-fastmcp-wrap-result" not in schema
    assert schema.get("properties")


@pytest.mark.parametrize("name", sorted(LISTING_TOOLS))
async def test_listing_tool_returns_the_shared_envelope(listed_tools, name):
    schema = listed_tools[name].output_schema
    assert set(schema["properties"]) == ENVELOPE_FIELDS
    assert set(schema["required"]) >= {"items", "truncated"}


@pytest.mark.parametrize("name", DOCUMENTED_TOOLS)
async def test_tool_describes_every_argument(listed_tools, name):
    schema = listed_tools[name].input_schema
    assert schema["type"] == "object"
    for prop, spec in schema.get("properties", {}).items():
        assert spec.get("description"), f"{name}.{prop} has no description"


@pytest.mark.parametrize("name", DOCUMENTED_TOOLS)
async def test_tool_description_starts_with_a_one_line_summary(listed_tools, name):
    first_line = (listed_tools[name].description or "").strip().splitlines()[0]
    assert first_line
    assert len(first_line) <= 120


@pytest.mark.parametrize("name", DOCUMENTED_TOOLS)
async def test_paging_arguments_are_bounded_in_the_schema(listed_tools, name):
    props = listed_tools[name].input_schema.get("properties", {})
    for arg in PAGING_ARGUMENTS & set(props):
        assert props[arg]["type"] == "integer"
        assert "minimum" in props[arg], f"{name}.{arg} has no minimum"
        assert "default" in props[arg], f"{name}.{arg} has no default"
    if "limit" in props:
        assert "maximum" in props["limit"], f"{name}.limit has no maximum"


@pytest.mark.parametrize(
    ("name", "arg"),
    [
        ("find_events_by_title", "from_date"),
        ("find_events_by_title", "to_date"),
        ("get_category_contributions", "from_date"),
        ("get_category_contributions", "to_date"),
        ("search_category_events", "from_date"),
        ("search_category_events", "to_date"),
        ("find_available_rooms", "date"),
        ("find_available_rooms", "from_time"),
        ("find_available_rooms", "to_time"),
        ("get_room_reservations", "from_dt"),
        ("get_room_reservations", "to_dt"),
        ("book_room", "from_dt"),
        ("book_room", "to_dt"),
    ],
)
async def test_dates_and_times_are_typed_in_the_schema(listed_tools, name, arg):
    spec = listed_tools[name].input_schema["properties"][arg]
    formats = {spec.get("format")} | {s.get("format") for s in spec.get("anyOf", [])}
    assert formats & {"date", "time", "date-time"}, f"{name}.{arg}: {spec}"
