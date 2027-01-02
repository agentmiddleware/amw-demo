"""Regression tests for SEL-1193: demo permit TTL must stay within the hosted cap."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import uuid

import pytest

from tests.test_examples import ScriptServer, _demo_env, _plan, _recorded_routes

DEMO_CAP_SECONDS = 120


def _scope_for_env(server, echo, transport="mcp"):
    wallet = echo["permit"]["request"]["subject_wallet_id"]
    permit = {
        "issuer_wallet_id": wallet,
        "subject_wallet_id": wallet,
        "max_credits": "5",
        "allowed_tools": ["partner.echo"],
        "scopes": ["tool:partner.echo:invoke", "billing:charge"],
    }
    return {
        "version": 1,
        "url": server.base_url,
        "issuer": echo["portable"]["issuer"],
        "transport": transport,
        "permit": permit,
        "arguments": {"message": "hello from the AMW demo"},
    }


def _write_legacy_operation(path, *, context: str, request_key: str, expires_at: str):
    """Create a pre-fix operation row with the old 15-minute style expiry."""
    db = sqlite3.connect(path)
    try:
        db.execute(
            "CREATE TABLE operation (id INTEGER PRIMARY KEY CHECK(id=1),"
            " context TEXT NOT NULL, permit_key TEXT NOT NULL,"
            " request_key TEXT NOT NULL, expires_at TEXT NOT NULL,"
            " permit_id TEXT, sent INTEGER NOT NULL DEFAULT 0, receipt_id TEXT)"
        )
        db.execute(
            "INSERT INTO operation(id, context, permit_key, request_key, expires_at)"
            " VALUES (1, ?, ?, ?, ?)",
            (context, str(uuid.uuid4()), request_key, expires_at),
        )
        db.commit()
    finally:
        db.close()
    if os.name == "posix":
        os.chmod(path, 0o600)


def test_new_permit_request_stays_within_demo_cap_and_stores_server_expiry(
    monkeypatch, tmp_path, local_echo
):
    """Fails on main (15-minute request); passes when the client stays <=120s."""
    from amw_demo import echo

    routes = _recorded_routes(local_echo)
    granted_expiry = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=45)
    ).isoformat()
    granted_scopes = ["tool:partner.echo:invoke", "billing:charge"]
    # Distinct from the client request so persistence of the server grant is visible.
    routes["/v1/permits"] = (
        201,
        {
            "permit_id": local_echo["permit"]["response"]["permit_id"],
            "expires_at": granted_expiry,
            "scopes": granted_scopes,
            "allowed_tools": ["partner.echo"],
        },
    )

    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        for name in ("AMW_ISSUER_WALLET_ID", "AMW_TRANSPORT"):
            monkeypatch.delenv(name, raising=False)

        path = tmp_path / "cap.db"
        assert echo.main(["--new", str(path)]) == 0

        permit_calls = [(p, body) for p, body in server.calls if p == "/v1/permits"]
        assert len(permit_calls) == 1
        requested = datetime.datetime.fromisoformat(permit_calls[0][1]["expires_at"])
        now = datetime.datetime.now(datetime.timezone.utc)
        remaining = (requested - now).total_seconds()
        assert remaining <= DEMO_CAP_SECONDS
        assert remaining > 0

        saved = _plan(path)
        assert saved["expires_at"] == granted_expiry
        assert saved["expires_at"] != permit_calls[0][1]["expires_at"]
        assert saved["request_key"] == server.post_keys[1]
        assert saved["permit_id"] == local_echo["permit"]["response"]["permit_id"]
        # Server grant fields are authoritative after mint.
        assert saved["permit_scopes"] == json.dumps(granted_scopes)


def test_resume_expired_fifteen_minute_plan_remints_keeping_request_key(
    monkeypatch, tmp_path, local_echo
):
    """Old saved 15-minute rows must remint within the cap without re-keying the call."""
    from amw_demo import echo

    routes = _recorded_routes(local_echo)
    request_key = "legacy-request-key-sel1193"
    # Bind MCP responses to the preserved tool idempotency key.
    mcp_result = local_echo["mcp"]["response"]["result"]
    routes["/mcp"] = (200, {"result": mcp_result})

    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        for name in ("AMW_ISSUER_WALLET_ID", "AMW_TRANSPORT"):
            monkeypatch.delenv(name, raising=False)

        scope = _scope_for_env(server, local_echo)
        context = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        path = tmp_path / "legacy-15min.db"
        # Mimic a pre-fix row whose hardcoded 15-minute window has already elapsed.
        expired = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(minutes=1)
        ).isoformat()
        _write_legacy_operation(
            path, context=context, request_key=request_key, expires_at=expired
        )
        before = _plan(path)
        assert before["request_key"] == request_key
        assert before["permit_id"] is None and not before["sent"]

        assert echo.main(["--resume", str(path)]) == 0

        permit_bodies = [body for p, body in server.calls if p == "/v1/permits"]
        assert len(permit_bodies) == 1
        requested = datetime.datetime.fromisoformat(permit_bodies[0]["expires_at"])
        remaining = (
            requested - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
        assert remaining <= DEMO_CAP_SECONDS

        mcp_calls = [body for p, body in server.calls if p == "/mcp"]
        # First call plus same-key retry; one logical dispatch.
        assert len(mcp_calls) == 2
        assert {body["id"] for body in mcp_calls} == {request_key}
        assert server.post_keys[1:] == [request_key, request_key]

        saved = _plan(path)
        assert saved["request_key"] == request_key
        assert saved["permit_key"] != before["permit_key"]
        assert saved["sent"] == 1
        assert saved["receipt_id"] == local_echo["portable"]["receipt_id"]
        assert saved["permit_id"] == local_echo["permit"]["response"]["permit_id"]


def test_stale_claim_call_cannot_overwrite_winner_permit_id(tmp_path):
    """Two processes: the loser must not replace the winner's saved permit_id."""
    from amw_demo import operation as journal
    from amw_demo.operation import OperationError, claim_call

    path = tmp_path / "race.db"
    scope = {
        "version": 1,
        "url": "http://127.0.0.1/test",
        "transport": "mcp",
        "arguments": {"message": "race"},
    }
    granted_expiry = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=45)
    ).isoformat()
    scopes = ["tool:partner.echo:invoke", "billing:charge"]

    with journal.operation(path, resume=False, scope=scope) as (db, plan):
        assert plan["permit_id"] is None and not plan["sent"]
        claim_call(
            db,
            "permit-winner",
            expected_permit_id=None,
            expires_at=granted_expiry,
            scopes=scopes,
        )

    winner = _plan(path)
    assert winner["permit_id"] == "permit-winner"
    assert winner["sent"] == 1

    # Stale process still believes permit_id is NULL and tries to claim its own mint.
    stale = sqlite3.connect(path)
    try:
        with pytest.raises(OperationError, match="already claimed"):
            claim_call(
                stale,
                "permit-stale",
                expected_permit_id=None,
                expires_at=granted_expiry,
                scopes=scopes,
            )
        row = stale.execute(
            "SELECT permit_id, sent FROM operation WHERE id=1"
        ).fetchone()
        # Winner's permit must remain; a blind overwrite breaks receipt recovery.
        assert row[0] == "permit-winner"
        assert row[1] == 1
    finally:
        stale.close()


