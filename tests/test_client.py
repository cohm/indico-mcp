import asyncio
import inspect

import httpx2
import httpx2_respx as respx
import pytest

from indico_mcp.client import (
    FileTooLargeError,
    IndicoClient,
    IndicoError,
)
from indico_mcp.config import DEFAULT_REQUEST_TIMEOUT, InstanceConfig

BASE = "https://indico.example"


@pytest.fixture
async def client():
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token="secret"))
    yield c
    await c.aclose()


@pytest.fixture
async def anon_client():
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None))
    yield c
    await c.aclose()


# --- export -----------------------------------------------------------------


@respx.mock
async def test_export_sends_token_and_drops_none_params(client):
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(200, json={"results": []})
    )
    assert await client.export("event/1", detail="contributions", limit=None) == {
        "results": []
    }
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer secret"
    assert dict(request.url.params) == {"detail": "contributions"}


@respx.mock
async def test_no_token_means_no_authorization_header(anon_client):
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(200, json={})
    )
    await anon_client.export("event/1")
    assert "Authorization" not in route.calls.last.request.headers


@respx.mock
@pytest.mark.parametrize("status", [401, 403, 404])
async def test_export_http_errors_keep_status_code(client, status):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx2.Response(status))
    with pytest.raises(IndicoError) as exc:
        await client.export("event/1")
    assert exc.value.status_code == status


@respx.mock
async def test_export_html_login_page_is_an_error(anon_client):
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(
            200, text="<html>login</html>", headers={"content-type": "text/html"}
        )
    )
    with pytest.raises(IndicoError, match="No token is configured"):
        await anon_client.export("event/1")


@respx.mock
async def test_network_error_becomes_indico_error(client):
    respx.get(f"{BASE}/export/event/1.json").mock(
        side_effect=httpx2.ConnectError("boom")
    )
    with pytest.raises(IndicoError, match="Network error"):
        await client.export("event/1")


@respx.mock
async def test_api_404_status_code(client):
    # Callers rely on status_code to decide whether to fall back to the export API.
    respx.get(f"{BASE}/api/search/").mock(return_value=httpx2.Response(404))
    with pytest.raises(IndicoError) as exc:
        await client.api("search/", q="x")
    assert exc.value.status_code == 404


# --- download ---------------------------------------------------------------


@respx.mock
async def test_download_relative_url_and_content_disposition(client):
    route = respx.get(f"{BASE}/export/event/1/material/2/3.bin").mock(
        return_value=httpx2.Response(
            200,
            content=b"%PDF",
            headers={
                "content-type": "application/pdf",
                "content-disposition": 'inline; filename="slides.pdf"',
            },
        )
    )
    result = await client.download("/event/1/attachments/2/3/talk.pdf")
    assert route.called
    assert result.filename == "slides.pdf"
    assert result.content == b"%PDF"
    assert result.size == 4
    assert result.content_type == "application/pdf"


@respx.mock
async def test_download_filename_falls_back_to_url(client):
    respx.get(f"{BASE}/files/report.pdf").mock(
        return_value=httpx2.Response(200, content=b"x")
    )
    result = await client.download(f"{BASE}/files/report.pdf?download=1")
    assert result.filename == "report.pdf"


@respx.mock
@pytest.mark.parametrize(
    ("header_name", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("/tmp/evil.sh", "evil.sh"),
        ("..", "download"),
    ],
)
async def test_download_filename_is_reduced_to_basename(client, header_name, expected):
    respx.get(f"{BASE}/f").mock(
        return_value=httpx2.Response(
            200,
            content=b"x",
            headers={"content-disposition": f'attachment; filename="{header_name}"'},
        )
    )
    assert (await client.download(f"{BASE}/f")).filename == expected


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/f",
        "https://indico.example.evil.example/f",
        "http://indico.example:8080/f",
    ],
)
async def test_download_rejects_other_hosts_without_requesting(client, url):
    with pytest.raises(IndicoError, match="does not match"):
        await client.download(url)
    assert not respx.calls  # the token was never sent anywhere


@respx.mock
async def test_download_non_http_scheme_stays_on_configured_host(client):
    # Anything not starting with http(s):// is treated as a path relative to the
    # configured instance, so it can never reach a local file or another host.
    route = respx.route(host="indico.example").mock(return_value=httpx2.Response(404))
    with pytest.raises(IndicoError) as exc:
        await client.download("file:///etc/passwd")
    assert exc.value.status_code == 404
    assert route.called
    assert len(respx.calls) == 1


@respx.mock
async def test_download_rejects_cross_host_redirect(client):
    respx.get(f"{BASE}/f").mock(
        return_value=httpx2.Response(
            302,
            headers={"location": "https://evil.example/f"},
        )
    )
    evil = respx.get("https://evil.example/f").mock(
        return_value=httpx2.Response(200, content=b"x")
    )
    with pytest.raises(IndicoError, match="redirected"):
        await client.download(f"{BASE}/f")
    assert "Authorization" not in evil.calls.last.request.headers


@respx.mock
async def test_download_size_limit(client):
    respx.get(f"{BASE}/f").mock(return_value=httpx2.Response(200, content=b"x" * 11))
    with pytest.raises(IndicoError, match="size limit"):
        await client.download(f"{BASE}/f", max_size=10)


class CountingStream(httpx2.AsyncByteStream):
    """A response body of `chunks` chunks of `chunk_size` bytes that counts reads."""

    def __init__(self, chunks: int, chunk_size: int = 4) -> None:
        self.chunks = chunks
        self.chunk_size = chunk_size
        self.read = 0

    async def __aiter__(self):
        for _ in range(self.chunks):
            self.read += 1
            yield b"x" * self.chunk_size


@respx.mock
async def test_download_refuses_a_declared_oversize_body_without_reading_it(client):
    body = CountingStream(chunks=250)
    respx.get(f"{BASE}/f").mock(
        return_value=httpx2.Response(
            200, headers={"content-length": "1000"}, stream=body
        )
    )
    with pytest.raises(FileTooLargeError, match="size limit") as exc:
        await client.download(f"{BASE}/f", max_size=10)
    assert exc.value.size == 1000
    assert body.read == 0


