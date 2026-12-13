"""
End-to-end tests against a real Indico instance.

Marked slow, so they only run with --runslow, because they need network
access:

    pixi run test-slow tests/integration/test_e2e_client.py

INDICO_E2E_URL selects the instance (default https://indico.cern.ch).
"""

import logging
import os

import pytest

from indico_mcp.client import IndicoClient, IndicoError
from indico_mcp.config import InstanceConfig

# Read at import time: the autouse conftest fixture clears INDICO_* per test.
E2E_URL = os.environ.get("INDICO_E2E_URL", "https://indico.cern.ch")

pytestmark = pytest.mark.slow


async def test_real_indico_refusal_of_an_unknown_token_is_reported():
    client = IndicoClient(
        InstanceConfig(
            name="e2e", base_url=E2E_URL, token="indp_this-token-does-not-exist"
        )
    )
    try:
        with pytest.raises(
            IndicoError, match="Indico rejected the token: invalid_token"
        ) as exc:
            await client.export("categ/0", limit=0)
    finally:
        await client.aclose()
    assert exc.value.status_code == 400
    assert "HTML instead of JSON" not in str(exc.value)


# A public file on indico.cern.ch (CHEP 2024's first bulletin).
PUBLIC_ATTACHMENT = (
    f"{E2E_URL}/event/1338689/attachments/2808243/4901158/chep2024_bulletin_no_1.pdf"
)


async def test_real_indico_public_attachment_downloads_anonymously(caplog):
    caplog.set_level(logging.INFO, logger="httpx2")
    client = IndicoClient(InstanceConfig(name="e2e", base_url=E2E_URL, token=None))
    try:
        result = await client.download(PUBLIC_ATTACHMENT)
    finally:
        await client.aclose()
    assert result.filename == "chep2024_bulletin_no_1.pdf"
    assert result.content.startswith(b"%PDF")
    # httpx2 logs one line per request: an anonymous caller skips the export
    # and the display URL answers directly.
    requests = [r.getMessage() for r in caplog.records if r.name == "httpx2"]
    assert len(requests) == 1
    assert PUBLIC_ATTACHMENT in requests[0]
