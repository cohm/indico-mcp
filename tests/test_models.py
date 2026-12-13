import zoneinfo

import pytest
from pydantic import ValidationError

from indico_mcp.models import (
    Contribution,
    Event,
    ListResult,
    _date_str,
    _person_name,
    extract_results,
    normalize_attachment,
    normalize_contribution,
    normalize_event,
    normalize_event_header,
    normalize_reservation,
    normalize_session,
    user_full_name,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("2026-01-02", "2026-01-02"),
        # ISO 8601 with the zone's UTC offset on that date (O3).
        (
            {"date": "2026-01-02", "time": "09:30:00", "tz": "Europe/Zurich"},
            "2026-01-02T09:30:00+01:00",
        ),
        (
            {"date": "2024-07-22", "time": "19:00:00", "tz": "Europe/Zurich"},
            "2024-07-22T19:00:00+02:00",
        ),
        (
            {"date": "2026-01-02", "time": "11:30:24.136605", "tz": "UTC"},
            "2026-01-02T11:30:24.136605+00:00",
        ),
        # An unknown zone name keeps the local time, without a made-up offset.
        (
            {"date": "2026-01-02", "time": "09:30:00", "tz": "Not/AZone"},
            "2026-01-02T09:30:00",
        ),
        ({"date": "2026-01-02", "time": "09:30:00"}, "2026-01-02T09:30:00"),
        ({"date": "2026-01-02"}, "2026-01-02"),
        # A malformed time from a third-party Indico is passed on as it came.
        ({"date": "2026-01-02", "time": "25:99", "tz": "UTC"}, "2026-01-02T25:99"),
        ({}, None),
    ],
)
def test_date_str(value, expected):
    assert _date_str(value) == expected


@pytest.mark.parametrize(
    ("person", "expected"),
    [
        ({"fullName": "Doe, Jane", "first_name": "Ignored"}, "Doe, Jane"),
        ({"first_name": "Jane", "last_name": "Doe"}, "Jane Doe"),
        ({"firstName": "Jane", "lastName": "Doe"}, "Jane Doe"),
        ({"name": "J. Doe"}, "J. Doe"),
        ({}, ""),
    ],
)
def test_person_name(person, expected):
    assert _person_name(person) == expected


def test_normalize_event_flattens_and_drops_empty_fields():
    raw = {
        "id": "42",
        "title": "Group meeting",
        "startDate": {"date": "2026-01-02", "time": "10:00:00", "tz": "UTC"},
        "roomFullname": "Room 1 (Building A)",
        "room": "Room 1",
        "categoryId": 7,
        "description": "",
        "contributions": [{"id": 1, "title": "Talk"}],
    }
    event = normalize_event(raw)
    assert event == {
        "id": "42",
        "title": "Group meeting",
        "start": "2026-01-02T10:00:00+00:00",
        "room": "Room 1 (Building A)",
        "category_id": 7,
    }


def test_normalize_event_includes_contributions_only_on_request():
    raw = {"id": "42", "contributions": [{"id": 1, "title": "Talk"}]}
    assert "contributions" not in normalize_event(raw)
    assert normalize_event(raw, include_contributions=True)["contributions"] == [
        {"id": 1, "title": "Talk"}
    ]


def test_normalize_contribution_people_and_session():
    raw = {
        "id": 1,
        "title": "Talk",
        "speakers": [{"fullName": "Doe, Jane"}],
        "primaryauthors": [{"first_name": "John", "last_name": "Roe"}],
        "session": {"id": 3, "title": "Morning"},
        "description": "Abstract text",
        "keywords": [],
    }
    assert normalize_contribution(raw) == {
        "id": 1,
        "title": "Talk",
        "speakers": ["Doe, Jane"],
        "authors": ["John Roe"],
        "session_id": 3,
        "session_title": "Morning",
        "abstract": "Abstract text",
    }


def test_normalize_contribution_plain_session_value():
    # Indico 3 exports a contribution's session as its title alone.
    contrib = normalize_contribution({"id": 1, "session": "Morning"})
    assert contrib["session_title"] == "Morning"
    assert "session_id" not in contrib


def test_normalize_contribution_duration_is_in_minutes():
    contrib = normalize_contribution({"id": 1, "duration": 45})
    assert contrib["duration_minutes"] == 45
    assert "duration" not in contrib


def test_normalize_contribution_drops_empty_strings():
    contrib = normalize_contribution({"id": 1, "location": "", "room": "", "type": ""})
    assert contrib == {"id": 1}


def test_normalize_contribution_attachments_only_on_request():
    raw = {
        "id": 1,
        "folders": [
            {
                "title": "Slides",
                "attachments": [
                    {
                        "id": 9,
                        "title": "talk.pdf",
                        "type": "file",
                        "download_url": "https://indico.example/f/9",
                        "filename": "talk.pdf",
                        "content_type": "application/pdf",
                        "size": 1234,
                    },
                ],
            }
        ],
    }
    assert "attachments" not in normalize_contribution(raw)
    [att] = normalize_contribution(raw, include_attachments=True)["attachments"]
    assert att["folder"] == "Slides"
    assert att["filename"] == "talk.pdf"


