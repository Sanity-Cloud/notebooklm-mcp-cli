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


def _validate_claim_directory(root: Path) -> None:
    """Trust only owner-controlled claim directories, including existing ones."""
    _reject_links(root)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Research claim root is not a directory")
    if os.name == "posix":
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Research claim directory is not owner-private")
    elif os.name == "nt":
        # A Python POSIX mode or current-user os.access check cannot prove
        # that another Windows principal lacks the right to replace the DB.
        import win32api
        import win32con
        import win32security

        descriptor = win32security.GetFileSecurity(
            str(root),
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        )
        owner = win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        current = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        )
        if owner != current:
            raise OSError("Research claim directory has another owner")
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None:
            raise OSError("Research claim directory has unrestricted DACL")
        trusted = {current, "S-1-5-18", "S-1-5-32-544"}
        write_mask = (
            0x40000000 | 0x10000000 | 0x00000002 | 0x00000004 | 0x00010000 | 0x00040000 | 0x00080000
        )
        for index in range(acl.GetAceCount()):
            header, mask, principal = acl.GetAce(index)
            sid = win32security.ConvertSidToStringSid(principal)
            if (
                header[0] == win32security.ACCESS_ALLOWED_ACE_TYPE
                and sid not in trusted
                and mask & write_mask
            ):
                raise OSError("Claim directory grants write to another identity")


def _verify_bound_path(path: Path, fd: int) -> None:
    """Ensure the disk path still names the object held by our guard handle."""
    _reject_links(path)
    handle = os.fstat(fd)
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or (current.st_dev, current.st_ino) != (handle.st_dev, handle.st_ino)
    ):
        raise OSError("Research claim database path changed")
    if os.name == "posix" and (current.st_uid != os.getuid() or current.st_mode & 0o077):
        raise OSError("Research claim database permissions too broad")


def _open_claim_store(db_path: Path) -> tuple[sqlite3.Connection, int, Any]:
    """Create a private, synchronous transactional store; fail closed on links."""
    _validate_claim_directory(db_path.parent)
    _reject_links(db_path)
    new = not os.path.lexists(db_path)
    if new:
        # SQLite otherwise uses the process umask and may create a broadly
        # readable journal before an ACL check. Own the initial file first.
        created = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(created)
    # A separate Windows handle explicitly omits FILE_SHARE_DELETE, so
    # another process cannot rename/repoint the SQLite database during use.
    # POSIX relies on the root's owner-only directory trust boundary.
    guard_lock = None
    guard_fd = None
    conn = None
    try:
        if os.name == "nt":
            import win32con
            import win32file

            guard_lock = win32file.CreateFile(
                str(db_path),
                win32con.GENERIC_READ,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
                None,
                win32con.OPEN_EXISTING,
                win32con.FILE_ATTRIBUTE_NORMAL,
                None,
            )
        guard_fd = os.open(db_path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        _verify_bound_path(db_path, guard_fd)
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        _verify_bound_path(db_path, guard_fd)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS claims ("
            "claim_id TEXT PRIMARY KEY, "
            "state TEXT NOT NULL CHECK(state IN ('pending','confirmed')), "
            "operation_id TEXT NOT NULL, created_at INTEGER NOT NULL)"
        )
        _verify_bound_path(db_path, guard_fd)
        if new:
            _sync_parent(db_path.parent)
        return conn, guard_fd, guard_lock
    except Exception:
        if conn is not None:
            conn.close()
        if guard_fd is not None:
            os.close(guard_fd)
        if guard_lock is not None:
            guard_lock.Close()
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
        conn, db_guard_fd, db_guard_lock = _open_claim_store(db_path)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None, "guard_unavailable", "import_guard_unavailable"

    operation = uuid.uuid4().hex
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            states = [
                (
                    row[0]
                    if (
                        row := conn.execute(
                            "SELECT state FROM claims WHERE claim_id=?", (claim_id,)
                        ).fetchone()
                    )
                    is not None
                    else None
                )
                for claim_id in ids
            ]
            if any(state is not None for state in states):
                conn.execute("ROLLBACK")
                if all(state == "confirmed" for state in states):
                    return True, "confirmed", None
                if "pending" in states:
                    return None, "unconfirmed", "import_unconfirmed"
                # Some sources are confirmed but others were never sent.
                # Do not report aggregate success for a mixed selection.
                return None, "partial", "import_selection_partially_confirmed"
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
        os.close(db_guard_fd)
        if db_guard_lock is not None:
            db_guard_lock.Close()