@respx.mock
@pytest.mark.parametrize("length", ["abc", "-5", "1, 2"])
async def test_download_treats_a_malformed_content_length_as_unknown(client, length):
    respx.get(f"{BASE}/f").mock(
        return_value=httpx2.Response(
            200, headers={"content-length": length}, stream=CountingStream(chunks=1)
        )
    )
    result = await client.download(f"{BASE}/f", max_size=10)
    assert result.content == b"x" * 4


@respx.mock
async def test_download_stops_reading_an_undeclared_body_once_past_the_limit(client):
    # No Content-Length (chunked transfer): the limit must cap what is read,
    # not only what is returned (AF guide B1).
    body = CountingStream(chunks=10_000)
    respx.get(f"{BASE}/f").mock(return_value=httpx2.Response(200, stream=body))
    with pytest.raises(FileTooLargeError, match="size limit") as exc:
        await client.download(f"{BASE}/f", max_size=10)
    assert body.read == 3  # 12 bytes read, the first point past 10
    assert exc.value.size == 12  # a lower bound: the rest was never read
    assert f"{BASE}/f" in str(exc.value)  # the next step: open it in a browser


@respx.mock
async def test_download_reads_only_the_start_of_a_large_error_body(client):
    # An error response is read to look for Indico's OAuth error, but a huge
    # error body must not be held whole either: the size cap covers it too.
    body = CountingStream(chunks=100_000, chunk_size=1024)
    respx.get(f"{BASE}/f").mock(return_value=httpx2.Response(500, stream=body))
    with pytest.raises(IndicoError, match="HTTP 500") as exc:
        await client.download(f"{BASE}/f", max_size=10)
    assert exc.value.status_code == 500
    assert body.read <= 256  # 256 KiB of 1 KiB chunks


@respx.mock
async def test_download_finds_an_oauth_error_near_the_end_of_a_large_page(client):
    # indico.cern.ch's export error page is ~95 KB, with "OAuth error: ..."
    # at ~92 KB: the bounded read must still reach it.
    padding = "<p>" + "x" * 92_000 + "</p>"
    html = (
        f"<html><body>{padding}<p>OAuth error: invalid_token: "
        f"The access token provided is expired</p>{'y' * 2_500}</body></html>"
    )
    assert 94_000 < len(html) < 96_000
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(
            400, text=html, headers={"content-type": "text/html; charset=utf-8"}
        )
    )
    with pytest.raises(IndicoError) as exc:
        await client.download(f"{BASE}/export/event/1.json")
    assert exc.value.category == "token_rejected"
    assert "expired" in str(exc.value)


@respx.mock
async def test_download_size_limit_error_carries_the_file_metadata(client):
    # A caller that refuses the content can still tell the user what the file is.
    respx.get(f"{BASE}/export/event/1/material/2/3.bin").mock(
        return_value=httpx2.Response(
            200, content=b"x" * 11, headers={"content-type": "application/pdf"}
        )
    )
    with pytest.raises(FileTooLargeError) as exc:
        await client.download(f"{BASE}/event/1/attachments/2/3/talk.pdf", max_size=10)
    assert (exc.value.filename, exc.value.content_type, exc.value.size) == (
        "talk.pdf",
        "application/pdf",
        11,
    )


# --- attachment downloads through the Classic API export --------------------

# What Indico 3.3 sends, as seen on indico.cern.ch or read from its source
# (indico/core/oauth/protector.py, indico/web/http_api/handlers.py).
EXPORT_URL = f"{BASE}/export/event/1/material/2/3.bin"
DISPLAY_URL = f"{BASE}/event/1/attachments/2/3/talk.pdf"
PDF_RESPONSE = httpx2.Response(
    200,
    content=b"%PDF",
    headers={
        "content-type": "application/pdf; charset=utf-8",
        "content-disposition": "inline; filename=talk.pdf",
    },
)
# The export, to a caller without access to the attachment.
EXPORT_RESTRICTED = httpx2.Response(
    403, json={"message": "Access to this resource is restricted."}
)
# The export, to a token without read:legacy_api (an 'Everything' token):
# Indico's HTML error page, with the OAuth error near its end.
EXPORT_WRONG_SCOPE = httpx2.Response(
    400,
    text=(
        "<!DOCTYPE html><html><head><title>Bad Request</title></head><body>"
        "<p>"
        + "x" * 2_000
        + "</p>"
        + "<p>OAuth error: insufficient_scope: The request requires higher "
        "privileges than provided by the access token.</p></body></html>"
    ),
    headers={"content-type": "text/html; charset=utf-8"},
)
# A display URL, to a token without an 'Everything' scope (a Classic API token).
DISPLAY_WRONG_SCOPE = httpx2.Response(
    403,
    json={
        "error": "insufficient_scope",
        "error_description": "The request requires higher privileges than "
        "provided by the access token.",
    },
)
# A display URL, to an 'Everything' token whose owner lacks access.
DISPLAY_ACCESS_DENIED = httpx2.Response(
    403,
    text="<!DOCTYPE html><html><body><h1>Access Denied</h1></body></html>",
    headers={"content-type": "text/html; charset=utf-8"},
)


@respx.mock
@pytest.mark.parametrize("base_path", ["", "/indico"])
@pytest.mark.parametrize(
    "scope",
    ["", "contributions/20/", "contributions/20/subcontributions/30/", "sessions/40/"],
)
async def test_download_classic_token_gets_the_attachment_from_the_export(
    base_path, scope
):
    base = BASE + base_path
    c = IndicoClient(InstanceConfig(name="default", base_url=base, token="secret"))
    export = respx.get(f"{base}/export/event/1/material/2/3.bin").mock(
        return_value=PDF_RESPONSE
    )
    display = respx.get(f"{base}/event/1/{scope}attachments/2/3/talk.pdf").mock(
        return_value=DISPLAY_WRONG_SCOPE
    )
    try:
        result = await c.download(f"event/1/{scope}attachments/2/3/talk.pdf?download=1")
    finally:
        await c.aclose()
    assert (result.content, result.filename, result.content_type) == (
        b"%PDF",
        "talk.pdf",
        "application/pdf; charset=utf-8",
    )
    assert export.calls.last.request.headers["Authorization"] == "Bearer secret"
    assert not export.calls.last.request.url.query
    assert not display.called