def test_normalize_session_nests_contributions():
    raw = {
        "id": 3,
        "title": "Morning",
        "conveners": [{"fullName": "Doe, Jane"}],
        "contributions": [{"id": 1, "title": "Talk"}],
    }
    assert normalize_session(raw) == {
        "id": 3,
        "title": "Morning",
        "conveners": ["Doe, Jane"],
        "contributions": [{"id": 1, "title": "Talk"}],
        "contribution_count": 1,
    }


def test_normalize_attachment_file_and_link():
    file_att = normalize_attachment(
        {
            "id": 1,
            "type": "file",
            "title": "slides",
            "filename": "s.pdf",
            "content_type": "application/pdf",
            "size": 10,
            "is_protected": False,
            "link_url": "ignored-for-files",
        }
    )
    assert file_att == {
        "id": 1,
        "type": "file",
        "title": "slides",
        "filename": "s.pdf",
        "content_type": "application/pdf",
        "size_bytes": 10,
    }

    link_att = normalize_attachment(
        {
            "id": 2,
            "type": "link",
            "link_url": "https://example.org",
            "is_protected": True,
            "filename": "ignored-for-links",
        }
    )
    assert link_att == {
        "id": 2,
        "type": "link",
        "link_url": "https://example.org",
        "is_protected": True,
    }


def test_normalize_event_header():
    assert normalize_event_header(
        {"id": "5", "title": "Seminar", "startDate": "2026-01-02"}
    ) == {
        "event_id": "5",
        "event_title": "Seminar",
        "event_start": "2026-01-02",
    }


def test_normalize_reservation():
    raw = {
        "id": 8,
        "room": {"id": 4, "fullName": "Room 1"},
        "startDT": {"date": "2026-01-02", "time": "10:00:00"},
        "endDT": {"date": "2026-01-02", "time": "11:00:00"},
        "bookedForName": "Jane Doe",
        "isConfirmed": False,
    }
    assert normalize_reservation(raw) == {
        "id": 8,
        "room_id": 4,
        "room_name": "Room 1",
        "start": "2026-01-02T10:00:00",
        "end": "2026-01-02T11:00:00",
        "booked_for": "Jane Doe",
        "is_confirmed": False,
    }


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"results": [{"id": 1}]}, [{"id": 1}]),
        ({"result": [{"id": 1}]}, [{"id": 1}]),
        ({"results": [[{"id": 1}, {"id": 2}]]}, [{"id": 1}, {"id": 2}]),
        ({"results": []}, []),
        ({}, []),
    ],
)
def test_extract_results(response, expected):
    assert extract_results(response) == expected


def test_result_models_leave_out_absent_fields():
    page = ListResult[Event](items=[Event(id=1)], truncated=False)
    assert page.model_dump(mode="json") == {
        "items": [{"id": 1}],
        "offset": 0,
        "truncated": False,
    }


def test_result_models_coerce_exported_string_ids():
    assert Event.model_validate({"id": "1291157"}).id == 1291157


def test_result_models_refuse_unknown_fields():
    with pytest.raises(ValidationError):
        Event.model_validate({"id": 1, "creator": {}})


@pytest.mark.parametrize(
    ("raw", "expected"),
    # A non-ASCII digit such as "²" is not a number to int(), so it stays a string.
    [("1502", 1502), (7, 7), ("s5t3", "s5t3"), ("²", "²")],
)
def test_contribution_ids_are_numbers_unless_legacy_strings(raw, expected):
    assert Contribution.model_validate({"id": raw}).id == expected


@pytest.mark.parametrize(
    ("user", "name"),
    [
        ({"first_name": "A", "last_name": "B"}, "A B"),
        ({"first_name": "A", "last_name": ""}, "A"),
        ({"last_name": "B"}, "B"),
        ({}, None),
    ],
)
def test_full_name_joins_what_indico_gives(user, name):
    assert user_full_name(user) == name


@pytest.fixture
def no_system_tz_database():
    """Hide the operating system's zoneinfo files, as on Windows.

    zoneinfo then has only the tzdata package to fall back on. Its cache is
    cleared on both sides so neither earlier nor later tests see a zone loaded
    under the other search path.
    """
    saved = zoneinfo.TZPATH
    zoneinfo.reset_tzpath(to=[])
    zoneinfo.ZoneInfo.clear_cache()
    yield
    zoneinfo.reset_tzpath(to=saved)
    zoneinfo.ZoneInfo.clear_cache()


@pytest.mark.usefixtures("no_system_tz_database")
def test_date_str_keeps_offset_without_system_tz_database():
    value = {"date": "2024-07-22", "time": "19:00:00", "tz": "Europe/Zurich"}
    assert _date_str(value) == "2024-07-22T19:00:00+02:00"
