"""Offline tests for the CLI and the example retry logic."""

import json
import os
import secrets
import subprocess
import sys
import threading

import pytest

from amw_demo.cli import main as cli_main
from amw_demo.client import AmwClient, extract_receipt_id

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
RECEIPT = os.path.join(FIXTURES, "proof_receipt.json")
KEYS = os.path.join(FIXTURES, "proof_trust_keys.json")


def test_cli_verify_ok():
    assert cli_main(["verify", RECEIPT, "--keys", KEYS]) == 0


def test_cli_verify_with_issuer_ok():
    assert (
        cli_main(
            [
                "verify",
                RECEIPT,
                "--keys",
                KEYS,
                "--issuer",
                "https://api.thisisatest.tech",
            ]
        )
        == 0
    )


def test_cli_verify_bad_signature_is_1(tmp_path):
    bad = os.path.join(str(tmp_path), "receipt.json")
    with open(RECEIPT, encoding="utf-8") as handle:
        data = json.load(handle)
    data["signature"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="
    with open(bad, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    assert cli_main(["verify", bad, "--keys", KEYS]) == 1


def test_cli_verify_unknown_kid_is_2(tmp_path, local_echo):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(local_echo["trust_keys"]), encoding="utf-8")
    assert cli_main(["verify", RECEIPT, "--keys", str(keys)]) == 2


def test_cli_verify_envelope_kid_mismatch_is_1(tmp_path, local_echo):
    bad = os.path.join(str(tmp_path), "receipt.json")
    with open(RECEIPT, encoding="utf-8") as handle:
        data = json.load(handle)
    data["kid"] = local_echo["portable"]["kid"]
    with open(bad, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    assert cli_main(["verify", bad, "--keys", KEYS]) == 1


def test_cli_verify_missing_file_is_2():
    assert cli_main(["verify", "nope.json", "--keys", KEYS]) == 2


@pytest.mark.parametrize("second_call", ["mcp", "new_key"])
def test_receipt_replay_depends_on_key(local_echo, second_call):
    permit = local_echo["permit"]
    first = local_echo["mcp"]
    second = local_echo[second_call]
    calls = {item["request"]["id"]: item for item in (first, second)}
    routes = {"/v1/permits": (200, permit["response"])}
    with ScriptServer(routes, mcp_calls=calls) as server:
        client = AmwClient(base_url=server.base_url, api_key=secrets.token_urlsafe())
        issued = client.create_permit(**permit["request"])
        assert issued == permit["response"]
        receipts = []
        for item in (first, second):
            request = item["request"]
            result = client.invoke(
                "partner.echo",
                request["params"]["arguments"],
                permit["request"]["subject_wallet_id"],
                issued["permit_id"],
                request["id"],
            )
            receipts.append(extract_receipt_id(result))
        assert server.calls == [
            ("/v1/permits", permit["request"]),
            ("/mcp", first["request"]),
            ("/mcp", second["request"]),
        ]
        if second_call == "mcp":
            assert receipts[0] == receipts[1] == local_echo["portable"]["receipt_id"]
        else:
            assert receipts[0] != receipts[1]


def test_permit_echo_retry_missing_key_exits_2():
    repo_root = os.path.join(os.path.dirname(__file__), "..")
    script = os.path.join(repo_root, "examples", "permit_echo_retry.py")
    env = {k: v for k, v in os.environ.items() if k not in ("AMW_API_KEY",)}
    env.pop("AMW_WALLET_ID", None)
    proc = subprocess.run(
        [sys.executable, script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 2
    assert "AMW_API_KEY" in proc.stdout
    assert "POST /v1/demo/keys" in proc.stdout


def test_verify_example_offline():
    repo_root = os.path.join(os.path.dirname(__file__), "..")
    script = os.path.join(repo_root, "examples", "verify_published_receipt.py")
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, script, "--offline"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Verified" in proc.stdout
    assert "reveal later edits but cannot prevent them" in proc.stdout


class ScriptServer:
    """Localhost stand-in for AMW used to run the example offline."""

    def __init__(self, routes, mcp_calls=None):
        self.routes = routes
        self.mcp_calls = mcp_calls
        self.calls = []
        self._server = None

    def __enter__(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, payload, status=200):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_body(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw or b"{}")

            def do_POST(self):
                body = self._read_body()
                outer.calls.append((self.path, body))
                if self.path == "/mcp" and outer.mcp_calls is not None:
                    record = outer.mcp_calls.get(self.headers.get("Idempotency-Key"))
                    if record is None or body != record["request"]:
                        self.send_error(400)
                    else:
                        self._send(record["response"])
                    return
                for prefix, (status, payload) in outer.routes.items():
                    if self.path.startswith(prefix):
                        if self.path == "/mcp" and status == 200:
                            payload = {"jsonrpc": "2.0", "id": body["id"], **payload}
                        self._send(payload, status=status)
                        return
                self._send({"detail": "not found"}, status=404)

            def do_GET(self):
                outer.calls.append((self.path, None))
                for prefix, (status, payload) in outer.routes.items():
                    if self.path.startswith(prefix):
                        self._send(payload, status=status)
                        return
                self._send({"detail": "not found"}, status=404)

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


def _run_permit_script(env_extra):
    repo_root = os.path.join(os.path.dirname(__file__), "..")
    script = os.path.join(repo_root, "examples", "permit_echo_retry.py")
    env = dict(os.environ)
    env.pop("AMW_ISSUER_WALLET_ID", None)
    env.pop("AMW_EXPECTED_ISSUER", None)
    env.pop("AMW_TRANSPORT", None)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_permit_echo_retry_401_exits_2_without_key_leak():
    sentinel = "sentinel-key-for-401-test"
    routes = {"/": (401, {"detail": "missing credentials"})}
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": sentinel,
                "AMW_WALLET_ID": "w-demo",
                "AMW_BASE_URL": server.base_url,
            }
        )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 2
    assert "Traceback" not in combined
    assert sentinel not in combined
    assert "Getting a key" in combined


def test_mcp_demo_replays_and_verifies_with_separate_issuer(local_echo):
    receipt = local_echo["portable"]
    receipt_id = receipt["receipt_id"]
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        # The subprocess creates a fresh JSON-RPC ID. Echo it with the recorded result.
        "/mcp": (200, {"result": local_echo["mcp"]["response"]["result"]}),
        f"/v1/receipts/{receipt_id}/portable": (200, receipt),
        "/.well-known/trust-keys.json": (200, local_echo["trust_keys"]),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": secrets.token_urlsafe(),
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
                "AMW_EXPECTED_ISSUER": receipt["issuer"],
            }
        )
        assert proc.returncode == 0, proc.stderr
        assert f"Verified receipt {receipt_id} offline" in proc.stdout
        assert (
            "a retry with the same key returns the original receipt instead of "
            "dispatching again."
        ) in proc.stdout
        assert [path for path, _ in server.calls] == [
            "/v1/permits",
            "/mcp",
            "/mcp",
            f"/v1/receipts/{receipt_id}/portable",
            "/.well-known/trust-keys.json",
        ]
        assert server.calls[1] == server.calls[2]
        assert server.calls[1][1]["params"] == local_echo["mcp"]["request"]["params"]


