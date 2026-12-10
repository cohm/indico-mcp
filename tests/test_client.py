import httpx
import pytest
import respx

from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig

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
        return_value=httpx.Response(200, json={"results": []})
    )
    assert await client.export("event/1", detail="contributions", limit=None) == {"results": []}
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer secret"
    assert dict(request.url.params) == {"detail": "contributions"}


@respx.mock
async def test_no_token_means_no_authorization_header(anon_client):
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx.Response(200, json={})
    )
    await anon_client.export("event/1")
    assert "Authorization" not in route.calls.last.request.headers


@respx.mock
@pytest.mark.parametrize("status", [401, 403, 404])
async def test_export_http_errors_keep_status_code(client, status):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx.Response(status))
    with pytest.raises(IndicoError) as exc:
        await client.export("event/1")
    assert exc.value.status_code == status


@respx.mock
async def test_export_html_login_page_is_an_error(anon_client):
    respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx.Response(200, text="<html>login</html>",
                                    headers={"content-type": "text/html"})
    )
    with pytest.raises(IndicoError, match="No token is configured"):
        await anon_client.export("event/1")


@respx.mock
async def test_network_error_becomes_indico_error(client):
    respx.get(f"{BASE}/export/event/1.json").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(IndicoError, match="Network error"):
        await client.export("event/1")


@respx.mock
async def test_api_404_status_code(client):
    # search_events_by_keyword relies on this to fall back to the legacy endpoint.
    respx.get(f"{BASE}/api/search/").mock(return_value=httpx.Response(404))
    with pytest.raises(IndicoError) as exc:
        await client.api("search/", q="x")
    assert exc.value.status_code == 404


# --- download ---------------------------------------------------------------

@respx.mock
async def test_download_relative_url_and_content_disposition(client):
    route = respx.get(f"{BASE}/event/1/attachments/2/3/talk.pdf").mock(
        return_value=httpx.Response(
            200, content=b"%PDF",
            headers={"content-type": "application/pdf",
                     "content-disposition": 'inline; filename="slides.pdf"'},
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
    respx.get(f"{BASE}/files/report.pdf").mock(return_value=httpx.Response(200, content=b"x"))
    result = await client.download(f"{BASE}/files/report.pdf?download=1")
    assert result.filename == "report.pdf"


@respx.mock
@pytest.mark.parametrize("header_name, expected", [
    ("../../etc/passwd", "passwd"),
    ("/tmp/evil.sh", "evil.sh"),
    ("..", "download"),
])
async def test_download_filename_is_reduced_to_basename(client, header_name, expected):
    respx.get(f"{BASE}/f").mock(return_value=httpx.Response(
        200, content=b"x", headers={"content-disposition": f'attachment; filename="{header_name}"'},
    ))
    assert (await client.download(f"{BASE}/f")).filename == expected


@respx.mock
@pytest.mark.parametrize("url", [
    "https://evil.example/f",
    "https://indico.example.evil.example/f",
    "http://indico.example:8080/f",
])
async def test_download_rejects_other_hosts_without_requesting(client, url):
    with pytest.raises(IndicoError, match="does not match"):
        await client.download(url)
    assert not respx.calls  # the token was never sent anywhere


@respx.mock
async def test_download_non_http_scheme_stays_on_configured_host(client):
    # Anything not starting with http(s):// is treated as a path relative to the
    # configured instance, so it can never reach a local file or another host.
    route = respx.route(host="indico.example").mock(return_value=httpx.Response(404))
    with pytest.raises(IndicoError) as exc:
        await client.download("file:///etc/passwd")
    assert exc.value.status_code == 404
    assert route.called
    assert len(respx.calls) == 1


@respx.mock
async def test_download_rejects_cross_host_redirect(client):
    respx.get(f"{BASE}/f").mock(return_value=httpx.Response(
        302, headers={"location": "https://evil.example/f"},
    ))
    evil = respx.get("https://evil.example/f").mock(return_value=httpx.Response(200, content=b"x"))
    with pytest.raises(IndicoError, match="redirected"):
        await client.download(f"{BASE}/f")
    assert "Authorization" not in evil.calls.last.request.headers


@respx.mock
async def test_download_size_limit(client):
    respx.get(f"{BASE}/f").mock(return_value=httpx.Response(200, content=b"x" * 11))
    with pytest.raises(IndicoError, match="size limit"):
        await client.download(f"{BASE}/f", max_size=10)


# --- OAuth errors from the export API ----------------------------------------

def _oauth_error_page(error: str, description: str) -> httpx.Response:
    # Indico's export API answers a token it refuses with HTTP 400 and its
    # generic HTML error page, not 401 with JSON.
    html = f"<html><body><p>OAuth error: {error}: {description}</p></body></html>"
    return httpx.Response(400, text=html, headers={"content-type": "text/html; charset=utf-8"})


@respx.mock
async def test_export_reports_an_invalid_token(client):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=_oauth_error_page(
        "invalid_token",
        "The access token provided is expired, revoked, malformed, or invalid for other reasons.",
    ))
    with pytest.raises(IndicoError, match="invalid_token") as exc:
        await client.export("event/1")
    assert exc.value.status_code == 400
    assert "HTML instead of JSON" not in str(exc.value)


@respx.mock
async def test_export_names_the_missing_scope(client):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=_oauth_error_page(
        "insufficient_scope",
        "The request requires higher privileges than provided by the access token.",
    ))
    with pytest.raises(IndicoError, match="read:legacy_api"):
        await client.export("event/1")


