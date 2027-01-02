"""Offline tests for the CLI and the example retry logic."""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading

import pytest

from amw_demo.cli import main as cli_main
from amw_demo.client import AmwClient, extract_receipt_id
from amw_demo.verify import verify_receipt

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
        issued = client.create_permit(
            **permit["request"], idempotency_key=secrets.token_urlsafe()
        )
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
        self.post_keys = []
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

            def _route(self, path):
                for prefix, entry in outer.routes.items():
                    if path.startswith(prefix):
                        if isinstance(entry, list):
                            if not entry:
                                return 500, {"detail": "no more responses"}
                            return entry.pop(0)
                        return entry
                return 404, {"detail": "not found"}

            def do_POST(self):
                body = self._read_body()
                outer.calls.append((self.path, body))
                outer.post_keys.append(self.headers.get('Idempotency-Key'))
                if self.path == "/mcp" and outer.mcp_calls is not None:
                    record = outer.mcp_calls.get(self.headers.get("Idempotency-Key"))
                    if record is None or body != record["request"]:
                        self.send_error(400)
                    else:
                        self._send(record["response"])
                    return
                status, payload = self._route(self.path)
                if status is None:
                    # Lose the response after reading the entire request.
                    self.close_connection = True
                    return
                if self.path == "/mcp" and status == 200:
                    payload = {"jsonrpc": "2.0", "id": body["id"], **payload}
                self._send(payload, status=status)

            def do_GET(self):
                outer.calls.append((self.path, None))
                status, payload = self._route(self.path)
                self._send(payload, status=status)

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


def _run_permit_script(env_extra, *options):
    repo_root = os.path.join(os.path.dirname(__file__), "..")
    script = os.path.join(repo_root, "examples", "permit_echo_retry.py")
    env = dict(os.environ)
    env.pop("AMW_ISSUER_WALLET_ID", None)
    env.pop("AMW_EXPECTED_ISSUER", None)
    env.pop("AMW_TRANSPORT", None)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, script, *options],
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


@pytest.mark.parametrize(
    ("invocation", "rewrite_envelope", "failure"),
    [
        pytest.param("mcp", False, None, id="matching-receipt"),
        pytest.param("new_key", True, "receipt_id mismatch", id="envelope-mismatch"),
        pytest.param(
            "new_key", False, "signed receipt_id mismatch", id="unrelated-receipt"
        ),
    ],
)
def test_mcp_demo_verifies_receipt_after_retry(
    local_echo, invocation, rewrite_envelope, failure
):
    receipt = local_echo["portable"].copy()
    keys = local_echo["trust_keys"]
    assert verify_receipt(receipt, keys, expected_issuer=receipt["issuer"]).ok
    result = local_echo[invocation]["response"]["result"]
    receipt_id = extract_receipt_id(result)
    assert (receipt_id != receipt["receipt_id"]) == (failure is not None)
    if rewrite_envelope:
        receipt["receipt_id"] = receipt_id
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        # The subprocess creates a fresh JSON-RPC ID. Echo it with the recorded result.
        "/mcp": (200, {"result": result}),
        f"/v1/receipts/{receipt_id}/portable": (200, receipt),
        "/.well-known/trust-keys.json": (200, keys),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": "offline-example-test",
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
                "AMW_EXPECTED_ISSUER": receipt["issuer"],
            }
        )
        if failure is None:
            assert proc.returncode == 0, proc.stderr
            assert f"Verified receipt {receipt_id} offline" in proc.stdout
        else:
            assert proc.returncode == 1, (proc.stdout, proc.stderr)
            assert proc.stderr.strip() == f"Receipt verification failed: {failure}"
            assert "Verified receipt" not in proc.stdout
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
        assert server.calls[1][1]["params"] == local_echo[invocation]["request"]["params"]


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
    assert ("AMW demo tool_not_found (MCP -32001)" in proc.stderr.splitlines()) == (
        transport == "mcp"
    )
    assert f"{server.base_url} does not expose partner.echo" in proc.stderr
    assert "agent-middleware/blob/main/QUICKSTART.md" in proc.stderr
    assert "Running against a local gateway" in proc.stderr


@pytest.mark.parametrize(
    "url",
    [
        "http://LOCALHOST:8000",
        "https://LocalHost",
        "http://127.0.0.1",
        "http://[::1]:8000",
    ],
)
def test_missing_tool_matches_loopback_hosts_case_insensitively(url, capsys):
    from amw_demo.echo import _tool_not_found_exit

    assert _tool_not_found_exit(url, mcp=True) == 1
    err = capsys.readouterr().err
    assert f"{url} does not expose partner.echo" in err
    assert "agent-middleware/blob/main/QUICKSTART.md" in err


