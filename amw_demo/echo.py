"""Full AMW loop: permit, echo call, retry with the same key, offline verification.

Needs AMW_API_KEY and AMW_WALLET_ID in the environment (see .env.example).
Optional: AMW_ISSUER_WALLET_ID (defaults to AMW_WALLET_ID), AMW_BASE_URL,
AMW_EXPECTED_ISSUER and AMW_TRANSPORT (defaults to mcp).

The selected gateway must expose partner.echo. Permit issuance and tool
registration are separate checks. For a gateway started with the local
quickstart see "Running against a local gateway" in the README.

Makes at most 2 invoke calls per run. Use --new FILE to record an operation
and --resume FILE to recover it after interruption.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
from importlib.metadata import version
from pathlib import Path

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
    encoded = json.dumps(
        request, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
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
            f"   {label} reported isError true (outcome {outcome}, reason: {reason}).",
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
    # Exception text can include gateway messages, URLs or reflected credentials.
    http = f" (HTTP {status})" if isinstance(status, int) else ""
    print(
        f"AMW request failed{http}. Check with the gateway operator.", file=sys.stderr
    )
    return 1


def _tool_not_found_exit(base_url: str, *, mcp: bool) -> int:
    """Report the gateway's classification without echoing server details."""
    if mcp:
        print("AMW demo tool_not_found (MCP -32001)", file=sys.stderr)
    if re.fullmatch(
        r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?",
        base_url,
        flags=re.ASCII | re.IGNORECASE,
    ):
        print(
            f"The gateway at {base_url} does not expose {TOOL}. "
            f"The local quickstart exposes a different tool. "
            f"Follow its walkthrough at {LOCAL_QUICKSTART_URL}. "
            'See "Running against a local gateway" in the README.',
            file=sys.stderr,
        )
    else:
        print(
            f"The gateway could not find {TOOL}. Ask the operator to confirm "
            "that the tool is registered on the serving gateway. "
            "A permit alone does not establish tool availability.",
            file=sys.stderr,
        )
    return 1


def _recover(client, permit_id, expected, saved_id, db):
    from amw_demo.operation import OperationError, save_receipt, valid_id

    print(f"Checking permit {permit_id} without sending another call.")
    page = client.permit_receipts(permit_id)
    rows = page.get("receipts")
    if (
        not isinstance(rows, list)
        or len(rows) != 1
        or type(page.get("total")) is not int
        or page["total"] != 1
        or page.get("has_more") is not False
        or not isinstance(rows[0], dict)
    ):
        raise OperationError(
            "Missing or ambiguous receipt. Reconcile with the operator."
        )
    receipt = rows[0]
    receipt_id = receipt.get("receipt_id")
    if receipt.get("outcome") == "delivery_uncertain":
        raise OperationError("delivery_uncertain. Reconcile with the upstream tool.")
    if (
        not valid_id(receipt_id)
        or (saved_id is not None and receipt_id != saved_id)
        or any(receipt.get(k) != v for k, v in expected.items())
    ):
        raise OperationError(
            "No matching success receipt. Reconcile with the operator."
        )
    status = _verify(client, receipt_id, expected)
    if status == 0 and saved_id is None:
        save_receipt(db, receipt_id)
    return status


def _verify(client, receipt_id, expected):
    from amw_demo.verify import verify_receipt

    print("4. Fetching the portable receipt and verifying it offline ...")
    portable = client.portable_receipt(receipt_id)
    keys = client.trust_keys()
    result = verify_receipt(
        portable,
        keys,
        expected_issuer=client.expected_issuer,
        expected_claims={**expected, "receipt_id": receipt_id},
    )
    if not result.ok:
        print(f"   Receipt verification failed: {result.reason}", file=sys.stderr)
        return 1
    print(f"   Verified receipt {result.receipt_id} offline (kid {result.kid}).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="amw-demo-echo",
        description="Run or recover one AMW echo demo.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {version('amw-demo-echo')}",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--once", action="store_true", help="start without a recovery file"
    )
    mode.add_argument("--new", type=Path, metavar="FILE", help="start a new operation")
    mode.add_argument(
        "--resume", type=Path, metavar="FILE", help="recover an operation"
    )
    args = parser.parse_args(argv)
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
    from amw_demo.client import AmwClient
    from amw_demo.operation import OperationError, operation

    client = AmwClient(api_key=api_key)
    arguments = {"message": "hello from the AMW demo"}
    permit = {
        "issuer_wallet_id": issuer_wallet_id,
        "subject_wallet_id": wallet_id,
        "max_credits": "5",
        "allowed_tools": [TOOL],
        "scopes": [f"tool:{TOOL}:invoke", "billing:charge"],
    }
    scope = {
        "version": 1,
        "url": client.base_url,
        "issuer": client.expected_issuer,
        "transport": transport,
        "permit": permit,
        "arguments": arguments,
    }
    path = args.new or args.resume
    try:
        with operation(path, resume=args.resume is not None, scope=scope) as (db, plan):
            status = _run(client, transport, permit, arguments, db, plan)
    except FileExistsError:
        print(
            "Operation file already exists. Use amw-demo-echo --resume FILE.",
            file=sys.stderr,
        )
        return 2
    except (sqlite3.Error, OSError, OperationError) as exc:
        print(f"Cannot continue this operation: {exc}", file=sys.stderr)
        status = 1
    if status and path is not None and path.exists():
        print(
            "Keep this file. Use amw-demo-echo --resume FILE, never a fresh key.",
            file=sys.stderr,
        )
    return status


