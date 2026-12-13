"""Full AMW loop: permit, echo call, retry with the same key, offline verification.

Needs AMW_API_KEY and AMW_WALLET_ID in the environment (see .env.example).
Optional: AMW_ISSUER_WALLET_ID (defaults to AMW_WALLET_ID), AMW_BASE_URL,
AMW_EXPECTED_ISSUER and AMW_TRANSPORT (defaults to mcp).

The gateway at AMW_BASE_URL must expose the partner.echo tool. The hosted
gateway does. A local gateway started with the agent-middleware quickstart
does not, so use its own walkthrough instead (see "Running against a local
gateway" in the README).

Makes at most 2 invoke calls per run.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sys
import uuid

TOOL = "partner.echo"
LOCAL_QUICKSTART_URL = (
    "https://github.com/agentmiddleware/agent-middleware/blob/main/QUICKSTART.md"
)


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value if value and value.strip() else None


def _invoke_outcome(response: dict) -> str | None:
    """Find the receipt outcome in an invoke response, if present."""
    receipt = response.get("receipt")
    if isinstance(receipt, dict) and receipt.get("outcome") is not None:
        return receipt.get("outcome")
    structured = response.get("structuredContent")
    if isinstance(structured, dict):
        inner = structured.get("receipt")
        if isinstance(inner, dict) and inner.get("outcome") is not None:
            return inner.get("outcome")
        if structured.get("outcome") is not None:
            return structured.get("outcome")
    if response.get("outcome") is not None:
        return response.get("outcome")
    return None


def _invoke_reason(response: dict) -> str | None:
    """Find a human readable reason in an invoke response, if present."""
    receipt = response.get("receipt")
    if isinstance(receipt, dict):
        for key in ("reason", "reason_code", "detail"):
            if receipt.get(key) is not None:
                return str(receipt.get(key))
    structured = response.get("structuredContent")
    if isinstance(structured, dict):
        inner = structured.get("receipt")
        if isinstance(inner, dict):
            for key in ("reason", "reason_code", "detail"):
                if inner.get(key) is not None:
                    return str(inner.get(key))
    if response.get("detail") is not None:
        return str(response.get("detail"))
    return None


def _expected_claims(wallet_id: str, permit_id: str, arguments: dict) -> dict[str, str]:
    # The gateway hashes the logical call, excluding transport and request IDs.
    # For this string-only echo request, compact sorted JSON matches RFC 8785.
    request = {
        "tool_name": TOOL,
        "arguments": arguments,
        "wallet_id": wallet_id,
        "permit_id": permit_id,
    }
    encoded = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {
        "wallet_id": wallet_id,
        "permit_id": permit_id,
        "tool": TOOL,
        "outcome": "success",
        "request_hash": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    }


def _check_tool_response(response: dict, label: str, expected: dict) -> int | None:
    """Only proceed if this result reports a successful, matching call."""
    if response.get("isError", False) is not False:
        outcome = _invoke_outcome(response) or "unknown"
        reason = _invoke_reason(response) or "no reason given"
        print(
            f"   {label} reported isError true "
            f"(outcome {outcome}, reason: {reason}).",
            file=sys.stderr,
        )
        return 1
    outcome = _invoke_outcome(response)
    if outcome != "success":
        reason = _invoke_reason(response) or "no reason given"
        print(
            f"   {label} ended with outcome {outcome!r} "
            f"(reason: {reason}). Expected outcome 'success'.",
            file=sys.stderr,
        )
        return 1
    receipt = response.get("receipt")
    if (
        not isinstance(response.get("content"), list)
        or response.get("outcome", "success") != "success"
        or not isinstance(receipt, dict)
        or not isinstance(receipt.get("receipt_id"), str)
        or not receipt["receipt_id"].strip()
        or any(receipt.get(k) != v for k, v in expected.items())
    ):
        print(
            f"   {label} returned an incomplete or mismatched receipt. "
            "Reconcile the call before starting another run.",
            file=sys.stderr,
        )
        return 1
    return None


def _api_error_exit(exc) -> int:
    """Print a short message for an AmwError (no traceback) and pick a code."""
    status = getattr(exc, "status", None)
    if status == 421:
        print(
            "The gateway rejected the API host (HTTP 421). Ask the operator "
            "to confirm AMW_BASE_URL and the hosted issuer. No transport "
            "switch was attempted. See the README before starting a new demo.",
            file=sys.stderr,
        )
        return 1
    if status in (401, 403):
        print(
            f"AMW rejected the request (HTTP {status}). The demo key is "
            "missing, expired, or not allowed for this call. See the "
            '"Getting a key" section of the README for how to request one.',
            file=sys.stderr,
        )
        return 2
    print(f"AMW request failed: {exc}", file=sys.stderr)
    return 1


def _tool_not_found_exit(base_url: str) -> int:
    """Explain a missing partner.echo on a local gateway."""
    print(
        f"The gateway at {base_url} does not expose {TOOL}. "
        f"This example needs the hosted gateway, or a gateway that exposes "
        f"{TOOL}. A local gateway started with the agent-middleware "
        f"quickstart exposes a different tool, so follow its walkthrough "
        f"instead: {LOCAL_QUICKSTART_URL}. "
        'See "Running against a local gateway" in the README.',
        file=sys.stderr,
    )
    return 1


def main() -> int:
    api_key = _env("AMW_API_KEY")
    wallet_id = _env("AMW_WALLET_ID")
    if not api_key or not wallet_id:
        print("This example needs a demo API key and a wallet id.")
        print("Get a key at https://www.agentmiddleware.dev/demo-key/.")
        print("The page uses POST /v1/demo/keys. See 'Getting a key' in the README,")
        print("then set:")
        print("  export AMW_API_KEY='<your key>'")
        print("  export AMW_WALLET_ID='<your wallet id>'")
        return 2
    issuer_wallet_id = _env("AMW_ISSUER_WALLET_ID") or wallet_id
    transport = _env("AMW_TRANSPORT") or "mcp"
    if transport not in {"mcp", "legacy-rest"}:
        print("AMW_TRANSPORT must be mcp or legacy-rest.", file=sys.stderr)
        return 2
    service_id = TOOL if transport == "legacy-rest" else None

    from amw_demo.client import AmwClient, AmwError, extract_receipt_id
    from amw_demo.verify import verify_receipt

    client = AmwClient()
    expires_at = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=15)
    ).isoformat()

    calling_tool = False
    try:
        print(f"1. Creating a temporary permit scoped to {TOOL} with a small budget ...")
        permit = client.create_permit(
            issuer_wallet_id=issuer_wallet_id,
            subject_wallet_id=wallet_id,
            max_credits="5",
            expires_at=expires_at,
            allowed_tools=[TOOL],
            scopes=[f"tool:{TOOL}:invoke", "billing:charge"],
            idempotency_key=str(uuid.uuid4()),
        )
        permit_id = permit.get("permit_id")
        if not isinstance(permit_id, str) or not permit_id.strip():
            print("Permit creation returned no valid permit_id.", file=sys.stderr)
            return 1
        print(f"   Permit {permit_id} issued, expires {expires_at}.")

        idempotency_key = str(uuid.uuid4())
        arguments = {"message": "hello from the AMW demo"}
        expected = _expected_claims(wallet_id, permit_id, arguments)
        print(
            f"2. Calling {TOOL} through the gateway "
            f"with idempotency key {idempotency_key} ..."
        )
        calling_tool = True
        first = client.invoke(
            TOOL, arguments, wallet_id, permit_id, idempotency_key,
            service_id=service_id,
        )
        failed = _check_tool_response(first, "First call", expected)
        if failed is not None:
            return failed
        first_id = extract_receipt_id(first)
        print(f"   Echoed result: {first.get('structuredContent', first.get('content'))}")
        print(f"   Receipt id: {first_id}")

        print("3. Retrying with the SAME key and SAME arguments ...")
        second = client.invoke(
            TOOL, arguments, wallet_id, permit_id, idempotency_key,
            service_id=service_id,
        )
        failed = _check_tool_response(second, "Retry call", expected)
        if failed is not None:
            return failed
        calling_tool = False
        second_id = extract_receipt_id(second)
        print(f"   Receipt id: {second_id}")
        if second_id != first_id:
            print(
                "   MISMATCH: the retry returned a different receipt id. "
                "Expected the original receipt back.",
                file=sys.stderr,
            )
            return 1
        print(
            "   a retry with the same key returns the original receipt "
            "instead of dispatching again."
        )

        print("4. Fetching the portable receipt and verifying it offline ...")
        portable = client.portable_receipt(first_id)
        keys = client.trust_keys()
        result = verify_receipt(
            portable,
            keys,
            expected_issuer=client.expected_issuer,
            expected_claims={**expected, "receipt_id": first_id},
        )
        if not result.ok:
            print(f"   Receipt verification failed: {result.reason}", file=sys.stderr)
            return 1
        print(f"   Verified receipt {result.receipt_id} offline (kid {result.kid}).")
        return 0
    except AmwError as exc:
        if calling_tool:
            if exc.status == 404 and transport == "mcp":
                print(
                    "The gateway did not expose POST /mcp (HTTP 404). "
                    "Check the endpoint with the operator. See the README "
                    "for the legacy transport option before starting a new demo.",
                    file=sys.stderr,
                )
                return 1
            if exc.status == 404 or (
                isinstance(exc.detail, dict) and exc.detail.get("code") == -32001
            ):
                return _tool_not_found_exit(client.base_url)
            if exc.status is None:
                print(
                    "The call may have completed. Reconcile it before starting "
                    "another run.",
                    file=sys.stderr,
                )
        return _api_error_exit(exc)


if __name__ == "__main__":
    raise SystemExit(main())
