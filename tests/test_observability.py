"""JSON log lines, the request id and the access line (AF guide L1, L2, L3)."""

import io
import json
import logging
import re
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from indico_mcp import server
from indico_mcp.observability import (
    HEALTH_PATH,
    MAX_REQUEST_ID_CHARS,
    JsonFormatter,
    RequestLogMiddleware,
    request_id_var,
)


@pytest.fixture
def log_lines(json_log: io.StringIO) -> Callable[[], list[dict[str, Any]]]:
    """Return a reader of the JSON lines logged so far."""

    def read() -> list[dict[str, Any]]:
        entries = [json.loads(line) for line in json_log.getvalue().splitlines()]
        # The tests' own HTTP client logs its requests through httpx2.
        return [e for e in entries if e["logger"] != "httpx2"]

    return read


def test_a_line_carries_the_standard_fields_and_the_request_id():
    record = logging.LogRecord(
        "indico_mcp", logging.INFO, "f", 1, "tool.call", (), None
    )
    record.fields = {"tool": "whoami", "outcome": "success"}
    reset = request_id_var.set("abc")
    try:
        entry = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(reset)
    assert entry.pop("timestamp").endswith("+00:00")
    assert entry == {
        "level": "info",
        "logger": "indico_mcp",
        "event": "tool.call",
        "request_id": "abc",
        "tool": "whoami",
        "outcome": "success",
    }


def test_configure_logging_writes_every_line_as_json(log_lines):
    logging.getLogger("indico_mcp.auth").warning("Token refused: HTTP %d", 401)
    logging.getLogger("fastmcp.server").warning("Error calling tool %r", "x")
    entries = log_lines()
    assert [(e["logger"], e["level"], e["event"]) for e in entries] == [
        ("indico_mcp.auth", "warning", "Token refused: HTTP 401"),
        ("fastmcp.server", "warning", "Error calling tool 'x'"),
    ]


# --- the access line ----------------------------------------------------------


def _app(health_status: int) -> Starlette:
    async def healthz(_request: Request) -> Response:
        return PlainTextResponse("ok", status_code=health_status)

    async def mcp(_request: Request) -> Response:
        logging.getLogger("indico_mcp").info("inside")
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Route(HEALTH_PATH, healthz), Route("/mcp", mcp, methods=["POST"])],
        middleware=[Middleware(RequestLogMiddleware)],
    )


async def _get(app: Starlette, method: str, path: str, **headers: str) -> None:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://t") as http:
        await http.request(method, path, headers=headers)


async def test_a_successful_health_probe_writes_no_line(log_lines):
    for _ in range(3):
        await _get(_app(200), "GET", HEALTH_PATH)
    assert log_lines() == []


async def test_a_failing_health_probe_is_logged(log_lines):
    await _get(_app(503), "GET", HEALTH_PATH)
    [entry] = log_lines()
    assert (entry["event"], entry["path"], entry["status"]) == (
        "http.request",
        HEALTH_PATH,
        503,
    )


async def test_every_line_of_a_request_carries_the_brokers_request_id(log_lines):
    await _get(_app(200), "POST", "/mcp", **{"X-Request-ID": "req-1"})
    entries = log_lines()
    assert [e["event"] for e in entries] == ["inside", "http.request"]
    assert {e["request_id"] for e in entries} == {"req-1"}
    access = entries[1]
    assert (access["method"], access["path"], access["status"]) == ("POST", "/mcp", 200)
    assert isinstance(access["duration_ms"], float)


async def test_a_request_without_an_id_gets_one(log_lines):
    await _get(_app(200), "POST", "/mcp")
    ids = {e["request_id"] for e in log_lines()}
    [only] = ids
    assert re.fullmatch(r"[0-9a-f]{32}", only)


async def test_a_long_request_id_is_cut(log_lines):
    await _get(_app(200), "POST", "/mcp", **{"X-Request-ID": "x" * 1000})
    assert {e["request_id"] for e in log_lines()} == {"x" * MAX_REQUEST_ID_CHARS}


# --- transports ---------------------------------------------------------------


def test_stdio_never_writes_logs_to_stdout(monkeypatch, capsys):
    # stdout carries the MCP protocol over stdio.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")

    def run(*_args: Any, **_kwargs: Any) -> None:
        logging.getLogger("indico_mcp").warning("a log line")

    monkeypatch.setattr(server.app, "run", run)
    server.main(["--transport", "stdio"])
    assert capsys.readouterr().out == ""


def test_http_mode_logs_json_and_serves_the_request_log_outermost(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    seen: dict[str, Any] = {}

    def run(asgi_app: Any, **kwargs: Any) -> None:
        seen.update(kwargs, app=asgi_app)

    monkeypatch.setattr(uvicorn, "run", run)
    configured: list[Any] = []
    monkeypatch.setattr(
        server, "configure_logging", lambda *args: configured.append(args)
    )
    server.main(["--transport", "http", "--port", "9999"])
    assert configured == [()]
    # Outside fastmcp's own middleware, so the token check's lines carry the id too.
    assert isinstance(seen["app"], RequestLogMiddleware)
    assert seen["access_log"] is False
    assert seen["log_config"] is None
    assert seen["port"] == 9999


@pytest.mark.parametrize(
    ("call", "category"),
    [
        (("no_such_tool", {}), "not_found"),
        (("get_event_details", {"event_id": "not a number"}), "invalid_argument"),
    ],
    ids=["unknown-tool", "bad-argument"],
)
async def test_a_call_fastmcp_refuses_is_logged_with_its_category(
    monkeypatch, log_lines, call, category
):
    # fastmcp refuses these before any tool runs; they are the caller's
    # mistakes, not faults in the server.
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    tool, args = call
    async with Client(server.app) as c:
        with pytest.raises(ToolError):
            await c.call_tool(tool, args)
    [line] = [e for e in log_lines() if e["event"] == "tool.call"]
    assert (line["tool"], line["error_category"]) == (tool, category)
