"""A per-caller concurrency bound in front of the shared Indico instance.

Agents fan out: one caller's burst of parallel tool calls would otherwise
reach Indico all at once, and every other user of the same instance would feel
it (AF guide B3). Each tool call holds one slot for its caller and one of the
server's, for as long as it runs. A call that cannot get both within one
deadline of a few seconds is refused with a tool error that says to retry
with fewer calls in parallel: excess calls never queue without bound.

The caller is the verified identity of the request: the Indico user ID in HTTP
mode. Over stdio there is one local user, whose own fan-out the per-caller
bound would only throttle, so only the server-wide bound applies there.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .errors import IndicoToolError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import mcp.types as mt
    from fastmcp.tools import ToolResult

# Tool calls one caller may have running at once, and the server in all.
PER_CALLER_CONCURRENCY = 4
TOTAL_CONCURRENCY = 16
# How long an excess call waits for both slots together before it is refused:
# well below the 30 s a gateway such as the AF MCP broker allows a tool call.
# With the client's 20 s budget for one read (client._READ_BUDGET_SECONDS), a
# call that gets its slots and makes one read still finishes within it.
WAIT_SECONDS = 5.0


def _verified_caller(_context: Any) -> str | None:
    """Return the verified caller's Indico user ID, or None over stdio."""
    access = get_access_token()
    if access is None:
        return None
    if not access.subject:
        # Never pool unidentified callers into one shared bucket.
        msg = "Could not identify the caller of this request; reconnect and retry."
        raise IndicoToolError(msg, category="auth_required")
    return access.subject


class CallerConcurrencyLimit(Middleware):
    """Bound concurrent tool calls per caller and in all; refuse the excess."""

    def __init__(
        self,
        per_caller: int = PER_CALLER_CONCURRENCY,
        total: int = TOTAL_CONCURRENCY,
        wait_seconds: float = WAIT_SECONDS,
        key: Callable[[Any], str | None] = _verified_caller,
    ) -> None:
        """Allow `per_caller` calls per caller and `total` in all, waiting up to `wait_seconds`.

        `key` names the caller of a request; None means no per-caller bound.
        """
        if per_caller < 1 or total < 1:
            msg = "concurrency bounds must be positive"
            raise ValueError(msg)
        self._per_caller = per_caller
        self._total_limit = total
        self._wait = wait_seconds
        self._key = key
        self._loop: asyncio.AbstractEventLoop | None = None
        self._total = asyncio.Semaphore(total)
        # Per-caller semaphores, with the calls holding or waiting for each, so
        # an idle caller's entry is dropped and the table stays small.
        self._callers: dict[str, tuple[asyncio.Semaphore, int]] = {}

    def active_callers(self) -> int:
        """Return how many callers have a call running or waiting."""
        return len(self._callers)

    def _bind_to_running_loop(self) -> None:
        # asyncio primitives belong to one event loop; a server runs in one,
        # but a new loop (as each test makes) starts from a clean state.
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop = loop
            self._total = asyncio.Semaphore(self._total_limit)
            self._callers.clear()

    def _join(self, caller: str) -> asyncio.Semaphore:
        semaphore, users = self._callers.get(
            caller, (asyncio.Semaphore(self._per_caller), 0)
        )
        self._callers[caller] = (semaphore, users + 1)
        return semaphore

    def _leave(self, caller: str) -> None:
        semaphore, users = self._callers[caller]
        if users <= 1:
            del self._callers[caller]
        else:
            self._callers[caller] = (semaphore, users - 1)

    @staticmethod
    async def _acquire(
        semaphore: asyncio.Semaphore, deadline: float, refusal: str
    ) -> None:
        try:
            async with asyncio.timeout_at(deadline):
                await semaphore.acquire()
        except TimeoutError:
            raise IndicoToolError(refusal, category="rate_limited") from None

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: Callable[
            [MiddlewareContext[mt.CallToolRequestParams]], Awaitable[ToolResult]
        ],
    ) -> ToolResult:
        """Run the call holding a slot for its caller and one of the server's."""
        self._bind_to_running_loop()
        # One deadline for both waits, so the total never exceeds self._wait.
        deadline = asyncio.get_running_loop().time() + self._wait
        caller = self._key(context)
        if caller is None:
            return await self._run(context, call_next, deadline)
        semaphore = self._join(caller)
        try:
            await self._acquire(
                semaphore,
                deadline,
                f"Too many Indico calls from you at once (at most {self._per_caller}). "
                "This is transient: retry when an earlier call has finished, and "
                "make fewer calls in parallel.",
            )
            try:
                return await self._run(context, call_next, deadline)
            finally:
                semaphore.release()
        finally:
            self._leave(caller)

    async def _run(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: Callable[
            [MiddlewareContext[mt.CallToolRequestParams]], Awaitable[ToolResult]
        ],
        deadline: float,
    ) -> ToolResult:
        await self._acquire(
            self._total,
            deadline,
            f"The server is at its limit of {self._total_limit} concurrent "
            "Indico calls. This is transient: retry shortly, with fewer calls "
            "in parallel.",
        )
        try:
            return await call_next(context)
        finally:
            self._total.release()
