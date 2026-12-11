# indico-mcp

<!-- --8<-- [start:intro] -->

An MCP (Model Context Protocol) server for the [Indico](https://getindico.io/)
meeting agenda system, letting AI agents search event categories, browse
agendas, and extract contribution and session details.

Works with any Indico instance — configure multiple instances simultaneously and
switch between them per tool call.
<!-- --8<-- [end:intro] -->

## Tools

<!-- --8<-- [start:tools] -->

| Tool                         | Description                                                                                                                                           |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `whoami`                     | The Indico user, token source and export-API status in use; the first diagnostic to run when a call fails                                             |
| `list_instances`             | List configured instance names and the current default instance                                                                                       |
| `search_categories`          | Find categories by name; returns ID, breadcrumb path, and event count                                                                                 |
| `find_events_by_title`       | Search event titles across the whole instance; each result includes `category_id` — useful for discovering which category a meeting series belongs to |
| `browse_category`            | List direct subcategories of a category by ID; works without the REST API                                                                             |
| `search_category_events`     | List events in a category, filtered by date range and keyword                                                                                         |
| `get_category_contributions` | Contributions from the events in a category within a date range, paged by contribution                                                                |
| `get_event_details`          | Event metadata with its first contributions (`contribution_limit`, default 20)                                                                        |
| `get_event_contributions`    | Paginated contributions: speakers, abstract, duration in minutes, track, session                                                                      |
| `get_event_sessions`         | Session blocks with nested contributions (full agenda view), paged by block                                                                           |
| `search_events_by_keyword`   | Full-text search across events                                                                                                                        |
| `list_category_info`         | Category name, parent ID, and direct subcategories with names                                                                                         |
| `list_event_attachments`     | Paginated attachments for an event or contribution                                                                                                    |
| `download_attachment`        | Download an attachment file to disk given its download URL                                                                                            |
| `get_attachment_content`     | Return an attachment inline (up to 2 MB) with its metadata; offered instead of `download_attachment` in HTTP mode and with `--read-only`              |
| `list_room_locations`        | List known room booking sites for this instance                                                                                                       |
| `discover_rooms`             | Scan reservation history to build a local room catalogue                                                                                              |
| `search_rooms`               | Find rooms by name and get their numeric IDs (needed for booking)                                                                                     |
| `find_available_rooms`       | List rooms not already booked in a given time window                                                                                                  |
| `get_room_reservations`      | List all confirmed reservations in a location within a time window                                                                                    |
| `book_room`                  | Create a room booking (requires Classic API write scope; same-day only)                                                                               |

All tools accept an optional `instance` parameter to select which Indico server
to query.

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
appear when they apply. IDs are integers, times are ISO 8601 with the UTC offset
(`2024-07-22T19:00:00+02:00`), durations are `duration_minutes` and file sizes
`size_bytes`. Fields with no value are left out.

Every result is bounded. Listings take a `limit` (at most 200) and an `offset`,
and a page is also cut short to keep its JSON under 50 KB, in which case the
`note` names the offset to continue from. A session block too large on its own
keeps only its first contributions, with `contributions_truncated` set and the
rest one `get_event_contributions` call away. In HTTP mode each caller (Indico
user) may run 4 tool calls at a time and each server process (replica) 16; over
stdio only the 16 applies. A call that waits more than 5 s for a slot is refused
with an error saying to retry.

A failed call returns an MCP tool error (`isError: true`) whose text starts with
a stable category in brackets, followed by what to do next:

```text
[not_found] Event 1 not found or not accessible. Check the ID with find_events_by_title or search_category_events.
```

| Category               | Meaning                                                        |
| ---------------------- | -------------------------------------------------------------- |
| `not_found`            | The ID, name or endpoint does not exist on this instance       |
| `invalid_argument`     | The arguments cannot be served as given                        |
| `auth_required`        | The content needs a token and none was sent                    |
| `token_rejected`       | Indico refused the token: invalid, expired or revoked          |
| `insufficient_scope`   | The token lacks the scope the request needs                    |
| `forbidden`            | Indico refused the token's owner access                        |
| `upstream_unavailable` | Indico could not be reached, or answered 502/503/504; retry    |
| `rate_limited`         | Indico, or this server's concurrency bound, asked to slow down |
| `too_large`            | A record or file is over a size limit                          |
| `upstream_error`       | Indico failed otherwise (an HTTP 500 or a non-JSON body)       |

A read that fails to connect, loses its connection, or meets a 502, 503 or 504
is tried once more after half a second; `book_room` is never repeated. An empty
listing's `note` says what to try next. `whoami` reports the token's owner,
where the token comes from (`bearer`, `environment` or `none`) and whether the
export API accepts it (`ok`, `token_rejected`, `insufficient_scope`,
`forbidden`, `unavailable` for a failure a retry may fix, or `error`), without
ever returning the token:

```json
{
  "instance": "default",
  "base_url": "https://indico.cern.ch",
  "token_source": "none",
  "export_api": "ok",
  "next_step": "No token is in use, so only public content is visible. Set INDICO_TOKEN to a 'Classic API' token created at https://indico.cern.ch/user/tokens/."
}
```

<!-- --8<-- [end:tools] -->

<!-- --8<-- [start:installation] -->

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)

