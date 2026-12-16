"""
Integration tests for the streamable-HTTP transport.

Both sides run as real uvicorn servers on loopback ports: indico-mcp in HTTP
mode, and a small stand-in for an Indico instance that implements just the
endpoints these tests touch (`/api/user/` and one `/export/` resource).
Nothing inside the indico-mcp process is patched.
"""

import asyncio
import base64
import io
import json
import logging
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
import httpx2_respx as respx
import pytest
from _servers import free_port, serve
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from indico_mcp import observability, server
from indico_mcp.auth import IndicoTokenVerifier
from indico_mcp.client import IndicoClient
from indico_mcp.config import Config, InstanceConfig
from indico_mcp.limits import CallerConcurrencyLimit

GOOD = "good-token"
DOWN = "indico-is-down"
MAINTENANCE = "indico-serves-a-maintenance-page"
PDF_BYTES = b"%PDF-1.4 fake slides"
REFUSED_EVENT = "13"
SCOPE_EVENT = "14"
HELD_EVENT = "21"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@dataclass
class FakeIndico:
    url: str
    user_lookups: int = 0
    export_auth: list[str | None] = field(default_factory=list)
    # (event_id, Authorization header) for every export request.
    export_seen: list[tuple[str, str | None]] = field(default_factory=list)
    download_auth: list[str | None] = field(default_factory=list)
    # Every booking request (POST) Indico received.
    bookings: int = 0
    # Tokens Indico has revoked since they were issued.
    revoked: set[str] = field(default_factory=set)
    # Exports of HELD_EVENT wait for this; held counts the requests waiting.
    release: threading.Event = field(default_factory=threading.Event)
    held: int = 0


