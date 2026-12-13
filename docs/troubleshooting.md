---
icon: lucide/life-buoy
---

# Troubleshooting

## Run `whoami` first

When a call fails or returns less than you expected, ask the agent to run
[`whoami`](tools.md#whoami). It costs one or two small requests and answers the
questions behind most failures: which instance, whose token, where the token
came from, and whether the export API accepts it. A token created with only the
"Everything" scopes, for example, gives something like this:

```json
{
  "instance": "default",
  "base_url": "https://indico.cern.ch",
  "token_source": "environment",
  "user_id": "123456",
  "name": "Ada Lovelace",
  "export_api": "insufficient_scope",
  "next_step": "The token lacks the 'read:legacy_api' scope every read needs: use a 'Classic API' token. Set INDICO_TOKEN to a 'Classic API' token created at https://indico.cern.ch/user/tokens/."
}
```

- `token_source: none` while you expected a token: the variable is not set in
  the server's environment, or the client is still running an old server
  process. Restart the MCP client after editing `.env`.
- `name` and `email` missing with a token in use: the token may not read
  `/api/user/` (it lacks `read:user` and `read:everything`). That alone is
  harmless over stdio.
- `export_api` other than `ok`: follow `next_step`. `insufficient_scope` and
  `token_rejected` are token problems; `forbidden` means the token's owner may
  not read the export; `unavailable` (Indico down or rate-limiting) may pass on
  a retry; `error` is a lasting failure, and `next_step` quotes Indico's error.

## Error categories

A failed tool call is an MCP tool error (`isError: true`) whose text starts with
a category in brackets and goes on to say what to do next:

```text
[not_found] Event 1 not found or not accessible. Check the ID with find_events_by_title or search_category_events.
```

The categories are stable, so clients, gateway audits and log queries can count
failures by category without parsing the prose. The same category appears as
`error_category` on the server's `tool.call` log line in HTTP mode.

| Category               | Meaning                                                                                                                                                                                                                                                                              | What to do                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------- |
| `not_found`            | The ID, name or endpoint does not exist on this instance                                                                                                                                                                                                                             | Check the ID (`search_categories`, `find_events_by_title`); for an `/api/` endpoint, see below            |
| `invalid_argument`     | The arguments passed the schema but cannot be served as given, including an `instance` that is not configured                                                                                                                                                                        | Read the message and change the arguments (`list_instances` names the instances); do not repeat unchanged |
| `auth_required`        | The content needs a token and none was sent                                                                                                                                                                                                                                          | Configure a token (stdio) or send one (HTTP)                                                              |
| `token_rejected`       | Indico refused the token: invalid, expired or revoked                                                                                                                                                                                                                                | Create a new token, or re-link the account at your gateway                                                |
| `insufficient_scope`   | The token is valid but lacks the scope the request needs                                                                                                                                                                                                                             | Add the scope named in the message, usually `read:legacy_api`; see [Tokens](configuration.md#tokens)      |
| `forbidden`            | Indico refused the token's owner access to this content                                                                                                                                                                                                                              | Ask the content's owner for access, or check the token's scopes; repeating will not help                  |
| `upstream_unavailable` | Indico could not be reached, a gateway in front of it answered 502, 503 or 504, or Indico did not answer within `INDICO_REQUEST_TIMEOUT` ("Indico at <url> did not answer within 60 s."; for a file, "The file at <url> was too slow to fetch: Indico did not send it within 60 s.") | Retry after a few seconds (reads were already retried once)                                               |
| `rate_limited`         | Indico answered 429, or this server's concurrency limit was reached                                                                                                                                                                                                                  | Retry after a pause (the message gives Indico's `Retry-After` when there is one)                          |
| `too_large`            | A record or file is over a size limit                                                                                                                                                                                                                                                | Use paging, or open the file's URL in a browser                                                           |
| `upstream_error`       | Indico failed in a way a retry will not fix: its own HTTP 500 (or another 5xx), or a success whose body is not JSON                                                                                                                                                                  | Read the message; report it if it persists. Not retried                                                   |

`upstream_unavailable` and `rate_limited` are transient. For the four
token-related categories, run `whoami` before anything else.

In HTTP mode some failures happen before any tool runs and are HTTP statuses,
not tool errors: 401 for a missing or refused token and 503 when Indico cannot
be reached for the token check. See
[Bearer verification](http-deployment.md#bearer-verification).

## Common Indico pitfalls

### `insufficient_scope` on every call

The token has no `read:legacy_api` scope. This is almost always a token created
with only the **Everything** scopes, which sound broader but are refused by
Indico's export API, which nearly every tool uses. Create a token with **Classic
API (read only)** ticked. `whoami` shows `export_api: insufficient_scope` in
this case.

### Errors from the web endpoints

Three tools call Indico web endpoints, which an older or locked-down Indico may
not offer. Each tool handles a missing or refusing endpoint in its own way:

- `list_category_info` calls `/category/<id>/info`. A 404 means the category
  does not exist:
  `[not_found] Category 42 not found; use search_categories to find the ID.` A
  403 gives
  `Category 42 is protected or the token lacks access (category info needs a token with the read:everything scope).`,
  as `[forbidden]`, or as `[auth_required]` with no token. Without a token,
  Indico often answers a protected category with its login page, which the tool
  reports as
  `[auth_required] Indico returned an HTML page instead of JSON for endpoint 'category/42/info', probably a login page. ...`.
- `list_category_info` falls back to the export API, with no error, in two
  cases. It returns only `event_count`, counted among the first 100 events, and
  `event_count_is_lower_bound: true` when a second read finds visible events
  past them. When Indico's 403 says the token lacks a scope, which is what a
  Classic API token without `read:everything` gets on this route (or when Indico
  sends its login page to a request with a token), the note begins "Full
  category metadata needs a token with the read:everything scope; event_count
  counts only the events this token can see." On a 405 it begins "Full category
  metadata not available on this instance." When the flag is set, the note goes
  on "Only the first 100 events were read and the category has more, so
  event_count is a lower bound." With `event_count: 0` it goes on "Indico's
  export answers the same for a category that does not exist, one this token
  cannot read and an empty one, so category 42 may not exist or may be
  protected. Check the ID with search_categories." If the read past the first
  100 fails, the count is still returned, and the note says "Could not check for
  events past the first 100 (...), so event_count may be a lower bound." Every
  note ends "Use search_category_events to list events."
- `search_events_by_keyword` calls `/search/api/search`. On a 403, 404 or 405 it
  switches to the export title search without reporting anything, and returns
  the same records as `find_events_by_title`. An error you see then comes from
  the export call and names it, for example
  `[not_found] Indico has no export resource 'event/search/ICHEP%202024' (HTTP 404). ...`.
- `search_categories` calls `/category/search` and has no fallback. A 404 or 405
  reads `[not_found] Indico has no endpoint 'category/search' (HTTP 404). ...`
  and a 403 reads
  `[forbidden] Indico denied access to endpoint 'category/search' (HTTP 403): the token's owner may lack permission. ...`.
  When the 403 says the token lacks a scope (a Classic API token without
  `read:everything`), it reads
  `[insufficient_scope] Indico rejected the token: insufficient_scope: <Indico's description>. ...`,
  followed by how to get a working token. `browse_category` and
  `list_category_info` also walk the category tree.

The text "The endpoint is absent on this Indico version, or its REST API is
disabled." is added only to a 404 or 405 from an endpoint under `/api/`. Of the
tools, only `book_room` (`/api/roomBooking/bookRoom.json`) can return it.

### Protected categories and events

`search_categories` marks protected categories with `is_protected: true`. Their
events, and protected events elsewhere, are only visible to a token whose owner
may see them:

- With no token, Indico answers 401 or 403, or sends its login page instead of
  JSON, and the tool reports `[auth_required]`.
- With a token whose owner lacks access, the tool reports `[forbidden]`, or
  `[not_found]` when the export simply leaves the event out ("not found or not
  accessible").
- Protected categories on the web endpoints (`search_categories`,
  `list_category_info`) and protected category attachments also need
  `read:everything` on the token. Event attachments are fetched through the
  export API, so the Classic API scope covers them.

### Legacy contribution IDs

Contribution IDs are numbered within their event. Events imported from old
Indico versions can have string IDs such as `s5t3` instead of numbers. Pass a
contribution ID to `list_event_attachments` exactly as a listing returned it,
string or number. In `get_category_contributions` results, which span events,
identify a contribution by `event_id` and `id` together.

### Room tools find nothing

Room locations are Indico's room booking site names and must match exactly; the
API cannot list them. Room discovery reads reservation history, which needs a
token with `read:legacy_api` that may see the site's bookings; without one the
room tools fail with `[auth_required]`. See [Rooms](configuration.md#rooms).

When `discover_rooms` cannot scan any location it saves nothing and fails with
the first location's error, so a failed run never leaves a catalogue that hides
`INDICO_ROOM_LOCATIONS`. With nothing configured and no catalogue,
`list_room_locations` returns an empty list whose `next_step` says what to do.

### HTTP mode refuses to start

- "unset INDICO_TOKEN": a token is set in the environment or in a `.env` file in
  the working directory. HTTP mode uses each caller's token only.
- "serves exactly one Indico instance": `INDICO_INSTANCES` lists more than one.
  Run one server per instance.

### Every HTTP request gets 503

The token check at `<base_url>/api/user/` cannot reach Indico, or Indico answers
with a redirect or something other than JSON. Check `INDICO_BASE_URL` (scheme,
host, no extra path) and the pod's egress to Indico. The server log names the
cause; the 503 body is generic.
