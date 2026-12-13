import logging
import re

import httpx2
import httpx2_respx as respx
import pytest

from indico_mcp.auth import IndicoTokenVerifier, IndicoUnavailableError

BASE = "https://indico.example"
USER_URL = f"{BASE}/api/user/"
USER = {
    "id": 42,
    "email": "a@example.org",
    "first_name": "A",
    "last_name": "B",
    "admin": False,
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
async def verifier(clock):
    async with IndicoTokenVerifier(BASE, cache_ttl_seconds=60, clock=clock) as v:
        yield v


@respx.mock
async def test_valid_token_resolves_to_the_indico_user(verifier):
    route = respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    access = await verifier.verify_token("tok")
    assert access is not None
    assert access.token == "tok"
    assert access.subject == "42"
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_token_indico_refuses_is_rejected(verifier, status):
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(status, json={"error": "invalid_token"})
    )
    assert await verifier.verify_token("tok") is None


@respx.mock
async def test_null_user_is_rejected(verifier):
    # /api/user/ answers 200 null when the request carries no usable identity.
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(
            200, content=b"null\n", headers={"content-type": "application/json"}
        )
    )
    assert await verifier.verify_token("tok") is None


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_refusal_is_logged_without_the_token(verifier, caplog, status):
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(status, json={"error": "invalid_token"})
    )
    with caplog.at_level(logging.WARNING, logger="indico_mcp.auth"):
        await verifier.verify_token("secret-token-bytes")
    assert [(r.name, r.levelname) for r in caplog.records] == [
        ("indico_mcp.auth", "WARNING")
    ]
    assert f"HTTP {status}" in caplog.records[0].getMessage()
    assert "secret-token-bytes" not in caplog.text


@respx.mock
async def test_null_user_refusal_is_logged_without_the_token(verifier, caplog):
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(
            200, content=b"null\n", headers={"content-type": "application/json"}
        )
    )
    with caplog.at_level(logging.WARNING, logger="indico_mcp.auth"):
        await verifier.verify_token("secret-token-bytes")
    assert [(r.name, r.levelname) for r in caplog.records] == [
        ("indico_mcp.auth", "WARNING")
    ]
    assert "secret-token-bytes" not in caplog.text


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        # An HTML maintenance or login page served with 200.
        httpx2.Response(
            200,
            content=b"<html>maintenance</html>",
            headers={"content-type": "text/html"},
        ),
        # JSON, but not a user object.
        httpx2.Response(200, json=["not", "a", "user"]),
        httpx2.Response(200, json={"email": "a@example.org"}),
    ],
    ids=["html", "json-list", "json-without-id"],
)
async def test_malformed_success_reply_raises_instead_of_rejecting(verifier, response):
    # Indico answered, but not with something we can read as a user or as a
    # refusal. That says nothing about the token, so it must not become a 401.
    respx.get(USER_URL).mock(return_value=response)
    with pytest.raises(IndicoUnavailableError):
        await verifier.verify_token("tok")


@respx.mock
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_indico_server_error_raises_instead_of_rejecting(verifier, status):
    # Answering 401 here would tell the caller the token is bad when Indico is
    # merely down; a gateway would then discard a perfectly good credential.
    respx.get(USER_URL).mock(return_value=httpx2.Response(status))
    with pytest.raises(IndicoUnavailableError):
        await verifier.verify_token("tok")


@respx.mock
async def test_redirect_is_not_followed_and_names_its_target(verifier):
    # Following it could send the token to another host. Naming the target in
    # the 503 makes a misconfigured base URL (http:// redirected to https://)
    # diagnosable from the log.
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(
            302, headers={"location": "https://login.example/"}
        )
    )
    with pytest.raises(
        IndicoUnavailableError, match=re.escape("https://login.example/")
    ):
        await verifier.verify_token("tok")


@respx.mock
async def test_network_error_raises_instead_of_rejecting(verifier):
    respx.get(USER_URL).mock(side_effect=httpx2.ConnectError("boom"))
    with pytest.raises(IndicoUnavailableError):
        await verifier.verify_token("tok")


@respx.mock
async def test_successful_lookup_is_cached_until_ttl(verifier, clock):
    route = respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    await verifier.verify_token("tok")
    clock.now += 59
    assert await verifier.verify_token("tok") is not None
    assert route.call_count == 1
    clock.now += 2
    await verifier.verify_token("tok")
    assert route.call_count == 2


@respx.mock
async def test_rejection_is_not_cached(verifier):
    route = respx.get(USER_URL).mock(
        side_effect=[httpx2.Response(401), httpx2.Response(200, json=USER)]
    )
    assert await verifier.verify_token("tok") is None
    assert await verifier.verify_token("tok") is not None
    assert route.call_count == 2


@respx.mock
async def test_cache_is_per_token(verifier):
    route = respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    await verifier.verify_token("tok-a")
    await verifier.verify_token("tok-b")
    assert route.call_count == 2


@respx.mock
async def test_forget_makes_the_next_request_check_the_token_again(verifier):
    # A token Indico refused during a tool call is evicted, so the next
    # request gets a fresh check (and a 401) instead of the cached success.
    route = respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    await verifier.verify_token("tok")
    await verifier.verify_token("other")
    verifier.forget("tok")
    route.mock(return_value=httpx2.Response(401))
    assert await verifier.verify_token("tok") is None
    assert await verifier.verify_token("other") is not None
    assert route.call_count == 3


def test_forget_of_an_unknown_token_is_a_no_op(verifier):
    verifier.forget("never-seen")


@respx.mock
async def test_the_verified_identity_carries_the_users_name_and_email(verifier):
    respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    access = await verifier.verify_token("tok")
    assert access is not None
    assert access.claims == {"email": "a@example.org", "name": "A B"}


# --- one long-lived HTTP client (AF guide X5) ---------------------------------


@respx.mock
async def test_checks_share_one_client_with_an_explicit_timeout(verifier):
    respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    http = verifier._http
    await verifier.verify_token("a")
    await verifier.verify_token("b")
    assert verifier._http is http
    assert http is not None
    assert http.timeout == httpx2.Timeout(10.0)


@respx.mock
async def test_a_cookie_from_one_check_is_never_sent_with_the_next(verifier):
    # The client is shared by every caller: a session cookie Indico set for
    # one caller must not go out with another caller's token check.
    route = respx.get(USER_URL).mock(
        return_value=httpx2.Response(
            200, json=USER, headers={"set-cookie": "indico_session=abc; Path=/"}
        )
    )
    await verifier.verify_token("a")
    await verifier.verify_token("b")
    assert "cookie" not in route.calls.last.request.headers


async def test_the_client_closes_with_the_verifier():
    v = IndicoTokenVerifier(BASE)
    async with v:
        http = v._http
        assert http is not None
    assert http.is_closed
    assert v._http is None


async def test_a_check_outside_the_verifiers_lifetime_fails_loudly():
    with pytest.raises(RuntimeError, match="not open"):
        await IndicoTokenVerifier(BASE).verify_token("a")


@respx.mock
async def test_a_non_ascii_token_is_rejected_without_asking_indico(verifier):
    # An HTTP header carries latin-1 at most, and an Indico token is ASCII:
    # httpx2 could not even encode such a token for the check.
    route = respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    assert await verifier.verify_token("tökén") is None
    assert not route.called
