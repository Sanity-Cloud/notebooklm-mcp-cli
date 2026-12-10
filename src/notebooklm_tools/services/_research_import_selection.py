"""Source-scoped durable claims for incremental manual research imports.

Each selected source gets an exclusive local reservation. A failed or unknown
provider mutation permanently holds that source for read-only reconciliation.
Older task-wide claims remain fences; no automatic conversion is assumed.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import time
from collections.abc import Callable
from typing import Any

from ._research_import_guard import (
    _claim_path,
    _confirmed,
    _legacy_claim_paths,
    _mark_confirmed,
    _reject_links,
    _sync_parent,
)


def _source_key(source: object) -> str:
    """Prefer URL identity; reject sources without a stable provider locator."""
    if not isinstance(source, dict):
        raise ValueError("Research source must be structured")
    value = source.get("url") or source.get("id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Research source lacks stable ID or URL")
    return value.strip().rstrip("/")


def _release_unsubmitted_reservations(owned: list[tuple[Any, int, int]]) -> bool:
    """Remove only files created by this attempt before provider dispatch.

    A matching inode prevents deleting a competing reservation after a path
    replacement. The state is deliberately not called provider-unknown when
    reservation acquisition fails; the provider callback has not been entered.
    """
    clean = True
    for path, device, inode in reversed(owned):
        try:
            _reject_links(path)
            current = path.lstat()
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or (current.st_dev, current.st_ino) != (device, inode)
            ):
                clean = False
                continue
            path.unlink()
            _sync_parent(path.parent)
        except (OSError, ValueError, TypeError):
            clean = False
    return clean


def import_selected_once(
    client: object,
    notebook_id: str,
    task_id: str,
    sources: list[dict],
    callback: Callable[[], Any],
) -> tuple[bool | None, str, str | None]:
    """Reserve every selected source before the provider write.

    A prior overlapping claim, even an unconfirmed one, prevents a new send.
    Disjoint selections from the same task remain independently available.
    This is local at-most-once, not a provider-side transaction guarantee.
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
        keys = [_source_key(source) for source in sources]
        if not keys or len(set(keys)) != len(keys):
            return None, "guard_unavailable", "import_selection_ambiguous"
        paths = []
        for key in keys:
            identity = json.dumps(
                ["source-selection-v1", notebook_id, task_id, key],
                separators=(",", ":"),
            )
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            paths.append(fence.parent / (digest + ".json"))
        for path in paths:
            if os.path.lexists(path):
                if _confirmed(path):
                    return True, "confirmed", None
                return None, "unconfirmed", "import_unconfirmed"
    except (OSError, ValueError, TypeError):
        return None, "guard_unavailable", "import_guard_unavailable"

    # A multi-source reservation is not atomic at the filesystem level.
    # Track every newly created file so an incomplete acquisition cannot
    # permanently poison a source the provider has never seen. No cleanup is
    # allowed once callback execution starts, since the outcome may be unknown.
    owned: list[tuple[Any, int, int]] = []
    nonce = secrets.token_hex(16)
    for path in sorted(paths):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except (FileExistsError, OSError):
            clean = _release_unsubmitted_reservations(owned)
            return (
                None,
                "guard_unavailable",
                "import_reservation_conflict" if clean else "import_reservation_cleanup_failed",
            )
        # Own the inode from the instant O_EXCL succeeds, including if the
        # receipt write or fsync fails before a full JSON body exists.
        try:
            metadata = os.fstat(fd)
            owned.append((path, metadata.st_dev, metadata.st_ino))
        except OSError:
            os.close(fd)
            _release_unsubmitted_reservations(owned)
            return None, "guard_unavailable", "import_reservation_cleanup_failed"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"state": "pending", "timestamp": int(time.time()), "reservation_id": nonce},
                    handle,
                )
                handle.flush()
                os.fsync(handle.fileno())
            _sync_parent(path.parent)
        except (OSError, ValueError, TypeError):
            clean = _release_unsubmitted_reservations(owned)
            return (
                None,
                "guard_unavailable",
                "import_reservation_write_failed" if clean else "import_reservation_cleanup_failed",
            )

    try:
        callback()
    except Exception:
        return None, "unconfirmed", "import_unconfirmed"
    for path in paths:
        try:
            _mark_confirmed(path)
        except OSError:
            return None, "unconfirmed", "import_unconfirmed"
    return True, "confirmed", None