@respx.mock
async def test_download_anonymous_caller_uses_the_display_url(anon_client):
    # An instance that requires an API key answers an anonymous export with 403
    # "API key is missing", even for a public file the display URL serves.
    export = respx.get(EXPORT_URL).mock(
        return_value=httpx2.Response(403, json={"message": "API key is missing"})
    )
    display = respx.get(DISPLAY_URL).mock(return_value=PDF_RESPONSE)
    assert (await anon_client.download(DISPLAY_URL)).content == b"%PDF"
    assert not export.called
    assert "Authorization" not in display.calls.last.request.headers


@respx.mock
@pytest.mark.parametrize(
    "url", [DISPLAY_URL, f"{BASE}/category/5/attachments/2/3/talk.pdf"]
)
async def test_download_anonymous_login_redirect_is_auth_required(anon_client, url):
    # Indico sends an anonymous caller asking for a protected file to its
    # login page; that page must not come back as the file.
    respx.get(url).mock(
        return_value=httpx2.Response(302, headers={"location": f"{BASE}/login/"})
    )
    respx.get(f"{BASE}/login/").mock(
        return_value=httpx2.Response(
            200,
            text="<html><body>Sign in</body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )
    )
    with pytest.raises(IndicoError) as exc:
        await anon_client.download(url)
    assert exc.value.status_code == 403
    assert exc.value.category == "auth_required"
    assert "No token is configured" in str(exc.value)


@respx.mock
async def test_download_login_redirect_to_an_sso_host_is_auth_required(anon_client):
    # On indico.cern.ch the login chain ends on the SSO host: the caller needs
    # to hear that the file is protected, not that the host was unexpected.
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    respx.get(url).mock(
        return_value=httpx2.Response(302, headers={"location": f"{BASE}/login/"})
    )
    respx.get(f"{BASE}/login/").mock(
        return_value=httpx2.Response(
            302, headers={"location": "https://auth.example/openid-connect/auth"}
        )
    )
    respx.get("https://auth.example/openid-connect/auth").mock(
        return_value=httpx2.Response(
            200,
            text="<html>Sign in to CERN</html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )
    )
    with pytest.raises(IndicoError) as exc:
        await anon_client.download(url)
    assert exc.value.category == "auth_required"
    assert "unexpected host" not in str(exc.value)


@respx.mock
async def test_download_web_page_without_content_disposition_is_refused(client):
    # An event with an access key answers its attachment URLs with the
    # access-key form, as a 200 HTML page at the URL itself.
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    respx.get(url).mock(
        return_value=httpx2.Response(
            200,
            text='<html><form><input name="access_key"></form></html>',
            headers={"content-type": "text/html; charset=utf-8"},
        )
    )
    with pytest.raises(IndicoError) as exc:
        await client.download(url)
    assert exc.value.status_code == 403
    assert exc.value.category == "auth_required"
    assert "browser" in str(exc.value)  # the next step


@respx.mock
async def test_download_html_attachment_is_returned(client):
    # Indico sends a stored HTML file as an attachment, never inline.
    url = f"{BASE}/category/5/attachments/2/3/page.html"
    respx.get(url).mock(
        return_value=httpx2.Response(
            200,
            text="<html>notes</html>",
            headers={
                "content-type": "text/html; charset=utf-8",
                "content-disposition": "attachment; filename=page.html",
            },
        )
    )
    result = await client.download(url)
    assert (result.filename, result.content) == ("page.html", b"<html>notes</html>")


@respx.mock
async def test_download_classic_token_without_access_is_forbidden(client):
    respx.get(EXPORT_URL).mock(return_value=EXPORT_RESTRICTED)
    display = respx.get(DISPLAY_URL).mock(return_value=DISPLAY_WRONG_SCOPE)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.status_code == 403
    assert exc.value.category == "forbidden"
    assert not display.called


@respx.mock
async def test_download_everything_token_falls_back_to_the_display_url(client):
    export = respx.get(EXPORT_URL).mock(return_value=EXPORT_WRONG_SCOPE)
    display = respx.get(DISPLAY_URL).mock(return_value=PDF_RESPONSE)
    result = await client.download(DISPLAY_URL)
    assert result.content == b"%PDF"
    assert export.call_count == display.call_count == 1
    assert display.calls.last.request.headers["Authorization"] == "Bearer secret"


@respx.mock
async def test_download_everything_token_without_access_keeps_the_display_403(client):
    respx.get(EXPORT_URL).mock(return_value=EXPORT_WRONG_SCOPE)
    respx.get(DISPLAY_URL).mock(return_value=DISPLAY_ACCESS_DENIED)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.status_code == 403
    assert exc.value.category == "forbidden"


@respx.mock
async def test_download_token_with_neither_scope_is_told_which_token_it_needs(client):
    # The export refused the token's scope and so did the display URL: the
    # token has neither, and either would fetch the file.
    respx.get(EXPORT_URL).mock(return_value=EXPORT_WRONG_SCOPE)
    respx.get(DISPLAY_URL).mock(return_value=DISPLAY_WRONG_SCOPE)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.category == "insufficient_scope"
    assert exc.value.status_code == 403
    message = str(exc.value)
    assert "'read:legacy_api'" in message
    assert "Classic API (read only)" in message
    assert "'read:everything'" in message


@respx.mock
async def test_download_export_refusal_names_the_classic_api_scope(client):
    respx.get(EXPORT_URL).mock(return_value=EXPORT_RESTRICTED)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.category == "forbidden"
    assert "'read:legacy_api' scope" in str(exc.value)
    assert "read:everything" not in str(exc.value)


@respx.mock
async def test_download_display_refusal_names_the_everything_scope(client):
    # An 'Everything' token falls back to the display URL, which never checks
    # read:legacy_api.
    respx.get(EXPORT_URL).mock(return_value=EXPORT_WRONG_SCOPE)
    respx.get(DISPLAY_URL).mock(return_value=DISPLAY_ACCESS_DENIED)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.category == "forbidden"
    assert "'read:everything' scope" in str(exc.value)
    assert "read:legacy_api" not in str(exc.value)


@respx.mock
async def test_download_category_attachment_refusal_names_the_everything_scope(
    client,
):
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    respx.get(url).mock(return_value=DISPLAY_WRONG_SCOPE)
    with pytest.raises(IndicoError) as exc:
        await client.download(url)
    assert exc.value.category == "insufficient_scope"
    assert "'read:everything' scope" in str(exc.value)


@respx.mock
async def test_download_anonymous_refusal_names_no_scope(anon_client):
    # Without a token the next step is to configure one, not to pick a scope.
    respx.get(DISPLAY_URL).mock(
        return_value=httpx2.Response(
            403, text="Forbidden", headers={"content-type": "text/plain"}
        )
    )
    with pytest.raises(IndicoError) as exc:
        await anon_client.download(DISPLAY_URL)
    assert exc.value.category == "auth_required"
    assert "No token is configured" in str(exc.value)
    assert "read:" not in str(exc.value)


@respx.mock
async def test_download_export_404_is_not_found_without_fallback(client):
    # The export answers 404 only for a missing attachment or a link, neither
    # of which the display URL would serve as a file.
    respx.get(EXPORT_URL).mock(
        return_value=httpx2.Response(404, json={"message": "File not found"})
    )
    display = respx.get(DISPLAY_URL).mock(return_value=DISPLAY_WRONG_SCOPE)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert (exc.value.status_code, exc.value.category) == (404, "not_found")
    assert not display.called


@respx.mock
async def test_download_export_server_error_is_reported_without_fallback(client):
    respx.get(EXPORT_URL).mock(return_value=httpx2.Response(503))
    display = respx.get(DISPLAY_URL).mock(return_value=PDF_RESPONSE)
    with pytest.raises(IndicoError) as exc:
        await client.download(DISPLAY_URL)
    assert exc.value.category == "upstream_unavailable"
    assert not display.called


@respx.mock
async def test_download_category_attachment_uses_its_display_url(client):
    # Category attachments have no Classic API export route.
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    display = respx.get(url).mock(return_value=PDF_RESPONSE)
    result = await client.download(url)
    assert result.content == b"%PDF"
    assert len(respx.calls) == display.call_count == 1


@respx.mock
async def test_download_category_attachment_refusal_is_not_retried(client):
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    respx.get(url).mock(return_value=DISPLAY_WRONG_SCOPE)
    with pytest.raises(IndicoError) as exc:
        await client.download(url)
    assert exc.value.category == "insufficient_scope"
    assert len(respx.calls) == 1


@respx.mock
@pytest.mark.parametrize(
    "path",
    [
        "/event/1/attachments/2/3/talk.pdf/extra",
        "/event/1/attachments/2/3/",
        "/event/1/material/2/3.pdf",
        "/indico/event/1/attachments/2/3/talk.pdf",
    ],
)
async def test_download_other_paths_use_the_url_as_given(client, path):
    route = respx.get(BASE + path).mock(return_value=httpx2.Response(200, content=b"x"))
    assert (await client.download(path)).content == b"x"
    assert len(respx.calls) == route.call_count == 1


@respx.mock
async def test_download_export_cross_host_redirect_is_refused(client):
    respx.get(EXPORT_URL).mock(
        return_value=httpx2.Response(
            302, headers={"location": "https://evil.example/f"}
        )
    )
    evil = respx.get("https://evil.example/f").mock(return_value=PDF_RESPONSE)
    display = respx.get(DISPLAY_URL).mock(return_value=PDF_RESPONSE)
    with pytest.raises(IndicoError, match=r"unexpected host 'evil\.example'"):
        await client.download(DISPLAY_URL)
    assert "Authorization" not in evil.calls.last.request.headers
    assert not display.called


@respx.mock
async def test_download_export_cross_host_redirect_is_refused_before_fallback(client):
    # A foreign host's 404 must not count as the export's own 404.
    respx.get(EXPORT_URL).mock(
        return_value=httpx2.Response(
            302, headers={"location": "https://evil.example/f"}
        )
    )
    respx.get("https://evil.example/f").mock(return_value=httpx2.Response(404))
    display = respx.get(DISPLAY_URL).mock(return_value=PDF_RESPONSE)
    with pytest.raises(IndicoError, match="unexpected host"):
        await client.download(DISPLAY_URL)
    assert not display.called


@respx.mock
async def test_download_size_limit_applies_to_the_export_response(client):
    body = CountingStream(chunks=250)
    respx.get(EXPORT_URL).mock(
        return_value=httpx2.Response(
            200, headers={"content-length": "1000"}, stream=body
        )
    )
    with pytest.raises(FileTooLargeError) as exc:
        await client.download(DISPLAY_URL, max_size=10)
    assert exc.value.size == 1000
    assert body.read == 0
    assert DISPLAY_URL in str(exc.value)  # the browser hint names the display URL


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        "https://INDICO.example/event/1/attachments/2/3/talk.pdf",
        "https://indico.example:443/event/1/attachments/2/3/talk.pdf",
    ],
)
async def test_download_host_comparison_ignores_case_and_default_port(client, url):
    export = respx.get(EXPORT_URL).mock(return_value=PDF_RESPONSE)
    assert (await client.download(url)).content == b"%PDF"
    assert export.called


