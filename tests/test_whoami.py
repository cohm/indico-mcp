"""whoami: the identity and token state a caller is served with (issue #15)."""

import json
from typing import Any

import httpx2
import httpx2_respx as respx
import pytest
from fastmcp import Client

from indico_mcp import server

BASE = "https://indico.example"
USER_URL = f"{BASE}/api/user/"
PROBE_URL = f"{BASE}/export/categ/0.json"
TOKEN = "indp_secret_value"
USER = {"id": 42, "email": "a@example.org", "first_name": "A", "last_name": "B"}


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)
    monkeypatch.setenv("INDICO_TOKEN", TOKEN)


@pytest.fixture
def without_token(monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", BASE)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    monkeypatch.setattr("indico_mcp.client._RETRY_DELAY_SECONDS", 0)


async def _whoami() -> dict[str, Any]:
    async with Client(server.app) as c:
        result = await c.call_tool("whoami", {})
    assert not result.is_error
    # The token never appears in the result, not even in part (AF guide U3).
    text = json.dumps(result.structured_content) + result.content[0].text
    assert TOKEN not in text
    assert TOKEN[-8:] not in text
    structured: dict[str, Any] = result.structured_content
    return structured


def _probe_ok() -> httpx2.Response:
    return httpx2.Response(200, json={"count": 0, "results": []})


@respx.mock
@pytest.mark.usefixtures("with_token")
async def test_whoami_names_the_tokens_owner_and_its_source():
    respx.get(USER_URL).mock(return_value=httpx2.Response(200, json=USER))
    probe = respx.get(PROBE_URL).mock(return_value=_probe_ok())
    assert await _whoami() == {
        "instance": "default",
        "base_url": BASE,
        "token_source": "environment",
        "user_id": "42",
        "name": "A B",
        "email": "a@example.org",
        "export_api": "ok",
    }
    # One tiny export call.
    assert probe.call_count == 1
    assert probe.calls.last.request.url.params["limit"] == "0"


@respx.mock
@pytest.mark.usefixtures("without_token")
async def test_whoami_without_a_token_says_only_public_content_is_visible():
    respx.get(USER_URL).mock(
        return_value=httpx2.Response(
            200, content=b"null", headers={"content-type": "application/json"}
        )
    )
    respx.get(PROBE_URL).mock(return_value=_probe_ok())
    result = await _whoami()
    assert result["token_source"] == "none"
    assert "user_id" not in result
    assert result["export_api"] == "ok"
    assert "public" in result["next_step"]
    assert "INDICO_TOKEN" in result["next_step"]


@respx.mock
@pytest.mark.usefixtures("with_token")
@pytest.mark.parametrize(
    ("probe", "status", "hint"),
    [
        (
            httpx2.Response(400, json={"error": "invalid_token"}),
            "token_rejected",
            "INDICO_TOKEN",
        ),
        (
            httpx2.Response(400, json={"error": "insufficient_scope"}),
            "insufficient_scope",
            "Classic API",
        ),
        (httpx2.Response(503), "unavailable", "retry"),
        (httpx2.ConnectError("down"), "unavailable", "retry"),
        (httpx2.Response(429), "unavailable", "Wait"),
        # A refusal or Indico's own error is not transient: no retry advice.
        (httpx2.Response(403), "forbidden", "HTTP 403"),
        (httpx2.Response(404), "error", "HTTP 404"),
        (httpx2.Response(500), "error", "HTTP 500"),
    ],
    ids=["rejected", "scope", "5xx", "network", "429", "403", "404", "500"],
)
async def test_whoami_reports_the_export_probe_without_failing(probe, status, hint):
    respx.get(USER_URL).mock(return_value=httpx2.Response(401))
    respx.get(PROBE_URL).mock(side_effect=[probe, probe])
    result = await _whoami()
    assert result["export_api"] == status
    assert hint in result["next_step"]


@respx.mock
@pytest.mark.usefixtures("with_token")
async def test_whoami_with_a_token_that_cannot_read_the_user_still_probes():
    # A Classic API token lacks read:user, so /api/user/ refuses it while the
    # export API, which every read uses, accepts it.
    respx.get(USER_URL).mock(return_value=httpx2.Response(403))
    respx.get(PROBE_URL).mock(return_value=_probe_ok())
    result = await _whoami()
    assert result["token_source"] == "environment"
    assert "user_id" not in result
    assert result["export_api"] == "ok"


async def test_whoami_is_a_read_only_diagnostic():
    tool = await server.app.get_tool("whoami")
    assert tool is not None
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    description = tool.description or ""
    assert "first" in description.split("\n\n")[1]
    assert "never returns the token" in description


@respx.mock
@pytest.mark.usefixtures("with_token")
@pytest.mark.parametrize("status", [403, 404, 500])
async def test_whoami_does_not_call_a_lasting_failure_transient(status):
    respx.get(USER_URL).mock(return_value=httpx2.Response(401))
    respx.get(PROBE_URL).mock(return_value=httpx2.Response(status))
    result = await _whoami()
    assert "transient" not in result["next_step"]
