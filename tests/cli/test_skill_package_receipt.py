"""Regression tests for verifiable local skill package receipts."""

from unittest.mock import patch

from typer.testing import CliRunner

from notebooklm_tools.cli import skill_package as sp
from notebooklm_tools.cli.main import app as main_app


def test_skill_package_receipt_detects_content_drift(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    zip_path = tmp_path / "nlm-skill.zip"
    zip_path.write_bytes(b"first-content")
    assert sp.record_packaged_skill(zip_path, version="0.19.4") is True
    data = sp.get_packaged_skill_state()
    assert data is not None
    assert len(data["sha256"]) == 64
    assert data["byte_size"] == str(len(b"first-content"))
    zip_path.write_bytes(b"second-content")
    assert sp.get_packaged_skill_state() is None


def test_skill_package_receipt_detects_missing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    zip_path = tmp_path / "nlm-skill.zip"
    zip_path.write_bytes(b"zip-bytes")
    assert sp.record_packaged_skill(zip_path)
    zip_path.unlink()
    assert sp.get_packaged_skill_state() is None


def test_skill_package_record_failure_does_not_claim_success(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    zip_path = tmp_path / "nlm-skill.zip"
    zip_path.write_bytes(b"zip-bytes")
    with patch.object(sp.os, "replace", side_effect=OSError("state locked")):
        assert sp.record_packaged_skill(zip_path) is False
    assert sp.get_packaged_skill_state() is None
    assert not list((tmp_path / "state").glob(".skill-package-*"))


def test_cli_package_reports_receipt_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    monkeypatch.setattr(sp, "reveal_in_file_manager", lambda path: False)
    monkeypatch.setattr(sp, "record_packaged_skill", lambda *args, **kwargs: False)
    result = CliRunner().invoke(main_app, ["skill", "package", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert (tmp_path / sp.zip_filename()).is_file()
    assert "receipt was not recorded" in result.output
    assert "Do not treat that older ZIP as this new package" in " ".join(result.output.split())
