import httpx
import pytest
import respx

from indico_mcp.client import FileTooLargeError, IndicoClient, IndicoError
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


class CountingStream(httpx.AsyncByteStream):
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
    respx.get(f"{BASE}/f").mock(return_value=httpx.Response(
        200, headers={"content-length": "1000"}, stream=body))
    with pytest.raises(FileTooLargeError, match="size limit") as exc:
        await client.download(f"{BASE}/f", max_size=10)
    assert exc.value.size == 1000
    assert body.read == 0


@respx.mock
async def test_download_stops_reading_an_undeclared_body_once_past_the_limit(client):
    # No Content-Length (chunked transfer): the limit must cap what is read,
    # not only what is returned (AF guide B1).
    body = CountingStream(chunks=10_000)
    respx.get(f"{BASE}/f").mock(return_value=httpx.Response(200, stream=body))
    with pytest.raises(FileTooLargeError, match="size limit") as exc:
        await client.download(f"{BASE}/f", max_size=10)
    assert body.read == 3  # 12 bytes read, the first point past 10
    assert exc.value.size == 12  # a lower bound: the rest was never read
    assert f"{BASE}/f" in str(exc.value)  # the next step: open it in a browser


@respx.mock
async def test_download_size_limit_error_carries_the_file_metadata(client):
    # A caller that refuses the content can still tell the user what the file is.
    respx.get(f"{BASE}/event/1/attachments/2/3/talk.pdf").mock(return_value=httpx.Response(
        200, content=b"x" * 11, headers={"content-type": "application/pdf"}))
    with pytest.raises(FileTooLargeError) as exc:
        await client.download(f"{BASE}/event/1/attachments/2/3/talk.pdf", max_size=10)
    assert (exc.value.filename, exc.value.content_type, exc.value.size) == ("talk.pdf", "application/pdf", 11)


# --- per-request token ----------------------------------------------------

@respx.mock
async def test_token_provider_is_consulted_on_every_request():
    tokens = iter(["alice", "bob"])
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None),
                     token_provider=lambda: next(tokens))
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx.Response(200, json={})
    )
    await c.export("event/1")
    await c.export("event/1")
    await c.aclose()
    assert [call.request.headers["Authorization"] for call in route.calls] == [
        "Bearer alice", "Bearer bob",
    ]


@respx.mock
@pytest.mark.parametrize("method,path,url", [
    ("api", "categories/1/", f"{BASE}/api/categories/1/"),
    ("get", "category/search", f"{BASE}/category/search"),
    ("download", f"{BASE}/event/1/attachments/2/3/f.pdf", f"{BASE}/event/1/attachments/2/3/f.pdf"),
])
async def test_token_provider_applies_to_every_request_kind(method, path, url):
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None),
                     token_provider=lambda: "carol")
    route = respx.get(url).mock(return_value=httpx.Response(200, json={}))
    await getattr(c, method)(path)
    await c.aclose()
    assert route.calls.last.request.headers["Authorization"] == "Bearer carol"


@respx.mock
async def test_token_provider_applies_to_post_form():
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None),
                     token_provider=lambda: "dave")
    route = respx.post(f"{BASE}/api/roomBooking/bookRoom.json").mock(
        return_value=httpx.Response(200, json={})
    )
    await c.post_form("roomBooking/bookRoom.json", a=1)
    await c.aclose()
    assert route.calls.last.request.headers["Authorization"] == "Bearer dave"


@respx.mock
async def test_cookies_set_for_one_caller_are_not_sent_for_the_next():
    # One client serves every caller in HTTP mode. A session cookie Indico
    # sets on alice's request must not ride along on bob's.
    tokens = iter(["alice", "bob"])
    c = IndicoClient(InstanceConfig(name="default", base_url=BASE, token=None),
                     token_provider=lambda: next(tokens))
    route = respx.get(f"{BASE}/export/event/1.json").mock(
        return_value=httpx.Response(200, json={},
                                    headers={"set-cookie": "indico_session=alice-session; Path=/"})
    )
    await c.export("event/1")
    await c.export("event/1")
    await c.aclose()
    assert "cookie" not in route.calls[1].request.headers