@respx.mock
@pytest.mark.parametrize(
    "url",
    [
        "http://indico.example/category/5/attachments/2/3/talk.pdf",
        "http://indico.example:443/category/5/attachments/2/3/talk.pdf",
    ],
)
async def test_download_rejects_plain_http_on_an_https_instance(client, url):
    # The token must never travel unencrypted, whatever port the URL names.
    with pytest.raises(IndicoError, match="does not match") as exc:
        await client.download(url)
    assert "'http://indico.example" in str(exc.value)  # the scheme is named
    assert exc.value.category == "invalid_argument"
    assert not respx.calls


@respx.mock
async def test_download_rejects_a_malformed_port_without_requesting(client):
    with pytest.raises(IndicoError, match="does not match") as exc:
        await client.download(
            "https://indico.example:abc/category/5/attachments/2/3/a.pdf"
        )
    assert exc.value.category == "invalid_argument"
    assert not respx.calls


@respx.mock
async def test_download_filename_needs_a_filename_parameter(client):
    # "filename=" inside another parameter's quoted value names no file.
    url = f"{BASE}/category/5/attachments/2/3/talk.pdf"
    respx.get(url).mock(
        return_value=httpx2.Response(
            200,
            content=b"%PDF",
            headers={"content-disposition": 'inline; title="filename=evil.sh"'},
        )
    )
    assert (await client.download(url)).filename == "download"


