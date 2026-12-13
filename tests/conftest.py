"""Shared offline fixtures for the demo client."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def local_echo():
    """Replay JSON recorded from permit_echo_retry.py against a local AMW gateway.

    The gateway used a disposable database, a local partner.echo and a temporary
    Ed25519 signer. The issuer is a test configuration, not a hosted signature.
    The same key returned identical JSON twice, so we keep it once. A further
    call with a fresh key used the same permit. Legacy REST ran separately.
    Only the permit ID was retained from issuance. No headers were recorded.
    The legacy request omits its client key. The test supplies a fresh one.
    """
    path = Path(__file__).parent / "fixtures" / "local_echo.json"
    return json.loads(path.read_text(encoding="utf-8"))
