"""
End-to-end tests against a real Indico instance.

Opt-in, because they need network access:

    INDICO_E2E_URL=https://indico.cern.ch uv run pytest tests/test_e2e_indico.py -v
"""

import os

import pytest

from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig

# Read at import time: the autouse conftest fixture clears INDICO_* per test.
E2E_URL = os.environ.get("INDICO_E2E_URL")

pytestmark = pytest.mark.skipif(not E2E_URL, reason="set INDICO_E2E_URL to run against a real Indico")


async def test_real_indico_refusal_of_an_unknown_token_is_reported():
    client = IndicoClient(
        InstanceConfig(name="e2e", base_url=E2E_URL, token="indp_this-token-does-not-exist")
    )
    try:
        with pytest.raises(IndicoError, match="Indico rejected the token: invalid_token") as exc:
            await client.export("categ/0", limit=0)
    finally:
        await client.aclose()
    assert exc.value.status_code == 400
    assert "HTML instead of JSON" not in str(exc.value)
