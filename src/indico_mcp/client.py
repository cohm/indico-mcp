"""
Async HTTP client for the Indico HTTP Export API and REST API.

Indico Export API pattern:  GET /export/{resource}.json?{params}
Indico REST API pattern:     GET /api/{path}?{params}  (write operations only)

Authentication: Authorization: Bearer <token>
  - Token must have the 'legacy_api' scope to access /export/ read endpoints.
  - Create tokens at: <indico-url>/user/tokens/
"""

import asyncio
import http.cookiejar
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import DEFAULT_REQUEST_TIMEOUT, InstanceConfig
from .errors import ErrorCategory

# A query-string value. None means "omit": the request methods drop it.
_ParamValue = str | int | float | bool | None

# How much of a download's error body is read: enough for Indico's OAuth error
# page or JSON error, while a large error body stays unread. The HTML page puts
# "OAuth error: ..." near its end; on indico.cern.ch the page is ~95 KB with
# the message at ~92 KB.
_MAX_ERROR_BODY = 256 * 1024
_MAX_ZOOM_SOURCE = 512 * 1024

# The export API answers a bearer token it refuses with HTTP 400 and an HTML
# error page containing e.g. "OAuth error: invalid_token: <description>".
_OAUTH_ERROR_RE = re.compile(r"OAuth error: ([a-z_]+)(?::\s*([^<]*))?")

# Reads (GET) are idempotent, so one that fails in a way a repeat may fix is
# tried once more after this pause (AF guide E3). Writes are never repeated.
_RETRY_DELAY_SECONDS = 0.5
# Failures to connect, or a connection lost mid-exchange: a repeat may succeed.
# ReadError and WriteError are a reset socket, typically a keep-alive
# connection Indico's side has already closed.
# A read timeout is not among them: the call has already waited its full timeout.
_RETRYABLE_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
)
# Gateway answers in front of Indico while it restarts or is overloaded.
_RETRYABLE_STATUSES = frozenset({502, 503, 504})

# Each step of a request has its own timeout: 5 s for each connect step (TCP,
# then TLS), 45 s for each wait for data (a cold export of a large category on
# indico.cern.ch takes 16-19 s to its first byte). They bound single steps, not
# the whole request: a slow trickle of data never trips the read timeout. The
# client's request_timeout (INDICO_REQUEST_TIMEOUT) bounds the whole request.
_TIMEOUT = httpx.Timeout(45.0, connect=5.0)

_TRANSIENT = "This is likely transient: retry the call in a few seconds."

# How <indico-url>/user/tokens/ labels each legacy scope. The "Everything"
# scopes grant neither, so /export/ refuses them. A write (booking) also reads,
# so it needs both.
_SCOPE_TOKEN_TYPES = {
    "read:legacy_api": "the 'Classic API (read only)' scope",
    "write:legacy_api": "the 'Classic API (write only)' scope together with "
    "'Classic API (read only)' (read:legacy_api)",
}


def default_credential_hint(base_url: str) -> str:
    """Advice appended to every token error unless the caller supplies its own.

    It says where Indico manages tokens without naming how this server got its
    token (an environment variable in stdio mode, the caller's bearer token in
    HTTP mode), so a caller that knows the mode can pass a sharper hint.
    """
    return f"Indico API tokens are managed at {base_url}/user/tokens/."


def refuse_all_cookies() -> http.cookiejar.CookieJar:
    """Return a cookie jar that stores nothing.

    A client shared by every caller in HTTP mode would share its cookie jar
    too: a session cookie Indico set on one caller's request would be sent
    with the next caller's. Every request authenticates with a bearer token,
    so no cookie is ever needed.
    """
    return http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
    )


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    if "json" not in resp.headers.get("content-type", ""):
        return {}
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _success_body(resp: httpx.Response, context: str) -> dict[str, Any]:
    """Return a successful response's JSON object, or raise a categorised error."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        msg = f"Indico's answer for {context} is not JSON (HTTP {resp.status_code})."
        raise IndicoError(msg, resp.status_code)
    return body


def _declared_length(resp: httpx.Response) -> int:
    """Return the response's Content-Length, or 0 if it is absent or malformed.

    0 means unknown: the size limit is then enforced while reading.
    """
    try:
        return max(int(resp.headers.get("content-length") or 0), 0)
    except ValueError:
        return 0


def _oauth_error(resp: httpx.Response) -> tuple[str, str] | None:
    """Return (error, description) if Indico refused the request's token.

    Indico reports this either as a JSON body ({"error": ..., "error_description"
    or "message": ...}) or, from the export API, as an HTML error page.
    """
    body = _json_body(resp)
    if isinstance(body.get("error"), str):
        description = body.get("error_description") or body.get("message") or ""
        return body["error"], str(description).strip().rstrip(".")
    if m := _OAUTH_ERROR_RE.search(resp.text):
        return m.group(1), (m.group(2) or "").strip().rstrip(".")
    return None


@dataclass
class DownloadResult:
    """Result of a binary file download."""

    content: bytes
    filename: str
    content_type: str
    size: int


class IndicoError(Exception):
    """Raised when the Indico API returns an error."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        category: ErrorCategory = "upstream_error",
    ) -> None:
        """Record the message, Indico's HTTP status if any, and the error category."""
        super().__init__(message)
        self.status_code = status_code
        self.category: ErrorCategory = category