## Installation

```bash
git clone <repo>
cd indico-mcp
uv sync
```

<!-- --8<-- [end:installation] -->

<!-- --8<-- [start:configuration] -->

## Configuration

Copy the example env file and fill in your details:

```bash
cp .env.example .env
```

### Single instance

```
INDICO_BASE_URL=https://indico.fysik.su.se
INDICO_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

### Multiple instances

```
INDICO_INSTANCES=cern,su
INDICO_DEFAULT=su

INDICO_CERN_URL=https://indico.cern.ch
INDICO_CERN_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

INDICO_SU_URL=https://indico.fysik.su.se
INDICO_SU_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

`INDICO_DEFAULT` sets which instance is used when no `instance=` argument is
passed to a tool. Tokens are optional for public-only access.

### Room booking setup

Room booking tools (`search_rooms`, `find_available_rooms`, `book_room`) require
knowing the **site name** as configured in Indico's room booking module. These
names are not discoverable via the API — you must look them up in the Indico
room booking interface (they appear as location headings, e.g.
`"AlbaNova Main Building"`, `"Albano Building 3"`).

#### 1. Configure site names

Add the known site names to your `.env`:

```
INDICO_SU_ROOM_LOCATIONS=AlbaNova Main Building,Albano Building 3
```

For single-instance: `INDICO_ROOM_LOCATIONS=Main Building,Building 40`

#### 2. Run room discovery

Once site names are configured, run `discover_rooms` once (e.g. by asking your
agent to do it). This scans reservation history across all configured sites and
saves a local room catalogue to `~/.indico_mcp/{instance}_rooms.json` (override
the directory with `INDICO_ROOMS_CACHE_DIR`).

After discovery, `search_rooms` finds rooms by partial name across all
catalogued sites without needing a location argument. Rooms with no booking
history are found on-the-fly via Indico's room name search endpoint, so
discovery does not need to be exhaustive.

Re-run `discover_rooms` periodically (or whenever new rooms are added) to keep
the catalogue fresh. The agent will offer to run it automatically if the cache
file is missing when a room operation is requested.

### Getting a token

1. Log in to your Indico instance
2. Go to **My Profile → Personal Tokens** (or `/user/tokens/`)
3. Click **Create token**
4. Give it a name and enable the **Classic API (read only)** scope
   (`read:legacy_api`) — this grants read access to the event export API
5. If you also need to book rooms, enable **Classic API (write only)**
   (`write:legacy_api`) as well; booking needs both scopes
6. Copy the generated token (starts with `indp_`)

> **Note on scope naming:** The scope is labelled "Classic API" in the UI but
> this refers to Indico's HTTP Export API (`/export/`), which is the only way to
> programmatically read event and contribution data. Despite the name, using it
> with a modern Bearer token (`indp_...`) is the current recommended approach —
> the deprecated system is the old API _key_ (a separate, shorter token found
> under My Profile → HTTP API).

