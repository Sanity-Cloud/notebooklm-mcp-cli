"""Package the Gemini Notebook skill as a zip for Claude and Gemini skill uploads.

Claude Desktop (Chat, Cowork), claude.ai, and the Gemini app / web load skills
uploaded to the user's account (Customize > Skills > Add), not local skill
folders. This builds one universal upload file from the packaged data files.
"""

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

import yaml

from notebooklm_tools import __version__
from notebooklm_tools.utils.config import get_storage_dir

SKILL_NAME = "nlm-skill"


def zip_filename(version: str = __version__) -> str:
    """Return the versioned skill upload zip filename (e.g. 'nlm-skill-v0.20.1.zip')."""
    return f"{SKILL_NAME}-v{version}.zip"


ZIP_NAME = zip_filename()

# Frontmatter keys defined by the Agent Skills specification.
ALLOWED_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
MAX_DESCRIPTION = 1024
_NAME_RE = re.compile(r"^[a-z0-9-]{1,64}$")


def _data_dir() -> Path:
    import notebooklm_tools

    return Path(notebooklm_tools.__file__).parent / "data"


def _split_frontmatter(text: str) -> tuple[str, str]:
    if not text.startswith("---"):
        raise ValueError("SKILL.md has no frontmatter")
    end = text.index("---", 3)
    return text[3:end], text[end + 3 :]


def packaged_skill_md(source_text: str, version: str) -> str:
    """Move the non-standard top-level `version:` into `metadata:`."""
    frontmatter, body = _split_frontmatter(source_text)
    frontmatter = re.sub(r"\nversion:.*", "", "\n" + frontmatter.strip("\n"))
    frontmatter = frontmatter.strip("\n") + f'\nmetadata:\n  version: "{version}"\n'
    return "---\n" + frontmatter + "---" + body


def validate_frontmatter(skill_md: str, folder_name: str) -> None:
    """Raise ValueError if the frontmatter would be rejected on upload."""
    try:
        frontmatter, _ = _split_frontmatter(skill_md)
    except ValueError as exc:
        raise ValueError("SKILL.md has no frontmatter") from exc
    data = yaml.safe_load(frontmatter) or {}
    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unsupported frontmatter keys: {', '.join(sorted(unknown))}")
    name = data.get("name", "")
    if not _NAME_RE.match(str(name)) or name != folder_name:
        raise ValueError(f"Skill name '{name}' must match folder '{folder_name}'")
    description = data.get("description")
    if not description:
        raise ValueError("Skill description is required")
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"Skill description is {len(description)} chars (max {MAX_DESCRIPTION})")


def _add_zip_dir(zf: zipfile.ZipFile, arcname: str) -> None:
    zi = zipfile.ZipInfo(arcname.rstrip("/") + "/", date_time=(2026, 1, 1, 0, 0, 0))
    zi.create_system = 3  # Unix
    zi.external_attr = (stat.S_IFDIR | 0o755) << 16
    zi.compress_type = zipfile.ZIP_STORED
    zf.writestr(zi, b"")


def _add_zip_file(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
    zi.create_system = 3  # Unix
    zi.external_attr = (stat.S_IFREG | 0o644) << 16
    zi.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(zi, data)


def build_skill_zip(output_dir: Path, data_dir: Path | None = None) -> Path:
    """Build <output_dir>/nlm-skill-v<version>.zip; replaces an existing one atomically."""
    data_dir = data_dir or _data_dir()
    skill_md = packaged_skill_md((data_dir / "SKILL.md").read_text(encoding="utf-8"), __version__)
    validate_frontmatter(skill_md, SKILL_NAME)

    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / zip_filename()
    fd, tmp_name = tempfile.mkstemp(prefix=".nlm-skill-", suffix=".zip", dir=output_dir)
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_name, "w", zipfile.ZIP_DEFLATED) as zf:
            _add_zip_dir(zf, SKILL_NAME)
            _add_zip_file(zf, f"{SKILL_NAME}/SKILL.md", skill_md.encode("utf-8"))
            _add_zip_dir(zf, f"{SKILL_NAME}/references")
            for ref in sorted((data_dir / "references").glob("*.md")):
                _add_zip_file(zf, f"{SKILL_NAME}/references/{ref.name}", ref.read_bytes())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return target


