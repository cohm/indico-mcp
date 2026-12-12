"""Per-caller concurrency bound in front of Indico (AF guide B3)."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.tools import ToolResult

from indico_mcp import limits, server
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


async def test_stdio_applies_only_the_server_wide_cap():
    # Over stdio there is one local user and no verified identity, so the
    # per-caller bound would only throttle that user's own fan-out.
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(per_caller=1, total=3, wait_seconds=0.05)
    app = _app(limit, release)

    held = [asyncio.create_task(_call(app, str(i))) for i in range(3)]
    await asyncio.sleep(0.05)
    refused = await _call(app, "x")
    release.set()

    assert not any(r.is_error for r in await asyncio.gather(*held))
    assert refused.is_error
    assert "server is at its limit" in refused.content[0].text


def _context(who: str) -> Any:
    return SimpleNamespace(message=SimpleNamespace(arguments={"who": who}))


async def test_cancelled_calls_give_back_their_slots():
    limit = CallerConcurrencyLimit(
        per_caller=1, total=1, wait_seconds=5.0, key=_by_argument
    )
    running = asyncio.Event()
    never = asyncio.Event()

    ok = ToolResult(content="ok")

    async def hold(_context: Any) -> ToolResult:
        running.set()
        await never.wait()
        return ok

    async def done(_context: Any) -> ToolResult:
        return ok

    active = asyncio.create_task(limit.on_call_tool(_context("alice"), hold))
    await running.wait()
    # bob waits for the server-wide slot, alice's second call for her own.
    waiting = [
        asyncio.create_task(limit.on_call_tool(_context(who), hold))
        for who in ("bob", "alice")
    ]
    await asyncio.sleep(0.05)

    for task in [*waiting, active]:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert limit.active_callers() == 0
    # Every slot is free again: a call runs at once for either caller.
    for who in ("alice", "bob"):
        async with asyncio.timeout(1):
            assert await limit.on_call_tool(_context(who), done) is ok


async def test_listing_tools_is_not_held_up_by_a_full_bucket():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=1, total=1, wait_seconds=0.05, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    async with Client(app) as c:
        tools = await c.list_tools()
    release.set()

    assert [t.name for t in tools] == ["slow"]
    assert not (await first).is_error


def test_a_verified_caller_is_keyed_by_indico_user(monkeypatch):
    token = AccessToken(token="t", client_id="indico", scopes=[], subject="42")
    monkeypatch.setattr(limits, "get_access_token", lambda: token)
    assert limits._verified_caller(None) == "42"


def test_a_verified_caller_without_a_subject_is_refused(monkeypatch):
    # Never pool unidentified callers into one shared bucket.
    token = AccessToken(token="t", client_id="indico", scopes=[], subject=None)
    monkeypatch.setattr(limits, "get_access_token", lambda: token)
    with pytest.raises(ToolError, match=r"^\[auth_required\] .*identify"):
        limits._verified_caller(None)


def test_stdio_has_no_caller_key(monkeypatch):
    monkeypatch.setattr(limits, "get_access_token", lambda: None)
    assert limits._verified_caller(None) is None


async def test_both_waits_share_one_deadline():
    # alice's own slot frees after most of the deadline; the server-wide slot
    # stays taken. Her call must be refused when the one deadline runs out,
    # not after a second full wait for the server-wide slot.
    wait = 0.3
    limit = CallerConcurrencyLimit(
        per_caller=1, total=2, wait_seconds=wait, key=_by_argument
    )
    ok = ToolResult(content="ok")
    never = asyncio.Event()
    running = asyncio.Event()

    async def hold(_context: Any) -> ToolResult:
        running.set()
        await never.wait()
        return ok

    async def hold_briefly(_context: Any) -> ToolResult:
        running.set()
        await asyncio.sleep(0.2)
        return ok

    alice_first = asyncio.create_task(
        limit.on_call_tool(_context("alice"), hold_briefly)
    )
    await running.wait()
    running.clear()
    # bob takes the second server-wide slot and keeps it; when alice's first
    # call ends, her own slot and its server-wide slot are free, so a third
    # caller takes that one.
    bob = asyncio.create_task(limit.on_call_tool(_context("bob"), hold))
    await running.wait()
    running.clear()

    loop = asyncio.get_running_loop()
    started = loop.time()
    alice_second = asyncio.create_task(limit.on_call_tool(_context("alice"), hold))
    await asyncio.sleep(0.1)
    carol = asyncio.create_task(limit.on_call_tool(_context("carol"), hold))
    # wait_for: a regression that let alice's call through would otherwise
    # hang in hold() instead of failing.
    with pytest.raises(ToolError, match=r"^\[rate_limited\] "):
        await asyncio.wait_for(alice_second, 2)
    elapsed = loop.time() - started

    # Two separate waits would take about 2 * wait (0.5 s here).
    assert elapsed < 2 * wait - 0.05
    # The refused call gave back alice's own slot: only bob and carol remain.
    assert limit.active_callers() == 2
    for task in (alice_first, bob, carol):
        task.cancel()
    await asyncio.gather(alice_first, bob, carol, return_exceptions=True)

    async def done(_context: Any) -> ToolResult:
        return ok

    # With the others gone, alice's next call runs at once.
    assert await asyncio.wait_for(limit.on_call_tool(_context("alice"), done), 1) is ok


async def test_a_refusal_suggests_fewer_parallel_calls():
    release = asyncio.Event()
    limit = CallerConcurrencyLimit(
        per_caller=1, total=10, wait_seconds=0.05, key=_by_argument
    )
    app = _app(limit, release)

    first = asyncio.create_task(_call(app, "alice"))
    await asyncio.sleep(0.05)
    second = await _call(app, "alice")
    release.set()
    await first

    assert "fewer" in second.content[0].text
    assert "parallel" in second.content[0].text
