"""docs/tools.md documents every tool the server lists, in the modes it lists it.

Each tool has a ``## `name` `` section with an ``**Access:**`` line (read-only
or write, from its annotations) and a ``**Modes:**`` line naming, in
backticks, the modes whose tools/list includes it.
"""

import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from indico_mcp import server
from indico_mcp.config import Config

TOOLS_MD = Path(__file__).parent.parent / "docs" / "tools.md"

MODES = ("stdio", "stdio --read-only", "http", "http --read-only")


def _sections() -> dict[str, str]:
    """Map each ``## `tool` `` heading in docs/tools.md to the text under it."""
    parts = re.split(r"^## `(\w+)`\s*$", TOOLS_MD.read_text(), flags=re.MULTILINE)
    # re.split with one group gives [preamble, name1, body1, name2, body2, ...].
    return dict(zip(parts[1::2], parts[2::2], strict=True))


async def _list() -> dict[str, Any]:
    async with Client(server.app) as client:
        return {t.name: t for t in await client.list_tools()}


@pytest.fixture
async def tools_by_mode(monkeypatch) -> dict[str, dict[str, Any]]:
    """Every mode's tools/list, keyed by mode name as docs/tools.md spells it."""
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.example")
    listed: dict[str, dict[str, Any]] = {}
    server.set_read_only(False)
    listed["stdio"] = await _list()
    server.set_read_only(True)
    listed["stdio --read-only"] = await _list()
    server.set_read_only(False)
    server.configure_http_mode(Config())
    listed["http"] = await _list()
    server.set_read_only(True)
    listed["http --read-only"] = await _list()
    return listed


def test_tools_md_has_no_duplicate_sections():
    names = re.findall(r"^## `(\w+)`\s*$", TOOLS_MD.read_text(), flags=re.MULTILINE)
    assert len(names) == len(set(names))


async def test_tools_md_documents_exactly_the_listed_tools(tools_by_mode):
    listed = set().union(*(set(tools) for tools in tools_by_mode.values()))
    assert set(_sections()) == listed


async def test_tools_md_modes_match_tools_list(tools_by_mode):
    for name, body in _sections().items():
        line = re.search(r"^\*\*Modes:\*\* (.+)$", body, flags=re.MULTILINE)
        assert line, f"{name}: no **Modes:** line"
        documented = set(re.findall(r"`([^`]+)`", line.group(1)))
        assert documented <= set(MODES), f"{name}: unknown mode in {documented}"
        actual = {mode for mode in MODES if name in tools_by_mode[mode]}
        assert documented == actual, name


async def test_tools_md_access_matches_annotations(tools_by_mode):
    tools: dict[str, Any] = {}
    for listed in tools_by_mode.values():
        tools.update(listed)
    for name, body in _sections().items():
        line = re.search(r"^\*\*Access:\*\* (read-only|write)\b", body, re.MULTILINE)
        assert line, f"{name}: no **Access:** line"
        read_only = tools[name].annotations.read_only_hint
        assert (line.group(1) == "read-only") == read_only, name
