"""Atomic source-scoped durable claims for incremental manual research imports.

SQLite's single BEGIN IMMEDIATE transaction reserves an entire source
selection. Collision or failure before COMMIT rolls back all inserts; no
filename-based cleanup is attempted. After COMMIT, any provider uncertainty
leaves an at-most-once hold. Local storage is not a provider transaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ._research_import_guard import (
    _claim_path,
    _confirmed,
    _legacy_claim_paths,
    _reject_links,
    _sync_parent,
)


def _source_key(source: object) -> str:
    """Require a stable provider URL/ID before reserving an import."""
    if not isinstance(source, dict):
        raise ValueError("Research source must be structured")
    value = source.get("url") or source.get("id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Research source lacks stable ID or URL")
    return value.strip().rstrip("/")


def _claim_id(notebook_id: str, task_id: str, source: object) -> str:
    identity = json.dumps(
        ["source-selection-v1", notebook_id, task_id, _source_key(source)],
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _open_claim_store(db_path: Path) -> sqlite3.Connection:
    """Create a private, synchronous transactional store; fail closed on links."""
    _reject_links(db_path)
    new = not os.path.lexists(db_path)
    if new:
        # SQLite otherwise uses the process umask, which may create a
        # world-readable journal on POSIX before an ACL check can run.
        fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        _reject_links(db_path)
        info = db_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe source-claim database")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise OSError("Source-claim database permissions too broad")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS claims ("
            "claim_id TEXT PRIMARY KEY, "
            "state TEXT NOT NULL CHECK(state IN ('pending','confirmed')), "
            "operation_id TEXT NOT NULL, created_at INTEGER NOT NULL)"
        )
        if new:
            _sync_parent(db_path.parent)
        return conn
    except Exception:
        conn.close()
        raise


def _reserve_selection(conn: sqlite3.Connection, claim_ids: list[str], operation_id: str) -> None:
    """Called only inside one SQLite write transaction."""
    for claim_id in claim_ids:
        conn.execute(
            "INSERT INTO claims(claim_id,state,operation_id,created_at) VALUES(?, 'pending', ?, ?)",
            (claim_id, operation_id, int(time.time())),
        )


def import_selected_once(
    client: object,
    notebook_id: str,
    task_id: str,
    sources: list[dict],
    callback: Callable[[], Any],
) -> tuple[bool | None, str, str | None]:
    """Commit all source reservations atomically before one provider attempt.

    Cross-profile local claims share a key. A confirmed or pending overlap
    blocks the whole selection without adding any new claim. Unknown provider
    outcomes leave all reservations pending for manual reconciliation.
    """
    try:
        fence = _claim_path(client, notebook_id, task_id)
        if os.path.lexists(fence):
            if _confirmed(fence):
                return True, "confirmed", None
            return None, "unconfirmed", "import_unconfirmed"
        for legacy in _legacy_claim_paths(client, notebook_id, task_id, fence.parent):
            if os.path.lexists(legacy):
                if _confirmed(legacy):
                    return True, "confirmed", None
                return None, "unconfirmed", "import_unconfirmed"
        ids = [_claim_id(notebook_id, task_id, source) for source in sources]
        if not ids or len(ids) != len(set(ids)):
            return None, "guard_unavailable", "import_selection_ambiguous"
        # Read historical per-source JSON claims from the previous candidate
        # format without deleting or converting unknown/unfinished receipts.
        for claim_id in ids:
            prior = fence.parent / (claim_id + ".json")
            _reject_links(prior)
            if os.path.lexists(prior):
                if _confirmed(prior):
                    return True, "confirmed", None
                return None, "unconfirmed", "import_unconfirmed"
        db_path = fence.parent / "research-source-claims-v2.sqlite3"
        conn = _open_claim_store(db_path)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None, "guard_unavailable", "import_guard_unavailable"

    operation = uuid.uuid4().hex
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for claim_id in ids:
                existing = conn.execute(
                    "SELECT state FROM claims WHERE claim_id=?", (claim_id,)
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    if existing[0] == "confirmed":
                        return True, "confirmed", None
                    return None, "unconfirmed", "import_unconfirmed"
            _reserve_selection(conn, ids, operation)
            conn.execute("COMMIT")
        except (sqlite3.Error, OSError, ValueError):
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            # COMMIT failures can have uncertain durable state; never assume
            # a provider send occurred or clean up an unverified receipt.
            return None, "guard_unavailable", "import_reservation_failed"

        try:
            callback()
        except Exception:
            return None, "unconfirmed", "import_unconfirmed"

        try:
            conn.execute("BEGIN IMMEDIATE")
            for claim_id in ids:
                result = conn.execute(
                    "UPDATE claims SET state='confirmed' "
                    "WHERE claim_id=? AND operation_id=? AND state='pending'",
                    (claim_id, operation),
                )
                if result.rowcount != 1:
                    raise sqlite3.IntegrityError("Source reservation lost")
            conn.execute("COMMIT")
        except (sqlite3.Error, OSError):
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            return None, "unconfirmed", "import_unconfirmed"
        return True, "confirmed", None
    finally:
        conn.close()
