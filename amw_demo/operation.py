"""Local write-ahead record for one permit and one demo invocation."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

# Hosted demo rejects permit windows above two minutes (SEL-1022 / SEL-1193).
DEMO_PERMIT_MAX_SECONDS = 120
# Ask for one minute so retries still fit under the cap after short pauses.
DEMO_PERMIT_REQUEST_SECONDS = 60
# Require a little remaining lifetime before dispatch to absorb clock skew.
PERMIT_CLOCK_SKEW_SECONDS = 5


class OperationError(Exception):
    """The demo cannot safely continue this operation."""


def valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))


def _ensure_columns(db: sqlite3.Connection) -> None:
    columns = {row[1] for row in db.execute("PRAGMA table_info(operation)")}
    if "permit_scopes" not in columns:
        db.execute("ALTER TABLE operation ADD COLUMN permit_scopes TEXT")


def _requested_expiry() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=DEMO_PERMIT_REQUEST_SECONDS)
    ).isoformat()


def permit_window_needs_refresh(expires_at: datetime.datetime) -> bool:
    """True when the window is expired (with skew), near expiry, or over the cap."""
    now = datetime.datetime.now(datetime.timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    if expires_at <= now + datetime.timedelta(seconds=PERMIT_CLOCK_SKEW_SECONDS):
        return True
    return (expires_at - now).total_seconds() > DEMO_PERMIT_MAX_SECONDS


def permit_scopes_allow(scopes: object, tool: str) -> bool:
    """True when scopes include the tool invoke grant and billing:charge."""
    if not isinstance(scopes, list) or not scopes:
        return False
    granted = {item for item in scopes if isinstance(item, str)}
    required = {f"tool:{tool}:invoke", "billing:charge"}
    return required.issubset(granted)


def refresh_permit_request(
    db: sqlite3.Connection,
    request_key: str,
    *,
    expected_permit_id: str | None = None,
    expected_permit_key: str | None = None,
) -> tuple[str, str]:
    """Mint metadata for a fresh within-cap permit. Keep the tool request key.

    Compare-and-swap against the permit generation the caller observed so a
    stale resume cannot clear a permit another process already claimed.
    """
    if not valid_id(request_key):
        raise OperationError("Invalid operation record.")
    if expected_permit_id is not None and not valid_id(expected_permit_id):
        raise OperationError("Invalid operation record.")
    if expected_permit_key is not None and not valid_id(expected_permit_key):
        raise OperationError("Invalid operation record.")
    _ensure_columns(db)
    permit_key = str(uuid.uuid4())
    expires_at = _requested_expiry()
    clauses = ["id=1", "sent=0", "request_key=?"]
    params: list[object] = [permit_key, expires_at, request_key]
    if expected_permit_key is not None:
        clauses.append("permit_key=?")
        params.append(expected_permit_key)
    if expected_permit_id is None:
        clauses.append("permit_id IS NULL")
    else:
        clauses.append("permit_id=?")
        params.append(expected_permit_id)
    updated = db.execute(
        "UPDATE operation SET permit_key=?, expires_at=?, permit_id=NULL,"
        f" permit_scopes=NULL WHERE {' AND '.join(clauses)}",
        params,
    )
    if updated.rowcount != 1:
        raise OperationError(
            "Cannot refresh a permit after the tool call may have been sent."
        )
    db.commit()
    return permit_key, expires_at


def _initialize(db: sqlite3.Connection, context: str) -> None:
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "CREATE TABLE operation (id INTEGER PRIMARY KEY CHECK(id=1),"
        " context TEXT NOT NULL, permit_key TEXT NOT NULL,"
        " request_key TEXT NOT NULL, expires_at TEXT NOT NULL,"
        " permit_id TEXT, sent INTEGER NOT NULL DEFAULT 0, receipt_id TEXT,"
        " permit_scopes TEXT)"
    )
    db.execute(
        "INSERT INTO operation(id, context, permit_key, request_key, expires_at)"
        " VALUES (1, ?, ?, ?, ?)",
        (context, str(uuid.uuid4()), str(uuid.uuid4()), _requested_expiry()),
    )
    db.commit()


def _publish_windows(staged: Path, path: Path) -> None:
    """Same-volume write-through move. Never set MOVEFILE_REPLACE_EXISTING."""
    import ctypes
    from ctypes import wintypes

    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    movefile_write_through = 0x8
    if not move(str(staged), str(path), movefile_write_through):
        raise ctypes.WinError(ctypes.get_last_error())


def _publish(path: Path, context: str) -> None:
    """Publish only a closed, committed database, without replacing a winner."""
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".amw-") as folder:
        staged = Path(folder) / "operation.db"
        os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(staged)) as db:
            db.execute("PRAGMA synchronous=EXTRA")
            _initialize(db, context)
        if os.name == "nt":
            _publish_windows(staged, path)
        else:
            # Same filesystem. The hard link is atomic and fails if path exists.
            os.link(staged, path)


@contextmanager
def operation(path: Path | None, *, resume: bool, scope: dict):
    """Lock the plan through permit issuance. Commit before any tool call."""
    # Hash configuration, including URLs, instead of recording user input.
    context = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    database = ":memory:"
    if path is not None:
        if not resume:
            _publish(path, context)
        database = path.absolute().as_uri() + "?mode=rw"

    with closing(sqlite3.connect(database, uri=True, timeout=0)) as db:
        db.execute("PRAGMA synchronous=EXTRA")
        db.row_factory = sqlite3.Row
        if path is None:
            _initialize(db, context)
        else:
            _ensure_columns(db)

        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM operation WHERE id=1").fetchone()
        if row is None or row["context"] != context:
            raise OperationError("Operation settings changed or the record is empty.")
        if (
            not valid_id(row["permit_key"])
            or not valid_id(row["request_key"])
            or row["sent"] not in (0, 1)
            or (row["permit_id"] is not None and not valid_id(row["permit_id"]))
            or (row["sent"] and not row["permit_id"])
            or (row["receipt_id"] is not None and not row["sent"])
            or (row["receipt_id"] is not None and not valid_id(row["receipt_id"]))
        ):
            raise OperationError("Invalid operation record.")
        if path is not None and os.name == "posix":
            # Open and lock the actual record first. A resume that starts
            # before publication must never sync an empty directory and
            # then proceed with a database that appeared after the sync.
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        yield db, row


def claim_call(
    db: sqlite3.Connection,
    permit_id: str,
    *,
    expected_permit_id: str | None = None,
    expires_at: str | None = None,
    scopes: list | None = None,
) -> None:
    """A crash after this commit requires receipt lookup, even before socket I/O.

    expected_permit_id is the permit_id value read before minting or reclaiming
    (None when the row still has a NULL permit_id). The first update is a
    compare-and-swap so a stale concurrent process cannot overwrite the winner.
    """
    if not valid_id(permit_id):
        raise OperationError("Permit creation returned no valid permit_id.")
    if expected_permit_id is not None and not valid_id(expected_permit_id):
        raise OperationError("Invalid operation record.")
    _ensure_columns(db)
    granted_expiry = expires_at
    if granted_expiry is not None:
        try:
            datetime.datetime.fromisoformat(granted_expiry)
        except (TypeError, ValueError) as exc:
            raise OperationError("Permit creation returned no valid expires_at.") from exc
    granted_scopes = None
    if scopes is not None:
        if not isinstance(scopes, list) or not all(isinstance(item, str) for item in scopes):
            raise OperationError("Permit creation returned no valid scopes.")
        granted_scopes = json.dumps(scopes)
    # Compare-and-swap on the permit_id we observed, and refuse if already sent.
    # Persist permit_id and sent=1 in one commit so a concurrent refresh cannot
    # land between those writes and clear the claimed permit.
    started = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started = True
    try:
        if expected_permit_id is None:
            updated = db.execute(
                "UPDATE operation SET permit_id=?, expires_at=COALESCE(?, expires_at),"
                " permit_scopes=COALESCE(?, permit_scopes)"
                " WHERE id=1 AND sent=0 AND permit_id IS NULL",
                (permit_id, granted_expiry, granted_scopes),
            )
        else:
            updated = db.execute(
                "UPDATE operation SET permit_id=?, expires_at=COALESCE(?, expires_at),"
                " permit_scopes=COALESCE(?, permit_scopes)"
                " WHERE id=1 AND sent=0 AND permit_id=?",
                (permit_id, granted_expiry, granted_scopes, expected_permit_id),
            )
        if updated.rowcount != 1:
            raise OperationError("Another process already claimed this call.")
        updated = db.execute(
            "UPDATE operation SET sent=1 WHERE id=1 AND sent=0 AND permit_id=?",
            (permit_id,),
        )
        if updated.rowcount != 1:
            raise OperationError("Another process already claimed this call.")
        db.commit()
    except Exception:
        if started or db.in_transaction:
            db.rollback()
        raise


def save_receipt(db: sqlite3.Connection, receipt_id: str) -> None:
    if not valid_id(receipt_id):
        raise OperationError("Invalid receipt ID.")
    db.execute("UPDATE operation SET receipt_id=? WHERE id=1", (receipt_id,))
    db.commit()