@respx.mock
async def test_download_rejects_https_on_port_80_of_an_http_instance():
    c = IndicoClient(
        InstanceConfig(name="default", base_url="http://indico.example", token="t")
    )
    try:
        with pytest.raises(IndicoError, match="does not match"):
            await c.download(
                "https://indico.example:80/category/5/attachments/2/3/a.pdf"
            )
    finally:
        await c.aclose()
    assert not respx.calls


# --- per-request token ----------------------------------------------------


@respx.mock
async def test_token_provider_is_consulted_on_every_request():
    tokens = iter(["alice", "bob"])
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token=None),
        token_provider=lambda: next(tokens),
    )
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(200, json={})
    )
    await c.export("event/1")
    await c.export("event/1")
    await c.aclose()
    assert [call.request.headers["Authorization"] for call in route.calls] == [
        "Bearer alice",
        "Bearer bob",
    ]


@respx.mock
@pytest.mark.parametrize(
    ("method", "path", "url"),
    [
        ("api", "categories/1/", f"{BASE}/api/categories/1/"),
        ("get", "category/search", f"{BASE}/category/search"),
        (
            "download",
            f"{BASE}/event/1/attachments/2/3/f.pdf",
            f"{BASE}/export/event/1/material/2/3.bin",
        ),
    ],
)
async def test_token_provider_applies_to_every_request_kind(method, path, url):
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token=None),
        token_provider=lambda: "carol",
    )
    route = respx.get(url).mock(return_value=httpx2.Response(200, json={}))
    await getattr(c, method)(path)
    await c.aclose()
    assert route.calls.last.request.headers["Authorization"] == "Bearer carol"


@respx.mock
async def test_token_provider_applies_to_post_form():
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token=None),
        token_provider=lambda: "dave",
    )
    route = respx.post(f"{BASE}/api/roomBooking/bookRoom.json").mock(
        return_value=httpx2.Response(200, json={})
    )
    await c.post_form("roomBooking/bookRoom.json", a=1)
    await c.aclose()
    assert route.calls.last.request.headers["Authorization"] == "Bearer dave"


@respx.mock
async def test_cookies_set_for_one_caller_are_not_sent_for_the_next():
    # One client serves every caller in HTTP mode. A session cookie Indico
    # sets on alice's request must not ride along on bob's.
    tokens = iter(["alice", "bob"])
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token=None),
        token_provider=lambda: next(tokens),
    )
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(
            200, json={}, headers={"set-cookie": "indico_session=alice-session; Path=/"}
        )
    )
    await c.export("event/1")
    await c.export("event/1")
    await c.aclose()
    assert "cookie" not in route.calls[1].request.headers


# --- OAuth errors from the export API ----------------------------------------


def _oauth_error_page(error: str, description: str) -> httpx2.Response:
    # Indico's export API answers a token it refuses with HTTP 400 and its
    # generic HTML error page, not 401 with JSON.
    html = f"<html><body><p>OAuth error: {error}: {description}</p></body></html>"
    return httpx2.Response(
        400, text=html, headers={"content-type": "text/html; charset=utf-8"}
    )


@respx.mock
async def test_export_reports_an_invalid_token(client):
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=_oauth_error_page(
            "invalid_token",
            "The access token provided is expired, revoked, malformed, or invalid for other reasons.",
        )
    )
    with pytest.raises(IndicoError, match="invalid_token") as exc:
        await client.export("event/1")
    assert exc.value.status_code == 400
    assert "HTML instead of JSON" not in str(exc.value)


@respx.mock
async def test_export_names_the_missing_scope(client):
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=_oauth_error_page(
            "insufficient_scope",
            "The request requires higher privileges than provided by the access token.",
        )
    )
    with pytest.raises(IndicoError, match="read:legacy_api"):
        await client.export("event/1")


def _oauth_error_json(
    error: str, description: str, key: str = "error_description"
) -> httpx2.Response:
    # Other Indico versions answer with a JSON body instead of the HTML page.
    return httpx2.Response(400, json={"error": error, key: description})


# Every request path, so each one is checked to go through the same error handling.
REQUEST_PATHS = [
    pytest.param(
        "GET", f"{BASE}/export/event/1.json", lambda c: c.export("event/1"), id="export"
    ),
    pytest.param("GET", f"{BASE}/api/search/", lambda c: c.api("search/"), id="api"),
    pytest.param(
        "GET", f"{BASE}/category/search", lambda c: c.get("category/search"), id="get"
    ),
    pytest.param("GET", f"{BASE}/f", lambda c: c.download(f"{BASE}/f"), id="download"),
    pytest.param(
        "POST",
        f"{BASE}/api/roomBooking/bookRoom.json",
        lambda c: c.post_form("roomBooking/bookRoom.json"),
        id="post_form",
    ),
]


@respx.mock
@pytest.mark.parametrize(("method", "url", "call"), REQUEST_PATHS)
async def test_every_path_reports_an_oauth_error_page(client, method, url, call):
    respx.route(method=method, url=url).mock(
        return_value=_oauth_error_page(
            "invalid_token",
            "The access token provided is expired, revoked, malformed, or invalid.",
        )
    )
    with pytest.raises(
        IndicoError, match="Indico rejected the token: invalid_token"
    ) as exc:
        await call(client)
    assert exc.value.status_code == 400