def test_stale_refresh_cannot_clear_claimed_unsent_permit_id(tmp_path):
    """A concurrent refresh must not wipe a permit claimed but not yet marked sent."""
    from amw_demo import operation as journal
    from amw_demo.operation import OperationError, refresh_permit_request

    path = tmp_path / "refresh-race.db"
    scope = {
        "version": 1,
        "url": "http://127.0.0.1/test",
        "transport": "mcp",
        "arguments": {"message": "race"},
    }
    granted_expiry = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=45)
    ).isoformat()

    with journal.operation(path, resume=False, scope=scope) as (db, plan):
        request_key = plan["request_key"]
        permit_key = plan["permit_key"]
        # First half of the historical claim_call gap: permit saved, sent still 0.
        db.execute(
            "UPDATE operation SET permit_id=?, expires_at=? "
            "WHERE id=1 AND sent=0 AND permit_id IS NULL",
            ("permit-winner", granted_expiry),
        )
        db.commit()

        stale = sqlite3.connect(path)
        try:
            with pytest.raises(OperationError):
                refresh_permit_request(
                    stale,
                    request_key,
                    expected_permit_id=None,
                    expected_permit_key=permit_key,
                )
            row = stale.execute(
                "SELECT permit_id, sent FROM operation WHERE id=1"
            ).fetchone()
            assert row[0] == "permit-winner"
            assert row[1] == 0
        finally:
            stale.close()

        db.execute("UPDATE operation SET sent=1 WHERE id=1 AND sent=0")
        db.commit()

    saved = _plan(path)
    assert saved["permit_id"] == "permit-winner"
    assert saved["sent"] == 1
    with journal.operation(path, resume=True, scope=scope) as (_db, resumed):
        assert resumed["permit_id"] == "permit-winner"
        assert resumed["sent"] == 1


