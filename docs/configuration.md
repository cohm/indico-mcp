---
icon: lucide/settings
---

# Configuration

indico-mcp is configured through `INDICO_*` environment variables and a few
command-line flags. At startup the server also reads `.env` from the directory
it is started in (copy `.env.example` to start one). Only that directory is
read: a `.env` in a parent directory, or next to the installed package, is
ignored. Variables already set in the environment win over the file.

## Environment variables

### Single instance

| Variable                | Required | Description                                                         |
| ----------------------- | -------- | ------------------------------------------------------------------- |
| `INDICO_BASE_URL`       | yes      | The instance's URL, e.g. `https://indico.cern.ch`                   |
| `INDICO_TOKEN`          | no       | API token (stdio only). Without one, only public content is visible |
| `INDICO_ROOM_LOCATIONS` | no       | Comma-separated room booking site names, see [Rooms](#rooms)        |

```bash
INDICO_BASE_URL=https://indico.fysik.su.se
INDICO_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

The instance is called `default` in tool arguments and `list_instances`.

### Multiple instances

Set `INDICO_INSTANCES` and the single-instance variables are ignored. For each
name in the list, set `INDICO_<NAME>_URL` and optionally a token and room
locations, with `<NAME>` upper-cased:

| Variable                       | Required | Description                                                              |
| ------------------------------ | -------- | ------------------------------------------------------------------------ |
| `INDICO_INSTANCES`             | yes      | Comma-separated names (letters, digits, `-` and `_` only)                |
| `INDICO_DEFAULT`               | no       | Instance used when a tool gets no `instance`; defaults to the first name |
| `INDICO_<NAME>_URL`            | yes      | That instance's URL                                                      |
| `INDICO_<NAME>_TOKEN`          | no       | That instance's token (stdio only)                                       |
| `INDICO_<NAME>_ROOM_LOCATIONS` | no       | That instance's room booking site names                                  |

```bash
INDICO_INSTANCES=cern,su
INDICO_DEFAULT=su

INDICO_CERN_URL=https://indico.cern.ch
INDICO_CERN_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

INDICO_SU_URL=https://indico.fysik.su.se
INDICO_SU_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

Startup fails with a message naming the problem if a listed instance has no URL,
a name has other characters, or `INDICO_DEFAULT` is not in the list. Tools
refuse an `instance` that is not configured and list the valid names.

### Other variables

| Variable                 | Default         | Description                                                                                                                                                                                                                                                                                         |
| ------------------------ | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `INDICO_ROOMS_CACHE_DIR` | `~/.indico_mcp` | Where `discover_rooms` saves `<instance>_rooms.json` (stdio)                                                                                                                                                                                                                                        |
| `INDICO_REQUEST_TIMEOUT` | `60`            | Seconds one Indico request may take in all: a read with its retry and whole body, or a download with its whole body. Must be a positive number; the server refuses to start otherwise. A gateway's per-tool timeout should exceed it by at least 5 s ([HTTP deployment](http-deployment.md#limits)) |

The live tests read `INDICO_E2E_URL` and `INDICO_E2E_TOKEN`; see
[Contributing](contributing.md).

## Command-line options

| Option             | Default     | Description                                                                                       |
| ------------------ | ----------- | ------------------------------------------------------------------------------------------------- |
| `--transport`      | `stdio`     | `stdio` for a local, single-user server; `http` for a shared streamable-HTTP server               |
| `--host`           | `127.0.0.1` | HTTP bind address                                                                                 |
| `--port`           | `8000`      | HTTP port                                                                                         |
| `--read-only`      | off         | Hide `book_room` and the tools that write to local disk (`download_attachment`, `discover_rooms`) |
| `--auth-cache-ttl` | `60`        | HTTP mode: seconds a successful token check is cached (accepts fractions)                         |

`--host`, `--port` and `--auth-cache-ttl` have no effect over stdio. The MCP
endpoint over HTTP is `/mcp`; see [HTTP deployment](http-deployment.md).

## Tokens

Create a personal token at `<instance>/user/tokens/` (on indico.cern.ch,
<https://indico.cern.ch/user/tokens/>; in the menus, **My Profile → Personal
Tokens**). Give it a name, tick its scopes, and copy the token, which starts
with `indp_`. The scopes Indico offers, by the labels on that page:

| Label on `/user/tokens/`     | Scope              | What indico-mcp needs it for                                                 |
| ---------------------------- | ------------------ | ---------------------------------------------------------------------------- |
| Classic API (read only)      | `read:legacy_api`  | Every read tool. Required                                                    |
| Classic API (write only)     | `write:legacy_api` | `book_room`, together with `read:legacy_api`                                 |
| User information (read only) | `read:user`        | Lets `whoami` name the token's owner                                         |
| Everything (only GET)        | `read:everything`  | Protected content on Indico's web endpoints (below); also covers `read:user` |
| Everything (all methods)     | `full:everything`  | Not needed                                                                   |

For reading, tick **Classic API (read only)**, and add **Everything (only GET)**
if you need protected categories, keyword search or protected category
attachments. Add **Classic API (write only)** only if you want to book rooms;
booking needs it in addition to **Classic API (read only)**, not instead of it.
A read-only token that leaks cannot create bookings.

Almost every read goes through Indico's HTTP export API (`/export/…`), and
Indico accepts exactly the `read:legacy_api` scope there. The "Everything"
scopes sound broader but do not include it, so a token with only those is
refused on every export call with an OAuth `insufficient_scope` error, which the
tools report as `[insufficient_scope]`. This is the most common setup mistake.

"Classic API" does not mean deprecated. It is Indico's name for the export API,
and a bearer token with that scope is the current way to call it. The deprecated
mechanism is the old HTTP API _key_, a separate, shorter credential under **My
Profile → HTTP API**, which this server does not use.

A few tools call Indico web endpoints instead of the export API, and for
protected content those need `read:everything`:

- `search_categories` (`/category/search`) and `list_category_info`
  (`/category/<id>/info`), which falls back to the export, with only an event
  count, when the info endpoint refuses the token's scope.
- `search_events_by_keyword` (`/search/api/search`), which falls back to the
  export title search when the search API refuses the token.
- `get_attachment_content` and `download_attachment`, for attachments of a
  category, which have no export route. Event attachments go through the export
  API's file route, so `read:legacy_api` covers protected ones.

In HTTP mode the token is also checked against `/api/user/`, which needs
`read:user` or `read:everything`; see [HTTP deployment](http-deployment.md).

Run [`whoami`](tools.md#whoami) after setting a token: it reports the owner (if
the token may read it) and whether the export API accepts the token, and its
`next_step` says what to fix.

## Modes

The server runs in one of four modes, from `--transport` and `--read-only`. Each
hides some tools, and the server instructions sent to the client are rebuilt so
they never mention a hidden tool.

| Mode                | Tokens from          | Instances  | Hidden tools                                                        |
| ------------------- | -------------------- | ---------- | ------------------------------------------------------------------- |
| stdio               | environment          | any number | `get_attachment_content`                                            |
| stdio `--read-only` | environment          | any number | `book_room`, `download_attachment`, `discover_rooms`                |
| HTTP                | each caller's bearer | exactly 1  | `download_attachment`, `discover_rooms`; `book_room`'s `booked_for` |
| HTTP `--read-only`  | each caller's bearer | exactly 1  | `book_room`, `download_attachment`, `discover_rooms`                |

Why each is hidden:

- `book_room` is the only tool that changes Indico. `--read-only` removes it.
- `download_attachment` and `discover_rooms` write files on the machine running
  the server. That is fine for a local stdio server, but on a shared server the
  files land where the caller cannot reach them, and `save_to` would let a
  caller write anywhere the server can. `get_attachment_content` takes
  `download_attachment`'s place and returns the file (up to 700 KB) inside the
  response instead. Over HTTP the room tools also never read a rooms catalogue,
  which one server would share across every caller; they use
  `INDICO_ROOM_LOCATIONS` and live lookups.
- `booked_for` books on behalf of another user. Over HTTP the caller's own token
  is the identity, so the server does not offer it.

The full per-tool list is in the [tools reference](tools.md).

## Rooms

The room tools need Indico's room booking **site names**, such as
`"AlbaNova Main Building"` or `"CERN"`. The API cannot list them; look them up
as the location headings in the instance's room booking pages, and configure
them:

```bash
INDICO_ROOM_LOCATIONS=Main Building,Building 40           # single instance
INDICO_SU_ROOM_LOCATIONS=AlbaNova Main Building,Albano Building 3
```

Over stdio (without `--read-only`) you can then ask the agent to run
[`discover_rooms`](tools.md#discover_rooms) once. It scans the reservation
history at each configured site and saves a catalogue to
`~/.indico_mcp/<instance>_rooms.json` (or `INDICO_ROOMS_CACHE_DIR`). After that
`search_rooms` finds rooms by partial name across every site without a
`location`. Rooms that were never booked are still found through Indico's
room-name search, so discovery does not have to be complete. Re-run it now and
then, or when rooms are added; the agent offers to run it when a room question
comes up and there is no catalogue yet.

Reading reservations needs a token with `read:legacy_api` that may see the
site's bookings. In HTTP mode and with `--read-only`, pass `location` to the
room tools or rely on `INDICO_ROOM_LOCATIONS` through `list_room_locations`.
