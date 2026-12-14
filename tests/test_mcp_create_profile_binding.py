"""Account attribution for create mutations must be taken from the bound client."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from notebooklm_tools.mcp.tools import notebooks as notebook_tools
from notebooklm_tools.utils import config as cfg


def test_notebook_create_reports_bound_client_after_concurrent_profile_switch(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    selected = SimpleNamespace(_profile_name="default")
    entered = Event()
    release = Event()

    def create_with_inflight_switch(client, title):
        assert client is selected
        assert title == "demo"
        entered.set()
        assert release.wait(timeout=3)
        return {
            "notebook_id": "nb-1",
            "title": "demo",
            "url": "https://notebook.google.com/notebook/nb-1",
            "message": "created",
        }

    cfg.set_session_profile(None)
    try:
        with (
            patch.object(notebook_tools, "get_client", return_value=selected),
            patch.object(
                notebook_tools.notebooks_service,
                "create_notebook",
                side_effect=create_with_inflight_switch,
            ),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(notebook_tools.notebook_create, "demo")
            assert entered.wait(timeout=3)
            cfg.set_session_profile("work")
            release.set()
            result = future.result(timeout=4)
        assert result["status"] == "success"
        assert result["active_profile"] == "default"
        assert result["notebook_id"] == "nb-1"
    finally:
        release.set()
        cfg.set_session_profile(None)


def test_notebook_create_omits_unverifiable_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOKLM_MCP_CLI_PATH", str(tmp_path / "storage"))
    selected = SimpleNamespace()
    expected = {
        "notebook_id": "nb-2",
        "title": "demo",
        "url": "https://notebook.google.com/notebook/nb-2",
        "message": "created",
    }
    with (
        patch.object(notebook_tools, "get_client", return_value=selected),
        patch.object(notebook_tools.notebooks_service, "create_notebook", return_value=expected),
    ):
        result = notebook_tools.notebook_create("demo")
    assert result["status"] == "success"
    assert result.get("profile_attribution") == "unverified"
    assert "active_profile" not in result
