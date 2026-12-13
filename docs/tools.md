---
icon: lucide/wrench
---

# Tools reference

Every tool takes an optional `instance` argument naming one of the configured
Indico instances (see [Configuration](configuration.md)); without it the default
instance is used. In HTTP mode there is exactly one instance, so `instance` can
always be left out.

The examples below ran against `https://indico.cern.ch` with no token, so they
show public content only. Long strings are cut with `...` and lists are
shortened.

## Modes

Each tool's **Modes** line names the modes whose `tools/list` includes it:
`stdio`, `stdio --read-only`, `http` and `http --read-only`. In short, HTTP mode
swaps `download_attachment` for `get_attachment_content`, drops
`discover_rooms`, and offers `book_room` without `booked_for`; `--read-only`
does the same swap and drop in either transport and also hides `book_room`.
`tests/test_docs.py` checks these lines against the server, so they stay
accurate. [Configuration](configuration.md#modes) explains why each mode hides
what it does.

## Results

Every tool returns a typed result: an `outputSchema` in `tools/list`, the result
as `structuredContent`, and the same JSON in a text block. Tools that return a
list share one envelope:

```json
{
  "items": [...],
  "total": 1265,
  "offset": 0,
  "truncated": true,
  "next_offset": 200,
  "note": "Showing 200 of 1265 contributions (offset=0). Pass offset=200 to see more."
}
```

`items` and `truncated` are always present; `total`, `next_offset` and `note`
appear when they apply. To get the next page, pass `next_offset` back as
`offset`. IDs are integers (except legacy contribution IDs, see
[`list_event_attachments`](#list_event_attachments)), times are ISO 8601 with
the UTC offset (`2024-07-22T19:00:00+02:00`), durations are `duration_minutes`
and file sizes `size_bytes`. Fields with no value are left out.

Listings that page through Indico's own order (`find_events_by_title`,
`search_category_events`, `search_events_by_keyword`) make one request per page,
and Indico orders events by start time (or search relevance) alone, breaking
ties differently per request. An event tied with another can therefore be
repeated or skipped where two pages meet, and a page with more to come says so
in its `note`. `get_category_contributions` reads events in batches itself and
breaks ties on event ID, so its pages keep one order. Two exceptions remain:
when 50 or more events start at the same moment, the run cannot be read whole,
so some of those events may be missing or repeated, and the page says so with
`truncated: true` and a `note` naming the start time. And Indico applies the
batch limit before it drops the events the token cannot see, so with restricted
events in the category the scan can stop early
([#46](https://github.com/cohm/indico-mcp/issues/46)).

Every result is bounded. Listings take a `limit` (at most 200, lower for some
tools) and an `offset` (at most 100000), and a page is also cut short to keep
its JSON under 50 KB, in which case the `note` names the offset to continue
from. Contribution IDs are numbered within their event, so in a listing that
spans events (`get_category_contributions`) identify a contribution by
`event_id` and `id` together.

A failed call returns an MCP tool error (`isError: true`) whose text starts with
a category in brackets, such as `[not_found]`. The categories and what to do
about each are in [Troubleshooting](troubleshooting.md).

## Data sensitivity

Agenda content, minutes and attachments returned by these tools go to the
language model, and from there to its provider. Attachments marked
`is_protected: true` are access-restricted by their owner; the server
instructions tell the model to confirm with the user before reading one. See
[Data sensitivity](index.md#data-sensitivity-and-privacy) on the home page.

---

## `whoami`

Shows which Indico user the server acts as, where the token comes from, and
whether Indico's export API accepts it. Run it first when any other call fails
with `auth_required`, `token_rejected`, `insufficient_scope` or `forbidden`, or
returns less than you expected. It never returns the token.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument   | Type   | Default | Notes |
| ---------- | ------ | ------- | ----- |
| `instance` | string | default |       |

Output fields:

- `instance`, `base_url`: the instance asked about.
- `token_source`: `bearer` (the caller's token, HTTP mode), `environment`
  (`INDICO_TOKEN` or `INDICO_<NAME>_TOKEN`, stdio) or `none`.
- `user_id`, `name`, `email`: the token's owner, when there is one.
- `export_api`: `ok`; `insufficient_scope` (the token lacks `read:legacy_api`);
  `token_rejected`; `forbidden`; `unavailable` (Indico is down or rate-limiting,
  so a retry may help); or `error` (a lasting failure).
- `next_step`: present when something above needs fixing; for `forbidden`,
  `unavailable` and `error` it quotes Indico's error.

In stdio mode `whoami` makes two Indico requests (`/api/user/` and a one-row
export); over HTTP the identity comes from the token check that already ran, so
it makes one.

```json
// whoami()
{
  "instance": "default",
  "base_url": "https://indico.cern.ch",
  "token_source": "none",
  "export_api": "ok",
  "next_step": "No token is in use, so only public content is visible. Set INDICO_TOKEN to a 'Classic API' token created at https://indico.cern.ch/user/tokens/."
}
```

## `list_instances`

Lists the configured instance names and which one is the default. Indico is not
contacted, so unlike every other tool it is not marked open-world.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

No arguments.

```json
// list_instances()
{ "default": "default", "instances": ["default"] }
```

With `INDICO_INSTANCES=cern,su` and `INDICO_DEFAULT=su` this returns
`{"default": "su", "instances": ["cern", "su"]}`.

## `search_categories`

Finds categories by name. Each match has its ID, title, breadcrumb path from the
root, event count and whether it is protected. This is the usual first step when
you need a `category_id`.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument   | Type   | Default  | Notes               |
| ---------- | ------ | -------- | ------------------- |
| `query`    | string | required | Name or part of one |
| `instance` | string | default  |                     |

Returns at most 10 matches in the list envelope, with no paging; refine the
query if the right one is missing. Items: `id`, `title`, `path`, `has_events`,
`has_children`, `event_count`, `is_protected`. Uses Indico's web endpoint
`/category/search`, so protected categories show up only for a token with
`read:everything`.

```json
// search_categories(query="ATLAS Weekly")
{
  "items": [
    {
      "id": 2636,
      "title": "ATLAS Weekly",
      "path": "Home > Experiments > ATLAS Meetings > ATLAS Weekly",
      "has_events": true,
      "has_children": false,
      "event_count": 740,
      "is_protected": true
    },
    ...
  ],
  "total": 3,
  "offset": 0,
  "truncated": false
}
```

## `find_events_by_title`

Searches event titles across the whole instance, newest first. Every result
carries `category_id` and `category`, which makes this the quickest way to find
the category a meeting series lives in when you know part of an event's title.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument    | Type                | Default  | Bounds      | Notes                |
| ----------- | ------------------- | -------- | ----------- | -------------------- |
| `title`     | string              | required |             | Title or part of one |
| `from_date` | date (`YYYY-MM-DD`) | none     |             | Start date filter    |
| `to_date`   | date (`YYYY-MM-DD`) | none     |             | End date filter      |
| `limit`     | integer             | 10       | 1 to 100    |                      |
| `offset`    | integer             | 0        | 0 to 100000 | Counts title matches |
| `instance`  | string              | default  |             |                      |

With a date filter only the 100 most recent title matches (from `offset`) are
considered; `truncated` and `note` say when that window was full, so older
events in the range may be missing. Items are events: `id`, `title`, `type`,
`url`, `start`, `end`, `timezone`, `location`, `room`, `category`,
`category_id`, `description`, `note`.

```json
// find_events_by_title(title="CERN Colloquium", limit=2)
{
  "items": [
    {
      "id": 1642062,
      "title": "COMETA Colloquium: Tim Cohen (CERN, University of Oregon)",
      "type": "meeting",
      "url": "https://indico.cern.ch/event/1642062/",
      "start": "2026-04-20T14:00:00+02:00",
      "end": "2026-04-20T16:00:00+02:00",
      "timezone": "Europe/Zurich",
      "category": "Colloquia and virtual events",
      "category_id": 18452,
      "description": "<p>This event is organised by the <a href=\"https://www.cost.eu/actions/CA22130/\">COMETA..."
    },
    ...
  ],
  "offset": 0,
  "truncated": true,
  "next_offset": 2,
  "note": "Showing 2 events (offset=0). Pass offset=2 to see more. Indico sets this order and may break ties differently between requests, so an event can be repeated or skipped where pages meet."
}
```

## `browse_category`

Lists the subcategories of a category with how many sampled events each has. It
reads the 200 most recent events in the category and collects the distinct
categories they belong to, so it works on instances where the REST API is off.
Subcategories with no event in the sample do not appear. For a leaf category the
list is empty and the `note` points at `search_category_events`, which lists the
category's own events.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument      | Type    | Default | Notes         |
| ------------- | ------- | ------- | ------------- |
| `category_id` | integer | 0       | 0 is the root |
| `instance`    | string  | default |               |

Items: `id`, `title`, `sampled_event_count`. No paging.

```json
// browse_category(category_id=18452), a leaf
{
  "items": [],
  "offset": 0,
  "truncated": false,
  "note": "Counted from a sample of 26 events; subcategories without events in the sample are not listed. list_category_info lists every direct subcategory. None of the sampled events is in a subcategory of 18452: search_category_events lists the category's own events."
}
```

```json
// browse_category(category_id=0)
{
  "items": [
    { "id": 4372, "title": "WLCG Operations Co-ordination", "sampled_event_count": 14 },
    { "id": 22094, "title": "LS3", "sampled_event_count": 11 },
    ...
  ],
  "offset": 0,
  "truncated": false,
  "note": "Counted from a sample of 39 events; subcategories without events in the sample are not ..."
}
```

## `list_category_info`

Returns a category's title, parent ID and direct subcategories, from Indico's
`/category/<id>/info` web endpoint, falling back to the export API where that
endpoint answers 405, or 403 `insufficient_scope` (a token without the
`read:everything` scope, such as a Classic API token). Any other 403 is reported
as a refusal.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument      | Type    | Default | Notes         |
| ------------- | ------- | ------- | ------------- |
| `category_id` | integer | 0       | 0 is the root |
| `instance`    | string  | default |               |

Output: `id`, `title`, `parent_id` (absent for the root), `subcategories` (each
`id` and `title`), and a `note` when part of this is unavailable. The export
fallback gives only `event_count`, the events the token can see, including those
in subcategories, among the first 100 events by ID. A second read of 100 events
past those checks for more: when it finds visible ones,
`event_count_is_lower_bound` is `true`. Indico applies these read limits before
it leaves out the events the token cannot see, so with the flag unset the count
misses visible events only in a category of more than 200 events whose second
hundred are all restricted. If the second read fails, the count is still
returned, without the flag, and the note says the check could not be made. The
export answers a missing category, one the token cannot read and an empty one
alike, so an `event_count` of 0 comes with a note saying the category may not
exist or may be protected.

```json
// list_category_info(category_id=18452)
{ "id": 18452, "title": "Colloquia and virtual events", "parent_id": 17113 }
```

## `search_category_events`

Lists the events in a category, optionally between two dates and filtered by a
keyword in the title (case-insensitive).

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument      | Type                | Default | Bounds      | Notes                  |
| ------------- | ------------------- | ------- | ----------- | ---------------------- |
| `category_id` | integer             | 0       |             | 0 is the root          |
| `from_date`   | date (`YYYY-MM-DD`) | none    |             |                        |
| `to_date`     | date (`YYYY-MM-DD`) | none    |             |                        |
| `keyword`     | string              | none    |             | Matched against titles |
| `limit`       | integer             | 50      | 1 to 200    |                        |
| `offset`      | integer             | 0       | 0 to 100000 |                        |
| `instance`    | string              | default |             |                        |

Items are events, with the same fields as in `find_events_by_title`. Event notes
are left out to keep listings compact; `get_event_details` has them.

```json
// search_category_events(category_id=18452, from_date="2026-01-01", to_date="2026-06-30", limit=2)
{
  "items": [
    {
      "id": 1608571,
      "title": "COMETA Colloquium: Anja Butter",
      "type": "meeting",
      "url": "https://indico.cern.ch/event/1608571/",
      "start": "2026-01-26T14:00:00+01:00",
      "end": "2026-01-26T16:00:00+01:00",
      "timezone": "Europe/Zurich",
      "category": "Colloquia and virtual events",
      "category_id": 18452,
      "description": "<table style=\"border-collapse: collapse; width: 85%; height: 60px; border-width: 0px;\" ..."
    },
    ...
  ],
  "offset": 0,
  "truncated": true,
  "next_offset": 2,
  "note": "Showing 2 events (offset=0). Pass offset=2 to see more. Indico sets this order and may break ties differently between requests, so an event can be repeated or skipped where pages meet."
}
```

## `get_category_contributions`

Returns the contributions of every event in a category, optionally within a date
range, as one flat list. Each contribution carries `event_id`, `event_title` and
`event_start`. One call replaces a `get_event_contributions` call per event, so
use it for anything that aggregates over a meeting series: all talks by a
speaker, recurring titles, themes across a seminar series.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument              | Type                | Default  | Bounds      | Notes                                |
| --------------------- | ------------------- | -------- | ----------- | ------------------------------------ |
| `category_id`         | integer             | required |             |                                      |
| `from_date`           | date (`YYYY-MM-DD`) | none     |             |                                      |
| `to_date`             | date (`YYYY-MM-DD`) | none     |             |                                      |
| `limit`               | integer             | 100      | 1 to 200    | Counts contributions                 |
| `offset`              | integer             | 0        | 0 to 100000 | Counts contributions, in event order |
| `include_attachments` | boolean             | false    |             | Add attachment metadata              |
| `include_notes`       | boolean             | false    |             | Add built-in minutes                 |
| `instance`            | string              | default  |             |                                      |

One call reads at most 500 events (10 batches of 50); a page that needs more
says so in its `note`, and a narrower date range reaches later events. When the
events in range have no contributions at all, the result is an empty page whose
`note` says so and suggests `get_event_details`; it fails with
`[insufficient_scope]` only when Indico withheld the contributions detail. Items
are contributions (see `get_event_contributions`) plus the three `event_*`
fields.

```json
// get_category_contributions(category_id=18452, from_date="2026-01-01", to_date="2026-06-30", limit=2)
{
  "items": [
    {
      "id": 1,
      "title": "Learning Particle Physics: From Simulation to Inference with Neural Networks",
      "url": "https://indico.cern.ch/event/1608571/contributions/6778078/",
      "start": "2026-01-26T14:00:00+01:00",
      "duration_minutes": 60,
      "speakers": ["Butter, Anja"],
      "abstract": "Neural networks are transforming the way we simulate and analyze data in particle physi...",
      "event_id": 1608571,
      "event_title": "COMETA Colloquium: Anja Butter",
      "event_start": "2026-01-26T14:00:00+01:00"
    },
    ...
  ],
  "total": 6,
  "offset": 0,
  "truncated": true,
  "next_offset": 2,
  "note": "Showing 2 of 6 contributions (offset=0). Pass offset=2 to see more."
}
```

## `search_events_by_keyword`

Full-text search for events. Uses Indico's search API (`/search/api/search`)
when it is available to the token, and otherwise falls back to the export API's
title search, which is also what happens when the token lacks the
`read:everything` scope the search API needs. The fallback returns the same
records as `find_events_by_title`, most recent first.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument   | Type    | Default  | Bounds      | Notes       |
| ---------- | ------- | -------- | ----------- | ----------- |
| `keyword`  | string  | required |             | Search term |
| `limit`    | integer | 20       | 1 to 100    |             |
| `offset`   | integer | 0        | 0 to 100000 |             |
| `instance` | string  | default  |             |             |

The search API serves fixed pages of 10 hits, and one call reads at most 10 of
them; `truncated` and `note` say when paging stopped before `limit` matches were
collected. `total` counts all matches when the search API reports it. Items are
events.

```json
// search_events_by_keyword(keyword="multiboson", limit=2)
{
  "items": [
    {
      "id": 1625514,
      "title": "COMETA workshop on precise event simulations for multiboson processes",
      "type": "conference",
      "url": "https://indico.cern.ch/event/1625514/",
      "start": "2026-07-20T10:00:00+02:00",
      "end": "2026-07-22T18:00:00+02:00",
      "timezone": "Europe/London",
      "location": "University of Sussex",
      "room": "Jubilee JUB-144",
      "category": "General Meetings and Workshops",
      "category_id": 17378,
      "description": "<p style=\"text-align: justify;\">This workshop, organized under the umbrella of the  <a ..."
    },
    ...
  ],
  "total": 73,
  "offset": 0,
  "truncated": true,
  "next_offset": 2,
  "note": "Showing 2 of 73 events (offset=0). Pass offset=2 to see more. Indico sets this order and may break ties differently between requests, so an event can be repeated or skipped where pages meet."
}
```

## `get_event_zoom_info`

Looks up Zoom details for one event. Pass the required integer `event_id` and
optionally the configured `instance`.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

The tool reads the event description and requests the category calendar for the
event's UTC start date with the caller's credentials. This export can include
Zoom links missing from the individual event export. Only a unique match on the
event UID contributes calendar details. The two requests share one
`INDICO_REQUEST_TIMEOUT` budget. The calendar is limited to 512 KiB.

`calendar_export_status` reports `matched`, `missing_metadata`,
`event_not_uniquely_found`, `invalid_calendar` or a source error such as
`token_rejected` or `too_large`. A match does not guarantee a Zoom link. The
`zoom_links` and explicitly labelled `passcodes` may refer to different rooms.
Share join details only as requested.

---

## `get_event_details`

Returns an event's metadata (title, description, dates, location, category,
built-in minutes) with its first contributions.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument              | Type    | Default  | Bounds   | Notes                                |
| --------------------- | ------- | -------- | -------- | ------------------------------------ |
| `event_id`            | integer | required |          |                                      |
| `contribution_limit`  | integer | 20       | 0 to 200 | 0 for the metadata alone             |
| `include_attachments` | boolean | false    |          | Add contribution attachment metadata |
| `include_notes`       | boolean | true     |          | Event and contribution minutes       |
| `instance`            | string  | default  |          |                                      |

Output: the event fields (as in the listings), plus `contributions`,
`contribution_count` (how many the event has in all), `contributions_truncated`
and a `next_step` pointing at `get_event_contributions` when more remain.
Minutes come as a `note` object with `html` (the export's HTML, unsanitised),
`url` and `modified`.

```json
// get_event_details(event_id=1642062, contribution_limit=1)
{
  "id": 1642062,
  "title": "COMETA Colloquium: Tim Cohen (CERN, University of Oregon)",
  "type": "meeting",
  "url": "https://indico.cern.ch/event/1642062/",
  "start": "2026-04-20T14:00:00+02:00",
  "end": "2026-04-20T16:00:00+02:00",
  "timezone": "Europe/Zurich",
  "category": "Colloquia and virtual events",
  "category_id": 18452,
  "description": "<p>This event is organised by the <a href=\"https://www.cost.eu/actions/CA22130/\">COMETA...",
  "contributions": [
    {
      "id": 1,
      "title": "The Geometry of Particle Physics",
      "url": "https://indico.cern.ch/event/1642062/contributions/6906582/",
      "start": "2026-04-20T14:00:00+02:00",
      "duration_minutes": 60,
      "speakers": ["Cohen, Tim"],
      "abstract": "In this colloquium, I will explain that there is a hidden geometry that exists within t..."
    }
  ],
  "contribution_count": 1
}
```

## `get_event_contributions`

Pages through an event's contributions as a flat list.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument              | Type    | Default  | Bounds      | Notes                   |
| --------------------- | ------- | -------- | ----------- | ----------------------- |
| `event_id`            | integer | required |             |                         |
| `limit`               | integer | 50       | 1 to 200    |                         |
| `offset`              | integer | 0        | 0 to 100000 |                         |
| `include_attachments` | boolean | false    |             | Add attachment metadata |
| `include_notes`       | boolean | true     |             | Add built-in minutes    |
| `instance`            | string  | default  |             |                         |

Items: `id` (within the event), `title`, `type`, `url`, `start`,
`duration_minutes`, `location`, `room`, `session_id`, `session_title`, `track`,
`speakers`, `authors`, `abstract`, `keywords`, `attachments`, `note`.

```json
// get_event_contributions(event_id=1642062, limit=2)
{
  "items": [
    {
      "id": 1,
      "title": "The Geometry of Particle Physics",
      "url": "https://indico.cern.ch/event/1642062/contributions/6906582/",
      "start": "2026-04-20T14:00:00+02:00",
      "duration_minutes": 60,
      "speakers": ["Cohen, Tim"],
      "abstract": "In this colloquium, I will explain that there is a hidden geometry that exists within t..."
    }
  ],
  "total": 1,
  "offset": 0,
  "truncated": false
}
```

## `get_event_sessions`

Returns an event's session blocks with their contributions nested inside: the
agenda as the timetable shows it.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument              | Type    | Default  | Bounds      | Notes                               |
| --------------------- | ------- | -------- | ----------- | ----------------------------------- |
| `event_id`            | integer | required |             |                                     |
| `limit`               | integer | 20       | 1 to 200    | Counts session blocks               |
| `offset`              | integer | 0        | 0 to 100000 | Counts session blocks               |
| `include_attachments` | boolean | false    |             | Attachments of nested contributions |
| `include_notes`       | boolean | true     |             | Block and contribution minutes      |
| `instance`            | string  | default  |             |                                     |

Items: `id`, `title`, `start`, `end`, `location`, `room`, `conveners`,
`contributions`, `contribution_count`, `contributions_truncated`, `note`. A
block too large for one result (a poster session, say) lists only its first
contributions and sets `contributions_truncated`; `get_event_contributions`
pages through all of them. An event without sessions returns an empty list whose
`note` points at `get_event_contributions`.

```json
// get_event_sessions(event_id=1625514, limit=1, include_notes=false)
{
  "items": [
    {
      "id": 661357,
      "title": "Talks",
      "start": "2026-07-22T10:45:00+02:00",
      "end": "2026-07-22T12:25:00+02:00",
      "location": "University of Sussex ",
      "room": "JUB-144",
      "contributions": [
        {
          "id": 17,
          "title": "Gauge Cancellations in Polarized Single- and Multiboson Production",
          "url": "https://indico.cern.ch/event/1625514/contributions/7182145/",
          "start": "2026-07-22T11:25:00+02:00",
          "duration_minutes": 40,
          "session_title": "Talks",
          "speakers": ["Ruiz, Richard"]
        },
        ...
      ],
      "contribution_count": 3
    }
  ],
  "total": 8,
  "offset": 0,
  "truncated": true,
  "next_offset": 1,
  "note": "Showing 1 of 8 session blocks (offset=0). Pass offset=1 to see more."
}
```

## `list_event_attachments`

Lists the files and links attached to an event, or to one of its contributions,
with their download URLs.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument          | Type              | Default  | Bounds      | Notes                                |
| ----------------- | ----------------- | -------- | ----------- | ------------------------------------ |
| `event_id`        | integer           | required |             |                                      |
| `contribution_id` | integer or string | none     |             | Only this contribution's attachments |
| `limit`           | integer           | 200      | 1 to 200    |                                      |
| `offset`          | integer           | 0        | 0 to 100000 |                                      |
| `instance`        | string            | default  |             |                                      |

`contribution_id` is the ID as the listings return it: usually a number, but
events imported from old Indico versions have legacy string IDs such as `s5t3`,
which are accepted as they are. Items: `id`, `title`, `type` (`file` or `link`),
`download_url`, `description`, `modified`, `is_protected`, `filename`,
`content_type`, `size_bytes`, `link_url`, `folder`, `event_id`,
`contribution_id`, `contribution_title`, `subcontribution_id`,
`subcontribution_title`.

```json
// list_event_attachments(event_id=1625514, limit=3)
{
  "items": [
    {
      "id": 5939049,
      "title": "rruiz_COMETA_GaugePol.pdf",
      "type": "file",
      "download_url": "https://indico.cern.ch/event/1625514/contributions/7182145/attachments/3317691/5939049/rruiz_COMETA_GaugePol.pdf",
      "modified": "2026-07-22T07:38:26.162203+00:00",
      "filename": "rruiz_COMETA_GaugePol.pdf",
      "content_type": "application/pdf",
      "size_bytes": 1316194,
      "event_id": 1625514,
      "contribution_id": 17,
      "contribution_title": "Gauge Cancellations in Polarized Single- and Multiboson Production"
    },
    ...
  ],
  "total": 14,
  "offset": 0,
  "truncated": true,
  "next_offset": 3,
  "note": "Showing 3 of 14 attachments (offset=0). Pass offset=3 to see more."
}
```

## `download_attachment`

Downloads an attachment to the server's local disk and returns where it went.
Only offered over stdio without `--read-only`, where the server and the user
share a machine.

**Access:** write (to local disk; Indico is unchanged)

**Modes:** `stdio`

| Argument       | Type   | Default        | Notes                         |
| -------------- | ------ | -------------- | ----------------------------- |
| `download_url` | string | required       | From `list_event_attachments` |
| `save_to`      | string | temp directory | Local file path               |
| `instance`     | string | default        |                               |

Files over 100 MB are refused with `[too_large]`. Without `save_to`, the file is
named after `filename` made valid on Windows too (forbidden characters become
`_`, a device name like `CON` gets a leading `_`), so `path` may differ from it.
A `save_to` that cannot be written is refused with `[invalid_argument]`. Output:
`path`, `filename`, `content_type`, `size_bytes`.

```json
// download_attachment(download_url="https://indico.cern.ch/event/1625514/contributions/7182145/attachments/3317691/5939049/rruiz_COMETA_GaugePol.pdf", save_to="/tmp/talk.pdf")
{
  "path": "/tmp/talk.pdf",
  "filename": "rruiz_COMETA_GaugePol.pdf",
  "content_type": "application/pdf; charset=utf-8",
  "size_bytes": 1316194
}
```

## `get_attachment_content`

Fetches an attachment and returns it inside the MCP result as an embedded
resource with its MIME type, next to its metadata. Nothing is written to disk.
Offered instead of `download_attachment` in HTTP mode and with `--read-only`.

**Access:** read-only

**Modes:** `stdio --read-only`, `http`, `http --read-only`

| Argument       | Type   | Default  | Notes                         |
| -------------- | ------ | -------- | ----------------------------- |
| `download_url` | string | required | From `list_event_attachments` |
| `instance`     | string | default  |                               |

Files up to 2 MB come back inline. A larger file comes back as metadata only,
with `content_included: false` and a `next_step` giving the URL for the user to
open in a browser. Structured output: `filename`, `content_type`, `size_bytes`,
`url`, `content_included`, `next_step`. Event attachments are fetched through
the Classic API export, so the token the other tools use is enough for protected
files; a category attachment is fetched from Indico's web endpoint, where a
protected file needs a token with `read:everything`.

```json
// get_attachment_content(download_url=".../5939049/rruiz_COMETA_GaugePol.pdf")
{
  "filename": "rruiz_COMETA_GaugePol.pdf",
  "content_type": "application/pdf",
  "size_bytes": 1316194,
  "url": "https://indico.cern.ch/event/1625514/contributions/7182145/attachments/3317691/5939049/rruiz_COMETA_GaugePol.pdf",
  "content_included": true
}
// plus a content block: {"type": "resource", "resource": {"uri": "file:///rruiz_COMETA_GaugePol.pdf", "mimeType": "application/pdf", "blob": "JVBERi0xLjcK..."}}
```

```json
// a 20 MB file
{
  "filename": "Cohen_The Geometry Of Particle Physics_COMETA.pdf",
  "content_type": "application/pdf",
  "size_bytes": 20491425,
  "url": "https://indico.cern.ch/event/1642062/contributions/6906582/attachments/3259019/5818375/...",
  "content_included": false,
  "next_step": "The file is over the 2097152-byte inline limit, so its content is not included. Give th..."
}
```

## `list_room_locations`

Lists the room booking locations (sites) known for the instance. The location
name is what `search_rooms`, `find_available_rooms`, `get_room_reservations` and
booking take as `location`.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument   | Type   | Default | Notes |
| ---------- | ------ | ------- | ----- |
| `instance` | string | default |       |

The locations come from the local rooms catalogue built by `discover_rooms` when
one exists (stdio only; `--read-only` still reads an existing one), with
`cache_updated` and `cache_age_days`; otherwise from `INDICO_ROOM_LOCATIONS` (or
`INDICO_<NAME>_ROOM_LOCATIONS`). A catalogue with no locations is ignored, so it
never hides the configured ones. When neither has any, the result is an empty
list with a `next_step`: run `discover_rooms` (plain stdio), or pass the site
name as `location` (HTTP mode and `--read-only`).

```json
// list_room_locations() with INDICO_ROOM_LOCATIONS="CERN"
{ "locations": ["CERN"] }

// list_room_locations() over stdio with nothing configured
{
  "locations": [],
  "next_step": "No rooms catalogue and no INDICO_*_ROOM_LOCATIONS configured. Run discover_rooms with the site names shown in Indico's room booking pages (ask the user if unknown), or set room locations in the env config."
}
```

## `discover_rooms`

Builds a local catalogue of rooms by scanning reservation history (the past two
years and the next six months) at each location, and saves it to
`~/.indico_mcp/<instance>_rooms.json` (the directory can be changed with
`INDICO_ROOMS_CACHE_DIR`). Afterwards `search_rooms` can search every location
without a `location` argument. Only offered over stdio without `--read-only`,
since one catalogue on a shared server would be shared by every caller.

**Access:** write (to local disk; Indico is unchanged)

**Modes:** `stdio`

| Argument    | Type            | Default                   | Notes          |
| ----------- | --------------- | ------------------------- | -------------- |
| `locations` | list of strings | `INDICO_*_ROOM_LOCATIONS` | Location names |
| `instance`  | string          | default                   |                |

Reading reservations needs a token with `read:legacy_api`; at most 5000
reservations are scanned per location. Output: `cache_path`, `room_count`,
`locations` (each `location` and `room_count`) and `errors` for locations that
failed. When no location could be scanned, nothing is saved and the call fails
with the first location's error.

```text
// discover_rooms(locations=["CERN"]) with no token
[auth_required] No location could be scanned; nothing was saved. CERN: Indico denied access to export resource 'reservation/CERN' (HTTP 403). No token is configured for this instance, ...
```

## `search_rooms`

Finds rooms by name and returns their numeric IDs, which `book_room` needs.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument      | Type    | Default | Bounds      | Notes                                    |
| ------------- | ------- | ------- | ----------- | ---------------------------------------- |
| `name_filter` | string  | none    |             | Case-insensitive substring of the name   |
| `location`    | string  | none    |             | Required unless a rooms catalogue exists |
| `limit`       | integer | 50      | 1 to 200    |                                          |
| `offset`      | integer | 0       | 0 to 100000 |                                          |
| `instance`    | string  | default |             |                                          |

With a local catalogue (stdio only) it searches the catalogue without calling
Indico. Otherwise, given a `name_filter`, it first asks Indico's room-name
export, which finds rooms that were never booked; failing that, it scans the
location's reservations from the past year and the next three months, which
needs a token with `read:legacy_api`. Items: `id`, `full_name`, `location`.

```json
// search_rooms(location="CERN", name_filter="Council", limit=3)
{
  "items": [
    { "id": 58, "full_name": "503/1-001 - Council Chamber", "location": "CERN" }
  ],
  "total": 1,
  "offset": 0,
  "truncated": false
}
```

## `find_available_rooms`

Lists the rooms at a location that have no reservation in a time window on one
day.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument      | Type                | Default  | Bounds      | Notes              |
| ------------- | ------------------- | -------- | ----------- | ------------------ |
| `location`    | string              | required |             | Site name          |
| `date`        | date (`YYYY-MM-DD`) | required |             |                    |
| `from_time`   | time (`HH:MM`)      | required |             | 24-hour            |
| `to_time`     | time (`HH:MM`)      | required |             | 24-hour            |
| `name_filter` | string              | none     |             | Room name fragment |
| `limit`       | integer             | 50       | 1 to 200    |                    |
| `offset`      | integer             | 0        | 0 to 100000 |                    |
| `instance`    | string              | default  |             |                    |

Known rooms come from reservation history (the past year and the next three
months), so a room never booked in that time is missing unless `name_filter`
finds it through the room-name search. Needs a token with `read:legacy_api` that
may read the location's reservations. Items: `id`, `full_name`, `location`.

```text
// find_available_rooms(location="CERN", date="2026-12-14", from_time="10:00", to_time="11:00") with no token
[auth_required] Could not fetch reservations for 'CERN': Indico denied access to export resource 'reservation/CERN' (HTTP 403). No token is configured for this instance, ...
```

## `get_room_reservations`

Lists the confirmed reservations at a location within a time window.

**Access:** read-only

**Modes:** `stdio`, `stdio --read-only`, `http`, `http --read-only`

| Argument   | Type                           | Default  | Bounds      | Notes                 |
| ---------- | ------------------------------ | -------- | ----------- | --------------------- |
| `location` | string                         | required |             | Site name             |
| `from_dt`  | date-time (`YYYY-MM-DDTHH:MM`) | required |             | Local time, no offset |
| `to_dt`    | date-time (`YYYY-MM-DDTHH:MM`) | required |             | Local time, no offset |
| `limit`    | integer                        | 50       | 1 to 200    |                       |
| `offset`   | integer                        | 0        | 0 to 100000 |                       |
| `instance` | string                         | default  |             |                       |

Needs a token with `read:legacy_api`. Items: `id`, `room_id`, `room_name`,
`start`, `end`, `booked_for`, `reason`, `is_confirmed`.

```text
// get_room_reservations(location="CERN", from_dt="2026-12-14T09:00", to_dt="2026-12-14T10:00") with no token
[auth_required] Indico denied access to export resource 'reservation/CERN' (HTTP 403). No token is configured for this instance, so only public content is accessible. ...
```

## `book_room`

Creates a room booking. It is the only tool that changes anything in Indico, and
`--read-only` hides it.

**Access:** write (creates a reservation in Indico; not idempotent)

**Modes:** `stdio`, `http`

| Argument     | Type                           | Default         | Notes                                           |
| ------------ | ------------------------------ | --------------- | ----------------------------------------------- |
| `room_id`    | integer                        | required        | From `search_rooms` or `find_available_rooms`   |
| `from_dt`    | date-time (`YYYY-MM-DDTHH:MM`) | required        | Local time, no offset                           |
| `to_dt`      | date-time (`YYYY-MM-DDTHH:MM`) | required        | Same day as `from_dt`                           |
| `reason`     | string                         | required        |                                                 |
| `booked_for` | string                         | the token owner | Indico username; stdio only                     |
| `dry_run`    | boolean                        | false           | Validate and return the request without booking |
| `instance`   | string                         | default         |                                                 |

The token needs "Classic API (write only)" (`write:legacy_api`) in addition to
"Classic API (read only)" (`read:legacy_api`); see
[Tokens](configuration.md#tokens). A booking must start and end on the same day;
multi-day and recurring bookings are made in the web interface. A failed booking
is never retried, because a repeat could create a second reservation. Over HTTP
`booked_for` is not offered: the caller's own token is always the one booking.
Confirm the details with the user, ideally after a `dry_run=true` call, before
booking for real.

Output: `dry_run`, `booking` (`room_id`, `start`, `end`, `reason`,
`booked_for`), and for a real booking `reservation_id` and `indico_response`.

```json
// book_room(room_id=57, from_dt="2026-12-14T09:00", to_dt="2026-12-14T10:00", reason="Docs example", dry_run=true)
{
  "dry_run": true,
  "booking": {
    "room_id": 57,
    "start": "2026-12-14T09:00",
    "end": "2026-12-14T10:00",
    "reason": "Docs example"
  }
}
```
