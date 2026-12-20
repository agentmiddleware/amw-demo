"""Offline tests for the client: request shapes, headers, receipt-id lookup."""

import http.client
import io
import json
import secrets
import urllib.error

import pytest

from amw_demo import client as client_module
from amw_demo.client import AmwClient, AmwError, extract_receipt_id


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture()
def captured(monkeypatch):
    calls = []

    def fake_urlopen(request, *args, **kwargs):
        calls.append(request)
        handler = getattr(fake_urlopen, "handler", None)
        if handler is not None:
            return handler(request)
        return FakeResponse({})

    monkeypatch.setattr(client_module.urllib.request, "urlopen", fake_urlopen)
    return calls


def _request_json(call):
    return json.loads(call.data.decode("utf-8")) if call.data else None


def test_health_needs_no_key(monkeypatch):
    seen = {}

    def fake_urlopen(request, *args, **kwargs):
        seen["headers"] = dict(request.header_items())
        return FakeResponse({"status": "healthy"})

    monkeypatch.setattr(client_module.urllib.request, "urlopen", fake_urlopen)
    client = AmwClient(base_url="https://x.example", api_key="")
    assert client.health() == {"status": "healthy"}
    assert "X-Api-Key" not in seen["headers"]


def test_create_permit_request_shape(captured):
    client = AmwClient(base_url="https://x.example", api_key="k123")

    def handler(request):
        assert request.full_url == "https://x.example/v1/permits"
        assert request.get_method() == "POST"
        assert request.get_header("Idempotency-key") == "idem-1"
        assert request.get_header("X-api-key") == "k123"
        body = _request_json(request)
        assert body["issuer_wallet_id"] == "w-issuer"
        assert body["subject_wallet_id"] == "w-subject"
        assert body["max_credits"] == "5"
        assert body["allowed_tools"] == ["partner.echo"]
        assert body["scopes"] == ["tool:partner.echo:invoke", "billing:charge"]
        return FakeResponse({"permit_id": "permit-1"})

    client_module.urllib.request.urlopen.handler = handler
    try:
        out = client.create_permit(
            issuer_wallet_id="w-issuer",
            subject_wallet_id="w-subject",
            max_credits="5",
            expires_at="2026-01-01T00:15:00+00:00",
            allowed_tools=["partner.echo"],
            scopes=["tool:partner.echo:invoke", "billing:charge"],
            idempotency_key="idem-1",
        )
    finally:
        del client_module.urllib.request.urlopen.handler
    assert out == {"permit_id": "permit-1"}
    assert len(captured) == 1


def test_hosted_origin_and_issuer_are_configured_separately(monkeypatch):
    monkeypatch.delenv("AMW_BASE_URL", raising=False)
    monkeypatch.delenv("AMW_EXPECTED_ISSUER", raising=False)
    client = AmwClient()
    assert client.base_url == "https://api.agentmiddleware.dev"
    assert client.expected_issuer == "https://api.thisisatest.tech"
    monkeypatch.setenv("AMW_BASE_URL", "https://x.example/")
    assert AmwClient().expected_issuer == "https://x.example"
    monkeypatch.setenv("AMW_EXPECTED_ISSUER", client.expected_issuer)
    assert AmwClient().base_url == "https://x.example"
    assert AmwClient().expected_issuer == client.expected_issuer


@pytest.mark.parametrize("metadata_only", [False, True])
def test_invoke_request_shape(captured, local_echo, metadata_only):
    api_key = secrets.token_urlsafe()
    client = AmwClient(base_url="https://x.example", api_key=api_key)
    request = local_echo["mcp"]["request"]
    response = local_echo["mcp"]["response"]
    receipt = response["result"]["receipt"]
    if metadata_only:
        # Also exercise the standard MCP metadata without the duplicate field.
        del response["result"]["receipt"]
    client_module.urllib.request.urlopen.handler = lambda _: FakeResponse(response)

    out = client.invoke(
        "partner.echo",
        request["params"]["arguments"],
        local_echo["permit"]["request"]["subject_wallet_id"],
        local_echo["permit"]["response"]["permit_id"],
        request["id"],
    )

    (call,) = captured
    assert call.full_url == "https://x.example/mcp"
    assert call.get_method() == "POST"
    assert call.get_header("Idempotency-key") == request["id"] == response["id"]
    assert call.get_header("X-api-key") == api_key
    assert call.get_header("Content-type") == "application/json"
    assert call.get_header("Accept") == "application/json, text/event-stream"
    assert _request_json(call) == request
    assert out["receipt"] == receipt
    assert extract_receipt_id(out) == local_echo["portable"]["receipt_id"]