def _run(client, transport, permit_request, arguments, db, plan):
    from amw_demo.client import AmwError, extract_receipt_id
    from amw_demo.operation import (
        OperationError,
        claim_call,
        permit_scopes_allow,
        permit_window_needs_refresh,
        refresh_permit_request,
        save_receipt,
    )

    wallet_id = permit_request["subject_wallet_id"]
    service_id = TOOL if transport == "legacy-rest" else None
    idempotency_key = plan["request_key"]
    permit_id = plan["permit_id"]
    permit_key = plan["permit_key"]
    calling_tool = False
    try:
        if plan["sent"]:
            expected = _expected_claims(wallet_id, permit_id, arguments)
            return _recover(client, permit_id, expected, plan["receipt_id"], db)

        expires_at = plan["expires_at"]
        try:
            expiry = datetime.datetime.fromisoformat(expires_at)
        except (TypeError, ValueError) as exc:
            raise OperationError("Invalid permit expiry.") from exc
        # Resume reuses a still-valid saved permit. Remint only when the saved
        # window is expired (with skew), over the hosted demo TTL cap, or
        # missing. Keep the tool request key so a resume never double-dispatches.
        if permit_window_needs_refresh(expiry):
            permit_key, expires_at = refresh_permit_request(
                db,
                idempotency_key,
                expected_permit_id=permit_id,
                expected_permit_key=permit_key,
            )
            permit_id = None
        if permit_id is None:
            print(
                f"1. Creating a temporary permit scoped to {TOOL} with a small budget ..."
            )
            reminted = False
            while True:
                permit = client.create_permit(
                    **permit_request,
                    expires_at=expires_at,
                    idempotency_key=permit_key,
                )
                permit_id = permit.get("permit_id")
                granted_expiry = permit.get("expires_at")
                if isinstance(granted_expiry, str) and granted_expiry.strip():
                    expires_at = granted_expiry
                granted_scopes = permit.get("scopes")
                if not isinstance(granted_scopes, list):
                    granted_scopes = None
                try:
                    grant_expiry = datetime.datetime.fromisoformat(expires_at)
                except (TypeError, ValueError) as exc:
                    raise OperationError("Invalid permit expiry.") from exc
                # Enforce the returned window before claim/dispatch. Remint once
                # within the cap when the gateway hands back an unusable expiry.
                if permit_window_needs_refresh(grant_expiry):
                    if reminted:
                        raise OperationError(
                            "Gateway returned a permit outside the demo TTL window."
                        )
                    reminted = True
                    permit_key, expires_at = refresh_permit_request(
                        db,
                        idempotency_key,
                        expected_permit_id=None,
                        expected_permit_key=permit_key,
                    )
                    permit_id = None
                    continue
                scopes_for_check = (
                    granted_scopes
                    if granted_scopes is not None
                    else permit_request["scopes"]
                )
                if not permit_scopes_allow(scopes_for_check, TOOL):
                    raise OperationError(
                        f"Permit scopes do not allow {TOOL}; refusing to dispatch."
                    )
                claim_call(
                    db,
                    permit_id,
                    expected_permit_id=None,
                    expires_at=expires_at,
                    scopes=scopes_for_check,
                )
                break
        else:
            raw_scopes = plan["permit_scopes"]
            if isinstance(raw_scopes, str) and raw_scopes.strip():
                try:
                    saved_scopes = json.loads(raw_scopes)
                except json.JSONDecodeError as exc:
                    raise OperationError("Invalid stored permit scopes.") from exc
            else:
                saved_scopes = None
            scopes_for_check = (
                saved_scopes if isinstance(saved_scopes, list) else permit_request["scopes"]
            )
            if not permit_scopes_allow(scopes_for_check, TOOL):
                raise OperationError(
                    f"Permit scopes do not allow {TOOL}; refusing to dispatch."
                )
            claim_call(db, permit_id, expected_permit_id=permit_id)
        print(f"   Permit {permit_id} issued, expires {expires_at}.")

        expected = _expected_claims(wallet_id, permit_id, arguments)
        print(
            f"2. Calling {TOOL} through the gateway "
            f"with idempotency key {idempotency_key} ..."
        )
        calling_tool = True
        first = client.invoke(
            TOOL,
            arguments,
            wallet_id,
            permit_id,
            idempotency_key,
            service_id=service_id,
        )
        failed = _check_tool_response(first, "First call", expected)
        if failed is not None:
            return failed
        first_id = extract_receipt_id(first)
        save_receipt(db, first_id)
        print(
            f"   Echoed result: {first.get('structuredContent', first.get('content'))}"
        )
        print(f"   Receipt id: {first_id}")

        print("3. Retrying with the SAME key and SAME arguments ...")
        second = client.invoke(
            TOOL,
            arguments,
            wallet_id,
            permit_id,
            idempotency_key,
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

        return _verify(client, first_id, expected)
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
            if exc.status == 404:
                return _tool_not_found_exit(client.base_url, mcp=False)
            if (
                transport == "mcp"
                and exc.status is None
                and isinstance(exc.detail, dict)
                and exc.detail.get("code") == -32001
            ):
                return _tool_not_found_exit(client.base_url, mcp=True)
            if exc.status is None:
                print(
                    "The call may have completed. Reconcile it before starting "
                    "another run.",
                    file=sys.stderr,
                )
        return _api_error_exit(exc)


if __name__ == "__main__":
    raise SystemExit(main())
