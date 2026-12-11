import io
import logging
import os
from collections.abc import Iterator

import pytest

from indico_mcp import observability, server


@pytest.fixture(autouse=True)
def clean_indico_env(monkeypatch):
    """Isolate tests from INDICO_* variables in the shell or a local .env file.

    server.py calls load_dotenv() at import time, so a developer's real
    configuration would otherwise leak into Config() during tests.
    """
    for key in list(os.environ):
        if key.startswith("INDICO_"):
            monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def restore_server_mode():
    """Return the module-level FastMCP app to stdio, read-write mode after each test.

    configure_http_mode and set_read_only change process-wide state (auth,
    tool visibility, instructions), which a server sets once at startup but
    tests change many times. FastMCP has no public API to remove a transform
    or clear its wire-schema cache, so this test-only fixture restores its
    private state directly; nothing in the shipped module does.
    """
    saved_transforms = list(server.app._transforms)
    yield
    server.app._transforms[:] = saved_transforms
    # Holds input schemas seen through transforms that were just removed
    # (e.g. book_room without booked_for); fastmcp refills it on tools/list.
    server.app._wire_input_schemas.clear()
    server.app.auth = None
    server._bearer_auth = False
    server._read_only = False
    server.app.instructions = server._instructions(http=False, read_only=False)


def pytest_addoption(parser):
    """Add command line options for test categories."""
    parser.addoption(
        "--runslow",
        action="store_true",
        default=False,
        help="run slow tests (those against a live Indico instance)",
    )


def pytest_collection_modifyitems(config, items):
    """Skip tests based on command line options."""
    # Skip slow tests unless --runslow option is given
    if not config.getoption("--runslow"):
        skip_slow = pytest.mark.skip(reason="need --runslow option to run")
        for item in items:
            if "slow" in item.keywords:
                item.add_marker(skip_slow)


@pytest.fixture
def json_log() -> Iterator[io.StringIO]:
    """Configure the HTTP transport's JSON logging into a buffer, restoring logging after."""
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    fastmcp_logger = logging.getLogger("fastmcp")
    saved_fastmcp = (fastmcp_logger.handlers[:], fastmcp_logger.propagate)
    quiet_levels = {
        name: logging.getLogger(name).level for name in observability.QUIET_LOGGERS
    }
    buffer = io.StringIO()
    observability.configure_logging(buffer)
    yield buffer
    root.handlers[:], root.level = saved
    for name, level in quiet_levels.items():
        logging.getLogger(name).setLevel(level)
    fastmcp_logger.handlers[:], fastmcp_logger.propagate = saved_fastmcp
