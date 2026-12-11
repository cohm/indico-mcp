---
icon: lucide/rocket
---

# indico-mcp

--8<-- "README.md:intro"

--8<-- "README.md:what-it-does"

## Where to go next

- [Getting started](getting-started.md): install, connect a client, first calls.
- [Configuration](configuration.md): environment variables, command-line flags,
  which token scopes to pick, and what each mode hides.
- [Tools](tools.md): every tool, its arguments, output and an example.
- [HTTP deployment](http-deployment.md): running one shared server for many
  users, including behind the AF MCP gateway.
- [Deploying with Helm](helm.md): the Kubernetes chart.
- [Troubleshooting](troubleshooting.md): error categories and common Indico
  pitfalls.

## How it works

The server reads Indico through the
[HTTP Export API](https://docs.getindico.io/en/stable/http-api/) (`/export/`),
with `detail=contributions` and `detail=sessions` for structured agenda data. A
few tools use Indico's web endpoints instead: category search and info, the
search API, category attachment downloads, and `/api/user/` for the token's
owner. `book_room` posts to the legacy room booking API. Every request
authenticates with `Authorization: Bearer <token>`.

File attachments are discovered via the `folders` structure included in the
export API response, which provides direct download URLs, filenames, content
types, and sizes. Downloads are authenticated with the same Bearer token. With a
token, an event attachment (on an event, session, contribution or
subcontribution) is fetched through the Classic API file export
(`/export/event/<event>/material/<folder>/<attachment>.bin`), which checks the
token against the attachment. So the Classic API token the other tools need is
enough for protected files too. If the export refuses the token's scope (a token
with only the "Everything" scopes), the server makes one more request, to the
attachment's own URL. Without a token, and for category attachments, which have
no export route, the attachment's own URL is fetched directly. When Indico
answers that URL with its login, access-key or registration page instead of the
file, the tool reports `[auth_required]` and gives the URL to open in a browser.
`download_attachment` saves them locally (to a temp directory by default, or a
specified path), up to 100 MB; `get_attachment_content` returns them inside the
response instead, up to 2 MB.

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

## Data sensitivity and privacy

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

Similarly, when `download_attachment` or `get_attachment_content` is used and
the AI reads the file, the file content is forwarded to the LLM provider.

**Before processing agenda data with an AI assistant:**

- Check whether the event or category is internal or access-restricted.
- Verify your organisation's data-handling and AI-usage policies.
- For confidential or proprietary material, prefer a locally-hosted LLM.
- A requested meeting lookup or summary, including an authorized standing
  workflow, covers reading relevant attachments with the current Indico
  identity. Protection may be inherited. Respect access denials, data-handling
  rules and client approvals. Ask if the scope or intended disclosure is
  unclear. Sharing with other people or services requires explicit
  authorization.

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

---

Ready to get started? See [Getting started](getting-started.md) for installation
and MCP client configuration.