def _oauth_error_json(error: str, description: str, key: str = "error_description") -> httpx.Response:
    # Other Indico versions answer with a JSON body instead of the HTML page.
    return httpx.Response(400, json={"error": error, key: description})


# Every request path, so each one is checked to go through the same error handling.
REQUEST_PATHS = [
    pytest.param("GET", f"{BASE}/export/event/1.json", lambda c: c.export("event/1"), id="export"),
    pytest.param("GET", f"{BASE}/api/search/", lambda c: c.api("search/"), id="api"),
    pytest.param("GET", f"{BASE}/category/search", lambda c: c.get("category/search"), id="get"),
    pytest.param("GET", f"{BASE}/f", lambda c: c.download(f"{BASE}/f"), id="download"),
    pytest.param("POST", f"{BASE}/api/roomBooking/bookRoom.json",
                 lambda c: c.post_form("roomBooking/bookRoom.json"), id="post_form"),
]


@respx.mock
@pytest.mark.parametrize("method, url, call", REQUEST_PATHS)
async def test_every_path_reports_an_oauth_error_page(client, method, url, call):
    respx.route(method=method, url=url).mock(return_value=_oauth_error_page(
        "invalid_token", "The access token provided is expired, revoked, malformed, or invalid.",
    ))
    with pytest.raises(IndicoError, match="Indico rejected the token: invalid_token") as exc:
        await call(client)
    assert exc.value.status_code == 400


@respx.mock
@pytest.mark.parametrize("key", ["error_description", "message"])
async def test_json_insufficient_scope_names_the_classic_api_token_type(client, key):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=_oauth_error_json(
        "insufficient_scope", "The request requires higher privileges", key=key,
    ))
    with pytest.raises(IndicoError) as exc:
        await client.export("event/1")
    message = str(exc.value)
    assert exc.value.status_code == 400
    assert "insufficient_scope: The request requires higher privileges" in message
    assert "read:legacy_api" in message
    assert "Classic API" in message


@respx.mock
@pytest.mark.parametrize("method, url, call", REQUEST_PATHS)
async def test_every_path_reports_a_json_invalid_token(client, method, url, call):
    respx.route(method=method, url=url).mock(return_value=_oauth_error_json(
        "invalid_token", "The access token provided is expired",
    ))
    with pytest.raises(IndicoError, match="Indico rejected the token: invalid_token: The access token"):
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
        return_value=httpx.Response(422, json={"message": "Invalid query"})
    )
    with pytest.raises(IndicoError, match="HTTP 422.*Invalid query") as exc:
        await client.api("search/")
    assert exc.value.status_code == 422


