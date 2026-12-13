"""Offline verifier for AMW portable receipts.

Checks the Ed25519 signature over the exact ``signing_input`` bytes, the
portable envelope and an optional issuer label. No network calls.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass


@dataclass
class VerificationResult:
    ok: bool
    reason: str
    receipt_id: str | None = None
    kid: str | None = None
    issuer: str | None = None
    tool: str | None = None
    outcome: str | None = None
    undetermined: bool = False


def _b64decode(value: str, *, urlsafe: bool = False) -> bytes:
    if not isinstance(value, str):
        raise TypeError("expected a base64 string")
    text = value.strip()
    padding = "=" * (-len(text) % 4)
    return base64.b64decode(
        text + padding, altchars=b"-_" if urlsafe else None, validate=True
    )


def _find_key(trust_keys: dict, kid: str) -> dict:
    keys = trust_keys.get("keys", [])
    if not isinstance(keys, list):
        raise TypeError("trust keys document has no 'keys' list")
    for entry in keys:
        if isinstance(entry, dict) and entry.get("kid") == kid:
            return entry
    raise LookupError(f"no key with kid {kid!r} in trust keys document")


def _public_bytes(entry: dict) -> bytes:
    if entry.get("alg", "Ed25519") != "Ed25519":
        raise ValueError("unsupported key algorithm")
    # Key set v0.1 gives a usable raw key precedence over the JWK mirror.
    try:
        raw = _b64decode(entry.get("public_key_b64", ""))
    except (TypeError, ValueError):
        raw = b""
    if len(raw) == 32:
        return raw
    jwk = entry.get("jwk")
    if isinstance(jwk, dict) and jwk.get("crv") == "Ed25519":
        raw = _b64decode(jwk.get("x", ""), urlsafe=True)
        if len(raw) == 32:
            return raw
    raise ValueError("no usable Ed25519 public_key_b64 or jwk.x")


def _check_p256(entry: dict, signature: bytes, signing_bytes: bytes) -> None:
    """Distinguish invalid from unsupported. Receipt v0.1 never accepts P-256."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    raw = _b64decode(entry.get("public_key_b64", ""))
    verifier = serialization.load_der_public_key(raw)
    if not isinstance(verifier, ec.EllipticCurvePublicKey) or not isinstance(
        verifier.curve, ec.SECP256R1
    ):
        raise TypeError("expected a P-256 public key")
    decode_dss_signature(signature)
    verifier.verify(signature, signing_bytes, ec.ECDSA(hashes.SHA256()))