def _state_file() -> Path:
    return get_storage_dir() / "skill_package.json"


def _zip_digest(zip_path: Path) -> tuple[str, int]:
    """Hash the exact archive bytes used for a local package receipt."""
    digest = hashlib.sha256()
    size = 0
    with zip_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@contextmanager
def _receipt_file_lock(state_path: Path):
    """Serialize receipt writers across processes using native file locks."""
    lock_path = state_path.with_name(".skill-package.lock")
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def record_packaged_skill(zip_path: Path, version: str = __version__) -> bool:
    """Record a verified local ZIP only on successful publication.

    A failure leaves the last *successfully recorded* receipt untouched. This
    API does not track the latest attempted package: that cannot be persisted
    reliably when the filesystem refuses writes. Callers must check the False
    result and must never describe an older receipt as the new attempt.
    """
    try:
        target = zip_path.expanduser().resolve(strict=True)
        if not target.is_file():
            return False
        digest, size = _zip_digest(target)
        state_path = _state_file()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": version,
            "path": str(target),
            "sha256": digest,
            "byte_size": size,
            "packaged_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with _receipt_file_lock(state_path):
            fd, tmp_name = tempfile.mkstemp(
                prefix=".skill-package-", suffix=".json", dir=state_path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, state_path)
            except BaseException:
                with suppress(OSError):
                    Path(tmp_name).unlink(missing_ok=True)
                # Failed publication is not a new successful receipt. Do not
                # erase an independently valid earlier package; importantly,
                # filesystem lockouts may prohibit both replace and unlink.
                raise
        return True
    except (OSError, ValueError):
        return False


def get_packaged_skill_state() -> dict[str, str] | None:
    """Return the last successfully recorded ZIP, verified against current bytes.

    This is never a latest-attempt status: rejected write attempts cannot be
    durably observed when storage is unavailable. A stale/missing ZIP fails
    verification and is not returned.
    """
    try:
        state_path = _state_file()
        if not state_path.is_file():
            return None
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        version = data.get("version")
        name = data.get("path")
        digest = data.get("sha256")
        size = data.get("byte_size")
        if (
            not isinstance(version, str)
            or not version
            or not isinstance(name, str)
            or not name
            or not isinstance(digest, str)
            or len(digest) != 64
            or type(size) is not int
            or size < 0
        ):
            return None
        archive = Path(name)
        if not archive.is_file() or archive.stat().st_size != size:
            return None
        actual_digest, actual_size = _zip_digest(archive)
        if actual_digest != digest or actual_size != size:
            return None
        result = {
            "receipt_kind": "last_successfully_recorded",
            "version": version,
            "path": str(archive),
            "sha256": digest,
            "byte_size": str(size),
        }
        if isinstance(data.get("packaged_at"), str):
            result["packaged_at"] = data["packaged_at"]
        return result
    except (OSError, ValueError, TypeError):
        return None


def default_output_dir() -> Path:
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.home()


def upload_instructions(zip_path: Path) -> list[str]:
    return [
        f"Saved: {zip_path}",
        "To add it: open Claude Desktop / claude.ai or the Gemini app → Customize → Skills → Add →",
        "pick this file → turn the skill on.",
        "After updating nlm, re-upload the new file to get the latest skill.",
    ]


def reveal_in_file_manager(path: Path) -> bool:
    """Show the file in Finder (macOS only). Never raises."""
    if platform.system() != "Darwin":
        return False
    opener = shutil.which("open")
    if not opener:
        return False
    try:
        return subprocess.run([opener, "-R", str(path)], check=False, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
