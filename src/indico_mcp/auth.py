"""
Per-caller authentication for the streamable-HTTP transport.

In HTTP mode every MCP request must carry the caller's own Indico token as
``Authorization: Bearer <token>``. ``IndicoTokenVerifier`` checks that token
against the Indico instance before any tool runs, so a revoked or invalid token
is answered with HTTP 401 at the transport rather than surfacing later as a
tool error. A gateway or MCP client can only notice a dead credential (and ask
the user to re-authorise) when it sees that 401.

The check is ``GET /api/user/``, which accepts the ``read:user`` or
``read:everything`` scope. Indico answers 401 (invalid token) or 403
(insufficient scope) for a token it refuses, and ``200 null`` when the request
carries no usable identity.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

import httpx2
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from .client import IndicoError, refuse_all_cookies
from .models import user_full_name

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

    from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)


class IndicoUnavailableError(IndicoError):
    """Indico could not answer a token check (network error, 5xx or unreadable reply)."""


class _IndicoUnavailableMiddleware:
    """Answer 503 when the token check could not reach Indico.

    Sits outside the authentication middleware. Without it the verifier's
    exception would escape as a bare 500 with a traceback in the server log.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self.app(scope, receive, send)
        except IndicoUnavailableError as exc:
            # The detail names the internal /api/user/ URL and any redirect
            # target, so it goes to the log, not to the unauthenticated caller.
            log.warning("Token check failed, Indico unavailable: %s", exc)
            response = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Indico could not be reached to check "
                    "the token. This is likely transient: retry in a few seconds.",
                },
                status_code=503,
            )
            await response(scope, receive, send)


@dataclass
class _CacheEntry:
    access: AccessToken
    expires: float


class IndicoTokenVerifier(TokenVerifier):
    """Resolve a bearer token to an Indico user via ``GET /api/user/``.

    Successful lookups are cached for ``cache_ttl_seconds``, keyed by the
    token's SHA-256 so the raw token is never a dict key. Rejections are not
    cached, so a token the user just re-authorised works immediately.

    A token revoked while its success is cached would keep passing the check,
    and Indico's refusal would surface only as a tool error inside a 200. So
    when a tool call finds Indico refusing the token, the server calls
    ``forget``: the next request is checked afresh and gets the 401 a gateway
    acts on (AF guide X2). Until a tool call meets the refusal, the cache TTL
    bounds how long a revoked token still passes the check.

    Only a definite refusal from Indico (401/403, or ``null`` user) rejects
    the token. A network error, a 5xx or an unreadable reply raises
    ``IndicoUnavailableError`` instead, which the transport answers with 503:
    an Indico outage must not look like a revoked token, or clients would throw
    away credentials that are still valid.
    """

    def __init__(
        self,
        base_url: str,
        *,
        cache_ttl_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Check tokens against ``base_url``'s /api/user/, caching successes."""
        super().__init__()
        self._user_url = f"{base_url.rstrip('/')}/api/user/"
        self._ttl = cache_ttl_seconds
        self._clock = clock
        self._cache: dict[str, _CacheEntry] = {}
        # One connection pool for every check, open for the server's lifetime
        # (the lifespan enters this verifier), with an explicit timeout (AF guide X5).
        self._http: httpx2.AsyncClient | None = None

    async def __aenter__(self) -> Self:
        """Open the HTTP client the token checks share."""
        # Redirects are not followed, so the token never goes to another host.
        # Shared by every caller, so it stores no cookies.
        self._http = httpx2.AsyncClient(timeout=10.0, cookies=refuse_all_cookies())
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the shared HTTP client."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def get_middleware(self) -> list[Middleware]:
        """Add the middleware that turns an Indico outage into HTTP 503."""
        return [Middleware(_IndicoUnavailableMiddleware), *super().get_middleware()]

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def forget(self, token: str) -> None:
        """Drop ``token``'s cached check, so the next request checks it again."""
        self._cache.pop(self._key(token), None)

    def _prune(self, now: float) -> None:
        for key in [k for k, e in self._cache.items() if e.expires <= now]:
            del self._cache[key]

    async def verify_token(self, token: str) -> AccessToken | None:
        """Return the caller's identity, or None if Indico refuses the token."""
        key = self._key(token)
        now = self._clock()
        self._prune(now)
        if (entry := self._cache.get(key)) is not None:
            return entry.access

        if not token.isascii():
            # Uvicorn decodes header bytes as latin-1, but an Indico token is
            # ASCII, and httpx2 could not encode this one for the check.
            log.warning("Token refused: it contains non-ASCII characters")
            return None
        if self._http is None:
            msg = "IndicoTokenVerifier is not open: enter it (the server lifespan does)"
            raise RuntimeError(msg)
        try:
            resp = await self._http.get(
                self._user_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
        except httpx2.RequestError as exc:
            msg = f"Network error verifying token at {self._user_url}: {exc}"
            raise IndicoUnavailableError(msg) from exc

        if resp.status_code in (401, 403):
            # Never log the token itself; the status is enough to tell a
            # revoked token (401) from one lacking scope (403).
            log.warning(
                "Token refused: Indico answered HTTP %d at %s",
                resp.status_code,
                self._user_url,
            )
            return None
        if not resp.is_success:
            # Redirects are not followed, so the token never goes to another
            # host; name the target so a wrong base URL shows in the log.
            location = resp.headers.get("location")
            redirect = f" (redirect to {location})" if location else ""
            msg = f"Indico returned HTTP {resp.status_code} verifying a token{redirect}"
            raise IndicoUnavailableError(
                msg,
                resp.status_code,
            )

        try:
            user = resp.json()
        except ValueError as exc:
            # A 200 that is not JSON (an HTML maintenance or login page) says
            # nothing about the token, so it is an outage, not a refusal.
            msg = f"Indico returned a non-JSON reply verifying a token at {self._user_url}"
            raise IndicoUnavailableError(msg) from exc
        if user is None:
            log.warning("Token refused: Indico returned no user at %s", self._user_url)
            return None
        if not isinstance(user, dict) or user.get("id") is None:
            msg = f"Indico returned an unexpected reply verifying a token at {self._user_url}"
            raise IndicoUnavailableError(msg)

        access = AccessToken(
            token=token,
            client_id="indico",
            scopes=[],
            subject=str(user["id"]),
            claims={"email": user.get("email"), "name": user_full_name(user)},
        )
        self._cache[key] = _CacheEntry(access=access, expires=now + self._ttl)
        return access
