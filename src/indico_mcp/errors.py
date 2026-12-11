"""Stable error categories for tool failures (AF guide E1, E2, E3).

Every tool failure reaches the caller as a ``ToolError`` (``isError: true``)
whose text starts with its category in brackets, e.g. ``[not_found] ...``, so
a client, the gateway's audit or a log query can chart failures by category
without parsing the prose. The prose after it says what to do next.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastmcp.exceptions import ToolError

ErrorCategory = Literal[
    # The ID, name or endpoint does not exist on this Indico instance.
    "not_found",
    # The arguments passed the schema but cannot be served as given.
    "invalid_argument",
    # The content needs a token and none was sent.
    "auth_required",
    # Indico refused the token: invalid, expired or revoked.
    "token_rejected",
    # The token is valid but lacks the scope this request needs.
    "insufficient_scope",
    # Indico refused the token's owner access to this content.
    "forbidden",
    # Indico could not be reached, or a gateway in front of it answered
    # 502/503/504; a retry may succeed.
    "upstream_unavailable",
    # Indico, or this server's concurrency bound, asked the caller to slow down.
    "rate_limited",
    # The result or file is over a size limit.
    "too_large",
    # Indico answered in a way none of the above describes, such as its own
    # HTTP 500 or a success whose body is not JSON; repeating will not help.
    "upstream_error",
]


class IndicoToolError(ToolError):
    """A tool failure with a stable category, rendered as ``[category] message``."""

    def __init__(self, message: str, *, category: ErrorCategory) -> None:
        """Prefix ``message`` with ``category`` for the caller."""
        # A tool error is an expected outcome the caller can act on, not a
        # server fault, so fastmcp logs it as a warning without a traceback.
        super().__init__(f"[{category}] {message}", log_level=logging.WARNING)
        self.category: ErrorCategory = category