@pytest.fixture
def fake_indico() -> Iterator[FakeIndico]:
    port = free_port()
    state = FakeIndico(url=f"http://127.0.0.1:{port}")

    async def api_user(request: Request) -> Response:
        state.user_lookups += 1
        auth = request.headers.get("authorization", "")
        if auth.removeprefix("Bearer ") in state.revoked:
            return JSONResponse({"error": "invalid_token"}, status_code=401)
        if auth == f"Bearer {GOOD}":
            return JSONResponse(
                {
                    "id": 7,
                    "email": "u@example.org",
                    "first_name": "U",
                    "last_name": "User",
                    "admin": False,
                }
            )
        if auth == f"Bearer {DOWN}":
            return Response(status_code=503)
        if auth == f"Bearer {MAINTENANCE}":
            return Response("<html>maintenance</html>", media_type="text/html")
        # tok<N> and tok<N>-<anything> are tokens of Indico user N.
        if (m := re.fullmatch(r"Bearer tok(\d+)(?:-\w+)?", auth)) is not None:
            return JSONResponse(
                {
                    "id": int(m[1]),
                    "email": f"u{m[1]}@example.org",
                    "first_name": "U",
                    "last_name": m[1],
                    "admin": False,
                }
            )
        return JSONResponse({"error": "invalid_token"}, status_code=401)

    async def export_event(request: Request) -> Response:
        state.export_auth.append(request.headers.get("authorization"))
        if request.path_params["event_id"] == REFUSED_EVENT:
            # Indico refusing the caller's token, e.g. after it was revoked.
            return JSONResponse(
                {"error": "invalid_token", "error_description": "revoked"},
                status_code=400,
            )
        if request.path_params["event_id"] == SCOPE_EVENT:
            return JSONResponse({"error": "insufficient_scope"}, status_code=400)
        if request.path_params["event_id"] == HELD_EVENT:
            state.held += 1
            await asyncio.to_thread(state.release.wait, 10)
        # Yield so that concurrent callers' requests interleave here.
        await asyncio.sleep(0.01)
        state.export_seen.append(
            (request.path_params["event_id"], request.headers.get("authorization"))
        )
        return JSONResponse(
            {
                "count": 1,
                "results": [
                    {
                        "id": request.path_params["event_id"],
                        "title": "Weekly meeting",
                        "startDate": {
                            "date": "2026-01-02",
                            "time": "10:00:00",
                            "tz": "UTC",
                        },
                        "contributions": [],
                    },
                ],
            }
        )

    async def export_probe(request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        if auth.removeprefix("Bearer ") in state.revoked:
            return JSONResponse({"error": "invalid_token"}, status_code=400)
        return JSONResponse({"count": 0, "results": []})

    async def attachment(request: Request) -> Response:
        state.download_auth.append(request.headers.get("authorization"))
        # The Classic API export names the attachment by its id alone.
        names = {"3": "slides.pdf", "5": "at-limit.pdf"}
        name = request.path_params.get("name") or names.get(
            request.path_params["file"], "huge.pdf"
        )
        bodies = {
            "slides.pdf": PDF_BYTES,
            "at-limit.pdf": b"x" * server.HTTP_MAX_ATTACHMENT_BYTES,
        }
        body = bodies.get(name, b"x" * (server.HTTP_MAX_ATTACHMENT_BYTES + 1))
        return Response(
            body,
            media_type="application/pdf",
            headers={"content-disposition": f'inline; filename="{name}"'},
        )

    async def book(_request: Request) -> Response:
        state.bookings += 1
        return JSONResponse({"success": True})

    app = Starlette(
        routes=[
            Route("/api/user/", api_user),
            Route("/api/roomBooking/bookRoom.json", book, methods=["POST"]),
            Route("/export/event/{event_id}.json", export_event),
            Route("/export/categ/0.json", export_probe),
            Route("/event/{event_id}/attachments/{folder}/{file}/{name}", attachment),
            Route("/export/event/{event_id}/material/{folder}/{file}.bin", attachment),
        ]
    )
    with serve(app, port):
        yield state


@pytest.fixture
def indico_mcp_url(monkeypatch, fake_indico) -> Iterator[str]:
    monkeypatch.setenv("INDICO_BASE_URL", fake_indico.url)
    server.configure_http_mode(Config())
    port = free_port()
    with serve(server.http_app(), port):
        yield f"http://127.0.0.1:{port}"


@pytest.fixture
def indico_mcp_read_only_url(monkeypatch, fake_indico) -> Iterator[str]:
    # The AF configuration: HTTP mode with --read-only.
    monkeypatch.setenv("INDICO_BASE_URL", fake_indico.url)
    server.set_read_only(True)
    server.configure_http_mode(Config())
    port = free_port()
    with serve(server.http_app(), port):
        yield f"http://127.0.0.1:{port}"


async def _post_initialize(url: str, token: str | None) -> httpx2.Response:
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx2.AsyncClient() as http:
        return await http.post(f"{url}/mcp", json=INITIALIZE, headers=headers)


async def test_request_without_bearer_gets_401(indico_mcp_url):
    resp = await _post_initialize(indico_mcp_url, None)
    assert resp.status_code == 401


async def test_bearer_indico_rejects_gets_401(indico_mcp_url, fake_indico):
    resp = await _post_initialize(indico_mcp_url, "revoked-token")
    assert resp.status_code == 401
    assert fake_indico.user_lookups == 1


async def test_indico_outage_is_503_not_401(indico_mcp_url, caplog):
    # A 401 would tell the caller its token is dead; Indico being down is not that.
    with caplog.at_level(logging.WARNING):
        resp = await _post_initialize(indico_mcp_url, DOWN)
    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"
    assert [(r.name, r.levelname) for r in caplog.records] == [
        ("indico_mcp.auth", "WARNING")
    ]
    assert "HTTP 503" in caplog.records[0].getMessage()


async def test_malformed_token_check_reply_is_503_not_500(indico_mcp_url, caplog):
    with caplog.at_level(logging.WARNING):
        resp = await _post_initialize(indico_mcp_url, MAINTENANCE)
    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"
    assert [(r.name, r.levelname) for r in caplog.records] == [
        ("indico_mcp.auth", "WARNING")
    ]


async def test_the_503_body_is_generic_and_the_detail_only_logged(
    indico_mcp_url, fake_indico, caplog
):
    # The detail names the internal /api/user/ URL (or a redirect target);
    # an unauthenticated caller gets a generic description.
    with caplog.at_level(logging.WARNING):
        resp = await _post_initialize(indico_mcp_url, MAINTENANCE)
    assert resp.status_code == 503
    assert fake_indico.url not in resp.text
    assert "/api/user/" not in resp.text
    assert resp.json()["error_description"]
    assert any(
        "Token check failed" in r.getMessage()
        and f"{fake_indico.url}/api/user/" in r.getMessage()
        for r in caplog.records
    )


async def test_a_non_ascii_bearer_is_401_without_asking_indico(
    indico_mcp_url, fake_indico
):
    # Uvicorn decodes header bytes as latin-1; such a token cannot be sent on.
    headers = {k.encode(): v.encode() for k, v in MCP_HEADERS.items()}
    headers[b"Authorization"] = "Bearer t\u00f6ken".encode("latin-1")
    async with httpx2.AsyncClient() as http:
        resp = await http.post(
            f"{indico_mcp_url}/mcp", json=INITIALIZE, headers=headers
        )
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith('Bearer error="invalid_token"')
    assert fake_indico.user_lookups == 0


async def test_tool_call_uses_the_callers_own_token(indico_mcp_url, fake_indico):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("get_event_details", {"event_id": 42})
    assert result.structured_content["title"] == "Weekly meeting"
    assert fake_indico.export_auth == [f"Bearer {GOOD}"]


async def test_refused_token_hint_points_to_relinking_not_indico_token(indico_mcp_url):
    # Over HTTP the token is the caller's own, issued through their MCP client
    # (or a gateway that brokers it); the server's environment is not theirs
    # to change, and the hint must not assume a particular deployment.
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        with pytest.raises(ToolError) as exc:
            await c.call_tool("get_event_details", {"event_id": int(REFUSED_EVENT)})
    message = str(exc.value)
    assert "invalid_token" in message
    assert "re-authorise your Indico account in your MCP client or gateway" in message
    assert "INDICO_TOKEN" not in message
    assert "portal" not in message


async def test_concurrent_callers_each_reach_indico_with_their_own_token(
    indico_mcp_url, fake_indico
):
    # One server and one IndicoClient serve every caller. Each caller's
    # Indico request must carry that caller's token, even while other
    # callers' requests are in flight (AF guide X1).
    async def one(i: int) -> None:
        async with Client(f"{indico_mcp_url}/mcp", auth=f"tok{i}") as c:
            await c.call_tool("get_event_details", {"event_id": 100 + i})

    await asyncio.gather(*(one(i) for i in range(10)))
    assert len(fake_indico.export_seen) == 10
    assert all(
        auth == f"Bearer tok{int(event_id) - 100}"
        for event_id, auth in fake_indico.export_seen
    )


async def test_concurrency_is_bounded_per_indico_user_not_per_token(
    indico_mcp_url, fake_indico
):
    # Two tokens of user 1 share one bucket; user 2 has their own (AF guide B3).
    [limit] = [
        m for m in server.app.middleware if isinstance(m, CallerConcurrencyLimit)
    ]

    async def one(token: str) -> None:
        async with Client(f"{indico_mcp_url}/mcp", auth=token) as c:
            await c.call_tool("get_event_details", {"event_id": int(HELD_EVENT)})

    calls = [asyncio.create_task(one(t)) for t in ("tok1-a", "tok1-b", "tok2")]
    try:
        async with asyncio.timeout(10):
            while fake_indico.held < 3:
                await asyncio.sleep(0.01)
        assert limit.active_callers() == 2
    finally:
        fake_indico.release.set()
        await asyncio.gather(*calls)


async def test_healthz_needs_no_token(indico_mcp_url):
    async with httpx2.AsyncClient() as http:
        resp = await http.get(f"{indico_mcp_url}/healthz")
    assert resp.status_code == 200


@respx.mock
async def test_no_verified_caller_never_falls_back_to_an_anonymous_request():
    # The /mcp auth middleware means a tool never runs without a verified
    # caller. If a route or library change broke that, an anonymous request
    # would silently return public-only data instead of failing; the token
    # provider must refuse rather than return None.
    route = respx.get("https://indico.example/export/event/1.json").mock(
        return_value=httpx2.Response(200, json={"results": []})
    )
    client = IndicoClient(
        InstanceConfig("default", "https://indico.example", None), server._caller_token
    )
    try:
        with pytest.raises(RuntimeError, match="no verified caller"):
            await client.export("event/1")
    finally:
        await client.aclose()
    assert not route.called


# --- configuration -----------------------------------------------------------


def test_http_mode_refuses_a_static_token(monkeypatch):
    # A token in the environment would be served to every caller.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_TOKEN", "indp_shared")
    with pytest.raises(ValueError, match="INDICO_TOKEN"):
        server.configure_http_mode(Config())
    assert server.app.auth is None


def test_http_mode_refuses_multiple_instances(monkeypatch):
    # A caller's token is only valid at the Indico instance that issued it.
    monkeypatch.setenv("INDICO_INSTANCES", "a,b")
    monkeypatch.setenv("INDICO_A_URL", "https://a.example")
    monkeypatch.setenv("INDICO_B_URL", "https://b.example")
    with pytest.raises(ValueError, match="one Indico instance"):
        server.configure_http_mode(Config())
    assert server.app.auth is None


def test_http_mode_cannot_be_configured_twice(monkeypatch):
    # A second call would stack another copy of the HTTP tool transform.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    server.configure_http_mode(Config())
    with pytest.raises(RuntimeError, match="already"):
        server.configure_http_mode(Config())


def test_cli_rejects_bad_http_configuration_with_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_TOKEN", "indp_shared")
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http"])
    assert exc.value.code == 2
    assert "INDICO_TOKEN" in capsys.readouterr().err
    assert server.app.auth is None


def test_cli_rejects_a_bad_request_timeout_with_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_REQUEST_TIMEOUT", "soon")
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http"])
    assert exc.value.code == 2
    assert "INDICO_REQUEST_TIMEOUT" in capsys.readouterr().err


# --- tools that are unsafe on a shared server ------------------------------


# --- hidden tools cannot be called by name -----------------------------------
# HTTP mode and --read-only hide tools through fastmcp's visibility rules,
# which also refuse a call by name. These tests pin that, since they are the
# only safeguard against remote file writes and bookings.


async def test_http_mode_refuses_download_attachment_by_name(
    indico_mcp_url, fake_indico, tmp_path
):
    target = tmp_path / "x"
    url = f"{fake_indico.url}/event/1/attachments/2/3/slides.pdf"
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool(
            "download_attachment",
            {"download_url": url, "save_to": str(target)},
            raise_on_error=False,
        )
    assert result.is_error
    assert "Unknown tool" in result.content[0].text
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
    assert fake_indico.download_auth == []


BOOKING = {
    "room_id": 1,
    "from_dt": "2027-01-04T10:00",
    "to_dt": "2027-01-04T11:00",
    "reason": "test",
    "dry_run": False,
}


async def test_http_read_only_mode_refuses_book_room_by_name(
    indico_mcp_read_only_url, fake_indico
):
    async with Client(f"{indico_mcp_read_only_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("book_room", BOOKING, raise_on_error=False)
    assert result.is_error
    assert "Unknown tool" in result.content[0].text
    assert fake_indico.bookings == 0


async def _tool_names(url: str) -> set[str]:
    async with Client(f"{url}/mcp", auth=GOOD) as c:
        return {t.name for t in await c.list_tools()}


async def test_http_mode_hides_tools_that_write_to_the_server_disk(indico_mcp_url):
    names = await _tool_names(indico_mcp_url)
    # download_attachment(save_to=...) would let any caller write any path on
    # the server; discover_rooms writes a catalogue file shared by all callers.
    assert "download_attachment" not in names
    assert "discover_rooms" not in names
    assert "get_attachment_content" in names


async def test_get_attachment_content_returns_the_file_inline(
    indico_mcp_url, fake_indico
):
    url = f"{fake_indico.url}/event/1/attachments/2/3/slides.pdf"
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("get_attachment_content", {"download_url": url})
    assert result.structured_content == {
        "filename": "slides.pdf",
        "content_type": "application/pdf",
        "size_bytes": len(PDF_BYTES),
        "url": url,
        "content_included": True,
    }
    [block] = [b for b in result.content if b.type == "resource"]
    assert block.resource.mime_type == "application/pdf"
    assert base64.b64decode(block.resource.blob) == PDF_BYTES
    assert str(block.resource.uri).endswith("slides.pdf")
    assert fake_indico.download_auth == [f"Bearer {GOOD}"]


async def test_get_attachment_content_declares_an_object_output_schema(indico_mcp_url):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        [tool] = [t for t in await c.list_tools() if t.name == "get_attachment_content"]
    assert tool.output_schema["type"] == "object"
    assert {"filename", "content_type", "size_bytes", "url"} <= set(
        tool.output_schema["properties"]
    )


async def test_get_attachment_content_at_the_inline_limit_fits_a_default_client(
    indico_mcp_url, fake_indico
):
    # The MCP SDK client refuses an SSE event over 1 MiB by default. Answers
    # to the handshake-era protocol are always SSE; newer clients get SSE only
    # when a call is slow, so "legacy" makes the test fast and deterministic.
    url = f"{fake_indico.url}/event/1/attachments/2/5/at-limit.pdf"
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD, mode="legacy") as c:
        result = await c.call_tool("get_attachment_content", {"download_url": url})
    assert result.structured_content["content_included"] is True
    [block] = [b for b in result.content if b.type == "resource"]
    assert len(base64.b64decode(block.resource.blob)) == (
        server.HTTP_MAX_ATTACHMENT_BYTES
    )


async def test_get_attachment_content_over_the_inline_limit_returns_metadata_and_url(
    indico_mcp_url, fake_indico
):
    url = f"{fake_indico.url}/event/1/attachments/2/4/huge.pdf"
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("get_attachment_content", {"download_url": url})
    assert not result.is_error
    meta = result.structured_content
    assert meta["content_included"] is False
    assert (meta["filename"], meta["content_type"], meta["url"]) == (
        "huge.pdf",
        "application/pdf",
        url,
    )
    assert meta["size_bytes"] == server.HTTP_MAX_ATTACHMENT_BYTES + 1
    assert url in meta["next_step"]
    assert [b.type for b in result.content] == ["text"]


async def test_http_mode_never_reads_a_rooms_cache_file(
    monkeypatch, tmp_path, fake_indico
):
    # A catalogue left on disk would be shared by every caller.
    (tmp_path / "default_rooms.json").write_text(
        '{"updated": "2026-01-01", "locations": {"Cached Site": []}}'
    )
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("INDICO_BASE_URL", fake_indico.url)
    monkeypatch.setenv("INDICO_ROOM_LOCATIONS", "Configured Site")
    server.configure_http_mode(Config())
    port = free_port()
    with serve(server.http_app(), port):
        async with Client(f"http://127.0.0.1:{port}/mcp", auth=GOOD) as c:
            result = await c.call_tool("list_room_locations", {})
    assert result.structured_content == {"locations": ["Configured Site"]}


# --- no text names a tool the caller cannot see ------------------------------

# Every tool the server registers, from the module docstring's tool list.
ALL_TOOLS = set(re.findall(r"^  (\w+)\s+—", server.__doc__, re.MULTILINE))


async def _hidden_tools_named(url: str) -> set[str]:
    async with Client(f"{url}/mcp", auth=GOOD) as c:
        listed = await c.list_tools()
        instructions = c.instructions or ""
    hidden = ALL_TOOLS - {t.name for t in listed}
    texts = [instructions] + [json.dumps(t.model_dump(mode="json")) for t in listed]
    return {
        name for name in hidden for text in texts if re.search(rf"\b{name}\b", text)
    }


async def test_http_mode_never_names_a_hidden_tool(indico_mcp_url):
    assert await _hidden_tools_named(indico_mcp_url) == set()


async def test_http_read_only_mode_never_names_a_hidden_tool(indico_mcp_read_only_url):
    async with Client(f"{indico_mcp_read_only_url}/mcp", auth=GOOD) as c:
        assert "book_room" not in {t.name for t in await c.list_tools()}
    assert await _hidden_tools_named(indico_mcp_read_only_url) == set()


async def test_list_room_locations_without_configuration_gives_a_next_step(
    indico_mcp_url,
):
    # Over HTTP there is no rooms catalogue. With no configured locations the
    # tool must still answer, without pointing at a tool the caller cannot see.
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("list_room_locations", {})
    assert result.structured_content["locations"] == []
    assert "INDICO_ROOM_LOCATIONS" in result.structured_content["next_step"]
    assert "search_rooms" in result.structured_content["next_step"]


async def test_search_rooms_without_location_names_the_location_argument(
    indico_mcp_url,
):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool(
            "search_rooms", {"name_filter": "Xenon"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text
    assert "location" in text
    assert "discover_rooms" not in text


# --- identity is ambient (AF guide U6) ---------------------------------------


async def test_http_mode_book_room_cannot_book_for_someone_else(
    indico_mcp_url, fake_indico
):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        [tool] = [t for t in await c.list_tools() if t.name == "book_room"]
        result = await c.call_tool(
            "book_room",
            {**BOOKING, "booked_for": "someone-else"},
            raise_on_error=False,
        )
    assert "booked_for" not in tool.input_schema["properties"]
    assert result.is_error
    assert "booked_for" in result.content[0].text
    assert fake_indico.bookings == 0


async def test_a_token_indico_refuses_mid_call_is_rejected_on_the_next_request(
    indico_mcp_url, fake_indico
):
    # The token check is cached, so a token revoked after it passed reaches
    # a tool, and Indico refuses it there. The refusal evicts the cached
    # check, so the next request gets the 401 a gateway acts on (AF guide X2),
    # not another tool error inside a 200.
    async with Client(f"{indico_mcp_url}/mcp", auth="tok5") as c:
        await c.call_tool("get_event_details", {"event_id": 42})
        lookups = fake_indico.user_lookups
        fake_indico.revoked.add("tok5")
        result = await c.call_tool(
            "get_event_details", {"event_id": int(REFUSED_EVENT)}, raise_on_error=False
        )
    assert result.is_error
    assert result.content[0].text.startswith("[token_rejected] ")
    assert fake_indico.user_lookups == lookups  # served from the cache until now

    resp = await _post_initialize(indico_mcp_url, "tok5")
    assert resp.status_code == 401
    assert fake_indico.user_lookups == lookups + 1


async def test_a_scope_refusal_mid_call_keeps_the_cached_check(
    indico_mcp_url, fake_indico
):
    # Insufficient scope is not a dead token: the broker must not drop it.
    async with Client(f"{indico_mcp_url}/mcp", auth="tok6") as c:
        result = await c.call_tool(
            "get_event_details", {"event_id": int(SCOPE_EVENT)}, raise_on_error=False
        )
    assert result.content[0].text.startswith("[insufficient_scope] ")
    lookups = fake_indico.user_lookups
    assert (await _post_initialize(indico_mcp_url, "tok6")).status_code == 200
    assert fake_indico.user_lookups == lookups


# --- whoami -------------------------------------------------------------------


async def test_whoami_reuses_the_verified_identity(indico_mcp_url, fake_indico):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        lookups = fake_indico.user_lookups
        result = await c.call_tool("whoami", {})
    assert result.structured_content == {
        "instance": "default",
        "base_url": fake_indico.url,
        "token_source": "bearer",
        "user_id": "7",
        "name": "U User",
        "email": "u@example.org",
        "export_api": "ok",
    }
    assert GOOD not in result.content[0].text
    # The identity comes from the cached token check, not another lookup.
    assert fake_indico.user_lookups == lookups


async def test_whoami_finding_the_token_revoked_evicts_it(indico_mcp_url, fake_indico):
    assert (await _post_initialize(indico_mcp_url, "tok8")).status_code == 200
    fake_indico.revoked.add("tok8")
    # One bare tools/call: a Client would follow it with requests of its own,
    # which the eviction already answers with 401.
    headers = {**MCP_HEADERS, "Authorization": "Bearer tok8"}
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "whoami", "arguments": {}},
    }
    async with httpx2.AsyncClient() as http:
        resp = await http.post(f"{indico_mcp_url}/mcp", json=call, headers=headers)
    assert resp.status_code == 200
    [data] = [line[5:] for line in resp.text.splitlines() if line.startswith("data:")]
    result = json.loads(data)["result"]["structuredContent"]
    assert result["export_api"] == "token_rejected"
    assert "re-authorise" in result["next_step"]
    assert (await _post_initialize(indico_mcp_url, "tok8")).status_code == 401


# --- logging (AF guide L1, L2, U3) --------------------------------------------


def _entries(buffer: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines()]


async def _call_with_request_id(
    url: str, tool: str, args: dict[str, Any], request_id: str
) -> None:
    transport = StreamableHttpTransport(
        f"{url}/mcp", headers={"X-Request-ID": request_id}, auth=GOOD
    )
    async with Client(transport) as c:
        await c.call_tool(tool, args, raise_on_error=False)


async def test_a_tool_call_writes_one_tool_call_line(indico_mcp_url, json_log):
    await _call_with_request_id(
        indico_mcp_url, "get_event_details", {"event_id": 42}, "r-1"
    )
    [line] = [e for e in _entries(json_log) if e["event"] == "tool.call"]
    assert line["request_id"] == "r-1"
    assert (line["tool"], line["subject"], line["outcome"]) == (
        "get_event_details",
        "7",
        "success",
    )
    assert isinstance(line["duration_ms"], float)
    assert {"timestamp", "level", "logger"} <= set(line)
    assert "error_category" not in line


async def test_a_failed_tool_call_logs_its_category(indico_mcp_url, json_log):
    await _call_with_request_id(
        indico_mcp_url, "get_event_details", {"event_id": int(SCOPE_EVENT)}, "r-2"
    )
    [line] = [e for e in _entries(json_log) if e["event"] == "tool.call"]
    assert (line["outcome"], line["error_category"]) == ("error", "insufficient_scope")


async def test_the_request_id_reaches_every_line_of_the_request(
    indico_mcp_url, json_log
):
    await _call_with_request_id(
        indico_mcp_url, "get_event_details", {"event_id": 42}, "r-3"
    )
    entries = _entries(json_log)
    events = {e["event"] for e in entries}
    # The server's own lines: one for the tool call, one per HTTP request.
    assert {"tool.call", "http.request"} <= events
    assert {e.get("request_id") for e in entries} == {"r-3"}


async def test_no_log_line_ever_carries_the_token(indico_mcp_url, json_log):
    await _call_with_request_id(
        indico_mcp_url, "get_event_details", {"event_id": 42}, "r-4"
    )
    await _call_with_request_id(
        indico_mcp_url, "get_event_details", {"event_id": int(REFUSED_EVENT)}, "r-5"
    )
    await _post_initialize(indico_mcp_url, "revoked-token")
    text = json_log.getvalue()
    assert text
    assert GOOD not in text
    assert "revoked-token" not in text


async def test_no_log_line_ever_carries_the_arguments(indico_mcp_url, json_log):
    # Even with every library at DEBUG beforehand (as FASTMCP_LOG_LEVEL=DEBUG
    # sets fastmcp's) and the root raised to DEBUG afterwards, neither the
    # MCP layers' argument dumps nor httpx2's Indico URLs reach the log.
    for name in ("fastmcp", "mcp", "httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    observability.configure_logging(json_log)
    logging.getLogger().setLevel(logging.DEBUG)
    query = "zebra-quokka-7731"
    await _call_with_request_id(
        indico_mcp_url, "search_categories", {"query": query}, "r-6"
    )
    text = json_log.getvalue()
    assert '"tool.call"' in text
    assert query not in text


async def test_a_successful_health_probe_writes_no_line(indico_mcp_url, json_log):
    async with httpx2.AsyncClient() as http:
        for _ in range(3):
            await http.get(f"{indico_mcp_url}/healthz")
    # The test's own client logs its requests through httpx2; the server must not.
    server_lines = [e for e in _entries(json_log) if e["logger"] != "httpx2"]
    assert not [e for e in server_lines if "/healthz" in json.dumps(e)]


async def test_the_server_lifespan_opens_and_closes_the_verifiers_client(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    server.configure_http_mode(Config())
    verifier = server.app.auth
    assert isinstance(verifier, IndicoTokenVerifier)
    async with server.lifespan(server.app):
        http = verifier._http
        assert http is not None
        assert not http.is_closed
    assert http.is_closed


async def test_the_token_checks_lines_carry_the_request_id(indico_mcp_url, json_log):
    headers = {
        **MCP_HEADERS,
        "Authorization": "Bearer revoked-token",
        "X-Request-ID": "r-6",
    }
    async with httpx2.AsyncClient() as http:
        resp = await http.post(
            f"{indico_mcp_url}/mcp", json=INITIALIZE, headers=headers
        )
    assert resp.status_code == 401
    [refusal] = [e for e in _entries(json_log) if e["logger"] == "indico_mcp.auth"]
    assert refusal["request_id"] == "r-6"
