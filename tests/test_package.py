from __future__ import annotations

import importlib.metadata

import indico_mcp as m


def test_version() -> None:
    assert importlib.metadata.version("indico-mcp") == m.__version__
