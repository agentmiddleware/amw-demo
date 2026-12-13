"""Check receipt v0.1 behavior against recorded gateway data."""

import base64
import json
from pathlib import Path

import pytest

from amw_demo.cli import main as cli_main
from amw_demo.verify import _b64decode, verify_receipt


def test_signed_receipt_needs_no_reserialization(local_echo, monkeypatch):
    def fail_on_reserialization(*args, **kwargs):
        pytest.fail("verification must use the original signing_input bytes")

    monkeypatch.setattr(json, "dumps", fail_on_reserialization)
    result = verify_receipt(local_echo["portable"], local_echo["trust_keys"])
    assert result.ok, result.reason


@pytest.mark.parametrize("field", ["alg", "canonicalization"])
def test_envelope_must_agree_with_signed_format(local_echo, field):
    receipt = local_echo["portable"]
    receipt[field] = local_echo["trust_keys"]["keys"][0]["jwk"]["alg"]
    result = verify_receipt(receipt, local_echo["trust_keys"])
    assert not result.ok
    assert field in result.reason


@pytest.mark.parametrize("short_raw", [False, True])
def test_jwk_mirror_when_raw_key_is_missing_or_short(local_echo, short_raw):
    entry = local_echo["trust_keys"]["keys"][0]
    raw = entry.pop("public_key_b64")
    if short_raw:
        entry["public_key_b64"] = raw[:4]
    result = verify_receipt(local_echo["portable"], local_echo["trust_keys"])
    assert result.ok, result.reason


def test_jwk_decoder_handles_unpadded_base64url(local_echo):
    # The recorded signature exercises both URL-safe characters.
    raw = base64.b64decode(local_echo["portable"]["signature"])
    text = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    assert _b64decode(text, urlsafe=True) == raw


def test_usable_raw_key_takes_precedence_over_jwk(local_echo):
    path = Path(__file__).parent / "fixtures" / "proof_trust_keys.json"
    published = json.loads(path.read_text(encoding="utf-8"))
    entry = local_echo["trust_keys"]["keys"][0]
    entry["public_key_b64"] = published["keys"][0]["public_key_b64"]
    result = verify_receipt(local_echo["portable"], local_echo["trust_keys"])
    assert not result.ok
    assert "signature invalid" in result.reason


def test_non_string_key_material_is_unusable(local_echo):
    entry = local_echo["trust_keys"]["keys"][0]
    entry["public_key_b64"] = entry.pop("jwk")
    result = verify_receipt(local_echo["portable"], local_echo["trust_keys"])
    assert not result.ok
    assert "cannot load public key" in result.reason


@pytest.mark.parametrize(
    "problem",
    ["disabled", "short_signature", "invalid_json", "key_list", "tagged_signature"],
)
def test_cli_cannot_determine_verification(tmp_path, local_echo, problem):
    receipt = local_echo["portable"]
    keys = local_echo["trust_keys"]
    if problem == "disabled":
        keys["keys"][0]["status"] = "disabled"
    elif problem == "short_signature":
        receipt["signature"] = receipt["signature"][:4]
    elif problem == "invalid_json":
        receipt["signing_input"] = receipt["signing_input"][:-1]
    elif problem == "key_list":
        keys = keys["keys"]
    elif problem == "tagged_signature":
        receipt["signature"] = "Ed25519-sha256-envelope:" + receipt["signature"]
    bundle_path = tmp_path / "receipt.json"
    keys_path = tmp_path / "keys.json"
    bundle_path.write_text(json.dumps(receipt), encoding="utf-8")
    keys_path.write_text(json.dumps(keys), encoding="utf-8")
    assert cli_main(["verify", str(bundle_path), "--keys", str(keys_path)]) == 2