@respx.mock
@pytest.mark.parametrize("key", ["error_description", "message"])
async def test_json_insufficient_scope_names_the_classic_api_token_type(client, key):
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=_oauth_error_json(
            "insufficient_scope",
            "The request requires higher privileges",
            key=key,
        )
    )
    with pytest.raises(IndicoError) as exc:
        await client.export("event/1")
    message = str(exc.value)
    assert exc.value.status_code == 400
    assert "insufficient_scope: The request requires higher privileges" in message
    assert "read:legacy_api" in message
    assert "Classic API" in message


@respx.mock
@pytest.mark.parametrize(("method", "url", "call"), REQUEST_PATHS)
async def test_every_path_reports_a_json_invalid_token(client, method, url, call):
    respx.route(method=method, url=url).mock(
        return_value=_oauth_error_json(
            "invalid_token",
            "The access token provided is expired",
        )
    )
    with pytest.raises(
        IndicoError, match="Indico rejected the token: invalid_token: The access token"
    ):
        await call(client)


@respx.mock
async def test_post_form_insufficient_scope_names_the_write_scope(client):
    respx.post(f"{BASE}/api/roomBooking/bookRoom.json").mock(
        return_value=_oauth_error_json("insufficient_scope", "higher privileges")
    )
    with pytest.raises(IndicoError, match="write:legacy_api"):
        await client.post_form("roomBooking/bookRoom.json")


@respx.mock
async def test_json_error_message_without_oauth_code_is_surfaced(client):
    respx.get(f"{BASE}/api/search/").mock(
        return_value=httpx2.Response(422, json={"message": "Invalid query"})
    )
    with pytest.raises(IndicoError, match=r"HTTP 422.*Invalid query") as exc:
        await client.api("search/")
    assert exc.value.status_code == 422


@respx.mock
@pytest.mark.parametrize("status", [404, 405])
async def test_api_endpoint_absent_says_rest_may_be_disabled(client, status):
    # indico.cern.ch answers 405 with an HTML page on /api/search/.
    respx.get(f"{BASE}/api/search/").mock(
        return_value=httpx2.Response(
            status,
            text="<html>Method Not Allowed</html>",
            headers={"content-type": "text/html"},
        )
    )
    with pytest.raises(IndicoError) as exc:
        await client.api("search/", q="x")
    message = str(exc.value)
    assert exc.value.status_code == status
    assert "search/" in message
    assert "REST API" in message
    assert "token" not in message.lower()


@respx.mock
@pytest.mark.parametrize(("method", "url", "call"), REQUEST_PATHS)
async def test_every_path_says_when_no_token_is_configured(
    anon_client, method, url, call
):
    respx.route(method=method, url=url).mock(return_value=httpx2.Response(401))
    with pytest.raises(IndicoError, match="No token is configured") as exc:
        await call(anon_client)
    assert exc.value.status_code == 401


@respx.mock
async def test_a_refused_token_is_not_reported_as_missing(client):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx2.Response(401))
    with pytest.raises(IndicoError, match="Indico rejected the token") as exc:
        await client.export("event/1")
    assert "No token is configured" not in str(exc.value)


@respx.mock
async def test_default_hints_do_not_assume_a_configuration_mode(anon_client):
    # The same client serves stdio (INDICO_TOKEN) and HTTP mode (a per-caller
    # token), so the default hint must not name either mechanism.
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx2.Response(401))
    with pytest.raises(IndicoError) as exc:
        await anon_client.export("event/1")
    assert "INDICO_TOKEN" not in str(exc.value)
    assert f"{BASE}/user/tokens/" in str(exc.value)


@respx.mock
async def test_credential_hint_replaces_the_default():
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token="secret"),
        credential_hint="Re-link your Indico account.",
    )
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=_oauth_error_json(
            "invalid_token",
            "expired",
        )
    )
    try:
        with pytest.raises(
            IndicoError, match=r"expired\. Re-link your Indico account\.$"
        ):
            await c.export("event/1")
    finally:
        await c.aclose()


def test_credential_hint_is_keyword_only():
    # A positional second argument (e.g. a token provider) must not silently
    # become the hint text.
    params = inspect.signature(IndicoClient).parameters
    assert params["credential_hint"].kind is inspect.Parameter.KEYWORD_ONLY


@respx.mock
async def test_a_token_sent_per_request_is_not_reported_as_missing(anon_client):
    # The client has no default Authorization header here; the token is added
    # to each request, as a per-caller token provider does.
    async def add_token(request: httpx2.Request) -> None:
        request.headers["Authorization"] = "Bearer per-request"

    anon_client._http.event_hooks["request"].append(add_token)
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(401)
    )
    with pytest.raises(IndicoError, match="Indico rejected the token") as exc:
        await anon_client.export("event/1")
    assert route.calls.last.request.headers["Authorization"] == "Bearer per-request"
    assert "No token is configured" not in str(exc.value)


@pytest.mark.parametrize(
    "resp",
    [
        httpx2.Response(
            400, json={"error": "insufficient_scope", "error_description": "more"}
        ),
        httpx2.Response(
            200, text="<html></html>", headers={"content-type": "text/html"}
        ),
    ],
    ids=["insufficient_scope", "html"],
)
async def test_an_unknown_scope_is_named_verbatim(client, resp):
    resp.request = httpx2.Request(
        "GET", f"{BASE}/export/event/1.json", headers={"Authorization": "Bearer secret"}
    )
    with pytest.raises(IndicoError, match="'read:everything' scope"):
        client._raise_for_indico_error(resp, "event 1", scope="read:everything")


# --- error categories (AF guide E2, E3) ---------------------------------------


def _with_request(resp: httpx2.Response, *, token: bool = True) -> httpx2.Response:
    headers = {"Authorization": "Bearer secret"} if token else {}
    resp.request = httpx2.Request("GET", f"{BASE}/export/event/1.json", headers=headers)
    return resp


