"""Receipt semantics under Windows IO denial and package replacement.

The latest attempt can fail when storage is unwritable. Historical receipts
describe last successfully recorded archive, never last attempted upload.
"""

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from notebooklm_tools.cli import skill_package as sp
from notebooklm_tools.cli.main import app as main_app


def test_failed_new_package_and_unlink_denial_leave_verified_old_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    previous = tmp_path / "last-success.zip"
    previous.write_bytes(b"verified-last-success")
    assert sp.record_packaged_skill(previous, version="0.19.3")
    receipt_a = sp.get_packaged_skill_state()
    assert receipt_a is not None

    attempted = tmp_path / "failed-new.zip"
    attempted.write_bytes(b"new-archive-that-was-not-recorded")
    actual_unlink = Path.unlink

    def denied_receipt_unlink(path, *args, **kwargs):
        if Path(path).name == "skill_package.json":
            raise PermissionError("Windows sharing violation")
        return actual_unlink(path, *args, **kwargs)

    with (
        patch.object(sp.os, "replace", side_effect=PermissionError("Windows replace denied")),
        patch.object(Path, "unlink", denied_receipt_unlink),
    ):
        assert sp.record_packaged_skill(attempted, version="0.19.4") is False

    receipt_after = sp.get_packaged_skill_state()
    assert receipt_after is not None
    assert receipt_after["receipt_kind"] == "last_successfully_recorded"
    assert receipt_after["path"] == str(previous.resolve())
    assert receipt_after["sha256"] == receipt_a["sha256"]
    assert receipt_after["version"] == "0.19.3"
    assert receipt_after["path"] != str(attempted.resolve())


def test_failed_record_after_same_archive_path_overwrite_is_not_current(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    archive = tmp_path / "nlm-skill.zip"
    archive.write_bytes(b"original-archive")
    assert sp.record_packaged_skill(archive, version="0.19.3")
    archive.write_bytes(b"new-archive-at-same-path")
    with patch.object(sp.os, "replace", side_effect=PermissionError("Windows replace denied")):
        assert not sp.record_packaged_skill(archive, version="0.19.4")
    # An old receipt cannot verify a new archive even if the path is identical.
    assert sp.get_packaged_skill_state() is None


def test_cli_package_failure_does_not_claim_new_success_after_old_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    previous = tmp_path / "last-success.zip"
    previous.write_bytes(b"prior-package")
    assert sp.record_packaged_skill(previous, version="0.19.3")
    monkeypatch.setattr(sp, "record_packaged_skill", lambda *args, **kwargs: False)
    result = CliRunner().invoke(main_app, ["skill", "package", "--output", str(tmp_path / "new")])
    assert result.exit_code == 1
    assert "receipt was not recorded" in result.output
    assert "Do not treat that older ZIP as this new package" in " ".join(result.output.split())
    assert "Saved:" not in result.output
    assert (tmp_path / "new" / sp.zip_filename()).exists()


def test_old_successful_receipt_is_not_cloud_or_latest_attempt_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    archive = tmp_path / "previous.zip"
    archive.write_bytes(b"previous")
    # Record at the *current* CLI version so the status notice takes the
    # equal-version branch (the disclaimer under test). A hardcoded version
    # breaks whenever the release version bump moves past it.
    from notebooklm_tools import __version__

    assert sp.record_packaged_skill(archive, version=__version__)
    from notebooklm_tools.cli.commands import skill as skill_cmd

    monkeypatch.setattr(skill_cmd, "check_install_status", lambda *_args: (False, None))
    outcome = CliRunner().invoke(main_app, ["skill", "list"])
    assert outcome.exit_code == 0
    assert "Last successfully recorded local" in outcome.output
    assert "not proof of latest attempt or cloud upload" in outcome.output.replace("\n", " ")
