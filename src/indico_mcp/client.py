"""
Async HTTP client for the Indico HTTP Export API and REST API.

Indico Export API pattern:  GET /export/{resource}.json?{params}
Indico REST API pattern:     GET /api/{path}?{params}  (write operations only)

Authentication: Authorization: Bearer <token>
  - Token must have the 'legacy_api' scope to access /export/ read endpoints.
  - Create tokens at: <indico-url>/user/tokens/
"""

import http.cookiejar
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import InstanceConfig


@dataclass
class DownloadResult:
    """Result of a binary file download."""
    content: bytes
    filename: str
    content_type: str
    size: int


class IndicoError(Exception):
    """Raised when the Indico API returns an error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class FileTooLargeError(IndicoError):
    """Raised when a download exceeds the caller's size limit.

    Carries the file's metadata so the caller can describe the file even
    though it refuses the content. ``size`` is the declared Content-Length
    or, when Indico declared none, a lower bound: the bytes read before
    reading stopped.
    """

    def __init__(self, message: str, *, filename: str, content_type: str, size: int) -> None:
        super().__init__(message)
        self.filename = filename
        self.content_type = content_type
        self.size = size


class IndicoClient:
    def __init__(
        self,
        instance: InstanceConfig,
        token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        """
        token_provider: called on every request to get the bearer token. When
        omitted, the instance's configured token is used. The HTTP transport
        passes a provider that returns the calling user's own token, so one
        client serves many users without ever holding a shared credential.
        """
        self._base_url = instance.base_url
        self._base_host = urlparse(instance.base_url).netloc
        self._token_provider = token_provider or (lambda: instance.token)
        # The client is shared by every caller in HTTP mode, and so would be
        # its cookie jar: a session cookie Indico set on one caller's request
        # would be sent with the next caller's. Every request authenticates
        # with a bearer token, so no cookie is ever needed; refuse them all.
        no_cookies = http.cookiejar.CookieJar(
            policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
        )
        self._http = httpx.AsyncClient(
            headers={"Accept": "application/json"},
            cookies=no_cookies,
            follow_redirects=True,
            timeout=30.0,
        )

    def _auth_headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def export(self, resource: str, **params: object) -> dict:
        """
        GET /export/{resource}.json

        resource examples: "categ/269", "event/9531", "event/search/OKC"
        Requires 'legacy_api' scope on the Bearer token.
        """
        clean_params = {k: v for k, v in params.items() if v is not None}
        url = f"{self._base_url}/export/{resource}.json"
        auth_headers = self._auth_headers()
        try:
            resp = await self._http.get(url, params=clean_params, headers=auth_headers)
        except httpx.RequestError as exc:
            raise IndicoError(f"Network error reaching {self._base_url}: {exc}") from exc

        if resp.status_code == 401:
            raise IndicoError(
                "Authentication failed. Check INDICO_TOKEN is set and valid.", 401
            )
        if resp.status_code == 403:
            raise IndicoError(
                "Access denied. The token may lack the 'legacy_api' scope.", 403
            )
        if resp.status_code == 404:
            raise IndicoError(f"Resource not found: {resource}", 404)
        if not resp.is_success or "text/html" in resp.headers.get("content-type", ""):
            token_hint = (
                " No token is configured for this instance, so authenticated export endpoints may return an HTML login page."
                if not auth_headers
                else ""
            )
            raise IndicoError(
                "Indico returned HTML instead of JSON. "
                "Ensure the token has the 'Classic API' scope enabled "
                f"(My Profile → Personal Tokens on {self._base_url}).{token_hint}",
                resp.status_code,
            )

        return resp.json()

    async def api(self, path: str, **params: object) -> dict:
        """
        GET /api/{path}
        """
        clean_params = {k: v for k, v in params.items() if v is not None}
        url = f"{self._base_url}/api/{path.lstrip('/')}"
        try:
            resp = await self._http.get(url, params=clean_params, headers=self._auth_headers())
        except httpx.RequestError as exc:
            raise IndicoError(f"Network error reaching {self._base_url}: {exc}") from exc

        if resp.status_code == 401:
            raise IndicoError("Authentication failed. Check INDICO_TOKEN.", 401)
        if resp.status_code == 403:
            raise IndicoError("Access denied.", 403)
        if resp.status_code == 404:
            raise IndicoError(f"API endpoint not found: {path}", 404)
        if not resp.is_success:
            raise IndicoError(
                f"Indico returned HTTP {resp.status_code} for {url}", resp.status_code
            )

        return resp.json()

    async def post_form(self, path: str, **data: object) -> dict:
        """
        POST /api/{path}  with form-encoded body.

        Used for write operations such as room booking.
        Requires a token with the 'write:legacy_api' scope.
        """
        clean_data = {k: str(v) for k, v in data.items() if v is not None}
        url = f"{self._base_url}/api/{path.lstrip('/')}"
        try:
            resp = await self._http.post(url, data=clean_data, headers=self._auth_headers())
        except httpx.RequestError as exc:
            raise IndicoError(f"Network error reaching {self._base_url}: {exc}") from exc

        if resp.status_code == 401:
            raise IndicoError(
                "Authentication failed. The token needs the 'write:legacy_api' scope "
                "to perform write operations.", 401
            )
        if resp.status_code == 403:
            raise IndicoError(
                "Access denied — ensure the token has the 'Classic API (read and write)' "
                "scope enabled and that you have permission to book the requested room.", 403
            )
        if not resp.is_success:
            raise IndicoError(
                f"Indico returned HTTP {resp.status_code} for {url}", resp.status_code
            )

        return resp.json()

    async def get(self, path: str, **params: object) -> dict:
        """
        GET {base_url}/{path}  (arbitrary path, no prefix added)

        Used for internal Indico web endpoints such as /category/search that are
        not under /api/ or /export/.
        """
        clean_params = {k: v for k, v in params.items() if v is not None}
        url = f"{self._base_url}/{path.lstrip('/')}"
        try:
            resp = await self._http.get(url, params=clean_params, headers=self._auth_headers())
        except httpx.RequestError as exc:
            raise IndicoError(f"Network error reaching {self._base_url}: {exc}") from exc

        if resp.status_code == 401:
            raise IndicoError("Authentication failed. Check INDICO_TOKEN.", 401)
        if resp.status_code == 403:
            raise IndicoError("Access denied.", 403)
        if resp.status_code == 404:
            raise IndicoError(f"Endpoint not found: {path}", 404)
        if not resp.is_success or "text/html" in resp.headers.get("content-type", ""):
            raise IndicoError(
                f"Indico returned HTTP {resp.status_code} for {url}", resp.status_code
            )

        return resp.json()

    async def download(self, url: str, max_size: int = 100 * 1024 * 1024) -> DownloadResult:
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
            raise IndicoError(
                f"Unsafe URL scheme '{parsed.scheme}' — only http/https downloads are allowed."
            )
        if parsed.netloc != self._base_host:
            raise IndicoError(
                f"Download URL host '{parsed.netloc}' does not match the configured "
                f"Indico instance '{self._base_host}'. Downloads are restricted to "
                "the configured Indico host."
            )

        # Stream the body so the size limit caps what is read into memory, not
        # only what is returned: a refused file is never held whole.
        try:
            async with self._http.stream("GET", url, headers=self._auth_headers()) as resp:
                # Belt-and-suspenders: verify no cross-host redirect occurred.
                # httpx already strips the Authorization header on cross-host redirects
                # (RFC behaviour), but we refuse the result anyway to avoid surprises.
                final_host = urlparse(str(resp.url)).netloc
                if final_host and final_host != self._base_host:
                    raise IndicoError(
                        f"Download redirected to an unexpected host '{final_host}'. "
                        "Refusing to process content from an untrusted host."
                    )

                if resp.status_code == 401:
                    raise IndicoError("Authentication failed. Check INDICO_TOKEN.", 401)
                if resp.status_code == 403:
                    raise IndicoError("Access denied — file may be protected.", 403)
                if resp.status_code == 404:
                    raise IndicoError("File not found.", 404)
                if not resp.is_success:
                    raise IndicoError(
                        f"Download failed with HTTP {resp.status_code}", resp.status_code
                    )

                # Extract filename from Content-Disposition header or URL.
                # Use only the basename to prevent path-traversal via a crafted header.
                filename = "download"
                cd = resp.headers.get("content-disposition", "")
                if "filename=" in cd:
                    # Parse filename from header (handles both quoted and unquoted)
                    for part in cd.split(";"):
                        part = part.strip()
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

                content_type = resp.headers.get("content-type", "application/octet-stream")

                def too_large(size: str, size_bytes: int) -> FileTooLargeError:
                    return FileTooLargeError(
                        f"File exceeds size limit ({size} > {max_size} bytes). "
                        f"Open {url} in a browser signed in to Indico to get it instead.",
                        filename=filename,
                        content_type=content_type,
                        size=size_bytes,
                    )

                declared = int(resp.headers.get("content-length") or 0)
                if declared > max_size:
                    raise too_large(str(declared), declared)
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if len(buf) > max_size:
                        raise too_large(f"at least {len(buf)}", len(buf))
                content = bytes(buf)
        except httpx.RequestError as exc:
            raise IndicoError(f"Network error downloading file: {exc}") from exc

        return DownloadResult(
            content=content,
            filename=filename,
            content_type=content_type,
            size=len(content),
        )