@pytest.mark.parametrize(
    ("resp", "token", "category"),
    [
        pytest.param(
            _oauth_error_page("invalid_token", "x"),
            True,
            "token_rejected",
            id="oauth-invalid",
        ),
        pytest.param(
            httpx2.Response(400, json={"error": "insufficient_scope"}),
            True,
            "insufficient_scope",
            id="oauth-scope",
        ),
        pytest.param(httpx2.Response(401), True, "token_rejected", id="401-token"),
        pytest.param(httpx2.Response(401), False, "auth_required", id="401-anon"),
        pytest.param(httpx2.Response(403), True, "forbidden", id="403-token"),
        pytest.param(httpx2.Response(403), False, "auth_required", id="403-anon"),
        pytest.param(httpx2.Response(404), True, "not_found", id="404"),
        pytest.param(httpx2.Response(405), True, "not_found", id="405"),
        pytest.param(httpx2.Response(400), True, "invalid_argument", id="400"),
        pytest.param(httpx2.Response(429), True, "rate_limited", id="429"),
        pytest.param(httpx2.Response(500), True, "upstream_error", id="500"),
        pytest.param(httpx2.Response(503), True, "upstream_unavailable", id="503"),
        pytest.param(httpx2.Response(418), True, "upstream_error", id="418"),
        pytest.param(
            httpx2.Response(200, text="<html/>", headers={"content-type": "text/html"}),
            False,
            "auth_required",
            id="html-anon",
        ),
        pytest.param(
            httpx2.Response(200, text="<html/>", headers={"content-type": "text/html"}),
            True,
            "insufficient_scope",
            id="html-token",
        ),
    ],
)
async def test_every_indico_error_carries_a_category(client, resp, token, category):
    with pytest.raises(IndicoError) as exc:
        client._raise_for_indico_error(
            _with_request(resp, token=token), "event 1", scope="read:legacy_api"
        )
    assert exc.value.category == category


def test_an_indico_error_defaults_to_upstream_error():
    assert IndicoError("x").category == "upstream_error"


async def test_a_403_with_a_token_gets_the_token_fix_hint():
    # The token may be fine and the user lack access, or the token may be the
    # wrong kind; the caller needs the fix for the second case too.
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token="secret"),
        credential_hint="Re-link your Indico account.",
    )
    try:
        with pytest.raises(IndicoError) as exc:
            c._raise_for_indico_error(
                _with_request(httpx2.Response(403)), "event 1", scope="read:legacy_api"
            )
    finally:
        await c.aclose()
    assert str(exc.value).endswith("Re-link your Indico account.")
    assert "Repeating the call will not help" in str(exc.value)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_transient_statuses_say_the_call_may_be_retried(client, status):
    with pytest.raises(IndicoError, match="retry") as exc:
        client._raise_for_indico_error(
            _with_request(httpx2.Response(status)), "event 1"
        )
    assert exc.value.status_code == status


async def test_rate_limit_names_indicos_retry_after(client):
    resp = _with_request(httpx2.Response(429, headers={"retry-after": "30"}))
    with pytest.raises(IndicoError, match="30 seconds"):
        client._raise_for_indico_error(resp, "event 1")


@respx.mock
@pytest.mark.parametrize(("method", "url", "call"), REQUEST_PATHS)
async def test_every_path_classifies_a_network_error_as_transient(
    client, method, url, call, monkeypatch
):
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    respx.route(method=method, url=url).mock(side_effect=httpx2.ConnectError("boom"))
    with pytest.raises(IndicoError, match="retry") as exc:
        await call(client)
    assert exc.value.category == "upstream_unavailable"


@respx.mock
async def test_a_timeout_is_classified_as_transient(client, monkeypatch):
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    respx.get(f"{BASE}/export/event/1.json").mock(side_effect=httpx2.ReadTimeout(""))
    with pytest.raises(IndicoError, match="ReadTimeout") as exc:
        await client.export("event/1")
    assert exc.value.category == "upstream_unavailable"


# --- one bounded retry for reads (AF guide E3) --------------------------------

READ_PATHS = [p for p in REQUEST_PATHS if p.id in {"export", "api", "get"}]


@respx.mock
@pytest.mark.parametrize(("method", "url", "call"), READ_PATHS)
@pytest.mark.parametrize(
    "first",
    [
        httpx2.ConnectError("reset"),
        httpx2.RemoteProtocolError("closed"),
        httpx2.ReadError("reset by peer"),
        httpx2.WriteError("broken pipe"),
        httpx2.Response(502),
        httpx2.Response(503),
        httpx2.Response(504),
    ],
    ids=["connect", "closed", "read-reset", "write-reset", "502", "503", "504"],
)
async def test_a_read_is_retried_once_after_a_transient_failure(
    client, method, url, call, first, monkeypatch
):
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    route = respx.route(method=method, url=url).mock(
        side_effect=[first, httpx2.Response(200, json={"ok": True})]
    )
    assert await call(client) == {"ok": True}
    assert route.call_count == 2


@respx.mock
async def test_a_read_is_retried_at_most_once(client, monkeypatch):
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(503)
    )
    with pytest.raises(IndicoError) as exc:
        await client.export("event/1")
    assert exc.value.category == "upstream_unavailable"
    assert route.call_count == 2


@respx.mock
@pytest.mark.parametrize(
    "first",
    [
        httpx2.Response(429),
        httpx2.Response(500),
        httpx2.Response(404),
        httpx2.ReadTimeout(""),
    ],
    ids=["429", "500", "404", "read-timeout"],
)
async def test_a_read_is_not_retried_when_a_repeat_would_not_help(
    client, first, monkeypatch
):
    # 429 asks the caller to slow down, a 500 or 404 is Indico's answer, and a
    # read timeout already waited the full timeout once.
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    route = respx.get(f"{BASE}/export/event/1.json").mock(side_effect=[first])
    with pytest.raises(IndicoError):
        await client.export("event/1")
    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    "first",
    [
        httpx2.ConnectError("reset"),
        httpx2.ReadError("reset by peer"),
        httpx2.WriteError("broken pipe"),
        httpx2.Response(503),
    ],
    ids=["connect", "read-reset", "write-reset", "503"],
)
async def test_a_booking_is_never_retried(client, first, monkeypatch):
    # A repeated POST could create a second booking (AF guide E3, A2).
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    route = respx.post(f"{BASE}/api/roomBooking/bookRoom.json").mock(
        side_effect=[first, httpx2.Response(200, json={})]
    )
    with pytest.raises(IndicoError):
        await client.post_form("roomBooking/bookRoom.json")
    assert route.call_count == 1


