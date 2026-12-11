"""Per-caller concurrency bound in front of Indico (AF guide B3)."""

import asyncio
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from indico_mcp import server
from indico_mcp.limits import CallerConcurrencyLimit


def _app(limit: CallerConcurrencyLimit, release: asyncio.Event) -> FastMCP:
    app = FastMCP("limits-test", middleware=[limit])

    @app.tool()
    async def slow(who: str) -> str:
        """Hold a slot until released."""
        await release.wait()
        return who

    return app


def _by_argument(context: Any) -> str:
    return str(context.message.arguments["who"])


async def _call(app: FastMCP, who: str) -> Any:
    async with Client(app) as c:
        return await c.call_tool("slow", {"who": who}, raise_on_error=False)


async def test_a_callers_excess_call_is_refused_with_a_retry_hint():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=1, total=10, wait_seconds=0.05, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    second = await _call(app, "alice")
    release.set()

    assert second.is_error
    assert second.content[0].text.startswith("[rate_limited] ")
    assert "retry" in second.content[0].text
    assert not (await first).is_error


async def test_other_callers_are_not_held_up():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=1, total=10, wait_seconds=0.05, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(_call(app, "bob"))
    await asyncio.sleep(0.05)
    release.set()

    assert not (await first).is_error
    assert not (await second).is_error


async def test_an_excess_call_waits_briefly_for_a_free_slot():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=1, total=10, wait_seconds=5.0, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    release.set()

    assert not (await first).is_error
    assert not (await second).is_error


async def test_the_server_wide_cap_refuses_past_it():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=5, total=1, wait_seconds=0.05, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    second = await _call(app, "bob")
    release.set()

    assert second.is_error
    assert second.content[0].text.startswith("[rate_limited] ")
    assert "retry" in second.content[0].text
    assert not (await first).is_error


async def test_idle_callers_are_forgotten():
    release = asyncio.Event()
    release.set()
    limit = CallerConcurrencyLimit(per_caller=1, total=10, key=_by_argument)
    app = _app(limit, release)

    for who in ("alice", "bob", "carol"):
        assert not (await _call(app, who)).is_error

    assert limit.active_callers() == 0


@pytest.mark.parametrize(("per_caller", "total"), [(0, 1), (1, 0)])
def test_bounds_must_be_positive(per_caller, total):
    with pytest.raises(ValueError, match="positive"):
        CallerConcurrencyLimit(per_caller=per_caller, total=total)


def test_the_server_bounds_every_tool_call():
    limits = [m for m in server.app.middleware if isinstance(m, CallerConcurrencyLimit)]
    assert len(limits) == 1
