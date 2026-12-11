from typing import Any

import pytest
from pydantic import BaseModel

from indico_mcp import server
from indico_mcp.models import (
    normalize_contribution,
    normalize_event,
    normalize_note,
    normalize_session,
)

EVENT_NOTE = {
    "html": "<p>Event minutes &amp; decisions</p>",
    "url": "https://indico.example/event/1/note/",
    "modified_dt": "2026-11-01T12:00:00+00:00",
    "user": 7,
}
NORMALIZED_EVENT_NOTE = {
    "html": "<p>Event minutes &amp; decisions</p>",
    "url": "https://indico.example/event/1/note/",
    "modified": "2026-11-01T12:00:00+00:00",
}
CONTRIBUTION_NOTE = {"html": "<p>Contribution minutes</p>"}
BLOCK_NOTE = {"html": "<p>Block minutes</p>"}


@pytest.mark.parametrize(
    "normalizer", [normalize_event, normalize_contribution, normalize_session]
)
@pytest.mark.parametrize(
    "note", [None, {}, {"html": None, "url": None, "modified_dt": None}, {"user": 7}]
)
def test_absent_or_empty_notes_are_omitted(normalizer, note):
    assert "note" not in normalizer({"id": "1", "note": note}, include_note=True)
    assert "note" not in normalizer({"id": "1"}, include_note=True)


@pytest.fixture
def raw_event(monkeypatch):
    contribution = {
        "id": "2",
        "title": "Talk",
        "note": CONTRIBUTION_NOTE,
        "folders": [{"title": "Slides", "attachments": [{"id": 5, "type": "file"}]}],
    }
    event = {
        "id": "1",
        "title": "Meeting",
        "note": EVENT_NOTE,
        "contributions": [contribution],
        "sessions": [
            {
                "id": 3,
                "title": "Block",
                "note": BLOCK_NOTE,
                "contributions": [contribution],
            }
        ],
    }

    class Client:
        async def export(self, _resource, **_params):
            return {"results": [event]}

    monkeypatch.setattr(server, "_client", lambda _instance: Client())
    return event


def dump(result: BaseModel) -> Any:
    """A tool result as the JSON it is sent as (structuredContent)."""
    return result.model_dump(mode="json")


def assert_no_notes(value: object) -> None:
    if isinstance(value, dict):
        assert "note" not in value
        for child in value.values():
            assert_no_notes(child)
    elif isinstance(value, list):
        for child in value:
            assert_no_notes(child)


@pytest.mark.asyncio
@pytest.mark.usefixtures("raw_event")
async def test_minutes_reach_detailed_tools_by_default():
    details = dump(await server.get_event_details(1))
    assert details["note"] == NORMALIZED_EVENT_NOTE
    assert details["contributions"][0]["note"] == CONTRIBUTION_NOTE
    contributions = dump(await server.get_event_contributions(1))
    assert contributions["items"][0]["note"] == CONTRIBUTION_NOTE
    sessions = dump(await server.get_event_sessions(1))["items"]
    assert sessions[0]["note"] == BLOCK_NOTE
    assert sessions[0]["contributions"][0]["note"] == CONTRIBUTION_NOTE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool",
    [
        server.get_event_details,
        server.get_event_contributions,
        server.get_event_sessions,
    ],
)
async def test_detail_opt_out_suppresses_all_notes_but_keeps_attachments(
    raw_event, tool
):
    result = dump(await tool(1, include_notes=False, include_attachments=True))
    assert_no_notes(result)
    if tool is server.get_event_details:
        contribution = result["contributions"][0]
    elif tool is server.get_event_contributions:
        contribution = result["items"][0]
        assert result["total"] == 1
    else:
        contribution = result["items"][0]["contributions"][0]
    assert contribution["title"] == "Talk"
    assert contribution["attachments"][0]["id"] == 5
    assert raw_event["note"] == EVENT_NOTE
    assert raw_event["contributions"][0]["note"] == CONTRIBUTION_NOTE


@pytest.mark.asyncio
@pytest.mark.usefixtures("raw_event")
async def test_category_contributions_are_compact_unless_notes_requested():
    compact = dump(await server.get_category_contributions(1))["items"]
    assert_no_notes(compact)
    assert compact[0]["event_id"] == 1
    assert compact[0]["title"] == "Talk"
    detailed = dump(await server.get_category_contributions(1, include_notes=True))[
        "items"
    ]
    assert detailed[0]["note"] == CONTRIBUTION_NOTE
    assert detailed[0]["event_title"] == "Meeting"
    assert "attachments" not in detailed[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("raw_event")
async def test_compact_event_search_still_omits_notes():
    assert_no_notes(dump(await server.search_category_events(1)))


def test_normalizers_omit_notes_by_default_throughout_nested_results(raw_event):
    assert_no_notes(normalize_event(raw_event, include_contributions=True))
    assert_no_notes(normalize_contribution(raw_event["contributions"][0]))
    assert_no_notes(normalize_session(raw_event["sessions"][0]))


def test_event_note_opt_in_normalizes_export_fields():
    assert (
        normalize_event({"note": EVENT_NOTE}, include_note=True)["note"]
        == NORMALIZED_EVENT_NOTE
    )
    assert "note" not in normalize_event({"note": None}, include_note=True)


@pytest.mark.parametrize(
    "normalizer", [normalize_event, normalize_contribution, normalize_session]
)
def test_note_opt_in_normalizes_fields_without_mutating_export(normalizer):
    note = {**EVENT_NOTE, "extension": {"synthetic": True}}
    assert (
        normalizer({"note": note}, include_note=True)["note"] == NORMALIZED_EVENT_NOTE
    )
    assert note == {**EVENT_NOTE, "extension": {"synthetic": True}}


@pytest.mark.parametrize(
    "html",
    [
        "",
        " <div class='minutes'>A &amp; B<br>\n<table><tr><td>1</td></tr></table></div> ",
    ],
)
def test_note_html_is_preserved_without_conversion(html):
    assert normalize_note({"html": html, "url": None, "modified_dt": None}) == {
        "html": html
    }


def test_note_with_only_metadata_omits_missing_content():
    assert normalize_note(
        {"url": EVENT_NOTE["url"], "modified_dt": EVENT_NOTE["modified_dt"]}
    ) == {
        "url": EVENT_NOTE["url"],
        "modified": EVENT_NOTE["modified_dt"],
    }
