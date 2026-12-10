"""Durable, fail-closed at-most-once guard for research source imports.

Manual and automatic imports of the same notebook/task share an exclusive claim
within one storage root. The claim deliberately does not partition on a profile
label, which is not an authenticated account identity. Cross-profile collisions
block an import rather than risk a duplicate write. Nothing here establishes
principal identity across installations or makes a provider mutation idempotent.
Uncertain outcomes require read-only reconciliation, never blind replay.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from notebooklm_tools.utils.config import get_storage_dir


def _reject_links(path: Path) -> None:
    """Fail closed if storage or a parent is a symlink / Windows junction."""
    for node in (path, *path.parents):
        if node.is_symlink() or (getattr(node, "is_junction", lambda: False)()):
            raise ValueError("Research import claim path contains a link")


def _create_secure_claim_dir(path: Path) -> None:
    """Create one exclusive owner-private directory, never resecure a pathname.

    Windows CreateDirectory applies the protected descriptor atomically, so
    neither a losing creator nor a later pathname replacement can be taken
    over by a separate SetFileSecurity call. POSIX mkdir uses mode 0700.
    """
    if os.name != "nt":
        path.mkdir(mode=0o700, parents=False, exist_ok=False)
        return
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    owner = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, owner)
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(owner, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    descriptor.SetSecurityDescriptorControl(
        win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED
    )
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    try:
        win32file.CreateDirectory(str(path), attributes)
    except pywintypes.error as exc:
        if exc.winerror in (80, 183):
            raise FileExistsError("Research claim directory already exists") from None
        raise OSError("Unable to create protected research claim directory") from None


def _sync_parent(path: Path) -> None:
    """Persist directory entries on POSIX; Windows needs separate power-loss QA."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_ENV_IDENTITY_COOKIE_NAMES = ("__Secure-1PSID", "__Secure-3PSID", "SID")


