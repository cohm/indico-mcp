---
icon: lucide/history
---

# Changelog

GitHub generates each release's list of merged pull requests (see
`.github/release.yml`). This page holds what that list does not say: changes an
existing MCP client or deployment has to adapt to. Copy the section for a
release into the top of its GitHub release body.

## Unreleased

- `get_attachment_content` returns files inline up to 700 KB, down from 2 MB. A
  larger file comes back as metadata with the URL to open in a browser. MCP
  clients refuse a streamed response over 1 MiB by default, so larger files
  could fail instead (#67).

## 0.1.0 (2026-12-13)

0.1.0 is the first release on PyPI and conda-forge. Anyone who ran the server
from a git checkout before it should read the breaking changes below; the tool
outputs changed shape in #20, #21 and #22.

### Breaking changes to tool results

- Every listing tool (`search_categories`, `find_events_by_title`,
  `browse_category`, `get_category_contributions`, `search_category_events`,
  `get_event_contributions`, `get_event_sessions`, `search_events_by_keyword`,
  `list_event_attachments`, `search_rooms`, `find_available_rooms`,
  `get_room_reservations`) used to return a bare list and now returns one
  envelope, `{items, total?, offset, truncated, next_offset?, note?}`. The
  nested `pagination` object is gone: `pagination.has_more` is now `truncated`,
  `pagination.next_offset` is now `next_offset`, and `returned` and `limit` were
  dropped.
- Listings used to return everything; they now return one page. Follow
  `next_offset` for more. A page is also cut at 50,000 bytes of JSON, and then
  `truncated` is true and `note` names the offset to continue from.
- Some default `limit`s are lower: `get_event_contributions` from 200 to 50, and
  `get_category_contributions` from 200 to 100 (its `limit` used to count events
  and now counts contributions). `search_rooms`, `find_available_rooms` and
  `get_room_reservations` had no limit and now return 50 by default.
- `get_event_details` used to return all contributions; it now returns the first
  20 by default. Set `contribution_limit` (0 to 200) to change that, or page
  with `get_event_contributions`. `get_event_sessions` returns 20 session blocks
  by default.
- Renamed fields: `size` is now `size_bytes` (attachments,
  `download_attachment`, `get_attachment_content`); a contribution's `duration`
  is now `duration_minutes`; `list_category_info`'s export fallback's `count` is
  now `event_count`.
- `list_category_info` no longer returns `description` or `url`. It used to read
  the REST API's category record and now reads Indico's `/category/<id>/info`.
- Contributions report their session as `session_title`. Indico 3 exports the
  session's title, which used to land in `session_id`. Contributions also gain
  `type` and `url`.
- `book_room` returns
  `{dry_run, booking: {room_id, start, end, reason, booked_for?}, reservation_id?}`.
  The dry run used to return `{dry_run, would_book: {room_id, from, to, ...}}`.
  A live booking used to return Indico's raw reply
  (`{"results": {"reservationID": ...}}`); it now returns `reservation_id` at
  the top level, and includes the raw reply (`indico_response`) only when it
  carries no reservation ID.
- When no locations are known, `list_room_locations` used to fail; it now
  returns `locations: []` with a `next_step`.
- `discover_rooms` used to return a text summary and now returns an object,
  `{cache_path, room_count, locations: [{location, room_count}], errors}`.
- IDs are integers (`"1291157"` is now `1291157`). A contribution ID from an
  event imported from an early Indico version stays a string (`"s5t3"`).
- Times carry their UTC offset: `"2024-07-22T19:00:00 (Europe/Zurich)"` is now
  `"2024-07-22T19:00:00+02:00"`. Empty strings and null fields are left out.

### Breaking changes to tool arguments

- `limit` and `offset` are bounded in each tool's input schema. A value outside
  the bounds used to be clamped and is now a schema error. Most listings allow
  `limit` up to 200 (`MAX_LIMIT`); `find_events_by_title` and
  `search_events_by_keyword` allow up to 100. `offset` allows up to 100000.
- `from_date` and `to_date` must be `YYYY-MM-DD`. Times and datetimes are
  checked the same way, and `book_room` and `get_room_reservations` refuse a
  datetime with a UTC offset. A malformed value is refused before any request to
  Indico.

### Breaking changes to errors

- A failed tool call is an MCP tool error whose text starts with a category in
  brackets, such as
  `[not_found] Event 999999999 not found or not accessible. ...`. The categories
  are listed in [Troubleshooting](troubleshooting.md#error-categories). Clients
  that matched on the old error text need updating.

### Breaking changes to deployment

- The server reads `.env` only from the directory it is started in, and
  variables already set in the environment take precedence over the file (#43).
  It used to search upward from the installed module's directory, so a source
  checkout found the repository's `.env` from any working directory. An MCP
  client that starts the server in another directory (Claude Desktop, for
  example) has to set the server's `cwd`, or pass the variables in the `env`
  block of its server configuration.
- One Indico request may now take up to `INDICO_REQUEST_TIMEOUT` seconds in
  total (default 60), its retry and whole body included (#38). A gateway's
  per-tool timeout must be above `INDICO_REQUEST_TIMEOUT` plus 5 s, for example
  `timeout_seconds: 90` with the default. A 30 s gateway timeout cuts calls off
  before the server can report why. See
  [HTTP deployment](http-deployment.md#limits).

### Install requirements

- fastmcp 4.2.0 or later (it was 4.0.4) (#39).
- The pixi environments need glibc 2.34 or later on Linux, because fastmcp 4.2
  depends on `caio` 0.12, which requires it (#39). The Helm chart's pixi image
  has glibc 2.35.
- The server's HTTP client is httpx2, which the MCP SDK already uses. httpx is
  no longer a dependency (#54).
- `tzdata` is a dependency, so event times keep their UTC offset where the
  operating system has no timezone database, such as Windows and slim container
  images (#55).

### New

- `get_event_zoom_info` finds Zoom links and labelled passcodes in an event's
  description and its category calendar entry (#48).
- HTTP transport (`--transport http`) for shared deployments. Each request
  carries the caller's own Indico token, which is checked against Indico before
  any tool runs. See [HTTP deployment](http-deployment.md).
- `--read-only` hides `book_room` and the tools that write to local disk.
- `whoami` reports which Indico user the server acts as and whether Indico
  accepts its token.
- `get_attachment_content` returns a file's contents inline, for HTTP mode and
  `--read-only`, where `download_attachment` is hidden.
- Concurrent tool calls are limited per caller (4) and per server process (16).
- `INDICO_REQUEST_TIMEOUT` (default 60 s) bounds one Indico request in total
  (#38). Each step has its own timeout: 5 s per connect step and 45 s per wait
  for data (both were 30 s). Reads of Indico's JSON endpoints are retried once
  after a connection reset, as after a failed connect. Attachment downloads are
  never retried.
- A Helm chart in `charts/indico-mcp`. See [Deploying with Helm](helm.md).
- Windows is supported and tested in CI, both with pixi and with a uv install
  (#58). `discover_rooms` can refresh an existing rooms cache on Windows (#56),
  and `download_attachment` saves files under names Windows accepts (#57).

### Attachment downloads

- Protected event attachments download with a Classic API token. With a token,
  `download_attachment` and `get_attachment_content` fetch an event attachment
  from Indico's Classic API file export first, and from its display URL only
  when the export answers HTTP 400 (a token with only the "Everything" scopes).
- Anonymous callers, and category attachments, use the attachment's display URL.
- An HTML answer without `Content-Disposition`, or a redirect through Indico's
  login page, is reported as `[auth_required]` with the URL to open in a
  browser.
- Download URLs must match the configured instance's scheme as well as its host
  and port.
- A refused download names the scope the refusing URL checks: `read:legacy_api`
  for the export, `read:everything` for an attachment's display URL.
- The server no longer instructs the assistant to ask again before reading
  relevant protected attachments for a meeting lookup or summary you request.
  Indico access controls and client approvals still apply (#47).

### Other changes to tool results

- `list_category_info` falls back to the export API when Indico's 403 says the
  token lacks the `read:everything` scope (`insufficient_scope`), as a Classic
  API token gets. The fallback counts at most the first 100 events, and the new
  optional field `event_count_is_lower_bound` is `true` when visible events
  exist past them (#41).
- `search_events_by_keyword`'s fallback to the export title search returns full
  event records, the same as `find_events_by_title`, most recent first (#41).
- `get_category_contributions` orders events that start at the same time by
  event ID, so its pages keep one order across calls. When 50 or more events
  share one start time, the page that reads them has `truncated: true`, no
  `total`, and a `note` naming that start time, as some of those events may be
  missing or repeated (#45).
- `find_events_by_title`, `search_category_events` and
  `search_events_by_keyword` page through Indico's own order. A page with more
  to come adds a sentence to its `note` saying that events tied in that order
  can be repeated or skipped where pages meet (#45).

### Known issues

- On indico.cern.ch, `find_available_rooms`, `search_rooms` without a rooms
  cache, `discover_rooms`, and `get_room_reservations` with `limit` of 100 or
  more fail with HTTP 400: Indico refuses reservation exports of more than 100
  records, and these tools ask for more (#53).

### Helm chart version

`indicoMcp.version` defaults to `"0.0.0"` in the chart's `values.yaml`.
`tbump 0.1.0` rewrites it to `"0.1.0"`, along with the chart's `version` and
`appVersion`, so the chart released with 0.1.0 installs 0.1.0. Pods install that
version from conda-forge, so they fail to start until the conda-forge package
for 0.1.0 is published.
