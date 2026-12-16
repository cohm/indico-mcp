---
icon: lucide/server
---

# HTTP deployment

Over stdio, indico-mcp serves one person with a token from its environment. To
serve many people from one process, for example behind an MCP gateway, run the
streamable-HTTP transport:

```bash
INDICO_BASE_URL=https://indico.cern.ch \
  indico-mcp --transport http --host 0.0.0.0 --port 8000 --read-only
```

The MCP endpoint is `/mcp`. `/healthz` answers `200 ok` without authentication,
for liveness and readiness probes. For Kubernetes, the Helm chart wraps all of
this; see [Deploying with Helm](helm.md).

## One instance, no server token

In HTTP mode the server holds no Indico credential of its own. Every request
carries the caller's own Indico token, and every Indico call made for that
request uses it, so each user sees exactly what their own Indico account can
see.

Two rules follow, and the server refuses to start if either is broken:

- **Exactly one instance.** A token is only valid at the Indico instance that
  issued it, so `INDICO_INSTANCES` with more than one name is refused. Run one
  server per instance.
- **No `INDICO_TOKEN`** (or `INDICO_<NAME>_TOKEN`). A token in the environment
  would be served to every caller.

```console
$ INDICO_BASE_URL=https://indico.cern.ch INDICO_TOKEN=indp_... indico-mcp --transport http
indico-mcp: error: HTTP mode authenticates each caller with their own token; unset INDICO_TOKEN (or INDICO_<NAME>_TOKEN) so no shared token is served.
```

HTTP mode reads `.env` from the working directory too, and only from there; a
`.env` in a parent directory is ignored, so an unrelated file such as `~/.env`
cannot set `INDICO_BASE_URL`. Make sure the working directory's `.env` sets no
token. Variables set in the environment win over the file.

## Bearer verification

Each request must send `Authorization: Bearer <token>`, with either a personal
token (`indp_…`) or an OAuth access token issued by the same Indico instance.
Before any tool runs, the server checks it with `GET <base_url>/api/user/`:

| Indico's answer to the check                                  | The client gets                         |
| ------------------------------------------------------------- | --------------------------------------- |
| 200 with a user record                                        | the request is served as that user      |
| 401 or 403, or `200 null` (no identity)                       | **401** `invalid_token`                 |
| (not asked: the token has non-ASCII characters)               | **401** `invalid_token`                 |
| no `Authorization` header at all                              | **401** with `WWW-Authenticate: Bearer` |
| network error, 5xx, a redirect, a non-JSON or malformed reply | **503** `temporarily_unavailable`       |

The split matters for clients and gateways: a 401 means "this credential is
dead, re-authorise", and a client may throw the token away. An Indico outage
must never look like that, so it is a 503 and the token is kept.

```console
$ curl -si -X POST localhost:8000/mcp -H 'Authorization: Bearer indp_bogus' \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer error="invalid_token", error_description="Authentication failed. ..."

{"error": "invalid_token", "error_description": "Authentication failed. The provided bearer token is invalid, expired, or no longer recognized by the server. ..."}
```

```console
$ # with INDICO_BASE_URL pointing at a host that does not answer
HTTP/1.1 503 Service Unavailable

{"error":"temporarily_unavailable","error_description":"Indico could not be reached to check the token. This is likely transient: retry in a few seconds."}
```

The 503 body is the same whatever the cause; the server log names it (for
example
`Network error verifying token at https://127.0.0.1:9/api/user/: All connection attempts failed`),
so internal URLs never reach an unauthenticated caller. Redirects are not
followed during the check, so the token is never sent to another host; a wrong
base URL that redirects shows up as a 503 whose log line names the redirect
target.

### Scopes

