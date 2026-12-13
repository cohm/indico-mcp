"""Copyright (c) 2026 Christian Ohm. MIT License.

indico-mcp: MCP server for the Indico meeting agenda system
"""

from __future__ import annotations

try:
    from indico_mcp._version import version as __version__
except ModuleNotFoundError:  # pragma: no cover - depends on how it was installed
    # _version.py is written by the hatch-vcs build hook and is not in git. An
    # editable install reused without a rebuild (pixi's cached CI environment
    # on a fresh checkout) has the package metadata but no _version.py.
    from importlib.metadata import version as _metadata_version

    __version__ = _metadata_version("indico-mcp")

__all__ = ["__version__"]