@pytest.mark.parametrize(
    "fault",
    [
        "conflicting_receipts",
        "uncertain_metadata",
        "malformed_flag",
        "missing_outcome",
        "permit_id",
        "wallet_id",
        "request_hash",
    ],
)
def test_ambiguous_first_result_stops_before_replay(local_echo, fault):
    result = local_echo["mcp"]["response"]["result"]
    meta = result["_meta"]
    if fault == "conflicting_receipts":
        meta["io.agentmiddleware/receipt"] = local_echo["new_key"]["response"]["result"][
            "receipt"
        ]
    elif fault == "uncertain_metadata":
        meta["outcome"] = "delivery_uncertain"
    elif fault == "malformed_flag":
        result["isError"] = "true"
    else:
        # Keep the two receipt locations consistent to isolate call matching.
        if fault == "missing_outcome":
            del result["receipt"]["outcome"]
        else:
            result["receipt"][fault] = local_echo["legacy"]["response"]["receipt"][fault]
        meta["io.agentmiddleware/receipt"] = result["receipt"]
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        "/mcp": (200, {"result": result}),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": secrets.token_urlsafe(),
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
            }
        )
        assert [path for path, _ in server.calls] == ["/v1/permits", "/mcp"]
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr
    assert "Verified receipt" not in proc.stdout


@pytest.mark.parametrize("status", [404, 421])
def test_mcp_host_or_endpoint_error_never_switches_transport(status, local_echo):
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        "/mcp": (status, {}),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": secrets.token_urlsafe(),
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
            }
        )
        assert [c[0] for c in server.calls] == ["/v1/permits", "/mcp"]
    assert proc.returncode == 1
    assert f"HTTP {status}" in proc.stderr
    assert "operator" in proc.stderr


def test_permit_echo_retry_is_error_exits_1_before_retry(local_echo):
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        "/mcp": (
            200,
            {
                "result": {
                    "content": [{"type": "text", "text": "broken"}],
                    "isError": True,
                    "structuredContent": {"echo": {}},
                    "receipt": {
                        "outcome": "error",
                        "reason": "upstream tool failed",
                    },
                }
            },
        ),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": secrets.token_urlsafe(),
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
            }
        )
        invokes = [c for c in server.calls if c[0] == "/mcp"]
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1
    assert "Traceback" not in combined
    assert "upstream tool failed" in combined
    assert len(invokes) == 1


@pytest.mark.parametrize("transport", ["mcp", "legacy-rest"])
def test_permit_echo_retry_tool_not_found_points_to_local_walkthrough(
    transport, local_echo
):
    path = "/mcp" if transport == "mcp" else "/mcp/tools/partner.echo/invoke"
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        path: (
            (200, {"error": {"code": -32001, "message": "Tool not found"}})
            if transport == "mcp"
            else (404, {"error": "Tool not found"})
        ),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": secrets.token_urlsafe(),
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
                "AMW_TRANSPORT": transport,
            }
        )
        assert [c[0] for c in server.calls] == ["/v1/permits", path]
    assert proc.returncode == 1
    assert "Traceback" not in proc.stdout + proc.stderr
    assert f"{server.base_url} does not expose partner.echo" in proc.stderr
    assert "agent-middleware/blob/main/QUICKSTART.md" in proc.stderr
    assert "Running against a local gateway" in proc.stderr


def test_permit_echo_retry_other_404_keeps_generic_message():
    # A 404 before the tool call is not a missing tool.
    routes = {"/": (404, {"detail": "not found"})}
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": "test-key",
                "AMW_WALLET_ID": "w-demo",
                "AMW_BASE_URL": server.base_url,
            }
        )
    assert proc.returncode == 1
    assert "AMW request failed" in proc.stderr
    assert "does not expose" not in proc.stderr


def test_readme_states_full_loop_gateway_requirement():
    repo_root = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(repo_root, "README.md"), encoding="utf-8") as handle:
        readme = handle.read()
    assert "## Running against a local gateway" in readme
    section = readme.split("## Running against a local gateway", 1)[1]
    section = section.split("\n## ", 1)[0]
    assert "partner.echo" in section
    assert "agent-middleware/blob/main/QUICKSTART.md" in section
