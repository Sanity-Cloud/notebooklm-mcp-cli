"""Source-scoped durable claims for incremental manual research imports.

Each selected source gets an exclusive local reservation. A failed or unknown
provider mutation permanently holds that source for read-only reconciliation.
Older task-wide claims remain fences; no automatic conversion is assumed.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from typing import Any

from ._research_import_guard import (
    _claim_path,
    _confirmed,
    _legacy_claim_paths,
    _mark_confirmed,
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

    # Reserve in deterministic order. Never dispatch if any selected
    # source is claimed by another process. A crash leaves pending receipts.
    for path in sorted(paths):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return None, "unconfirmed", "import_unconfirmed"
        except OSError:
            return None, "guard_unavailable", "import_guard_unavailable"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"state": "pending", "timestamp": int(time.time())}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            _sync_parent(path.parent)
        except (OSError, ValueError, TypeError):
            return None, "unconfirmed", "import_unconfirmed"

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