<!-- --8<-- [end:configuration] -->

<!-- --8<-- [start:connecting] -->

## Connecting to Claude

Run `claude add indico -- uv run --directory /path/to/indico-mcp indico-mcp` or
manually add to your Claude config (`~/.claude.json` or Claude Desktop
settings):

```json
{
  "mcpServers": {
    "indico": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/indico-mcp", "indico-mcp"]
    }
  }
}
```

The `.env` file in the project directory is loaded automatically. Alternatively,
pass configuration directly via the `env` block in the MCP config:

```json
{
  "mcpServers": {
    "indico": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/indico-mcp", "indico-mcp"],
      "env": {
        "INDICO_INSTANCES": "cern,su",
        "INDICO_DEFAULT": "su",
        "INDICO_CERN_URL": "https://indico.cern.ch",
        "INDICO_CERN_TOKEN": "indp_xxx",
        "INDICO_SU_URL": "https://indico.fysik.su.se",
        "INDICO_SU_TOKEN": "indp_yyy"
      }
    }
  }
}
```

<!-- --8<-- [end:connecting] -->

<!-- --8<-- [start:http-server] -->

## Running as a shared HTTP server

For a server that many users reach over the network (for example behind an MCP
gateway), run the streamable-HTTP transport:

```bash
INDICO_BASE_URL=https://indico.cern.ch \
  uv run indico-mcp --transport http --host 0.0.0.0 --port 8000
```

The MCP endpoint is `/mcp`, and `/healthz` answers `ok` without authentication.

In this mode the server holds **no Indico token of its own**. Every request must
carry the caller's own Indico token as `Authorization: Bearer <token>`: a
personal token (`indp_…`) or an OAuth access token issued by that Indico
instance. The server checks the token with `GET /api/user/` before any tool runs
and uses it for every Indico call made on that request.

- A missing, invalid, or revoked token gets **HTTP 401**, so the client knows to
  re-authorise.
- If Indico cannot be reached for the check, the answer is **HTTP 503**, not
  401: an outage is not a bad token.
- A successful check is cached for 60 s (`--auth-cache-ttl`); a failed one is
  never cached. The TTL is the longest a revoked token keeps passing the check:
  as soon as Indico refuses the token during a tool call, that call fails with
  `[token_rejected]` and the cached check is dropped, so the next request gets
  the 401.

The token needs the `read:legacy_api` scope ("Classic API (read only)") for the
export API, plus `read:user` or `read:everything` for the token check. Tools
that call Indico's web endpoints (`search_categories`, `list_category_info`,
`search_events_by_keyword`) also need `read:everything`.

Tools that would write to the server's own disk are swapped out in HTTP mode:

- `download_attachment` is replaced by `get_attachment_content`, which returns
  the file inside the MCP response (up to 2 MB) with its metadata, instead of
  saving it on the server. For a larger file it returns only the metadata and
  the URL, for the user to open in a browser. Attachment downloads are Indico
  web endpoints, so the token needs `read:everything`.
- `discover_rooms` is not offered, and the room tools never read a rooms cache
  file, because one catalogue would be shared by every caller. They use the
  configured `INDICO_ROOM_LOCATIONS` and live lookups instead.
- `book_room` takes no `booked_for` argument: the caller's own token is always
  the one booking.

`--read-only` (either transport) hides `book_room`, the only tool that changes
anything in Indico, and the tools that write to local disk
(`download_attachment`, `discover_rooms`). `get_attachment_content`, which
writes nothing, is offered in their place, as in HTTP mode.

