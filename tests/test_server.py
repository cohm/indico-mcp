import re

import httpx
import pytest
import respx
from fastmcp import Client

from indico_mcp import server


class FakeClient:
    """Stands in for IndicoClient; returns a canned export response."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    async def export(self, resource, **params):
        self.calls.append((resource, params))
        return self.response


def use_fake(monkeypatch, response):
    fake = FakeClient(response)
    monkeypatch.setattr(server, "_client", lambda instance: fake)
    return fake


async def test_server_starts_and_registers_documented_tools(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    async with Client(server.app) as c:
        registered = {t.name for t in await c.list_tools()}
        instances = await c.call_tool("list_instances", {})
    documented = set(re.findall(r"^  (\w+)\s+—", server.__doc__, re.MULTILINE))
    # stdio is the default transport; HTTP-only tools stay hidden here.
    assert registered == documented - {"get_attachment_content"}
    assert instances.data == {"default": "default", "instances": ["default"]}


async def test_get_event_contributions_pagination(monkeypatch):
    contribs = [{"id": i, "title": f"Talk {i}"} for i in range(5)]
    use_fake(monkeypatch, {"results": [{"id": "1", "contributions": contribs}]})

    page = await server.get_event_contributions(1, limit=2, offset=2)
    assert [c["id"] for c in page["items"]] == [2, 3]
    assert page["pagination"] == {
        "total": 5, "returned": 2, "limit": 2, "offset": 2,
        "has_more": True, "next_offset": 4,
    }

    last = await server.get_event_contributions(1, limit=2, offset=4)
    assert last["pagination"]["has_more"] is False
    assert last["pagination"]["next_offset"] is None


async def test_get_event_details_not_found(monkeypatch):
    use_fake(monkeypatch, {"results": []})
    with pytest.raises(ValueError, match="not found"):
        await server.get_event_details(1)


async def test_get_category_contributions_annotates_event(monkeypatch):
    fake = use_fake(monkeypatch, {"count": 1, "results": [
        {"id": "7", "title": "Seminar", "startDate": "2026-01-02",
         "contributions": [{"id": 1, "title": "Talk"}]},
    ]})
    result = await server.get_category_contributions(5, limit=9999)
    assert result == [{"id": 1, "title": "Talk", "event_id": "7",
                       "event_title": "Seminar", "event_start": "2026-01-02"}]
    resource, params = fake.calls[0]
    assert resource == "categ/5"
    assert params["detail"] == "contributions"
    assert params["limit"] == 500


async def test_get_category_contributions_explains_missing_scope(monkeypatch):
    use_fake(monkeypatch, {"count": 3, "results": [{"id": "7", "contributions": []}]})
    with pytest.raises(ValueError, match="legacy_api"):
        await server.get_category_contributions(5)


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


async def test_read_only_list_room_locations_gives_a_next_step(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    server.set_read_only(True)
    async with Client(server.app) as c:
        result = await c.call_tool("list_room_locations", {})
    assert result.data["locations"] == []
    assert "discover_rooms" not in result.data["next_step"]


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
    route = respx.get(url).mock(return_value=httpx.Response(
        200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"}))
    server.set_read_only(True)
    async with Client(server.app) as c:
        result = await c.call_tool("get_attachment_content", {"download_url": url})
    assert result.structured_content["content_included"] is True
    assert route.calls.last.request.headers["Authorization"] == "Bearer indp_mine"
