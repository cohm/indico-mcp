# indico-mcp — Contributor Guide

MCP server that exposes the [Indico](https://getindico.io/) meeting agenda
system (categories, events, contributions, attachments, room booking) as tools
for LLMs. Built on [FastMCP](https://gofastmcp.com) and `httpx2`.

## Architecture

Two transport modes (`--transport`):

```
# stdio (default; local, single user)
LLM <--MCP/stdio--> indico-mcp <--HTTPS, token from INDICO_*TOKEN--> Indico instance(s)

# http (shared, many users, e.g. behind an MCP gateway)
MCP client --Authorization: Bearer <caller's Indico token>--> indico-mcp /mcp
                                                                  |
                                       IndicoTokenVerifier: GET /api/user/ (cached)
                                                                  |
                                         Indico, with the caller's own token
```

**stdio:** tokens come from the environment (`INDICO_TOKEN`, or
`INDICO_<NAME>_TOKEN` per instance). Several instances can be configured at
once; tools take an optional `instance` argument.

**http:** the server holds no Indico token. Each request carries the caller's
own token, which `auth.py::IndicoTokenVerifier` checks against Indico's
`/api/user/` before any tool runs (401 if refused, 503 if Indico is down).
`configure_http_mode()` enforces exactly one instance and no environment token,
hides the tools that write to the server's disk (`local-files` tag) in favour of
`get_attachment_content` (`inline-files` tag), and hides `book_room`'s
`booked_for` argument through a tool transform.

**`--read-only`** (either transport) hides `book_room` (`write` tag) and the
`local-files` tools. The server instructions are rebuilt so they never name a
hidden tool.

## Project layout

```
src/indico_mcp/
  server.py   FastMCP app, all tools, instructions, lifespan, CLI (main)
  client.py   IndicoClient: export/api/get/post_form/download, one error helper
  auth.py     IndicoTokenVerifier and the outage-to-503 middleware (HTTP mode)
  config.py   Config/InstanceConfig from INDICO_* environment variables
  errors.py   error categories and IndicoToolError ("[category] message")
  limits.py   CallerConcurrencyLimit: concurrent tool calls per caller and in all
  observability.py  JSON log lines, X-Request-ID binding, access and tool.call lines
  models.py   normalize_* helpers that flatten Indico's export JSON, and the
              pydantic result models every tool returns
tests/
  conftest.py            clears INDICO_* per test, resets server mode, --runslow
  _servers.py            run ASGI apps on loopback ports
  test_*.py              unit tests (respx mocks, FakeClient stand-ins)
  test_http_transport.py HTTP mode end to end against a stand-in Indico
  integration/           live tests against a real Indico (marked slow)
docs/                    zensical site; some pages include README.md sections
```

## Tool registration pattern

Every tool is a module-level `async def` in `server.py`, decorated with
`@app.tool(annotations=...)`. Its docstring is the tool description the model
sees (first line: a one-line summary), and its `Annotated[..., Field(...)]`
parameters become the input schema, with bounds and formats in the schema
(`ge`/`le` on `limit`/`offset`, `date`/`time`/`NaiveDatetime` types). Its return
annotation is a pydantic model from `models.py`, which gives the tool its
`outputSchema`, `structuredContent` and JSON text block; a list is returned in
the shared `ListResult[...]` envelope: take `limit`/`offset` with
`_limit_field`/`_offset_field` and build the envelope with `_page(...)`, which
cuts the page to `MAX_RESULT_BYTES` and writes the continuation note. Cap any
upstream read too (`limit=` on the export), so no call fetches without bound.
Tools get a client with `_client(instance)` and turn an `IndicoError` into a
categorised tool error with `_tool_error(e)`; a failure the tool finds itself
raises `IndicoToolError(msg, category=...)` (categories in `errors.py`). The
caller sees `[category] message`, and the message says what to do next:

```python
@app.tool(annotations=_reader("Get event details"))
async def get_event_details(
    event_id: Annotated[int, Field(description="Indico event ID.")],
    instance: Annotated[str | None, _instance_field()] = None,
) -> EventDetails:
    """Get full metadata for an event, including all contributions."""
    client = _client(instance)
    try:
        data = await client.export(f"event/{event_id}", detail="contributions")
    except IndicoError as e:
        raise _tool_error(e) from e
    ...
```

`_reader(title)` is the annotation for a read-only tool; a tool that writes
spells out `ToolAnnotations` with all four hints. `tests/test_tool_contract.py`
checks every tool's annotations, schemas and description against `tools/list`.

Tag tools that write to local disk with `LOCAL_FILES_TAG` and tools that change
Indico with `WRITE_TAG`, so HTTP mode and `--read-only` hide them. Add every new
tool to the module docstring's tool list:
`test_server_starts_and_registers_documented_tools` checks the two match.

## Build and test commands

```bash
pixi run test          # quick tests (offline, no token); Python 3.14
pixi run -e py311 test # the same on another Python (py311..py314)
pixi run test-slow     # also the live tests in tests/integration/
pixi run test-all      # everything CI runs, with coverage
pixi run lint          # pre-commit (ruff, mypy, prettier, codespell, ...) + pylint
pixi run build         # sdist + wheel (version from git tags via hatch-vcs)
pixi run build-check   # build, then twine check
pixi run docs-build    # zensical build into site/
pixi run docs-serve    # build and serve the docs
pixi run check-docstrings
```

## Development setup

```bash
pixi install
pixi run pre-commit-install
```

## Adding a new tool

1. Write a failing test first: a unit test in `tests/test_server.py` using
   `use_fake()` or respx, plus an HTTP-mode test in `test_http_transport.py` if
   behaviour differs by transport.
2. Add the tool to `server.py` with `@app.tool()` (and a tag if it writes to
   disk or to Indico), and list it in the module docstring.
3. Document it in `docs/tools.md`: a `` ## `name` `` section with its
   `**Access:**` and `**Modes:**` lines, which `tests/test_docs.py` checks
   against `tools/list`.
4. `pixi run test` and `pixi run lint`.

## Conventions

- Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `build:`, `ci:`).
- ruff, mypy `--strict` (typed defs required in `indico_mcp.*`) and pylint run
  in pre-commit and CI; fix findings rather than ignoring them, and give any
  unavoidable ignore a scoped comment saying why.
- pytest runs with `filterwarnings = error` and `--strict-markers`.
- Agenda data can be confidential: never put real tokens, private event IDs or
  restricted content in tests or fixtures.

## Indico API notes

- Reads go through the export API (`/export/<resource>.json`), which needs a
  token with the `read:legacy_api` scope ("Classic API" token types; the
  "Everything" types do not grant it). Writes (`book_room`) need
  `write:legacy_api` ("Classic API (write only)") in addition.
- Some tools call Indico web endpoints (`/category/search`, `/search/api/...`,
  `/category/<id>/info`, category attachment downloads), which need
  `read:everything` for protected content.
- With a token, `IndicoClient.download` fetches an event attachment through the
  export's file route (`/export/event/<e>/material/<folder>/<id>.bin`), which
  takes a `read:legacy_api` token. It falls back to the display URL only on an
  export 400 (an "Everything" token); a 404 there is a missing attachment or a
  link. Anonymous callers use the display URL, since instances that require an
  API key refuse an anonymous export. An HTML answer without
  `Content-Disposition`, or a redirect through `/login`, is a protected file.
- Indico answers a refused token on `/export/` with HTTP 400 and an HTML error
  page ("OAuth error: invalid_token ..."), not 401;
  `IndicoClient._raise_for_indico_error` recognises it.
- Releases are tags: `pixi run -e dev tbump X.Y.Z`, then publish a GitHub
  release from the tag to upload to PyPI (cd.yml, trusted publishing). Before
  tagging, rename `docs/changelog.md`'s "Unreleased" section to the version;
  paste that section above GitHub's generated notes in the release body. tbump
  also moves the chart's `version`, `appVersion` and `indicoMcp.version`.

## Testing against a real instance

The tests in `tests/integration/` are marked `slow` and need `--runslow`:

```bash
pixi run test-slow                                   # https://indico.cern.ch
INDICO_E2E_URL=https://indico.example.org pixi run test-slow
INDICO_E2E_TOKEN=indp_... pixi run test-slow         # include authenticated tests
```

The expected data in `test_e2e_server.py` (ICHEP 2024, the Conferences category)
is public on indico.cern.ch. CI does not run these tests.
