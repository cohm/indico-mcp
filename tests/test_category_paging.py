"""get_category_contributions paging against a brute-force oracle.

The fake export behaves like Indico's category export: ORDER BY start time
only (ties shuffled per request), LIMIT/OFFSET in SQL, then hidden events
dropped. Every case is seeded, so the shuffles are deterministic.
"""

import itertools
import random
from typing import Any

import httpx2
import httpx2_respx as respx
import pytest
from fastmcp import Client

from indico_mcp import server

BASE = "https://indico.example"

# Contribution rows as (event_id, contribution_id).
Row = tuple[int, str]


@pytest.fixture
def mcp_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    monkeypatch.setenv("INDICO_TOKEN", "indp_test")
    monkeypatch.setenv("INDICO_ROOMS_CACHE_DIR", str(tmp_path))


class FakeCategory:
    """Indico's categ export over events with the given start times."""

    def __init__(
        self,
        starts: list[int],
        *,
        seed: int,
        hidden: frozenset[int] = frozenset(),
        one_contribution_each: bool = False,
    ) -> None:
        rng = random.Random(seed)
        self.events: list[dict[str, Any]] = []
        for eid, start in enumerate(starts, start=1):
            k = 1 if one_contribution_each else rng.randint(0, 3)
            self.events.append(
                {
                    "id": str(eid),
                    "title": f"E{eid}",
                    "startDate": {
                        "date": "2024-07-17",
                        "time": f"{start:05d}",
                        "tz": "UTC",
                    },
                    "contributions": [
                        {"id": f"{eid}-{j}", "title": "t"} for j in range(k)
                    ],
                }
            )
        self.hidden = {str(h) for h in hidden}
        self.rng = random.Random(seed + 1000)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        ordered: list[dict[str, Any]] = []
        for _, run in itertools.groupby(
            self.events, key=lambda e: e["startDate"]["time"]
        ):
            run_events = list(run)
            self.rng.shuffle(run_events)
            ordered += run_events
        rows = ordered[offset : offset + limit]
        visible = [e for e in rows if e["id"] not in self.hidden]
        return httpx2.Response(200, json={"count": len(visible), "results": visible})

    def oracle(self) -> list[Row]:
        """Every visible contribution, in (start, event ID) order."""
        visible = [e for e in self.events if e["id"] not in self.hidden]
        visible.sort(key=lambda e: (e["startDate"]["time"], int(e["id"])))
        return [(int(e["id"]), c["id"]) for e in visible for c in e["contributions"]]


async def page_all(limit: int) -> tuple[list[Row], list[dict[str, Any]]]:
    """Follow next_offset to the end; return every row and every page."""
    rows: list[Row] = []
    pages: list[dict[str, Any]] = []
    offset: int | None = 0
    async with Client(server.app) as c:
        while offset is not None:
            assert len(pages) < 10_000
            result = await c.call_tool(
                "get_category_contributions",
                {"category_id": 5, "limit": limit, "offset": offset},
            )
            page = result.structured_content
            pages.append(page)
            rows += [(int(i["event_id"]), i["id"]) for i in page["items"]]
            offset = page.get("next_offset")
    return rows, pages


def flagged(pages: list[dict[str, Any]]) -> bool:
    """Whether any page said a run of tied events may be missing events."""
    return any(p["truncated"] and "start at" in (p.get("note") or "") for p in pages)


@pytest.fixture
def serve(monkeypatch):
    def install(fake: FakeCategory, batch: int) -> None:
        monkeypatch.setattr(server, "_CATEGORY_EVENT_BATCH", batch)
        # No batch cap, so only the tie handling decides what is read.
        monkeypatch.setattr(server, "_MAX_CATEGORY_EVENT_BATCHES", 10_000)
        respx.get(f"{BASE}/export/categ/5.json").mock(side_effect=fake)

    return install


