"""Recoverably fail-closed skill ZIP receipt publication checks."""

from pathlib import Path
from unittest.mock import patch

from notebooklm_tools.cli import skill_package as sp


def test_failed_new_receipt_does_not_publish_stale_old_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    old_path = tmp_path / "archive-A.zip"
    old_path.write_bytes(b"zip-A")
    assert sp.record_packaged_skill(old_path, version="0.19.3") is True
    old = sp.get_packaged_skill_state()
    assert old is not None
    new_path = tmp_path / "archive-B.zip"
    new_path.write_bytes(b"different-zip-B")
    assert new_path.resolve() != Path(old["path"]).resolve()
    with patch.object(sp.os, "replace", side_effect=OSError("locked receipt")):
        assert sp.record_packaged_skill(new_path, version="0.19.4") is False
    preserved = sp.get_packaged_skill_state()
    assert preserved is not None
    assert preserved["receipt_kind"] == "last_successfully_recorded"
    assert preserved["version"] == "0.19.3"
    assert Path(preserved["path"]) == old_path.resolve()
    assert preserved["sha256"] == old["sha256"]
    assert not list((tmp_path / "state").glob(".skill-package-*.json"))


def test_receipt_reestablished_after_a_failed_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "state"))
    first = tmp_path / "first.zip"
    first.write_bytes(b"first")
    second = tmp_path / "second.zip"
    second.write_bytes(b"second")
    assert sp.record_packaged_skill(first)
    with patch.object(sp.os, "replace", side_effect=OSError("injected lock")):
        assert sp.record_packaged_skill(second) is False
    still_first = sp.get_packaged_skill_state()
    assert still_first is not None
    assert Path(still_first["path"]) == first.resolve()
    assert sp.record_packaged_skill(second)
    state = sp.get_packaged_skill_state()
    assert state is not None
    assert Path(state["path"]) == second.resolve()
    assert state["byte_size"] == str(len(b"second"))