def _network_error(exc: httpx.RequestError, what: str) -> IndicoError:
    """Return the IndicoError for a request that got no answer from Indico."""
    # Some httpx exceptions (timeouts) have empty text, so name the type too.
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return IndicoError(
        f"Network error {what} ({detail}). {_TRANSIENT}",
        category="upstream_unavailable",
    )


class FileTooLargeError(IndicoError):
    """Raised when a download exceeds the caller's size limit.

    Carries the file's metadata so the caller can describe the file even
    though it refuses the content. ``size`` is the declared Content-Length
    or, when Indico declared none, a lower bound: the bytes read before
    reading stopped.
    """

    def __init__(
        self, message: str, *, filename: str, content_type: str, size: int
    ) -> None:
        """Record the refused file's metadata alongside the message."""
        super().__init__(message, category="too_large")
        self.filename = filename
        self.content_type = content_type
        self.size = size


class IndicoClient:
    """Async client for one Indico instance's export, REST and web endpoints."""

    def __init__(
        self,
        instance: InstanceConfig,
        token_provider: Callable[[], str | None] | None = None,
        *,
        credential_hint: str | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        """Create a client for ``instance``.

        token_provider: called on every request to get the bearer token. When
        omitted, the instance's configured token is used. The HTTP transport
        passes a provider that returns the calling user's own token, so one
        client serves many users without ever holding a shared credential.

        request_timeout: seconds one request may take in all, retry and whole
        body included.
        """
        self.request_timeout = request_timeout
        self._base_url = instance.base_url
        self._credential_hint = credential_hint or default_credential_hint(
            instance.base_url
        )
        self._base_host = urlparse(instance.base_url).netloc
        self._token_provider = token_provider or (lambda: instance.token)
        # The client is shared by every caller in HTTP mode, and so would be
        # its cookie jar: a session cookie Indico set on one caller's request
        # would be sent with the next caller's. Every request authenticates
        # with a bearer token, so no cookie is ever needed; refuse them all.
        self._http = httpx.AsyncClient(
            headers={"Accept": "application/json"},
            cookies=refuse_all_cookies(),
            follow_redirects=True,
            timeout=_TIMEOUT,
        )

    def _auth_headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    def _raise_for_indico_error(
        self,
        resp: httpx.Response,
        context: str,
        *,
        scope: str | None = None,
        expect_json: bool = True,
    ) -> None:
        """Raise an IndicoError that says which of the failure states this is.

        The states an agent must tell apart are: no token configured, a token
        Indico refuses (invalid, or lacking ``scope``), and an endpoint that is
        absent or disabled on this instance. ``context`` names what was
        requested; ``expect_json`` makes an HTML answer (a login page) an error.
        """
        status = resp.status_code
        # Check the request actually sent: a token may be added per request
        # rather than set as a client default.
        has_token = "Authorization" in resp.request.headers
        hint = self._credential_hint

        if resp.is_client_error and (oauth := _oauth_error(resp)):
            error, description = oauth
            detail = f"{error}: {description}" if description else error
            scope_hint = ""
            if error == "insufficient_scope" and scope:
                token_types = _SCOPE_TOKEN_TYPES.get(scope)
                scope_hint = f" This request needs the '{scope}' scope" + (
                    f", which only a token with {token_types} has ('Everything' tokens do not)."
                    if token_types
                    else "."
                )
            msg = f"Indico rejected the token: {detail}.{scope_hint} {hint}"
            category: ErrorCategory = (
                "insufficient_scope"
                if error == "insufficient_scope"
                else "token_rejected"
            )
            raise IndicoError(msg, status, category=category)

        no_token = f"No token is configured for this instance, so only public content is accessible. {hint}"

        if status == 401:
            if not has_token:
                msg = f"Indico requires a token for {context} (HTTP 401). {no_token}"
                raise IndicoError(msg, 401, category="auth_required")
            msg = f"Indico rejected the token for {context} (HTTP 401). {hint}"
            raise IndicoError(msg, 401, category="token_rejected")
        if status == 403:
            if not has_token:
                msg = f"Indico denied access to {context} (HTTP 403). {no_token}"
                raise IndicoError(msg, 403, category="auth_required")
            scope_note = f", or the token may lack the '{scope}' scope" if scope else ""
            # The token may be the wrong kind rather than its owner lacking
            # access, so the token fix is named too.
            msg = (
                f"Indico denied access to {context} (HTTP 403): the token's owner may "
                f"lack permission{scope_note}. Repeating the call will not help; ask "
                f"the content's owner for access if it is needed, or fix the token: "
                f"{hint}"
            )
            raise IndicoError(msg, 403, category="forbidden")
        if status in (404, 405):
            rest_note = (
                " The endpoint is absent on this Indico version, or its REST API is disabled."
                if str(resp.request.url).startswith(f"{self._base_url}/api/")
                else ""
            )
            msg = f"Indico has no {context} (HTTP {status}).{rest_note}"
            raise IndicoError(msg, status, category="not_found")
        if status == 429:
            wait = resp.headers.get("retry-after", "")
            after = f"{wait} seconds" if wait.isdigit() else "a minute"
            msg = (
                f"Indico is rate-limiting requests (HTTP 429 for {context}). "
                f"Wait {after}, then retry."
            )
            raise IndicoError(msg, 429, category="rate_limited")
        if not resp.is_success:
            message = _json_body(resp).get("message")
            msg = (
                f"Indico returned HTTP {status} for {context}"
                f"{': ' + str(message) if message else ''}."
            )
            # Only what _read retries is called transient (AF guide E3): a
            # gateway's 502/503/504. A 500 is Indico's own failure, which a
            # repeat of the same call is unlikely to fix.
            if status in _RETRYABLE_STATUSES:
                msg = f"{msg} {_TRANSIENT}"
                raise IndicoError(msg, status, category="upstream_unavailable")
            if status == 400:
                raise IndicoError(msg, status, category="invalid_argument")
            raise IndicoError(msg, status)
        if expect_json and "text/html" in resp.headers.get("content-type", ""):
            if not has_token:
                msg = (
                    f"Indico returned an HTML page instead of JSON for {context}, "
                    f"probably a login page. {no_token}"
                )
                raise IndicoError(msg, status, category="auth_required")
            scope_note = ""
            if scope:
                token_types = _SCOPE_TOKEN_TYPES.get(scope)
                scope_note = f" The token may lack the '{scope}' scope" + (
                    f" (a token needs {token_types})." if token_types else "."
                )
            msg = f"Indico returned HTML instead of JSON for {context}.{scope_note}"
            raise IndicoError(msg, status, category="insufficient_scope")

    async def _read(self, url: str, params: dict[str, _ParamValue]) -> httpx.Response:
        """GET ``url``, trying once more after a failure a repeat may fix (AF guide E3).

        The whole read, retry and body included, is bounded by
        request_timeout.
        """
        try:
            async with asyncio.timeout(self.request_timeout):
                return await self._read_with_retry(url, params)
        except TimeoutError:
            msg = (
                f"Indico at {self._base_url} did not answer within "
                f"{self.request_timeout:g} s. {_TRANSIENT}"
            )
            raise IndicoError(msg, category="upstream_unavailable") from None

    async def _read_with_retry(
        self, url: str, params: dict[str, _ParamValue]
    ) -> httpx.Response:
        clean_params = {k: v for k, v in params.items() if v is not None}
        loop = asyncio.get_running_loop()
        started = loop.time()
        for attempt in range(2):
            try:
                resp = await self._http.get(
                    url, params=clean_params, headers=self._auth_headers()
                )
            except httpx.RequestError as exc:
                if attempt or not isinstance(exc, _RETRYABLE_ERRORS):
                    raise _network_error(exc, f"reaching {self._base_url}") from exc
                failure: httpx.RequestError | httpx.Response = exc
            else:
                if attempt or resp.status_code not in _RETRYABLE_STATUSES:
                    return resp
                failure = resp
            # A second attempt needs at least a connect and the pause; with
            # less budget left, report the first failure rather than be cut off.
            left = self.request_timeout - (loop.time() - started)
            if left < (_TIMEOUT.connect or 0) + _RETRY_DELAY_SECONDS:
                break
            await asyncio.sleep(_RETRY_DELAY_SECONDS)
        if isinstance(failure, httpx.Response):
            return failure
        raise _network_error(failure, f"reaching {self._base_url}") from failure

    async def export(self, resource: str, **params: _ParamValue) -> dict[str, Any]:
        """GET /export/{resource}.json.

        resource examples: "categ/269", "event/9531", "event/search/OKC"
        Requires 'legacy_api' scope on the Bearer token.
        """
        resp = await self._read(f"{self._base_url}/export/{resource}.json", params)
        context = f"export resource '{resource}'"
        self._raise_for_indico_error(resp, context, scope="read:legacy_api")
        return _success_body(resp, context)

    async def _zoom_source(
        self,
        path: str,
        media_type: str,
        headers: dict[str, str],
    ) -> bytes:
        """Read one bounded calendar or public page from this Indico instance."""
        try:
            async with self._http.stream(
                "GET",
                f"{self._base_url}/{path}",
                headers={"Accept": media_type, **headers},
                follow_redirects=False,
            ) as resp:
                if not resp.is_success:
                    await self._raise_for_download_error(resp, path)
                if (
                    resp.headers.get("content-type", "")
                    .partition(";")[0]
                    .strip()
                    .lower()
                    != media_type
                ):
                    msg = "Zoom lookup source unavailable."
                    raise IndicoError(msg, resp.status_code)
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_ZOOM_SOURCE:
                        msg = "Zoom lookup source exceeds 512 KiB."
                        raise IndicoError(msg, category="too_large")
                    body.extend(chunk)
                return bytes(body)
        except httpx.RequestError as exc:
            raise _network_error(exc, "reading Zoom meeting metadata") from exc

    async def event_calendar(self, event_id: int) -> bytes:
        """Fetch a permission-filtered iCalendar with the current caller's token."""
        return await self._zoom_source(
            f"export/event/{event_id}.ics",
            "text/calendar",
            self._auth_headers(),
        )

    async def public_videoconference_page(self, event_id: int) -> str:
        """Read the public page anonymously, using the cookie-free client."""
        body = await self._zoom_source(
            f"event/{event_id}/videoconference/",
            "text/html",
            {"Accept-Language": "en"},
        )
        return body.decode("utf-8", errors="replace")

    async def api(self, path: str, **params: _ParamValue) -> dict[str, Any]:
        """GET /api/{path}."""
        resp = await self._read(f"{self._base_url}/api/{path.lstrip('/')}", params)
        context = f"API endpoint '{path}'"
        self._raise_for_indico_error(resp, context, expect_json=False)
        return _success_body(resp, context)

    async def post_form(self, path: str, **data: object) -> dict[str, Any]:
        """
        POST /api/{path}  with form-encoded body.

        Used for write operations such as room booking.
        Requires a token with the 'write:legacy_api' scope.
        """
        clean_data = {k: str(v) for k, v in data.items() if v is not None}
        url = f"{self._base_url}/api/{path.lstrip('/')}"
        try:
            resp = await self._http.post(
                url, data=clean_data, headers=self._auth_headers()
            )
        except httpx.RequestError as exc:
            # Never repeated: a second POST could create a second booking.
            raise _network_error(exc, f"reaching {self._base_url}") from exc

        context = f"API endpoint '{path}'"
        self._raise_for_indico_error(
            resp, context, scope="write:legacy_api", expect_json=False
        )
        return _success_body(resp, context)

    async def get(self, path: str, **params: _ParamValue) -> dict[str, Any]:
        """GET {base_url}/{path}, an arbitrary path with no prefix added.

        Used for internal Indico web endpoints such as /category/search that are
        not under /api/ or /export/.
        """
        resp = await self._read(f"{self._base_url}/{path.lstrip('/')}", params)
        context = f"endpoint '{path}'"
        self._raise_for_indico_error(resp, context)
        return _success_body(resp, context)

    async def _raise_for_download_error(self, resp: httpx.Response, url: str) -> None:
        """Raise the IndicoError for a streamed download's error response.

        The error helper looks in the body for Indico's OAuth error, which sits
        within the first _MAX_ERROR_BODY bytes of the page, so only those are
        read: a huge error body is never held whole.
        """
        head = bytearray()
        async for chunk in resp.aiter_bytes():
            head += chunk
            if len(head) >= _MAX_ERROR_BODY:
                break
        # Only the content-type is carried over: aiter_bytes() has already
        # decoded the body, so a content-encoding header would decode it twice.
        bounded = httpx.Response(
            resp.status_code,
            headers={"content-type": resp.headers.get("content-type", "")},
            content=bytes(head[:_MAX_ERROR_BODY]),
            request=resp.request,
        )
        self._raise_for_indico_error(bounded, f"file {url}", expect_json=False)

    async def download(
        self, url: str, max_size: int = 100 * 1024 * 1024
    ) -> DownloadResult:
        """
        Download a binary file from an Indico download URL.

        The URL should be an absolute download_url from the attachment metadata,
        or a path relative to the base URL.

        Args:
            url: Absolute or relative download URL.
            max_size: Maximum file size in bytes (default 100 MB).
        """
        if not url.startswith(("http://", "https://")):
            url = f"{self._base_url}/{url.lstrip('/')}"

        # Validate scheme and host before making the request to prevent SSRF
        # and avoid sending the auth token to unintended hosts.
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            msg = f"Unsafe URL scheme '{parsed.scheme}' — only http/https downloads are allowed."
            raise IndicoError(msg, category="invalid_argument")
        if parsed.netloc != self._base_host:
            msg = (
                f"Download URL host '{parsed.netloc}' does not match the configured "
                f"Indico instance '{self._base_host}'. Downloads are restricted to "
                "the configured Indico host."
            )
            raise IndicoError(msg, category="invalid_argument")

        # Stream the body so the size limit caps what is read into memory, not
        # only what is returned: a refused file is never held whole.
        # request_timeout bounds the request and the whole body, as for _read;
        # a download is never retried.
        try:
            async with (
                asyncio.timeout(self.request_timeout),
                self._http.stream("GET", url, headers=self._auth_headers()) as resp,
            ):
                # Belt-and-suspenders: verify no cross-host redirect occurred.
                # httpx already strips the Authorization header on cross-host redirects
                # (RFC behaviour), but we refuse the result anyway to avoid surprises.
                final_host = urlparse(str(resp.url)).netloc
                if final_host and final_host != self._base_host:
                    msg = (
                        f"Download redirected to an unexpected host '{final_host}'. "
                        "Refusing to process content from an untrusted host."
                    )
                    raise IndicoError(msg)

                if not resp.is_success:
                    await self._raise_for_download_error(resp, url)
                self._raise_for_indico_error(resp, f"file {url}", expect_json=False)

                # Extract filename from Content-Disposition header or URL.
                # Use only the basename to prevent path-traversal via a crafted header.
                filename = "download"
                cd = resp.headers.get("content-disposition", "")
                if "filename=" in cd:
                    # Parse filename from header (handles both quoted and unquoted)
                    for raw_part in cd.split(";"):
                        part = raw_part.strip()
                        if part.startswith("filename="):
                            filename = part.split("=", 1)[1].strip().strip('"')
                            break
                else:
                    # Fall back to last path segment of URL
                    filename = url.rsplit("/", 1)[-1].split("?")[0] or filename

                # Strip any directory components supplied by the server to prevent
                # path-traversal when the filename is later used to build a file path.
                filename = Path(filename).name
                if filename in ("", "..", "."):
                    filename = "download"

                content_type = resp.headers.get(
                    "content-type", "application/octet-stream"
                )

                def too_large(size: str, size_bytes: int) -> FileTooLargeError:
                    return FileTooLargeError(
                        f"File exceeds size limit ({size} > {max_size} bytes). "
                        f"Open {url} in a browser signed in to Indico to get it instead.",
                        filename=filename,
                        content_type=content_type,
                        size=size_bytes,
                    )

                declared = _declared_length(resp)
                if declared > max_size:
                    raise too_large(str(declared), declared)
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if len(buf) > max_size:
                        msg = f"at least {len(buf)}"
                        raise too_large(msg, len(buf))
                content = bytes(buf)
        except httpx.RequestError as exc:
            raise _network_error(exc, "downloading file") from exc
        except TimeoutError:
            msg = (
                f"The file at {url} was too slow to fetch: Indico did not send it "
                f"within {self.request_timeout:g} s. This is likely transient: try "
                "again in a few seconds, or open the URL in a browser signed in to "
                "Indico to get it instead."
            )
            raise IndicoError(msg, category="upstream_unavailable") from None

        return DownloadResult(
            content=content,
            filename=filename,
            content_type=content_type,
            size=len(content),
        )
