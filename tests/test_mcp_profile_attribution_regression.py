"""Create-response attribution regressions for provider profile switches."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from notebooklm_tools.mcp.tools import studio as studio_tools
from notebooklm_tools.mcp.tools._utils import maybe_attach_active_profile_note
from notebooklm_tools.utils import config as cfg


@pytest.fixture(autouse=True)
def isolated_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    cfg.set_session_profile(None)
    yield
    cfg.set_session_profile(None)


def test_unverified_create_cannot_acquire_note_from_changed_session():
    cfg.set_session_profile("work")
    result = {
        "status": "success",
        "profile_attribution": "unverified",
        "active_profile": "another-account",
        "active_profile_note": "old-note",
    }
    maybe_attach_active_profile_note(result, "studio_create")
    assert result["profile_attribution"] == "unverified"
    assert "active_profile" not in result
    assert "active_profile_note" not in result


@pytest.mark.parametrize(
    ("client_profile", "provider_profile", "expected"),
    [
        ("default", "work", "default"),
        (None, "work", None),
    ],
)
def test_studio_create_overrides_conflicting_service_attribution(
    client_profile, provider_profile, expected
):
    selected = SimpleNamespace(**({"_profile_name": client_profile} if client_profile else {}))
    with (
        patch.object(studio_tools, "get_client", return_value=selected),
        patch.object(studio_tools, "_studio_auth_is_valid", return_value=(True, None, None)),
        patch.object(studio_tools, "_get_auth_file_mtime", return_value=0),
        patch.object(studio_tools, "_auth_guard_expires", 0.0),
        patch.object(studio_tools, "_auth_guard_mtime", 0.0),
        patch.object(
            studio_tools.studio_service,
            "create_artifact",
            return_value={
                "status": "queued",
                "artifact_id": "art-1",
                "active_profile": provider_profile,
                "active_profile_note": "untrusted-provider-attribution",
            },
        ),
        patch.object(
            studio_tools.notebooks_service,
            "notebook_url",
            return_value="https://notebook.google.com/notebook/nb1",
        ),
    ):
        cfg.set_session_profile("work")
        result = studio_tools.studio_create("nb1", "comic", confirm=True)
    assert result["status"] == "success"
    assert "active_profile_note" not in result
    if expected is None:
        assert result["profile_attribution"] == "unverified"
        assert "active_profile" not in result
    else:
        assert result["active_profile"] == expected
        assert "profile_attribution" not in result


def test_studio_profile_switch_during_create_keeps_client_bound_identity():
    selected = SimpleNamespace(_profile_name="default")
    entered = Event()
    release = Event()

    def block_create(client, notebook_id, artifact_type, **options):
        assert client is selected
        entered.set()
        assert release.wait(timeout=4)
        return {"status": "queued", "artifact_id": "art-2", "active_profile": "work"}

    with (
        patch.object(studio_tools, "get_client", return_value=selected),
        patch.object(studio_tools, "_studio_auth_is_valid", return_value=(True, None, None)),
        patch.object(studio_tools, "_get_auth_file_mtime", return_value=0),
        patch.object(studio_tools, "_auth_guard_expires", 0.0),
        patch.object(studio_tools, "_auth_guard_mtime", 0.0),
        patch.object(studio_tools.studio_service, "create_artifact", side_effect=block_create),
        patch.object(
            studio_tools.notebooks_service,
            "notebook_url",
            return_value="https://notebook.google.com/notebook/nb1",
        ),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(studio_tools.studio_create, "nb1", "comic", confirm=True)
        try:
            assert entered.wait(timeout=4)
            cfg.set_session_profile("work")
        finally:
            release.set()
        result = future.result(timeout=5)
    assert result["status"] == "success"
    assert result["active_profile"] == "default"
    assert "profile_attribution" not in result
