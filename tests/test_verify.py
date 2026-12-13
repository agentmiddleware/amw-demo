"""Offline tests for the receipt verifier."""

import copy
import hashlib
import json
import os

import pytest

from amw_demo.verify import verify_receipt

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture()
def receipt():
    return _load("proof_receipt.json")


@pytest.fixture()
def keys():
    return _load("proof_trust_keys.json")


def test_fixture_receipt_verifies(receipt, keys):
    result = verify_receipt(
        receipt, keys, expected_issuer="https://api.thisisatest.tech"
    )
    assert result.ok, result.reason
    assert result.receipt_id == "rcpt-9daf745e477d45ab"
    assert result.tool == "partner.echo"


def test_tampered_signing_input_fails(receipt, keys):
    bad = copy.deepcopy(receipt)
    claims = json.loads(bad["signing_input"])
    claims["credits_charged"] = "999"
    bad["signing_input"] = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    result = verify_receipt(bad, keys)
    assert not result.ok


def test_flipped_signature_byte_fails(receipt, keys):
    import base64

    bad = copy.deepcopy(receipt)
    raw = bytearray(base64.b64decode(bad["signature"]))
    raw[0] ^= 1
    bad["signature"] = base64.b64encode(bytes(raw)).decode("ascii")
    result = verify_receipt(bad, keys)
    assert not result.ok


def test_unknown_signed_kid_is_undetermined(receipt, local_echo):
    result = verify_receipt(receipt, local_echo["trust_keys"])
    assert not result.ok
    assert result.undetermined
    assert "unknown kid" in result.reason
    assert "not in trust keys document" in result.reason


def test_wrong_envelope_kid_is_a_mismatch(receipt, keys, local_echo):
    receipt["kid"] = local_echo["portable"]["kid"]
    result = verify_receipt(receipt, keys)
    assert not result.ok
    assert not result.undetermined
    assert "key id mismatch" in result.reason


def test_disabled_key_refused(receipt, keys):
    bad_keys = copy.deepcopy(keys)
    for entry in bad_keys["keys"]:
        if entry.get("kid") == receipt["kid"]:
            entry["status"] = "disabled"
    result = verify_receipt(receipt, bad_keys)
    assert not result.ok
    assert "disabled" in result.reason


def test_payload_hash_mismatch_detected():
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    # Build a receipt whose signature is valid but whose payload_hash is
    # wrong, so a failure below can only come from the payload_hash check.
    private_key = Ed25519PrivateKey.generate()
    public_b64 = base64.b64encode(
        private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    claims = {"receipt_id": "rcpt-test", "tool": "partner.echo"}
    claims["payload_hash"] = "0" * 64
    signing_input = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    forged = {
        "receipt_id": "rcpt-test",
        "issuer": "https://api.thisisatest.tech",
        "kid": "fresh-test-key",
        "signing_input": signing_input,
        "signature": base64.b64encode(
            private_key.sign(signing_input.encode("utf-8"))
        ).decode("ascii"),
    }
    forged_keys = {
        "keys": [
            {"kid": "fresh-test-key", "status": "active", "public_key_b64": public_b64}
        ]
    }
    result = verify_receipt(forged, forged_keys)
    assert not result.ok
    assert "payload_hash" in result.reason


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_non_ascii_payload_hash_accepts_both_forms(ensure_ascii):
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private_key = Ed25519PrivateKey.generate()
    public_b64 = base64.b64encode(
        private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    rest = {
        "receipt_id": "rcpt-nonascii",
        "tool": "partner.echo",
        "message": "h\u00e9llo w\u00f6rld \u2713",
    }
    canonical = json.dumps(
        rest, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii
    )
    claims = dict(rest)
    claims["payload_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    signing_input = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    signed = {
        "receipt_id": "rcpt-nonascii",
        "issuer": "https://api.thisisatest.tech",
        "kid": "nonascii-test-key",
        "signing_input": signing_input,
        "signature": base64.b64encode(
            private_key.sign(signing_input.encode("utf-8"))
        ).decode("ascii"),
    }
    signed_keys = {
        "keys": [
            {
                "kid": "nonascii-test-key",
                "status": "active",
                "public_key_b64": public_b64,
            }
        ]
    }
    result = verify_receipt(signed, signed_keys)
    assert result.ok, result.reason


def test_issuer_mismatch(receipt, keys):
    result = verify_receipt(
        receipt, keys, expected_issuer="https://someone-else.example"
    )
    assert not result.ok
    assert "issuer" in result.reason


def test_issuer_pin_also_applies_to_key_document(receipt, keys):
    keys["issuer"] = "https://someone-else.example"
    result = verify_receipt(receipt, keys, expected_issuer=receipt["issuer"])
    assert not result.ok
    assert "issuer" in result.reason


def test_envelope_receipt_id_must_match_signed_id(receipt, keys):
    receipt["receipt_id"] += "-changed"
    result = verify_receipt(receipt, keys)
    assert not result.ok
    assert "receipt_id" in result.reason


def test_explicit_null_receipt_id_disagrees_with_signed_id(receipt, keys):
    expected_id = receipt.pop("receipt_id")
    signed_only = verify_receipt(receipt, keys)
    assert signed_only.ok and signed_only.receipt_id == expected_id
    receipt["receipt_id"] = None
    result = verify_receipt(receipt, keys)
    assert not result.ok and not result.undetermined
    assert "receipt_id" in result.reason


@pytest.mark.parametrize(
    "field", ["receipt_id", "wallet_id", "permit_id", "tool", "outcome", "request_hash"]
)
def test_valid_signature_must_match_expected_call(local_echo, field):
    bundle = local_echo["portable"]
    keys = local_echo["trust_keys"]
    # A genuine signed receipt must not validate as proof of another operation.
    expected = local_echo["legacy"]["response"]["receipt"].copy()
    expected["tool"] = local_echo["mcp"]["request"]["method"]
    expected["outcome"] = "delivery_uncertain"
    assert verify_receipt(bundle, keys).ok
    result = verify_receipt(bundle, keys, expected_claims={field: expected[field]})
    assert not result.ok
    assert field in result.reason


def test_malformed_key_document_returns_failure(receipt, keys):
    keys["keys"] = None
    result = verify_receipt(receipt, keys)
    assert not result.ok
    assert "cannot determine" in result.reason