# name: (start times, batch size); every run of ties is shorter than the batch.
SHORT_RUNS = {
    "run_spans_a_boundary": ([1, 2, *[3] * 3, 4, 5], 4),
    "ties_at_end": ([1, 2, 3, *[4] * 3], 4),
    "exact_multiple_empty_next": ([1, 2, 3, 4, 5, 6, 7, 8], 4),
    "ties_at_end_exact_multiple": ([1, 2, 3, 4, 5, 6, 7, 7], 4),
}

# Runs of a batch or more, which cannot be held back whole.
LONG_RUNS = {
    "run_spans_two_boundaries": ([1, 2, *[3] * 9, 4, 5], 4),
    "run_larger_than_batch": ([*[1] * 7, 2, 3], 4),
    "run_equals_batch": ([1, *[2] * 4, 3], 4),
    "all_one_start": ([1] * 10, 4),
}


@respx.mock
@pytest.mark.usefixtures("mcp_env")
@pytest.mark.parametrize("name", list(SHORT_RUNS))
@pytest.mark.parametrize("limit", [1, 3, 200])
async def test_short_runs_come_exactly_once(serve, name, limit):
    starts, batch = SHORT_RUNS[name]
    fake = FakeCategory(starts, seed=7, one_contribution_each=True)
    serve(fake, batch)

    rows, pages = await page_all(limit)

    assert rows == fake.oracle()
    assert not flagged(pages)


@respx.mock
@pytest.mark.usefixtures("mcp_env")
@pytest.mark.parametrize("seed", range(40))
async def test_random_short_runs_come_exactly_once(serve, seed):
    rng = random.Random(seed)
    n = rng.randint(0, 60)
    batch = rng.randint(4, 9)
    starts: list[int] = []
    start = 0
    while len(starts) < n:
        start += 1
        starts += [start] * rng.randint(1, batch - 1)
    fake = FakeCategory(starts[:n], seed=seed)
    serve(fake, batch)

    rows, pages = await page_all(rng.randint(1, 7))

    assert rows == fake.oracle()
    assert not flagged(pages)


@respx.mock
@pytest.mark.usefixtures("mcp_env")
@pytest.mark.parametrize("name", list(LONG_RUNS))
@pytest.mark.parametrize("limit", [1, 3, 200])
async def test_long_runs_are_flagged(serve, name, limit):
    starts, batch = LONG_RUNS[name]
    fake = FakeCategory(starts, seed=7, one_contribution_each=True)
    serve(fake, batch)

    rows, pages = await page_all(limit)

    assert flagged(pages)
    if len(pages) == 1:
        # One call reads each event at most once; across calls the run's order
        # can differ, which the note owns up to.
        assert len(rows) == len(set(rows))


@respx.mock
@pytest.mark.usefixtures("mcp_env")
@pytest.mark.parametrize("seed", range(40))
async def test_random_runs_are_complete_or_flagged(serve, seed):
    rng = random.Random(seed)
    n = rng.randint(0, 60)
    batch = rng.randint(2, 9)
    starts = sorted(rng.randint(1, max(1, n // 3)) for _ in range(n))
    fake = FakeCategory(starts, seed=seed)
    serve(fake, batch)

    rows, pages = await page_all(rng.randint(1, 7))

    assert rows == fake.oracle() or flagged(pages)


@respx.mock
@pytest.mark.usefixtures("mcp_env")
@pytest.mark.xfail(
    strict=True,
    reason="Indico applies LIMIT before dropping hidden events, so a short "
    "batch ends the scan early: cohm/indico-mcp#46",
)
@pytest.mark.parametrize("seed", range(20))
async def test_hidden_events_do_not_end_the_scan(serve, seed):
    rng = random.Random(seed)
    n = rng.randint(20, 60)
    starts = list(range(1, n + 1))  # no ties at all
    hidden = frozenset(rng.sample(range(1, n + 1), k=n // 10))
    fake = FakeCategory(starts, seed=seed, hidden=hidden)
    serve(fake, 8)

    rows, _ = await page_all(5)

    assert rows == fake.oracle()