@pytest.fixture
async def short_budget_client(monkeypatch):
    # A client whose overall request budget is short; a retry needs a connect
    # timeout plus the pause left in it.
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr("indico_mcp.client._TIMEOUT", httpx2.Timeout(15.0, connect=0.5))
    c = IndicoClient(
        InstanceConfig(name="default", base_url=BASE, token="secret"),
        request_timeout=1.0,
    )
    yield c
    await c.aclose()


def test_each_step_has_its_own_timeout(client):
    # 5 s per connect step (TCP, then TLS), 45 s per wait for data: a cold
    # export of a large category on indico.cern.ch takes 16-19 s to its first
    # byte.
    assert client._http.timeout == httpx2.Timeout(45.0, connect=5.0)


def test_the_request_budget_defaults_to_60_seconds(client):
    assert client.request_timeout == DEFAULT_REQUEST_TIMEOUT == 60.0


@respx.mock
async def test_a_late_gateway_error_is_not_retried(short_budget_client):
    # A 503 that arrives after most of the budget leaves no time for a second
    # attempt, so the first failure is reported instead.
    client = short_budget_client

    async def late_503(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.6)
        return httpx2.Response(503)

    route = respx.get(f"{BASE}/export/event/1.json").mock(side_effect=late_503)
    with pytest.raises(IndicoError) as exc:
        await asyncio.wait_for(client.export("event/1"), 5)
    assert exc.value.category == "upstream_unavailable"
    assert route.call_count == 1


class TricklingStream(httpx2.AsyncByteStream):
    """A body that sends a byte every 50 ms and never ends."""

    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.05)
            yield b"x"


@respx.mock
async def test_a_trickling_answer_is_cut_off_at_the_request_budget(
    short_budget_client,
):
    # Each chunk arrives well within the per-read timeout, so only the overall
    # budget stops it.
    client = short_budget_client
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx2.Response(200, stream=TricklingStream())
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(IndicoError, match="retry") as exc:
        await asyncio.wait_for(client.export("event/1"), 5)
    assert exc.value.category == "upstream_unavailable"
    assert loop.time() - started < 2.0


@respx.mock
async def test_a_trickling_download_is_cut_off_at_the_request_budget(
    short_budget_client,
):
    # A download streams its body, so it needs the same overall bound as a
    # read; it is never retried.
    client = short_budget_client
    route = respx.get(f"{BASE}/f").mock(
        return_value=httpx2.Response(200, stream=TricklingStream())
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(IndicoError, match="browser") as exc:
        await asyncio.wait_for(client.download(f"{BASE}/f"), 5)
    assert exc.value.category == "upstream_unavailable"
    assert "try again" in str(exc.value)
    assert loop.time() - started < 2.0
    assert route.call_count == 1


@respx.mock
async def test_an_export_and_its_fallback_share_one_request_budget(
    short_budget_client,
):
    # A slow export refusal followed by a slow display answer must be cut off
    # at the single budget, not given a fresh one for the fallback.
    client = short_budget_client
    requested: list[str] = []

    def slow(response: httpx2.Response):
        async def answer(request: httpx2.Request) -> httpx2.Response:
            requested.append(request.url.path)
            await asyncio.sleep(0.7)
            return response

        return answer

    respx.get(EXPORT_URL).mock(side_effect=slow(EXPORT_WRONG_SCOPE))
    respx.get(DISPLAY_URL).mock(side_effect=slow(PDF_RESPONSE))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(IndicoError, match="too slow") as exc:
        await asyncio.wait_for(client.download(DISPLAY_URL), 5)
    assert exc.value.category == "upstream_unavailable"
    assert loop.time() - started < 1.3
    # The fallback started, and nothing was retried.
    assert requested == [
        "/export/event/1/material/2/3.bin",
        "/event/1/attachments/2/3/talk.pdf",
    ]


async def test_a_500_is_indicos_answer_and_says_nothing_of_retrying(client):
    # Only gateway answers (502/503/504) and lost connections are retried and
    # called transient; a 500 from Indico itself is not (AF guide E3).
    with pytest.raises(IndicoError) as exc:
        client._raise_for_indico_error(_with_request(httpx2.Response(500)), "event 1")
    assert exc.value.category == "upstream_error"
    assert "retry" not in str(exc.value)


@respx.mock
@pytest.mark.parametrize(
    "url",
    ["https://elsewhere.example/f", "http://indico.example:8080/f"],
    ids=["host", "port"],
)
async def test_a_rejected_download_url_is_an_invalid_argument(client, url):
    with pytest.raises(IndicoError) as exc:
        await client.download(url)
    assert exc.value.category == "invalid_argument"


@respx.mock
@pytest.mark.parametrize(
    ("method", "url", "call"),
    [p for p in REQUEST_PATHS if p.id != "download"],
)
async def test_a_success_that_is_not_json_is_an_upstream_error(
    client, method, url, call
):
    respx.route(method=method, url=url).mock(
        return_value=httpx2.Response(
            200, text="not json", headers={"content-type": "application/json"}
        )
    )
    with pytest.raises(IndicoError) as exc:
        await call(client)
    assert exc.value.category == "upstream_error"
    assert "not JSON" in str(exc.value)


@respx.mock
async def test_a_write_scope_refusal_names_both_classic_api_scopes(client):
    respx.post(f"{BASE}/api/roomBooking/bookRoom").mock(
        return_value=_oauth_error_json("insufficient_scope", "Needs write")
    )
    with pytest.raises(IndicoError) as exc:
        await client.post_form("roomBooking/bookRoom")
    message = str(exc.value)
    assert exc.value.category == "insufficient_scope"
    assert "Classic API (write only)" in message
    assert "read:legacy_api" in message
    assert "read and write" not in message