def test_server_expired_grant_remints_within_cap_before_dispatch(
    monkeypatch, tmp_path, local_echo
):
    """An already-expired server expires_at must remint before any tool call."""
    from amw_demo import echo

    routes = _recorded_routes(local_echo)
    fixture = local_echo["permit"]["response"]
    scopes = ["tool:partner.echo:invoke", "billing:charge"]
    expired = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=30)
    ).isoformat()
    good = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=45)
    ).isoformat()
    routes["/v1/permits"] = [
        (
            201,
            {
                "permit_id": "expired-server-grant",
                "expires_at": expired,
                "scopes": scopes,
                "allowed_tools": ["partner.echo"],
            },
        ),
        (
            201,
            {
                "permit_id": fixture["permit_id"],
                "expires_at": good,
                "scopes": scopes,
                "allowed_tools": ["partner.echo"],
            },
        ),
    ]

    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        for name in ("AMW_ISSUER_WALLET_ID", "AMW_TRANSPORT"):
            monkeypatch.delenv(name, raising=False)

        path = tmp_path / "expired-grant.db"
        assert echo.main(["--new", str(path)]) == 0

        permit_calls = [body for p, body in server.calls if p == "/v1/permits"]
        assert len(permit_calls) == 2
        assert any(p == "/mcp" for p, _ in server.calls)
        saved = _plan(path)
        assert saved["expires_at"] == good
        assert saved["permit_id"] == fixture["permit_id"]
        assert saved["sent"] == 1


def test_out_of_scope_grant_refuses_without_dispatch(
    monkeypatch, tmp_path, local_echo
):
    """Missing tool scope must stop before claim_call and before invoke."""
    from amw_demo import echo

    routes = _recorded_routes(local_echo)
    good = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=45)
    ).isoformat()
    routes["/v1/permits"] = (
        201,
        {
            "permit_id": local_echo["permit"]["response"]["permit_id"],
            "expires_at": good,
            # billing alone is not enough to invoke partner.echo
            "scopes": ["billing:charge"],
            "allowed_tools": ["partner.echo"],
        },
    )

    with ScriptServer(routes) as server:
        env = _demo_env(server, local_echo)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        for name in ("AMW_ISSUER_WALLET_ID", "AMW_TRANSPORT"):
            monkeypatch.delenv(name, raising=False)

        path = tmp_path / "out-of-scope.db"
        assert echo.main(["--new", str(path)]) != 0
        assert not any(p == "/mcp" for p, _ in server.calls)
        saved = _plan(path)
        assert saved["sent"] == 0
        assert saved["permit_id"] is None
