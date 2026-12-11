# indico-mcp

<!-- --8<-- [start:intro] -->

An MCP (Model Context Protocol) server for the [Indico](https://getindico.io/)
meeting agenda system, letting AI agents search event categories, browse
agendas, and extract contribution and session details.

Works with any Indico instance — configure multiple instances simultaneously and
switch between them per tool call.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:what-it-does] -->

## What it does

`indico-mcp` lets Claude, or any MCP client, read Indico the way you would in a
browser:

- **Find things**: categories by name, events by title or keyword, the
  subcategories of a category.
- **Read agendas**: event details, contributions with speakers and abstracts,
  session blocks, built-in minutes, and contributions across a whole meeting
  series in one call.
- **Get files**: list an event's attachments and download or read them.
- **Rooms**: find rooms, check which are free, list reservations, and book one
  (same-day bookings, with a token that may write).
- **Diagnose**: `whoami` says whose token is in use and whether Indico accepts
  it.

Results are typed and bounded (paged listings, a 50 KB cap per result), and
failures start with a stable category such as `[not_found]` followed by what to
do next. It runs locally over stdio for one user, or as a shared HTTP server in
which every caller brings their own Indico token, for example behind an MCP
gateway.

<!-- --8<-- [end:what-it-does] -->

**Documentation: <https://indico-mcp.readthedocs.io/>**: the
[tools reference](https://indico-mcp.readthedocs.io/en/latest/tools/),
[configuration](https://indico-mcp.readthedocs.io/en/latest/configuration/)
(tokens, several instances, rooms),
[HTTP deployment](https://indico-mcp.readthedocs.io/en/latest/http-deployment/)
and
[troubleshooting](https://indico-mcp.readthedocs.io/en/latest/troubleshooting/).

<!-- --8<-- [start:installation] -->

## Installation

Requires Python 3.11+. Install it from PyPI:

```bash
pip install indico-mcp
```

or run it without installing, with [uv](https://docs.astral.sh/uv/):

```bash
uvx indico-mcp
```

Before the first PyPI release, install from GitHub instead:

```bash
pip install git+https://github.com/cohm/indico-mcp
uvx --from git+https://github.com/cohm/indico-mcp indico-mcp
```

To work on the code itself, see
[Contributing](https://indico-mcp.readthedocs.io/en/latest/contributing/):
development uses pixi only.

<!-- --8<-- [end:installation] -->

<!-- --8<-- [start:quick-start] -->

## Quick start

Point the server at your Indico instance with environment variables, for example
in the `env` block of your MCP client configuration, or in a `.env` file (copy
`.env.example`) in the directory the server is started from. Only that
directory's `.env` is read, and variables already in the environment win over
it:

```bash
INDICO_BASE_URL=https://indico.cern.ch
INDICO_TOKEN=indp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

The token is optional; without one only public content is visible. Create it at
`<instance>/user/tokens/` with the **Classic API (read only)** scope ticked. The
"Everything" scopes alone do not work, because Indico's export API, which nearly
every tool reads through, accepts only the Classic API scope. Several instances,
write access and room booking are covered in
[Configuration](https://indico-mcp.readthedocs.io/en/latest/configuration/).

Add it to Claude Code:

```bash
claude mcp add indico -- uvx indico-mcp
```

or to any MCP client's configuration (`~/.claude.json`, Claude Desktop settings,
...):

```json
{
  "mcpServers": {
    "indico": {
      "command": "uvx",
      "args": ["indico-mcp"],
      "env": {
        "INDICO_BASE_URL": "https://indico.cern.ch",
        "INDICO_TOKEN": "indp_xxx"
      }
    }
  }
}
```

Then ask your agent to run `whoami` to check the token, and try something like
"What talks were given in the COMETA colloquia this year?".

To serve many users over the network instead, each with their own Indico token:

```bash
INDICO_BASE_URL=https://indico.cern.ch indico-mcp --transport http --host 0.0.0.0 --port 8000 --read-only
```

See
[HTTP deployment](https://indico-mcp.readthedocs.io/en/latest/http-deployment/).

<!-- --8<-- [end:quick-start] -->

## Data sensitivity

Agenda content, minutes and attachments that the tools return are sent to the
language model, and so to its provider if it is cloud-hosted. Check your
organisation's policies before using it on internal or restricted material. A
requested meeting lookup or summary covers reading relevant attachments with
the current Indico identity, subject to client approvals. See
[Data sensitivity and privacy](https://indico-mcp.readthedocs.io/en/latest/#data-sensitivity-and-privacy).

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
      <td align="center" valign="top" width="14.28%"><a href="http://gordonwatts.wordpress.com"><img src="https://avatars.githubusercontent.com/u/1778366?v=4&size=80" width="80px" height="80px" alt="Gordon Watts"/><br /><sub><b>Gordon Watts</b></sub></a><br /><a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Code">💻</a> <a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Documentation">📖</a> <a href="https://github.com/cohm/indico-mcp/commits?author=gordonwatts" title="Tests">⚠️</a> <a href="https://github.com/cohm/indico-mcp/pulls?q=is%3Apr+reviewed-by%3Agordonwatts" title="Reviewed Pull Requests">👀</a> <a href="#maintenance-gordonwatts" title="Maintenance">🚧</a></td>
      <td align="center" valign="top" width="14.28%"><a href="https://giordonstark.com/"><img src="https://avatars.githubusercontent.com/u/761483?v=4&size=80" width="80px" height="80px" alt="Giordon Stark"/><br /><sub><b>Giordon Stark</b></sub></a><br /><a href="https://github.com/cohm/indico-mcp/commits?author=kratsg" title="Code">💻</a> <a href="https://github.com/cohm/indico-mcp/commits?author=kratsg" title="Documentation">📖</a> <a href="https://github.com/cohm/indico-mcp/commits?author=kratsg" title="Tests">⚠️</a> <a href="#infra-kratsg" title="Infrastructure (Hosting, Build-Tools, etc)">🚇</a> <a href="#maintenance-kratsg" title="Maintenance">🚧</a> <a href="https://github.com/cohm/indico-mcp/pulls?q=is%3Apr+reviewed-by%3Akratsg" title="Reviewed Pull Requests">👀</a> <a href="#security-kratsg" title="Security">🛡️</a> <a href="#platform-kratsg" title="Packaging/porting to new platform">📦</a> <a href="https://github.com/cohm/indico-mcp/issues?q=author%3Akratsg" title="Bug reports">🐛</a> <a href="#ideas-kratsg" title="Ideas, Planning, & Feedback">🤔</a> <a href="#projectManagement-kratsg" title="Project Management">📆</a></td>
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