@respx.mock
@pytest.mark.parametrize("status", [404, 405])
async def test_api_endpoint_absent_says_rest_may_be_disabled(client, status):
    # indico.cern.ch answers 405 with an HTML page on /api/search/.
    respx.get(f"{BASE}/api/search/").mock(return_value=httpx.Response(
        status, text="<html>Method Not Allowed</html>", headers={"content-type": "text/html"},
    ))
    with pytest.raises(IndicoError) as exc:
        await client.api("search/", q="x")
    message = str(exc.value)
    assert exc.value.status_code == status
    assert "search/" in message
    assert "REST API" in message
    assert "token" not in message.lower()


@respx.mock
@pytest.mark.parametrize("method, url, call", REQUEST_PATHS)
async def test_every_path_says_when_no_token_is_configured(anon_client, method, url, call):
    respx.route(method=method, url=url).mock(return_value=httpx.Response(401))
    with pytest.raises(IndicoError, match="No token is configured") as exc:
        await call(anon_client)
    assert exc.value.status_code == 401


@respx.mock
async def test_a_refused_token_is_not_reported_as_missing(client):
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx.Response(401))
    with pytest.raises(IndicoError, match="Indico rejected the token") as exc:
        await client.export("event/1")
    assert "No token is configured" not in str(exc.value)


@respx.mock
async def test_default_hints_do_not_assume_a_configuration_mode(anon_client):
    # The same client serves stdio (INDICO_TOKEN) and HTTP mode (a per-caller
    # token), so the default hint must not name either mechanism.
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx.Response(401))
    with pytest.raises(IndicoError) as exc:
        await anon_client.export("event/1")
    assert "INDICO_TOKEN" not in str(exc.value)
    assert f"{BASE}/user/tokens/" in str(exc.value)


@respx.mock
async def test_credential_hint_replaces_the_default():
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token="secret"),
                     credential_hint="Re-link your Indico account.")
    respx.get(f"{BASE}/export/event/1.json").mock(return_value=_oauth_error_json(
        "invalid_token", "expired",
    ))
    try:
        with pytest.raises(IndicoError, match="expired. Re-link your Indico account.$"):
            await c.export("event/1")
    finally:
        await c.aclose()


def test_credential_hint_is_keyword_only():
    # A positional second argument (e.g. a token provider) must not silently
    # become the hint text.
    with pytest.raises(TypeError):
        IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None), "hint")


@respx.mock
async def test_a_token_sent_per_request_is_not_reported_as_missing(anon_client):
    # The client has no default Authorization header here; the token is added
    # to each request, as a per-caller token provider does.
    async def add_token(request: httpx.Request) -> None:
        request.headers["Authorization"] = "Bearer per-request"

    anon_client._http.event_hooks["request"].append(add_token)
    route = respx.get(f"{BASE}/export/event/1.json").mock(return_value=httpx.Response(401))
    with pytest.raises(IndicoError, match="Indico rejected the token") as exc:
        await anon_client.export("event/1")
    assert route.calls.last.request.headers["Authorization"] == "Bearer per-request"
    assert "No token is configured" not in str(exc.value)


@pytest.mark.parametrize("resp", [
    httpx.Response(400, json={"error": "insufficient_scope", "error_description": "more"}),
    httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"}),
], ids=["insufficient_scope", "html"])
async def test_an_unknown_scope_is_named_verbatim(client, resp):
    resp.request = httpx.Request("GET", f"{BASE}/export/event/1.json",
                                 headers={"Authorization": "Bearer secret"})
    with pytest.raises(IndicoError, match="'read:everything' scope"):
        client._raise_for_indico_error(resp, "event 1", scope="read:everything")