@pytest.mark.parametrize(
    "response,reason",
    [
        ({"id": "wrong-id", "result": {}}, "mismatched"),
        ({"id": "key-1", "result": None}, "no tool result"),
        ({"id": "key-1", "error": None}, "Malformed"),
        (
            {
                "id": "key-1",
                "error": {"code": -32603, "message": "idempotency_key_reused"},
            },
            "idempotency_key_reused",
        ),
    ],
)
def test_invalid_rpc_response_never_reissues_or_switches_transport(
    captured, response, reason
):
    client = AmwClient(base_url="https://x.example", api_key="k123")
    client_module.urllib.request.urlopen.handler = lambda _: FakeResponse(
        {"jsonrpc": "2.0", **response}
    )
    with pytest.raises(AmwError, match=reason):
        client.invoke("partner.echo", {"message": "hi"}, "w-1", "permit-1", "key-1")
    assert [call.full_url for call in captured] == ["https://x.example/mcp"]


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), http.client.RemoteDisconnected(), http.client.IncompleteRead(b"")],
)
def test_interrupted_response_is_bounded_and_not_retried(monkeypatch, local_echo, failure):
    attempts = []

    class Interrupted(FakeResponse):
        def read(self):
            raise failure

    def open_once(request, *, timeout):
        attempts.append(request.full_url)
        assert 0 < timeout <= 60
        return Interrupted(None)

    monkeypatch.setattr(client_module.urllib.request, "urlopen", open_once)
    request = local_echo["mcp"]["request"]
    client = AmwClient(base_url="https://x.example", api_key="")
    with pytest.raises(AmwError, match="interrupted or timed out"):
        client.invoke(
            "partner.echo",
            request["params"]["arguments"],
            local_echo["permit"]["request"]["subject_wallet_id"],
            local_echo["permit"]["response"]["permit_id"],
            request["id"],
        )
    assert attempts == ["https://x.example/mcp"]


def test_explicit_legacy_request_shape(captured, local_echo):
    client = AmwClient(base_url="https://x.example", api_key="")
    request = local_echo["legacy"]["request"]
    request["mcp_context"]["idempotency_key"] = secrets.token_hex(16)
    response = local_echo["legacy"]["response"]
    client_module.urllib.request.urlopen.handler = lambda _: FakeResponse(response)
    out = client.invoke(
        "partner.echo",
        request["arguments"],
        **request["mcp_context"],
        service_id="partner.echo",
    )
    (call,) = captured
    assert call.full_url == "https://x.example/mcp/tools/partner.echo/invoke"
    assert call.get_method() == "POST"
    assert _request_json(call) == request
    assert extract_receipt_id(out) == response["receipt"]["receipt_id"]


def test_401_message_points_to_key_docs(monkeypatch):
    def fake_urlopen(request, *args, **kwargs):
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"detail": "missing credentials"}'),
        )

    monkeypatch.setattr(client_module.urllib.request, "urlopen", fake_urlopen)
    client = AmwClient(base_url="https://x.example", api_key="bad")
    with pytest.raises(AmwError) as excinfo:
        client.health()
    assert excinfo.value.status == 401
    assert "POST /v1/demo/keys" in str(excinfo.value)
    assert "https://www.agentmiddleware.dev/demo-key/" in str(excinfo.value)
    assert "bad" not in str(excinfo.value)


def test_error_shows_server_detail(monkeypatch):
    def fake_urlopen(request, *args, **kwargs):
        raise urllib.error.HTTPError(
            request.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"detail": "insufficient_scope"}'),
        )

    monkeypatch.setattr(client_module.urllib.request, "urlopen", fake_urlopen)
    client = AmwClient(base_url="https://x.example", api_key="k")
    with pytest.raises(AmwError) as excinfo:
        client.health()
    assert excinfo.value.status == 403
    assert excinfo.value.detail == "insufficient_scope"


@pytest.mark.parametrize(
    "response,expected",
    [
        ({"receipt": {"receipt_id": "r1"}}, "r1"),
        ({"receipt": {"id": "r2"}}, "r2"),
        ({"structuredContent": {"receipt_id": "r3"}}, "r3"),
        ({"receipt_id": "r4"}, "r4"),
    ],
)
def test_extract_receipt_id_variants(response, expected):
    assert extract_receipt_id(response) == expected


def test_extract_receipt_id_missing():
    with pytest.raises(AmwError):
        extract_receipt_id({"content": []})


def test_legacy_ambient_key_cannot_start_another_operation(
    captured, monkeypatch, local_echo
):
    # Old examples ignore --resume and --help and call AmwClient() with
    # a new permit key before sending any invocation.
    monkeypatch.setenv("AMW_API_KEY", secrets.token_urlsafe())
    permit = local_echo["permit"]["request"]
    with pytest.raises(AmwError, match="amw-demo-echo --resume FILE"):
        AmwClient().create_permit(**permit, idempotency_key=secrets.token_urlsafe())
    assert not captured


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "",
        "  ",
        "\t",
        " padded",
        "padded ",
        "line\nbreak",
        "ascii\x7f",
        "control\x00",
        "nonascii\u00e9",
        "x" * 129,
        42,
    ],
)
def test_invalid_permit_key_never_reaches_transport(captured, local_echo, invalid):
    client = AmwClient(api_key=secrets.token_urlsafe())
    with pytest.raises(AmwError, match="idempotency_key"):
        client.create_permit(**local_echo["permit"]["request"], idempotency_key=invalid)
    assert not captured


def test_missing_permit_key_never_reaches_transport(captured, local_echo):
    client = AmwClient(api_key=secrets.token_urlsafe())
    with pytest.raises(AmwError, match="idempotency_key"):
        client.create_permit(**local_echo["permit"]["request"])
    assert not captured


def test_permit_retry_preserves_the_original_key(captured, local_echo):
    client = AmwClient(api_key=secrets.token_urlsafe())
    key = secrets.token_hex(64)

    def interrupt_first(request):
        if len(captured) == 1:
            raise TimeoutError
        return FakeResponse(local_echo["permit"]["response"])

    client_module.urllib.request.urlopen.handler = interrupt_first
    permit = local_echo["permit"]["request"]
    with pytest.raises(AmwError):
        client.create_permit(**permit, idempotency_key=key)
    assert (
        client.create_permit(**permit, idempotency_key=key)
        == local_echo["permit"]["response"]
    )
    assert [call.get_header("Idempotency-key") for call in captured] == [key, key]
    assert captured[0].data == captured[1].data