def test_missing_tool_does_not_treat_localhost_prefix_as_loopback(capsys):
    from amw_demo.echo import _tool_not_found_exit

    assert _tool_not_found_exit("http://LOCALHOST.example", mcp=True) == 1
    err = capsys.readouterr().err
    assert "registered" in err and "quickstart" not in err


@pytest.mark.parametrize("status", [500, 200])
def test_invoke_errors_never_print_reflected_credentials(status, local_echo):
    key = secrets.token_urlsafe()
    if status == 500:
        # An HTTP error body can resemble the missing-tool RPC code.
        failure = {"detail": {"code": -32001, "message": key}}
    else:
        failure = {"error": {"code": -32603, "message": key}}
    routes = {
        "/v1/permits": (200, local_echo["permit"]["response"]),
        "/mcp": (status, failure),
    }
    with ScriptServer(routes) as server:
        proc = _run_permit_script(
            {
                "AMW_API_KEY": key,
                "AMW_WALLET_ID": local_echo["permit"]["request"]["subject_wallet_id"],
                "AMW_BASE_URL": server.base_url,
            }
        )
        assert [path for path, _ in server.calls] == ["/v1/permits", "/mcp"]
    assert proc.returncode == 1
    assert key not in proc.stdout + proc.stderr
    assert "AMW request failed" in proc.stderr
    assert "tool_not_found" not in proc.stderr
    if status == 500:
        assert "HTTP 500" in proc.stderr
    else:
        assert "Reconcile" in proc.stderr


