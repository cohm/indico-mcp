"""Request id, JSON logs and the access line, so one call can be followed end to end.

A gateway or proxy in front of the server can send its correlation id as
``X-Request-ID``; without one the server generates an id. In HTTP mode
``RequestLogMiddleware`` binds it for the request and writes the access line,
``JsonFormatter`` puts it on every line written meanwhile (AF guide L1, L2),
and ``ToolCallMiddleware`` writes one ``tool.call`` line per tool invocation. A
health probe that succeeds writes no line (L3).

Over stdio, stdout carries the MCP protocol, so logging is never pointed there:
``configure_logging`` is called for the HTTP transport only.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

from fastmcp.exceptions import NotFoundError, ValidationError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from starlette.datastructures import Headers

from .errors import ErrorCategory, IndicoToolError

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.tools import ToolResult
    from mcp.types import CallToolRequestParams
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEALTH_PATH = "/healthz"
MAX_REQUEST_ID_CHARS = 128

# Library loggers whose verbose lines carry what a call sends: httpx2 (the HTTP
# client of this server and of the MCP SDK), httpcore2 under it, and httpx and
# httpcore log every URL, query string included, at INFO, and the MCP SDK and
# fastmcp dump tool arguments at DEBUG. Their levels are pinned so no
# argument reaches the log whatever the root level is (AF guide U3).
QUIET_LOGGERS = {
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "httpx2": logging.WARNING,
    "httpcore2": logging.WARNING,
    "mcp": logging.INFO,
    "fastmcp": logging.INFO,
}

log = logging.getLogger("indico_mcp")
# The caller's X-Request-ID for the request being served. A ContextVar so tool
# code and library log calls carry it without passing it around.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


class JsonFormatter(logging.Formatter):
    """One JSON object per line with the standard fields.

    Call-specific fields travel as ``extra={"fields": {...}}``.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Render the record as a single JSON line."""
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        if request_id := request_id_var.get():
            entry["request_id"] = request_id
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(stream: TextIO | None = None) -> None:
    """Send every log line, the server's, fastmcp's and uvicorn's, to *stream* as JSON.

    *stream* defaults to stdout, which is safe because only the HTTP transport
    calls this; stdio uses stdout for the MCP protocol.
    """
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # fastmcp gives its logger its own (rich, stderr) handler and stops it
    # propagating; route it through the JSON handler like everything else.
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.handlers.clear()
    fastmcp_logger.propagate = True
    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


class RequestLogMiddleware:
    """Bind ``X-Request-ID`` for the request and write its access line.

    The caller's id is authoritative; one is generated only when the header is
    absent, so every line still carries an id. A health probe that succeeds
    writes no access line; a failing one does.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap *app*."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one request inside its request-id context."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header = Headers(scope=scope).get("x-request-id", "")
        reset = request_id_var.set(header[:MAX_REQUEST_ID_CHARS] or uuid.uuid4().hex)
        status = 500
        started = time.perf_counter()

        async def send_and_note_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note_status)
        finally:
            if scope["path"] != HEALTH_PATH or status >= 400:
                log.info(
                    "http.request",
                    extra={
                        "fields": {
                            "method": scope["method"],
                            "path": scope["path"],
                            "status": status,
                            "duration_ms": round(
                                (time.perf_counter() - started) * 1000, 1
                            ),
                        }
                    },
                )
            request_id_var.reset(reset)


class ToolCallMiddleware(Middleware):
    """One ``tool.call`` line per tool invocation.

    The line carries the tool name, duration, outcome and, over HTTP, the
    verified caller's Indico user ID as ``subject``; a failure adds its
    ``error_category``. Never the token, the arguments or the result (U3).
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Time the call and log how it went."""
        fields: dict[str, Any] = {"tool": context.message.name, "outcome": "error"}
        access = get_access_token()
        if access is not None and access.subject:
            fields["subject"] = access.subject
        started = time.perf_counter()
        try:
            result = await call_next(context)
            fields["outcome"] = "success"
        except IndicoToolError as exc:
            fields["error_category"] = exc.category
            raise
        except (ValidationError, NotFoundError) as exc:
            # fastmcp refused the call before the tool ran: bad arguments or
            # an unknown tool, the caller's mistake rather than a fault.
            category: ErrorCategory = (
                "invalid_argument" if isinstance(exc, ValidationError) else "not_found"
            )
            fields["error_category"] = category
            raise
        except Exception:
            # A fault in the server rather than a failure it reports.
            fields["error_category"] = "internal"
            raise
        finally:
            fields["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
            log.info("tool.call", extra={"fields": fields})
        return result
