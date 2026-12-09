"""CLI must not recommend a blind import retry after an uncertain import."""

from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from notebooklm_tools.cli.commands import research as research_cli
from notebooklm_tools.cli.commands.verbs import research_app as verbs_research_app


@pytest.mark.parametrize(
    ("import_state", "expected", "prohibited"),
    [
        ("confirmed", "already confirmed", "nlm research import"),
        ("unconfirmed", "Reconcile existing notebook sources", "nlm research import"),
        ("guard_unavailable", "Reconcile existing notebook sources", "nlm research import"),
        ("blocked_identity", "Reconcile existing notebook sources", "nlm research import"),
        ("identity_unresolved", "Reconcile existing notebook sources", "nlm research import"),
        ("task_not_found", "Reconcile existing notebook sources", "nlm research import"),
        ("not_requested", "nlm research import", "already confirmed"),
    ],
)
def test_cli_research_status_import_guidance(monkeypatch, import_state, expected, prohibited):
    console = Console(record=True, width=140)
    monkeypatch.setattr(research_cli, "console", console)
    status = {
        "status": "completed",
        "notebook_id": "synthetic-nb",
        "task_id": "synthetic-task",
        "sources_found": 0,
        "sources": [],
        "report": "",
        "import_state": import_state,
    }
    research_cli._display_research_status(status, compact=True)
    output = console.export_text()
    assert expected in output
    assert prohibited not in output


@pytest.mark.parametrize(
    ("import_state", "expected_exit"),
    [("confirmed", 1), ("unconfirmed", 1), ("guard_unavailable", 1)],
)
def test_start_auto_import_rejects_before_provider_mutation(import_state, expected_exit):
    """Blocked automatic imports must not even start a provider research task."""
    alias = MagicMock()
    alias.resolve.return_value = "synthetic-nb"
    client = MagicMock()
    client.__enter__.return_value = client
    client.poll_research.return_value = None
    state = {
        "status": "completed",
        "notebook_id": "synthetic-nb",
        "task_id": "provider-renamed-task",
        "sources_found": 0,
        "sources": [],
        "report": "",
        "import_state": import_state,
    }
    with (
        patch.object(research_cli, "get_alias_manager", return_value=alias),
        patch.object(research_cli, "get_client", return_value=client),
        patch.object(
            research_cli.research_service,
            "start_research",
            return_value={"task_id": "original-task-id"},
        ) as start,
        patch.object(research_cli.research_service, "poll_research", return_value=state) as poll,
        patch.object(research_cli.research_service, "import_research") as manual_import,
    ):
        result = CliRunner().invoke(
            research_cli.app,
            [
                "start",
                "synthetic query",
                "--notebook-id",
                "synthetic-nb",
                "--force",
                "--auto-import",
            ],
        )
    assert result.exit_code == expected_exit, result.output
    assert "Automatic import is disabled" in result.output
    start.assert_not_called()
    manual_import.assert_not_called()
    poll.assert_not_called()


@pytest.mark.parametrize("command", [research_cli.app, verbs_research_app])
def test_manual_import_requires_task_id_before_provider_access(command):
    """Omitting the target ID cannot select the first task or issue an import."""
    with (
        patch.object(research_cli, "get_client") as get_client,
        patch.object(research_cli.research_service, "import_research") as importer,
    ):
        result = CliRunner().invoke(command, ["import", "synthetic-nb"])
    assert result.exit_code != 0
    assert "TASK_ID" in result.output or "TASK-ID" in result.output
    get_client.assert_not_called()
    importer.assert_not_called()


@pytest.mark.parametrize("command", [research_cli.app, verbs_research_app])
def test_manual_import_with_explicit_id_preserves_selected_task(command):
    alias = MagicMock()
    # A colliding task-name alias MUST NOT retarget the literal task ID.
    alias.resolve.side_effect = lambda value: (
        "resolved-notebook-id" if value == "synthetic-nb" else "wrong-task-B"
    )
    client = MagicMock()
    client.__enter__.return_value = client
    with (
        patch.object(research_cli, "get_alias_manager", return_value=alias),
        patch.object(research_cli, "get_client", return_value=client),
        patch.object(
            research_cli.research_service,
            "import_research",
            return_value={"message": "Synthetic import accepted", "imported_sources": []},
        ) as importer,
    ):
        result = CliRunner().invoke(research_cli.app, ["import", "synthetic-nb", "chosen-task-A"])
    assert result.exit_code == 0, result.output
    importer.assert_called_once()
    args = importer.call_args.args
    assert args[1:] == ("resolved-notebook-id", "chosen-task-A")
    alias.resolve.assert_called_once_with("synthetic-nb")
    client.poll_research.assert_not_called()
