"""
Integration tests for the streamable-HTTP transport.

Both sides run as real uvicorn servers on loopback ports: indico-mcp in HTTP
mode, and a small stand-in for an Indico instance that implements just the
endpoints these tests touch (`/api/user/` and one `/export/` resource).
Nothing inside the indico-mcp process is patched.
"""

import asyncio
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import httpx
import pytest
import respx
from fastmcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from _servers import free_port, serve
from indico_mcp import server
from indico_mcp.client import IndicoClient
from indico_mcp.config import Config, InstanceConfig

GOOD = "good-token"
DOWN = "indico-is-down"
MAINTENANCE = "indico-serves-a-maintenance-page"

INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@dataclass
class FakeIndico:
    url: str
    user_lookups: int = 0
    export_auth: list[str | None] = field(default_factory=list)
    # (event_id, Authorization header) for every export request.
    export_seen: list[tuple[str, str | None]] = field(default_factory=list)


@pytest.fixture
def fake_indico() -> Iterator[FakeIndico]:
    port = free_port()
    state = FakeIndico(url=f"http://127.0.0.1:{port}")

    async def api_user(request: Request) -> Response:
        state.user_lookups += 1
        auth = request.headers.get("authorization", "")
        if auth == f"Bearer {GOOD}":
            return JSONResponse({"id": 7, "email": "u@example.org", "first_name": "U",
                                 "last_name": "Ser", "admin": False})
        if auth == f"Bearer {DOWN}":
            return Response(status_code=503)
        if auth == f"Bearer {MAINTENANCE}":
            return Response("<html>maintenance</html>", media_type="text/html")
        if (m := re.fullmatch(r"Bearer tok(\d+)", auth)) is not None:
            return JSONResponse({"id": int(m[1]), "email": f"u{m[1]}@example.org",
                                 "first_name": "U", "last_name": m[1], "admin": False})
        return JSONResponse({"error": "invalid_token"}, status_code=401)

    async def export_event(request: Request) -> Response:
        state.export_auth.append(request.headers.get("authorization"))
        # Yield so that concurrent callers' requests interleave here.
        await asyncio.sleep(0.01)
        state.export_seen.append((request.path_params["event_id"], request.headers.get("authorization")))
        return JSONResponse({"count": 1, "results": [
            {"id": request.path_params["event_id"], "title": "Weekly meeting",
             "startDate": {"date": "2026-01-02", "time": "10:00:00", "tz": "UTC"},
             "contributions": []},
        ]})

    app = Starlette(routes=[
        Route("/api/user/", api_user),
        Route("/export/event/{event_id}.json", export_event),
    ])
    with serve(app, port):
        yield state


@pytest.fixture
def indico_mcp_url(monkeypatch, fake_indico) -> Iterator[str]:
    monkeypatch.setenv("INDICO_BASE_URL", fake_indico.url)
    server.configure_http_auth(Config())
    port = free_port()
    try:
        with serve(server.app.http_app(stateless_http=True), port):
            yield f"http://127.0.0.1:{port}"
    finally:
        server.reset_auth()


async def _post_initialize(url: str, token: str | None) -> httpx.Response:
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient() as http:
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
    assert [(r.name, r.levelname) for r in caplog.records] == [("indico_mcp.auth", "WARNING")]
    assert "HTTP 503" in caplog.records[0].getMessage()


async def test_malformed_token_check_reply_is_503_not_500(indico_mcp_url, caplog):
    with caplog.at_level(logging.WARNING):
        resp = await _post_initialize(indico_mcp_url, MAINTENANCE)
    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"
    assert [(r.name, r.levelname) for r in caplog.records] == [("indico_mcp.auth", "WARNING")]


async def test_tool_call_uses_the_callers_own_token(indico_mcp_url, fake_indico):
    async with Client(f"{indico_mcp_url}/mcp", auth=GOOD) as c:
        result = await c.call_tool("get_event_details", {"event_id": 42})
    assert result.data["title"] == "Weekly meeting"
    assert fake_indico.export_auth == [f"Bearer {GOOD}"]


async def test_concurrent_callers_each_reach_indico_with_their_own_token(indico_mcp_url, fake_indico):
    # One server and one IndicoClient serve every caller. Each caller's
    # Indico request must carry that caller's token, even while other
    # callers' requests are in flight (AF guide X1).
    async def one(i: int) -> None:
        async with Client(f"{indico_mcp_url}/mcp", auth=f"tok{i}") as c:
            await c.call_tool("get_event_details", {"event_id": 100 + i})

    await asyncio.gather(*(one(i) for i in range(10)))
    assert len(fake_indico.export_seen) == 10
    assert all(auth == f"Bearer tok{int(event_id) - 100}" for event_id, auth in fake_indico.export_seen)


async def test_healthz_needs_no_token(indico_mcp_url):
    async with httpx.AsyncClient() as http:
        resp = await http.get(f"{indico_mcp_url}/healthz")
    assert resp.status_code == 200


@respx.mock
async def test_no_verified_caller_never_falls_back_to_an_anonymous_request():
    # The /mcp auth middleware means a tool never runs without a verified
    # caller. If a route or library change broke that, an anonymous request
    # would silently return public-only data instead of failing; the token
    # provider must refuse rather than return None.
    route = respx.get("https://indico.example/export/event/1.json").mock(
        return_value=httpx.Response(200, json={"results": []}))
    client = IndicoClient(InstanceConfig("default", "https://indico.example", None),
                          server._caller_token)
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
        server.configure_http_auth(Config())
    assert server.app.auth is None


def test_http_mode_refuses_multiple_instances(monkeypatch):
    # A caller's token is only valid at the Indico instance that issued it.
    monkeypatch.setenv("INDICO_INSTANCES", "a,b")
    monkeypatch.setenv("INDICO_A_URL", "https://a.example")
    monkeypatch.setenv("INDICO_B_URL", "https://b.example")
    with pytest.raises(ValueError, match="one Indico instance"):
        server.configure_http_auth(Config())
    assert server.app.auth is None


def test_cli_rejects_bad_http_configuration_with_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    monkeypatch.setenv("INDICO_TOKEN", "indp_shared")
    with pytest.raises(SystemExit) as exc:
        server.main(["--transport", "http"])
    assert exc.value.code == 2
    assert "INDICO_TOKEN" in capsys.readouterr().err
    assert server.app.auth is None