In HTTP mode the server logs one JSON object per line to stdout, with
`timestamp`, `level`, `logger`, `event` and the broker's `X-Request-ID` as
`request_id` on every line written for a request (one is generated when the
header is absent). Each request gets an `http.request` access line, except a
successful `/healthz` probe, and each tool call a `tool.call` line with `tool`,
`subject` (the caller's Indico user ID), `duration_ms`, `outcome` and, for a
failure, `error_category`. No line carries a token, a tool's arguments or its
result: the HTTP libraries, which log request URLs, are held at WARNING, and the
MCP SDK and fastmcp, which log arguments at DEBUG, at INFO. Over stdio, stdout
carries the MCP protocol, so nothing is logged there.

HTTP mode serves exactly one Indico instance, because a token is only valid at
the instance that issued it, and it refuses to start if `INDICO_TOKEN` is set,
so a shared token can never be served to every caller. Run one server per
instance.

To run the end-to-end tests against a real instance, see `tests/integration/`
(`pixi run test-slow`).
<!-- --8<-- [end:http-server] -->

<!-- --8<-- [start:usage] -->

## Usage examples

```python
# Events in the next month (default instance)
search_category_events(from_date="2025-04-01", to_date="2025-04-30")

# Events in a specific category on CERN Indico
search_category_events(category_id=72, instance="cern")

# First page of contributions for a meeting
get_event_contributions(event_id=1234567, instance="cern")

# Built-in event minutes appear in the note field (note.html contains HTML)
get_event_details(event_id=1574842, instance="cern")

# Omit minutes from the event and all nested contributions
get_event_details(event_id=1574842, include_notes=False, instance="cern")

# Category-wide contribution listings omit minutes unless explicitly requested
get_category_contributions(category_id=72, include_notes=True, instance="cern")

# Continue with paging using `next_offset`
get_event_contributions(event_id=1234567, limit=100, offset=0, instance="cern")

# Full session/agenda structure of a conference
get_event_sessions(event_id=9876543, instance="su")

# Full-text search
search_events_by_keyword("dark matter", instance="cern")

# Navigate the category hierarchy
list_category_info(category_id=0, instance="su")

# First page of attachments for an event
list_event_attachments(event_id=1234567, instance="cern")

# Continue with paging using `next_offset`
list_event_attachments(event_id=1234567, limit=100, offset=0, instance="cern")

# List attachments for a specific contribution
list_event_attachments(event_id=1234567, contribution_id=42, instance="cern")

# Download a file (URL from list_event_attachments output)
download_attachment(download_url="https://indico.cern.ch/event/.../file.pdf")
```

<!-- --8<-- [end:usage] -->

<!-- --8<-- [start:how-it-works] -->

## How it works

The server uses the
[Indico HTTP Export API](https://docs.getindico.io/en/stable/http-api/)
(`/export/`) with `detail=contributions` and `detail=sessions` query parameters
to retrieve structured agenda data. Authentication uses a standard
`Authorization: Bearer <token>` header. The `/api/` endpoints in Indico are
write-only (POST); all read operations go through `/export/`.

File attachments are discovered via the `folders` structure included in the
export API response, which provides direct download URLs, filenames, content
types, and sizes. Downloads are authenticated with the same Bearer token and
saved locally (to a temp directory by default, or a specified path). Maximum
file size is 100 MB.

Built-in minutes are separate from file attachments. When present, a normalized
`note` object is included in event details, contributions, and session blocks;
its `html` field contains the formatted minutes. Use `get_event_details` for
event minutes, `get_event_contributions` for contribution minutes, and
`get_event_sessions` for session-block and nested contribution minutes. Category
event listings omit event notes to keep results compact. Availability depends on
what the instance exports and the caller can access.

Notes contain `html` (unchanged export HTML), `url`, and `modified` (the
export's `modified_dt` timestamp), when available. The export's numeric `user`
ID and other fields are omitted. Missing or null fields and empty note objects
are omitted. HTML is passed through without sanitization or conversion;
consumers that render it should apply their own HTML sanitization.

`include_notes` defaults to `True` on those three detailed tools; set it to
`False` to omit notes throughout the returned structure, including nested
contributions. `get_category_contributions` defaults to `include_notes=False` to
keep category-wide results compact, with explicit opt-in using `True`. Note
inclusion is independent of `include_attachments`. This controls the MCP output;
it does not exclude notes from Indico's underlying export response.
<!-- --8<-- [end:how-it-works] -->

<!-- --8<-- [start:privacy] -->

## Data Sensitivity & Privacy

Indico agendas and their attachments may contain **sensitive or confidential
information** — internal meeting minutes, unpublished research results,
restricted-access talks, personnel matters, and similar content.

### What gets sent to the LLM provider

When an AI assistant calls tools such as `get_event_details`,
`get_event_contributions`, `get_event_sessions`, or `list_event_attachments`,
the returned data (including built-in minutes, titles, abstracts, speaker names,
and descriptions) is forwarded to the underlying language model. If you are
using a cloud-hosted LLM provider (e.g. Anthropic Claude, OpenAI GPT), **this
data leaves your local machine** and is processed by the provider according to
their data-handling policies.

Similarly, when `download_attachment` is used and the AI reads the downloaded
file, the file content is forwarded to the LLM provider.

**Before processing agenda data with an AI assistant:**

- Check whether the event or category is internal or access-restricted.
- Verify your organisation's data-handling and AI-usage policies.
- For confidential or proprietary material, prefer a locally-hosted LLM.
- Attachments with `is_protected: true` in `list_event_attachments` output are
  explicitly access-restricted by the owner — require explicit user approval
  before downloading or summarising them.

### Token and access control

The Indico API token grants read (and optionally write) access to the instance.
Apply the **principle of least privilege**:

- Use a **read-only** token (`Classic API` read scope) unless write access is
  explicitly needed.
- Do not store tokens in version-controlled files (use `.env`, which is excluded
  by `.gitignore`).
- Rotate tokens if they are accidentally exposed.

### Room booking

The `book_room` tool creates **real reservations** immediately. Always confirm
all booking details with the user before calling `book_room` with
`dry_run=False`, and never retry automatically on network failures — each retry
may create a duplicate booking.
<!-- --8<-- [end:privacy] -->

## Contributing

Feature requests and bug reports are welcome. Contributions are especially
encouraged from Indico users who can test new functionality against a real
instance before submitting a pull request — the Indico API has enough
instance-to-instance variation that untested changes are hard to review
reliably.

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up a development
environment, run the tests, and get a pull request merged.

Substantial contributions will be recognised by adding the contributor as an
author.

## Contributors

Everyone who contributes is credited here, following the
[all-contributors](https://allcontributors.org) specification
([emoji key](https://allcontributors.org/docs/en/emoji-key)).

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/cohm"><img src="https://avatars.githubusercontent.com/u/7143813?v=4&size=80" width="80px" height="80px" alt="Christian Ohm"/><br /><sub><b>Christian Ohm</b></sub></a><br /><a href="https://github.com/cohm/indico-mcp/commits?author=cohm" title="Code">💻</a> <a href="https://github.com/cohm/indico-mcp/commits?author=cohm" title="Documentation">📖</a> <a href="#maintenance-cohm" title="Maintenance">🚧</a> <a href="https://github.com/cohm/indico-mcp/pulls?q=is%3Apr+reviewed-by%3Acohm" title="Reviewed Pull Requests">👀</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://github.com/The-Ludwig"><img src="https://avatars.githubusercontent.com/u/31670556?v=4&size=80" width="80px" height="80px" alt="Ludwig Neste"/><br /><sub><b>Ludwig Neste</b></sub></a><br /><a href="https://github.com/cohm/indico-mcp/commits?author=The-Ludwig" title="Code">💻</a> <a href="https://github.com/cohm/indico-mcp/commits?author=The-Ludwig" title="Documentation">📖</a></td>
      <td align="center" valign="top" width="14.28%"><a href="http://gordonwatts.wordpress.com"><img src="https://avatars.githubusercontent.com/u/1778366?v=4&size=80" width="80px" height="80px" alt="Gordon Watts"/><br /><sub><b>Gordon Watts</b></sub></a><br /><a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Code">💻</a> <a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Documentation">📖</a> <a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Tests">⚠️</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->

<!-- ALL-CONTRIBUTORS-LIST:END -->

## License

Copyright (c) 2026 Christian Ohm. MIT License — see the [LICENSE](LICENSE) file.

Indico itself is also
[MIT licensed](https://github.com/indico/indico/blob/master/LICENSE), so this
can perhaps be absorbed into that repository.