def _env_auth_partition(client: object) -> str | None:
    """Derive a stable account partition key from an env-auth client's cookies."""
    cookies = getattr(client, "cookies", None)
    pairs: dict[str, str] = {}
    if isinstance(cookies, dict):
        for k, v in cookies.items():
            key = str(k).strip() if k is not None else ""
            val = str(v).strip() if v is not None else ""
            if key and val:
                pairs[key] = val
    elif isinstance(cookies, list):
        for item in cookies:
            if isinstance(item, dict):
                raw_name = item.get("name")
                raw_val = item.get("value")
                key = str(raw_name).strip() if raw_name is not None else ""
                val = str(raw_val).strip() if raw_val is not None else ""
                if key and val:
                    pairs[key] = val
    if not pairs:
        return None
    stable = [(k, pairs[k]) for k in _ENV_IDENTITY_COOKIE_NAMES if k in pairs]
    key_items = stable if stable else sorted(pairs.items())
    digest = hashlib.sha256(
        json.dumps(key_items, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"env:{digest[:16]}"


def _claim_path(client: object, notebook_id: str, task_id: str) -> Path:
    """Conservatively deduplicate notebook/task across all local profiles."""
    # The client must prove the exact account profile used to load its cookies.
    # A configured *default* profile is not proof of this client's identity.
    profile = getattr(client, "_profile_name", None)
    is_env_auth = getattr(client, "_is_env_auth", False) is True
    if is_env_auth:
        partition = _env_auth_partition(client)
        if not partition:
            raise ValueError("Automatic import needs cookies on an env-auth client")
    elif isinstance(profile, str) and profile.strip():
        partition = profile
    else:
        raise ValueError("Automatic import needs a bound auth profile or env cookies")
    if not all(isinstance(v, str) and v.strip() for v in (notebook_id, task_id)):
        raise ValueError("Notebook ID and task ID must be nonempty strings")

    storage_root = get_storage_dir()
    _reject_links(storage_root)
    root = storage_root / "research-auto-import-claims"
    _reject_links(root)
    # Exclusive creation with final Windows owner/DACL is one operation.
    # A pre-existing or raced root is inspected but never taken over.
    try:
        _create_secure_claim_dir(root)
    except FileExistsError:
        created = False
    else:
        created = True
    _reject_links(root)
    if not root.is_dir():
        raise ValueError("Unsafe automatic import claim directory")
    if created:
        _sync_parent(storage_root)
    # The configured profile is an eligibility check, not authenticated user
    # identity. A shared notebook/task key is deliberately conservative: it
    # can deny a second legitimate attempt after a profile switch, but will
    # never authorize an extra provider mutation on the strength of a label.
    identity = json.dumps(["notebook-task-v2", notebook_id, task_id], separators=(",", ":"))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return root / (digest + ".json")


def _legacy_claim_paths(client: object, notebook_id: str, task_id: str, root: Path) -> list[Path]:
    """Find possible historical claims for registered local profiles, read-only.

    Old receipts were hashed by a profile label. We cannot reverse arbitrary
    hashes or discover deleted profile names; a bounded scan of still-existing
    profile directories catches common renamed/default-profile transitions.
    """
    profile = getattr(client, "_profile_name", None)
    if not isinstance(profile, str) or not profile.strip():
        # Environment-auth clients have no profile label, but the shared
        # notebook/task fence is checked independently before any new send.
        if getattr(client, "_is_env_auth", False) is True and _env_auth_partition(client):
            return []
        raise ValueError("Legacy research claim has no bound profile")
    names = {profile}
    profiles_dir = root.parent / "profiles"
    _reject_links(profiles_dir)
    if profiles_dir.exists():
        if not profiles_dir.is_dir():
            raise ValueError("Unsafe profile directory for legacy claim scan")
        for count, child in enumerate(profiles_dir.iterdir()):
            if count >= 2048:
                raise ValueError("Too many profiles to safely reconcile legacy claims")
            _reject_links(child)
            if child.is_dir():
                names.add(child.name)

    paths = []
    for name in sorted(names):
        identity = json.dumps([name, notebook_id, task_id], separators=(",", ":"))
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        paths.append(root / (digest + ".json"))
    return paths


def _confirmed(path: Path) -> bool:
    """Corrupt, missing, and in-flight receipts are all unconfirmed."""
    try:
        _reject_links(path)
        prior = path.lstat()
        if not stat.S_ISREG(prior.st_mode) or prior.st_nlink != 1:
            return False
        if os.name == "posix" and (prior.st_uid != os.getuid() or prior.st_mode & 0o077):
            return False
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            current = os.fstat(handle.fileno())
            if (prior.st_dev, prior.st_ino) != (current.st_dev, current.st_ino):
                return False
            data = json.load(handle)
        return isinstance(data, dict) and data.get("state") == "confirmed"
    except (OSError, UnicodeError, ValueError, TypeError):
        return False


def _mark_confirmed(path: Path) -> None:
    """Atomically publish successful provider confirmation with disk flush."""
    fd, tmp = tempfile.mkstemp(prefix=".confirmed-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"state": "confirmed", "timestamp": int(time.time())}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _sync_parent(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def import_once(
    client: object, notebook_id: str, task_id: str, import_callback: Callable[[], Any]
) -> tuple[bool | None, str, str | None]:
    """Return (imported, import_state, safe_error_code).

    A confirmed claim can be read repeatedly. An unconfirmed claim is NEVER
    replayed; the operator must reconcile sources before any manual retry.
    """
    try:
        path = _claim_path(client, notebook_id, task_id)
    except (OSError, ValueError, TypeError):
        return None, "guard_unavailable", "import_guard_unavailable"

    # Older releases used profile-scoped auto-import claims. Inspect the
    # current and other still-registered local profiles before any new send.
    # Removed profile names and independent storage roots remain unknowable.
    try:
        for legacy in _legacy_claim_paths(client, notebook_id, task_id, path.parent):
            if os.path.lexists(legacy):
                if _confirmed(legacy):
                    return True, "confirmed", None
                return None, "unconfirmed", "import_unconfirmed"
    except (OSError, ValueError, TypeError):
        return None, "guard_unavailable", "import_guard_unavailable"

    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if _confirmed(path):
            return True, "confirmed", None
        return None, "unconfirmed", "import_unconfirmed"
    except OSError:
        return None, "guard_unavailable", "import_guard_unavailable"

    # Existing path, even with an incomplete body, blocks another send.
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"state": "pending", "timestamp": int(time.time())}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        _sync_parent(path.parent)
    except (OSError, ValueError, TypeError):
        return None, "unconfirmed", "import_unconfirmed"

    try:
        import_callback()
    except Exception:
        return None, "unconfirmed", "import_unconfirmed"

    try:
        _mark_confirmed(path)
    except OSError:
        return None, "unconfirmed", "import_unconfirmed"
    return True, "confirmed", None
