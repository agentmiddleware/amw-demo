"""Tiny AMW client built on the Python standard library.

Only speaks the public API described by the live OpenAPI document at
https://api.agentmiddleware.dev/openapi.json. Authentication uses an
API key. Creating a permit requires an explicit api_key argument.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlencode

DEFAULT_BASE_URL = "https://api.agentmiddleware.dev"
# Allow for the gateway's own connection and call timeouts.
SOCKET_TIMEOUT_SECONDS = 60
# The hosted issuer label can migrate separately from the HTTP origin.
# Never learn the expected value from a response we are about to check.
HOSTED_ISSUER = "https://api.thisisatest.tech"

_GETTING_KEY_HINT = (
    "Get a demo key at https://www.agentmiddleware.dev/demo-key/. "
    'The page uses POST /v1/demo/keys. See "Getting a key" in the README.'
)


class AmwError(Exception):
    """An AMW request failed. Carries the HTTP status and server detail."""

    def __init__(self, message: str, status: int | None = None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail


def _auth_headers(api_key: str | None) -> dict:
    if not api_key:
        return {}
    return {"X-API-Key": api_key}


def _read_json_response(response) -> dict:
    raw = response.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise AmwError("Expected a JSON object from AMW.")
    return payload


def _friendly_message(status: int, detail, url: str) -> str:
    if status == 401:
        return (
            f"AMW returned 401 for {url}: an API key is "
            f"required. Set AMW_API_KEY and retry. {_GETTING_KEY_HINT} "
            f"Server detail: {detail}"
        )
    return f"AMW request to {url} failed with status {status}: {detail}"


class AmwClient:
    """Minimal client for the AMW public API."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        expected_issuer: str | None = None,
    ):
        base = base_url or os.environ.get("AMW_BASE_URL", DEFAULT_BASE_URL)
        self.base_url = base.rstrip("/")
        self.expected_issuer = (
            expected_issuer
            or os.environ.get("AMW_EXPECTED_ISSUER")
            or (HOSTED_ISSUER if self.base_url == DEFAULT_BASE_URL else self.base_url)
        )
        # Legacy examples ignore every CLI flag and issue a fresh permit with
        # ambient credentials, even on --resume or --help. Require the caller
        # to opt in before it can start a new operation.
        self._explicit_key = bool(api_key and api_key.strip())
        if api_key is not None:
            self.api_key = api_key
        else:
            self.api_key = os.environ.get("AMW_API_KEY")

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        extra_headers: dict | None = None,
    ) -> dict:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        headers.update(_auth_headers(self.api_key))
        if extra_headers:
            headers.update(extra_headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                request, timeout=SOCKET_TIMEOUT_SECONDS
            ) as response:
                return _read_json_response(response)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except (ValueError, OSError, http.client.HTTPException):
                payload = None
            detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
            raise AmwError(
                _friendly_message(exc.code, detail, url),
                status=exc.code,
                detail=detail,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise AmwError(
                f"Connection interrupted or timed out during {method} {path}."
            ) from exc
        except ValueError as exc:
            raise AmwError(f"AMW returned unreadable JSON from {url}") from exc

    def health(self) -> dict:
        """Return the public liveness payload. No key needed."""
        return self._request("GET", "/health")

    def trust_keys(self) -> dict:
        """Return the public signing key set. No key needed."""
        return self._request("GET", "/.well-known/trust-keys.json")

    def create_permit(
        self,
        issuer_wallet_id: str,
        subject_wallet_id: str,
        max_credits: str,
        expires_at: str,
        allowed_tools: list | None = None,
        scopes: list | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Create a scoped permit. Reuse its required key for retries."""
        if not self._explicit_key:
            raise AmwError(
                "Permit creation requires AmwClient(api_key=...). "
                "For a saved operation use amw-demo-echo --resume FILE. "
                "No request was sent."
            )
        # urllib encodes string headers as Latin-1. Limit this demo to the
        # printable ASCII subset that round-trips through the UTF-8 gateway.
        if (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 128
            or not idempotency_key.isascii()
            or not idempotency_key.isprintable()
            or idempotency_key != idempotency_key.strip()
        ):
            raise AmwError(
                "Permit creation requires idempotency_key with 1 to 128 printable "
                "ASCII characters and no leading or trailing whitespace."
            )
        body = {
            "issuer_wallet_id": issuer_wallet_id,
            "subject_wallet_id": subject_wallet_id,
            "max_credits": max_credits,
            "expires_at": expires_at,
        }
        if allowed_tools is not None:
            body["allowed_tools"] = allowed_tools
        if scopes is not None:
            body["scopes"] = scopes
        return self._request(
            "POST",
            "/v1/permits",
            body=body,
            extra_headers={"Idempotency-Key": idempotency_key},
        )

    def invoke(
        self,
        tool: str,
        arguments: dict,
        wallet_id: str,
        permit_id: str,
        idempotency_key: str,
        service_id: str | None = None,
    ) -> dict:
        """Call the stateless MCP endpoint. An explicit service_id selects legacy REST.

        Choose the transport before sending anything. A failed response cannot
        tell us whether the gateway already dispatched the call.
        """
        if service_id is not None:
            return self._invoke_legacy(
                service_id, tool, arguments, wallet_id, permit_id, idempotency_key
            )

        # POST /mcp derives the wallet from the key. Supply the permit created
        # by the caller so the gateway cannot auto-mint a different permit.
        body = {
            "jsonrpc": "2.0",
            "id": idempotency_key,
            "method": "tools/call",
            "params": {
                "name": tool,
                "arguments": arguments,
                "_meta": {"io.agentmiddleware/permit_id": permit_id},
            },
        }
        response = self._request(
            "POST",
            "/mcp",
            body=body,
            extra_headers={
                "Accept": "application/json, text/event-stream",
                "Idempotency-Key": idempotency_key,
            },
        )
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != body["id"]
        ):
            raise AmwError("Invalid MCP response or mismatched JSON-RPC request id.")
        if "error" in response:
            error = response["error"]
            if (
                "result" in response
                or not isinstance(error, dict)
                or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise AmwError("Malformed MCP error response.")
            raise AmwError(
                f"MCP error {error.get('code')}: {error.get('message')}", detail=error
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise AmwError("MCP response contained no tool result.")
        if not isinstance(result.get("isError", False), bool):
            raise AmwError("Malformed MCP isError flag.")
        meta = result.get("_meta", {})
        if not isinstance(meta, dict):
            raise AmwError("Malformed MCP metadata.")
        if "io.agentmiddleware/receipt" in meta:
            receipt = meta["io.agentmiddleware/receipt"]
            if not isinstance(receipt, dict) or result.get("receipt", receipt) != receipt:
                raise AmwError("Invalid or conflicting MCP receipts.")
            result["receipt"] = receipt
        if (
            "outcome" in meta
            and isinstance(result.get("receipt"), dict)
            and meta["outcome"] != result["receipt"].get("outcome")
        ):
            raise AmwError("Conflicting MCP outcomes.")
        return result

    def _invoke_legacy(
        self,
        service_id: str,
        tool: str,
        arguments: dict,
        wallet_id: str,
        permit_id: str,
        idempotency_key: str,
    ) -> dict:
        body = {
            "name": tool,
            "arguments": arguments,
            "mcp_context": {
                "wallet_id": wallet_id,
                "permit_id": permit_id,
                "idempotency_key": idempotency_key,
            },
        }
        path = f"/mcp/tools/{service_id}/invoke"
        return self._request("POST", path, body=body)

    def permit_receipts(self, permit_id: str) -> dict:
        """Look for a completed call without sending another invocation."""
        query = urlencode({"permit_id": permit_id, "limit": 2})
        return self._request("GET", f"/v1/receipts?{query}")

    def portable_receipt(self, receipt_id: str) -> dict:
        """Fetch the portable receipt bundle. Requires an API key."""
        return self._request("GET", f"/v1/receipts/{receipt_id}/portable")


def extract_receipt_id(invoke_response: dict) -> str:
    """Find the receipt id in an invoke response.

    Looks in the places the API may put it and fails clearly if absent.
    """
    if not isinstance(invoke_response, dict):
        raise AmwError(f"Invoke response has no receipt id: {invoke_response!r}")
    receipt = invoke_response.get("receipt")
    candidates = []
    if isinstance(receipt, dict):
        candidates.extend([receipt.get("receipt_id"), receipt.get("id")])
    structured = invoke_response.get("structuredContent")
    if isinstance(structured, dict):
        candidates.extend([structured.get("receipt_id"), structured.get("id")])
        inner = structured.get("receipt")
        if isinstance(inner, dict):
            candidates.extend([inner.get("receipt_id"), inner.get("id")])
    candidates.extend(
        [invoke_response.get("receipt_id"), invoke_response.get("receiptId")]
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    raise AmwError(
        "Invoke response contained no receipt id "
        "(looked in receipt.receipt_id, receipt.id, "
        "structuredContent.receipt_id, and top level receipt_id)."
    )
