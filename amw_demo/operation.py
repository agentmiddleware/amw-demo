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


class OperationError(Exception):
    """The demo cannot safely continue this operation."""


def valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))


def _initialize(db: sqlite3.Connection, context: str) -> None:
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "CREATE TABLE operation (id INTEGER PRIMARY KEY CHECK(id=1),"
        " context TEXT NOT NULL, permit_key TEXT NOT NULL,"
        " request_key TEXT NOT NULL, expires_at TEXT NOT NULL,"
        " permit_id TEXT, sent INTEGER NOT NULL DEFAULT 0, receipt_id TEXT)"
    )
    expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        minutes=15
    )
    db.execute(
        "INSERT INTO operation(id, context, permit_key, request_key, expires_at)"
        " VALUES (1, ?, ?, ?, ?)",
        (context, str(uuid.uuid4()), str(uuid.uuid4()), expiry.isoformat()),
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


def claim_call(db: sqlite3.Connection, permit_id: str) -> None:
    """A crash after this commit requires receipt lookup, even before socket I/O."""
    if not valid_id(permit_id):
        raise OperationError("Permit creation returned no valid permit_id.")
    db.execute("UPDATE operation SET permit_id=? WHERE id=1", (permit_id,))
    db.commit()
    # Concurrent resumes can race between these two commits. Only one may send.
    updated = db.execute("UPDATE operation SET sent=1 WHERE id=1 AND sent=0")
    if updated.rowcount != 1:
        raise OperationError("Another process already claimed this call.")
    db.commit()


def save_receipt(db: sqlite3.Connection, receipt_id: str) -> None:
    if not valid_id(receipt_id):
        raise OperationError("Invalid receipt ID.")
    db.execute("UPDATE operation SET receipt_id=? WHERE id=1", (receipt_id,))
    db.commit()