def test_hosted_missing_tool_keeps_operation_and_reports_only_code(
    monkeypatch, tmp_path, local_echo, capsys
):
    from amw_demo import echo

    calls = []
    permit = local_echo["permit"]
    key = secrets.token_urlsafe()

    def reply(self, method, path, body=None, extra_headers=None):
        calls.append((method, path))
        if path == "/v1/permits":
            return permit["response"]
        return {
            "jsonrpc": "2.0",
            "id": body["id"],
            "error": {"code": -32001, "message": key, "data": {"detail": key}},
        }

    monkeypatch.setattr(AmwClient, "_request", reply)
    monkeypatch.setenv("AMW_API_KEY", key)
    monkeypatch.setenv("AMW_WALLET_ID", permit["request"]["subject_wallet_id"])
    for name in ("AMW_BASE_URL", "AMW_TRANSPORT", "AMW_ISSUER_WALLET_ID"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "operation.db"
    assert echo.main(["--new", str(path)]) == 1
    assert calls == [("POST", "/v1/permits"), ("POST", "/mcp")]
    saved = _plan(path)
    assert saved["sent"] and saved["receipt_id"] is None
    err = capsys.readouterr().err
    assert "AMW demo tool_not_found (MCP -32001)" in err.splitlines()
    assert "registered" in err and "partner.echo" in err
    assert "quickstart" not in err and "needs the hosted gateway" not in err
    assert "--resume" in err
    assert key not in err and saved["request_key"] not in err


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


def _recorded_routes(echo):
    receipt = echo["mcp"]["response"]["result"]["receipt"]
    return {
        "/v1/permits": (201, echo["permit"]["response"]),
        "/mcp": (200, {"result": echo["mcp"]["response"]["result"]}),
        "/v1/receipts?": (200, {"receipts": [receipt], "total": 1, "has_more": False}),
        f"/v1/receipts/{receipt['receipt_id']}/portable": (200, echo["portable"]),
        "/.well-known/trust-keys.json": (200, echo["trust_keys"]),
    }


def _demo_env(server, echo):
    return {
        "AMW_API_KEY": secrets.token_urlsafe(),
        "AMW_WALLET_ID": echo["permit"]["request"]["subject_wallet_id"],
        "AMW_BASE_URL": server.base_url,
        "AMW_EXPECTED_ISSUER": echo["portable"]["issuer"],
    }


def _plan(path):
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        return dict(db.execute("SELECT * FROM operation").fetchone())
    finally:
        db.close()


def test_interrupted_permit_reuses_original_body_and_both_keys(tmp_path, local_echo):
    file = tmp_path / "one operation.db"
    routes = _recorded_routes(local_echo)
    permit = routes["/v1/permits"]
    routes["/v1/permits"] = (None, None)
    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        first = _run_permit_script(env, "--new", file)
        assert first.returncode == 1
        assert "--resume" in first.stderr
        plan = _plan(file)
        assert plan["permit_id"] is None and not plan["sent"]
        assert plan["permit_key"] != plan["request_key"]
        assert _run_permit_script(env, "--new", file).returncode == 2
        assert len(server.calls) == 1
        routes["/v1/permits"] = permit
        recovered = _run_permit_script(env, "--resume", file)
        assert recovered.returncode == 0, recovered.stderr
        assert server.calls[0] == server.calls[1]
        assert server.post_keys == [plan["permit_key"]] * 2 + [plan["request_key"]] * 2
        assert server.calls[2] == server.calls[3]
        assert _plan(file)["permit_id"] == permit[1]["permit_id"]
        assert _plan(file)["receipt_id"] == local_echo["portable"]["receipt_id"]
        assert env["AMW_API_KEY"].encode() not in file.read_bytes()
        if os.name == "posix":
            assert file.stat().st_mode & 0o077 == 0

        # A separate path is an explicit new operation, even with identical arguments.
        other = tmp_path / "another.db"
        assert _run_permit_script(env, "--new", other).returncode == 0
        assert _plan(other)["request_key"] != plan["request_key"]
        assert _plan(other)["permit_key"] != plan["permit_key"]


@pytest.mark.parametrize("transport", ["mcp", "legacy-rest"])
def test_lost_call_response_resumes_by_lookup_only(transport, tmp_path, local_echo):
    file = tmp_path / "echo.db"
    routes = _recorded_routes(local_echo)
    routes["/mcp"] = (None, None)
    page = routes["/v1/receipts?"][1]
    receipt = page["receipts"][0]
    with ScriptServer(routes) as server:
        env = {**_demo_env(server, local_echo), "AMW_TRANSPORT": transport}
        assert _run_permit_script(env, "--new", file).returncode == 1
        plan = _plan(file)
        assert plan["permit_id"] == receipt["permit_id"] and plan["sent"]
        path, request = server.calls[1]
        if transport == "mcp":
            assert path == "/mcp" and request["id"] == plan["request_key"]
        else:
            assert path == "/mcp/tools/partner.echo/invoke"
            assert request["mcp_context"]["idempotency_key"] == plan["request_key"]
        for fault in (
            {**page, "receipts": [], "total": 0},
            {**page, "has_more": True, "total": 2},
            {**page, "receipts": [{**receipt, "outcome": "delivery_uncertain"}]},
            {**page, "receipts": [local_echo["legacy"]["response"]["receipt"]]},
        ):
            routes["/v1/receipts?"] = (200, fault)
            result = _run_permit_script(env, "--resume", file)
            assert result.returncode == 1
            assert "Reconcile" in result.stderr
            assert _plan(file) == plan

        routes["/v1/receipts?"] = (200, page)
        success = _run_permit_script(env, "--resume", file)
        assert success.returncode == 0, success.stderr
        assert f"Verified receipt {receipt['receipt_id']} offline" in success.stdout
        assert [path for path, _ in server.calls[2:]] == [
            f"/v1/receipts?permit_id={plan['permit_id']}&limit=2",
        ] * 5 + [
            f"/v1/receipts/{receipt['receipt_id']}/portable",
            "/.well-known/trust-keys.json",
        ]
        assert len(server.post_keys) == 2
        assert _plan(file)["receipt_id"] == receipt["receipt_id"]


def test_resume_rejects_wrong_scope_and_changed_receipt(tmp_path, local_echo):
    file = tmp_path / "echo.db"
    routes = _recorded_routes(local_echo)
    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        assert _run_permit_script(env, "--new", file).returncode == 0
        count = len(server.calls)
        for changed in (
            {"AMW_TRANSPORT": "legacy-rest"},
            {"AMW_BASE_URL": server.base_url + "/other"},
            {"AMW_EXPECTED_ISSUER": server.base_url},
            {"AMW_WALLET_ID": local_echo["legacy"]["request"]["mcp_context"]["wallet_id"]},
        ):
            result = _run_permit_script({**env, **changed}, "--resume", file)
            assert result.returncode == 1
            assert "settings changed" in result.stderr
        assert len(server.calls) == count

        page = routes["/v1/receipts?"][1]
        page["receipts"] = [local_echo["new_key"]["response"]["result"]["receipt"]]
        assert _run_permit_script(env, "--resume", file).returncode == 1
        assert len(server.calls) == count + 1
        assert len(server.post_keys) == 3


def test_resume_fails_closed_on_missing_corrupt_or_locked_state(tmp_path, local_echo):
    file = tmp_path / "echo.db"
    routes = _recorded_routes(local_echo)
    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        assert _run_permit_script(env, "--resume", file).returncode == 1
        assert not file.exists()
        file.write_bytes(b"truncated")
        assert _run_permit_script(env, "--resume", file).returncode == 1
        assert not server.calls
        valid = tmp_path / "locked.db"
        routes["/v1/permits"] = (None, None)
        assert _run_permit_script(env, "--new", valid).returncode == 1
        db = sqlite3.connect(valid)
        try:
            db.execute("BEGIN IMMEDIATE")
            assert _run_permit_script(env, "--resume", valid).returncode == 1
            assert len(server.calls) == 1
        finally:
            db.close()


def test_interrupted_setup_never_publishes_partial_operation(tmp_path, monkeypatch):
    from amw_demo import operation as journal

    path = tmp_path / "run.db"

    def interrupted():
        # The table exists in the private staging transaction at this point.
        assert not path.exists()
        raise InterruptedError("interrupted during initialization")

    with monkeypatch.context() as patch:
        patch.setattr(journal.uuid, "uuid4", interrupted)
        with pytest.raises(InterruptedError), journal.operation(path, resume=False, scope={}):
            pytest.fail("uninitialized operation reached the caller")
    assert not path.exists()
    with journal.operation(path, resume=False, scope={}) as (_, saved):
        assert not saved["sent"]
    with pytest.raises(FileExistsError), journal.operation(path, resume=False, scope={}):
        pytest.fail("new operation replaced a saved file")
    with journal.operation(path, resume=True, scope={}) as (_, resumed):
        assert dict(resumed) == dict(saved)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory sync")
def test_directory_sync_failure_blocks_start_and_resume(tmp_path, monkeypatch):
    from amw_demo.operation import operation

    def fail_sync(fd):
        raise OSError("directory sync failed")

    file = tmp_path / "op.db"
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        for resume in (False, True):
            with pytest.raises(OSError, match="directory sync failed"), operation(
                file, resume=resume, scope={}
            ):
                pytest.fail("a request could start before sync")
    with operation(file, resume=True, scope={}) as (_, plan):
        assert not plan["sent"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory sync")
def test_resume_cannot_use_a_file_published_after_sync(tmp_path, monkeypatch):
    from amw_demo import operation as journal

    path = tmp_path / "late.db"
    waiting = tmp_path / "waiting.db"
    with journal.operation(waiting, resume=False, scope={}):
        pass

    sync = os.fsync

    def publish_after_flush(fd):
        sync(fd)
        if not path.exists():
            os.link(waiting, path)

    monkeypatch.setattr(os, "fsync", publish_after_flush)
    with pytest.raises(sqlite3.OperationalError), journal.operation(
        path, resume=True, scope={}
    ):
        pytest.fail("resume accepted a record published after its last directory sync")
    assert not path.exists()


def test_installed_echo_requires_mode_and_recovers_lost_call(tmp_path, local_echo):
    """Use both installed entry points from outside the checkout."""
    import sysconfig
    from importlib.metadata import version
    from pathlib import Path

    console = Path(sysconfig.get_path("scripts")) / (
        "amw-demo-echo.exe" if os.name == "nt" else "amw-demo-echo"
    )
    module = [sys.executable, "-I", "-m", "amw_demo.echo"]
    file = tmp_path / "saved operation.db"
    routes = _recorded_routes(local_echo)
    routes["/mcp"] = (None, None)
    with ScriptServer(routes) as server:
        env = {**os.environ, **_demo_env(server, local_echo)}
        for name in ("AMW_ISSUER_WALLET_ID", "AMW_TRANSPORT", "PYTHONPATH"):
            env.pop(name, None)

        def run(*args):
            return subprocess.run(
                args,
                env=env,
                cwd=tmp_path,
                timeout=30,
                capture_output=True,
                text=True,
                check=False,
            )

        assert (
            run(console, "--version").stdout.strip()
            == f"amw-demo-echo {version('amw-demo-echo')}"
        )
        assert run(console, "--help").returncode == 0
        assert run(console).returncode == 2
        assert run(console, "--ne", file).returncode == 2
        assert run(console, "--new", file, "--resume", file).returncode == 2
        assert run(console, "--resume", file).returncode == 1
        assert not file.exists() and not server.calls

        first = run(console, "--new", file)
        assert first.returncode == 1, first.stderr
        assert "amw-demo-echo --resume" in first.stderr
        plan = _plan(file)
        assert plan["sent"] and plan["receipt_id"] is None
        assert [path for path, _ in server.calls] == ["/v1/permits", "/mcp"]

        for command in ([console], module):
            recovered = run(*command, "--resume", file)
            assert recovered.returncode == 0, recovered.stderr
            assert (
                f"Verified receipt {local_echo['portable']['receipt_id']}"
                in recovered.stdout
            )
            assert server.post_keys == [plan["permit_key"], plan["request_key"]]


def test_new_launcher_without_supporting_package_stops_before_sending(
    tmp_path, local_echo
):
    script = os.path.join(
        os.path.dirname(__file__), "..", "examples", "permit_echo_retry.py"
    )
    with ScriptServer(_recorded_routes(local_echo)) as server:
        missing = subprocess.run(
            [sys.executable, "-I", "-S", script, "--resume", tmp_path / "saved.db"],
            cwd=tmp_path,
            env={**os.environ, **_demo_env(server, local_echo)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert missing.returncode != 0
        assert "Install amw-demo-echo" in missing.stderr
        assert "Traceback" not in missing.stderr
        assert not server.calls