The token check needs `read:user` or `read:everything`, and the tools need
`read:legacy_api` for the export API (plus `read:everything` for protected
content on Indico's web endpoints; see [Tokens](configuration.md#tokens)). A
token with only `read:legacy_api` fails the check and gets a 401. The usual
choice, and what the AF gateway requests, is `read:legacy_api read:everything`.

## The cache TTL is the revocation window

A successful check is cached for `--auth-cache-ttl` seconds (default 60), keyed
by the token's SHA-256 so the raw token is never stored as a key. A refused
check is never cached, so a user who just re-authorised gets through at once.

The TTL is the longest a revoked token keeps passing the check. It is usually
much shorter: as soon as Indico refuses the token during a tool call, that call
fails with `[token_rejected]` and the cached check is dropped, so the next
request is checked afresh and gets the 401. Lower the TTL for faster revocation
at the cost of one more `/api/user/` request per caller per TTL; `0` checks
every request.

## Stateless streamable HTTP

The server runs FastMCP's streamable-HTTP app with `stateless_http=True`: there
is no MCP session state on the server, and every request is authenticated on its
own. Any replica can serve any request, so you can run several behind a plain
load balancer without sticky sessions. The verifier cache and the concurrency
limits below are per process.

## Limits

Every tool call is bounded so that one caller cannot swamp the Indico instance
or the model's context:

- **Result size.** A listing returns at most `limit` items (at most 200, less
  for some tools) and stops early to keep its JSON under 50 KB, with a `note`
  naming the `offset` to continue from. Upstream reads are capped too (for
  example 500 events per `get_category_contributions` call). Attachments come
  back inline only up to 700 KB.
- **Concurrency.** Each caller (Indico user ID) may have 4 tool calls running at
  once, and each server process 16 across all callers. A call waits for both
  slots under one deadline of 5 s in total; if it has not got both by then, it
  is refused with `[rate_limited]` and a message saying to retry with fewer
  calls in parallel. Excess calls are refused rather than queued without bound.
  A slow tool (for example `get_category_contributions`, which makes up to 11
  Indico requests) holds its slot for as long as it runs, so an agent that fires
  more than 4 such calls at once should expect refusals. Over stdio only the
  process-wide 16 applies.
- **Retries.** A read that fails to connect, loses its connection (a reset
  socket, `ReadError` or `WriteError`, or a connection closed mid-answer), or
  meets a 502, 503 or 504 is tried once more after 0.5 s, if enough of the
  request budget (below) is left for a connect and that pause. A read timeout is
  not retried. Only reads of Indico's JSON endpoints are retried; an attachment
  download is not, and `book_room` is never repeated.
- **Timeouts.** Each step of an Indico request has its own timeout: 5 s for each
  connect step (TCP, then TLS) and 45 s for each wait for data. Token checks
  time out after 10 s. On top of that, one request gets at most
  `INDICO_REQUEST_TIMEOUT` seconds in total (default 60): for a read, both
  attempts and the whole body; for an attachment download
  (`get_attachment_content`, `download_attachment`), the whole body. So an
  answer that trickles in is cut off too. A cold (uncached) export of a large
  category on indico.cern.ch takes 16–19 s to its first byte and up to about 30
  s in all, which is what these defaults allow for.
- **Gateway timeout.** A tool call first waits up to 5 s for its concurrency
  slots, then makes its Indico request. Set the gateway's per-tool timeout above
  `INDICO_REQUEST_TIMEOUT` plus 5 s, or the gateway cuts calls off before this
  server reports why. For example, with the 60 s default, give the service entry
  in the AF MCP gateway `timeout_seconds: 90`. A tool that makes several Indico
  requests (such as `get_category_contributions`) can take longer still.

## Logs

In HTTP mode the server writes one JSON object per line to stdout. Every line
has `timestamp`, `level`, `logger` and `event`; lines written while serving a
request also carry `request_id`, taken from the `X-Request-ID` header (cut to
128 characters) or generated when the header is absent. A gateway that sends its
correlation ID this way can follow one call from its own logs into the server's.

Each request gets one `http.request` line with `method`, `path`, `status` and
`duration_ms`. A successful `/healthz` probe writes nothing, so probes do not
flood the log; a failing one is logged. Each tool call gets one `tool.call` line
with `tool`, `subject` (the caller's Indico user ID), `duration_ms`, `outcome`
(`success` or `error`) and, for a failure, `error_category` (one of the
[categories](troubleshooting.md#error-categories), or `internal` for a server
fault).

```json
{"timestamp": "2026-12-11T01:55:14.001+00:00", "level": "info", "logger": "indico_mcp", "event": "http.request", "request_id": "docs-demo-1", "method": "POST", "path": "/mcp", "status": 401, "duration_ms": 0.1}
{"timestamp": "2026-12-11T01:55:14.460+00:00", "level": "warning", "logger": "indico_mcp.auth", "event": "Token refused: Indico answered HTTP 401 at https://indico.cern.ch/api/user/", "request_id": "d5986df29ff24309b1deb580150137ce"}
{"timestamp": "2026-12-11T02:01:08.302+00:00", "level": "info", "logger": "indico_mcp", "event": "tool.call", "tool": "find_events_by_title", "subject": "<Indico user ID>", "outcome": "success", "duration_ms": 890.5}
```

No line carries a token, a tool's arguments or its result. The libraries that
would log them are held back whatever the root level: `httpx2`, `httpcore2`,
`httpx` and `httpcore` log every request URL, query string included, at `info`,
so they are kept at `warning`; the MCP SDK (`mcp`) and `fastmcp` dump tool
arguments at `debug`, so they are kept at `info`.

Over stdio nothing is logged to stdout, because stdout carries the MCP protocol.

## Connecting a client directly

Without a gateway, each user's MCP client sends their own Indico token:

```json
{
  "mcpServers": {
    "indico": {
      "type": "http",
      "url": "https://indico-mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer <your Indico token>" }
    }
  }
}
```

The token needs `read:legacy_api` and `read:everything` (or `read:user`).

## Behind an MCP gateway: an example from one site

!!! example "One site's deployment, not a requirement"

    This section describes how one site, the UChicago ATLAS Analysis Facility,
    runs indico-mcp. Any gateway that forwards each user's own Indico token as
    the bearer works the same way; the names, URLs and values below are that
    site's.

At the UChicago ATLAS Analysis Facility, indico-mcp runs behind the AF MCP
gateway ([af-mcp-platform](https://github.com/maniaclab/af-mcp-platform)), a
credential-brokering gateway. Users never handle an Indico token. Each one links
their CERN Indico account once in the gateway's portal through an OAuth flow,
and the gateway then forwards that user's own Indico access token as the bearer
on every call to indico-mcp. This is the gateway's `oauth21-direct` pattern: the
gateway is an OAuth client of Indico, and indico-mcp only ever sees, and checks,
an ordinary Indico token. The authority stays the user's own, so the service is
`user-tier`.

### Register an Indico OAuth application

An Indico administrator registers the gateway under **Administration →
Applications** (`<instance>/admin/apps/`). On indico.cern.ch, ask the Indico
team.

| Field                               | Value                                                                                                                  |
| ----------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Name                                | e.g. `AF MCP gateway`                                                                                                  |
| Allowed authorization callback URLs | `<broker publicOrigin>/v1/oauth/callback/<alias>`, e.g. `https://mcp-portal.example.org/v1/oauth/callback/indico-cern` |
| Allowed scopes                      | Classic API (read only), Everything (only GET)                                                                         |
| Enabled                             | on                                                                                                                     |
| Allow PKCE flow                     | off: the gateway is a confidential client with a secret                                                                |
| Trusted                             | your choice; off shows users a consent page                                                                            |

Indico then shows a client ID (a UUID) and a client secret. Because the client
ID is a UUID assigned by Indico, the gateway cannot identify itself with a
client ID metadata document (CIMD); it must be configured with this ID and the
secret.

The gateway requests the scopes `read:legacy_api read:everything`:
`read:legacy_api` for the export API that nearly every tool reads through, and
`read:everything` for the token check at `/api/user/` and for protected content
on Indico's web endpoints. Indico's token response carries no `expires_in` and
no refresh token. The access token does not expire, but once a user revokes it
(or an admin disables the application), indico-mcp answers 401, the gateway
marks the stored token rejected, and the user has to link their account again.

### Gateway configuration

The identity provider, in the af-mcp-platform chart's values (the secret lives
in a Kubernetes Secret, for example a SealedSecret, under the key
`client-secret`):

```yaml
broker:
  publicOrigin: "https://mcp-portal.example.org"
  identityProviders:
    # Indico is the OAuth server; the broker is a confidential client of an
    # application an Indico admin registered. No refresh tokens: a revoked
    # token is found on the next 401 and needs a re-link.
    - type: oauth21-direct
      alias: indico-cern
      targets: ["indico_service"]
      authorizationEndpoint: "https://indico.cern.ch/oauth/authorize"
      tokenEndpoint: "https://indico.cern.ch/oauth/token"
      issuer: "https://indico.cern.ch"
      scope: "read:legacy_api read:everything"
      clientId: "00000000-0000-0000-0000-000000000000" # from Indico's application page
      existingClientSecretSecret: "indico-client-secret"
      displayName: "Indico (CERN)"
      enables:
        "Searching CERN Indico events, agendas, contributions, and attachments
        via indico-mcp"
```

There is no `revocationEndpoint`: on indico.cern.ch `/oauth/*` sits behind a bot
challenge for non-browser clients, so unlinking only deletes the stored token.
Users who want the token gone at Indico revoke it under their Indico profile.

The service entry, under the aggregator's services:

```yaml
- name: indico_service
  display_name: Indico (CERN)
  description:
    Search CERN Indico events, agendas, contributions, sessions, attachments,
    and room bookings.
  docs_url: "https://indico-mcp.readthedocs.io/"
  prefix: indico
  url: "http://indico-mcp.mcp.svc.cluster.local:80/mcp"
  transport: http
  tools_cache_ttl: 300
  # indico-mcp runs with --read-only, so every tool is a read-only lookup.
  required_permission: read_metadata
  auth_type: bearer # forwards the caller's linked Indico token (provider "indico-cern")
  trust_tier: user-tier # acts only with the caller's own Indico token
  agent_policy: >-
    All indico tools are read-only lookups and safe to call without
    confirmation. Results are limited to what the user's own Indico account can
    see.
```

With `prefix: indico` the gateway exposes the tools as `indico_whoami`,
`indico_search_categories` and so on. Run the server with `--read-only` (the
chart's default), which hides `book_room`; the `agent_policy` above relies on
that.

The site deploys the [Helm chart](helm.md) from a release tag with Flux, with
`readOnly: true`, no Ingress, and a NetworkPolicy that admits only the broker's
pods, like the one in [Behind an MCP gateway](helm.md#behind-an-mcp-gateway).