def verify_receipt(
    receipt: dict,
    trust_keys: dict,
    expected_issuer: str | None = None,
    *,
    expected_claims: dict[str, str] | None = None,
) -> VerificationResult:
    """Check a portable signature and any expected fields in its signed claims.

    Issuer labels are separate, unsigned configuration checks.
    """
    if not isinstance(receipt, dict) or not isinstance(trust_keys, dict):
        return VerificationResult(
            False, "cannot determine: expected JSON objects", undetermined=True
        )
    try:
        signing_input = receipt["signing_input"]
        signature_b64 = receipt["signature"]
        envelope_kid = receipt["kid"]
    except KeyError as exc:
        return VerificationResult(
            False, f"receipt is missing field: {exc}", undetermined=True
        )
    receipt_id = receipt.get("receipt_id")
    issuer = receipt.get("issuer")
    if not all(
        isinstance(v, str) and v for v in (envelope_kid, signing_input, signature_b64)
    ):
        return VerificationResult(
            False, "cannot determine: malformed receipt", undetermined=True
        )
    if signature_b64.startswith("Ed25519-sha256-envelope:"):
        return VerificationResult(
            False, "unsupported signature scheme", undetermined=True
        )

    # Read the key ID from the signed bytes. No claims are trusted until
    # the signature verifies over the exact original UTF-8 representation.
    try:
        signing_bytes = signing_input.encode("utf-8")
        claims = json.loads(signing_input)
        signature = _b64decode(signature_b64)
    except (ValueError, RecursionError):
        return VerificationResult(
            False, "malformed signing_input or signature", undetermined=True
        )
    if not isinstance(claims, dict):
        return VerificationResult(
            False, "signed claims must be an object", undetermined=True
        )
    # Legacy demo receipts omitted both algorithm and key ID.
    kid = claims.get("kid")
    if "kid" not in claims and "alg" not in claims:
        kid = envelope_kid
    if not isinstance(kid, str) or not kid:
        return VerificationResult(False, "missing signed key ID", undetermined=True)

    try:
        key_entry = _find_key(trust_keys, kid)
    except TypeError as exc:
        return VerificationResult(False, f"cannot determine: {exc}", undetermined=True)
    except LookupError:
        return VerificationResult(
            ok=False,
            reason=f"unknown kid {kid!r}: not in trust keys document",
            undetermined=True,
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )
    if key_entry.get("status") == "disabled":
        return VerificationResult(
            ok=False,
            reason=f"key {kid!r} is disabled, refusing to verify",
            undetermined=True,
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )

    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )

        if key_entry.get("alg") == "ECDSA-P256-SHA256":
            _check_p256(key_entry, signature, signing_bytes)
            return VerificationResult(
                False, "unsupported P-256 receipt", undetermined=True
            )
        if len(signature) != 64:
            return VerificationResult(
                False, "malformed Ed25519 signature length", undetermined=True
            )
        public_key = Ed25519PublicKey.from_public_bytes(_public_bytes(key_entry))
        public_key.verify(signature, signing_bytes)
    except ImportError:
        return VerificationResult(
            ok=False,
            reason="cannot determine: the 'cryptography' package is not installed",
            undetermined=True,
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )
    except InvalidSignature:
        return VerificationResult(
            ok=False,
            reason="signature invalid: bytes do not match the signing_input",
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        return VerificationResult(
            ok=False,
            reason=f"cannot load public key or signature for {kid!r}: {exc}",
            undetermined=True,
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )

    signed_id = claims.get("receipt_id")
    if not isinstance(signed_id, str) or not signed_id:
        return VerificationResult(
            False, "signed receipt is missing receipt_id", undetermined=True
        )
    if "receipt_id" in receipt and receipt_id != signed_id:
        return VerificationResult(ok=False, reason="receipt_id mismatch")
    if envelope_kid != kid:
        return VerificationResult(ok=False, reason="signed key id mismatch")
    for field, supported in (
        ("alg", "Ed25519"),
        ("canonicalization", "awi-canonical-json/1"),
    ):
        if claims.get(field, supported) != supported:
            return VerificationResult(
                False, f"unsupported signed {field}", undetermined=True
            )
        if receipt.get(field, supported) != supported:
            return VerificationResult(ok=False, reason=f"envelope {field} mismatch")

    payload_hash = claims.get("payload_hash")
    if payload_hash is not None and (
        not isinstance(payload_hash, str) or not re.fullmatch("[0-9a-f]{64}", payload_hash)
    ):
        return VerificationResult(False, "malformed payload_hash", undetermined=True)
    # In receipt v0.1 the signature covers the advisory hash. Re-serializing
    # signed numbers can change their spelling and reject genuine receipts.
    # Retain the legacy check for claims without a signed algorithm or key ID.
    if payload_hash is not None and ("alg" not in claims or "kid" not in claims):
        rest = {k: v for k, v in claims.items() if k != "payload_hash"}
        ascii_form = json.dumps(rest, sort_keys=True, separators=(",", ":"))
        text_form = json.dumps(
            rest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digests = {
            hashlib.sha256(ascii_form.encode("utf-8")).hexdigest(),
            hashlib.sha256(text_form.encode("utf-8")).hexdigest(),
        }
        if payload_hash not in digests:
            return VerificationResult(
                ok=False,
                reason="payload_hash mismatch: signing_input does not match its hash",
                receipt_id=receipt_id,
                kid=kid,
                issuer=issuer,
            )

    if expected_issuer is not None and (
        issuer != expected_issuer or trust_keys.get("issuer") != expected_issuer
    ):
        return VerificationResult(
            ok=False,
            reason=(
                f"issuer mismatch: receipt {issuer!r}, key set "
                f"{trust_keys.get('issuer')!r}, expected {expected_issuer!r}"
            ),
            receipt_id=receipt_id,
            kid=kid,
            issuer=issuer,
        )

    for field, expected in (expected_claims or {}).items():
        if claims.get(field) != expected:
            return VerificationResult(False, f"signed {field} mismatch")

    return VerificationResult(
        ok=True,
        reason="signature valid",
        receipt_id=signed_id,
        kid=kid,
        issuer=issuer,
        tool=claims.get("tool"),
        outcome=claims.get("outcome"),
    )
