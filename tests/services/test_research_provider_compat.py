"""Provider-shaped research regression fixtures; no live credentials or writes."""

from unittest.mock import MagicMock

import pytest

from notebooklm_tools.core.research import ResearchMixin
from notebooklm_tools.services import _research_import_guard as guard
from notebooklm_tools.services._research_import_selection import import_selected_once
from notebooklm_tools.services.errors import ValidationError
from notebooklm_tools.services.research import _derive_cited_source_positions, poll_research


class _Client:
    _profile_name = "synthetic-account"
    _is_env_auth = False
    cookies = {}


@pytest.fixture(autouse=True)
def isolated_claims(monkeypatch, tmp_path):
    monkeypatch.setattr(guard, "get_storage_dir", lambda: tmp_path)


def _source(label):
    return {"id": label, "url": f"https://example.test/{label}", "title": label}


def test_incremental_disjoint_imports_and_overlap_blocked():
    client = _Client()
    sent = []
    a, b, c = _source("a"), _source("b"), _source("c")
    assert import_selected_once(client, "nb", "task", [a, b], lambda: sent.append("ab"))[0]
    assert import_selected_once(client, "nb", "task", [c], lambda: sent.append("c"))[0]
    assert (
        import_selected_once(client, "nb", "task", [b], lambda: sent.append("repeat"))[1]
        == "confirmed"
    )
    assert sent == ["ab", "c"]


def test_uncertain_outcome_never_replays_same_source():
    client = _Client()
    sent = []

    def unknown():
        sent.append("attempt")
        raise TimeoutError("native reply unknown")

    assert import_selected_once(client, "nb", "task", [_source("a")], unknown)[1] == "unconfirmed"
    assert (
        import_selected_once(client, "nb", "task", [_source("a")], lambda: sent.append("retry"))[1]
        == "unconfirmed"
    )
    assert sent == ["attempt"]


def test_profile_switch_does_not_authorize_second_write():
    first = _Client()
    second = _Client()
    second._profile_name = "other-label"
    sent = []
    assert import_selected_once(first, "nb", "task", [_source("a")], lambda: sent.append("first"))[
        0
    ]
    assert (
        import_selected_once(second, "nb", "task", [_source("a")], lambda: sent.append("other"))[1]
        == "confirmed"
    )
    assert sent == ["first"]


def test_manual_cookie_auth_supported_without_profile_label():
    client = _Client()
    client._is_env_auth = True
    client._profile_name = None
    client.cookies = {"__Secure-1PSID": "synthetic-cookie-token"}
    sent = []
    assert import_selected_once(client, "nb", "task", [_source("a")], lambda: sent.append(1))[0]
    assert import_selected_once(client, "nb", "task", [_source("b")], lambda: sent.append(2))[0]
    assert sent == [1, 2]


def test_missing_source_identity_fails_before_provider_write():
    sent = []
    assert (
        import_selected_once(
            _Client(), "nb", "task", [{"title": "unknown"}], lambda: sent.append(1)
        )[1]
        == "guard_unavailable"
    )
    assert sent == []


def test_realistic_deep_report_citations_with_horizontal_rule_and_markdown_urls():
    sources = [_source("a"), _source("b"), _source("c")]
    report = (
        "Study A and C are cited [cite: 1, 3].\n\n---\n\n"
        "1. Source A, [https://example.test/a](https://example.test/a) "
        "[mirror](https://not-a-source.test/mirror)\n"
        "2. Source B, [https://example.test/b](https://example.test/b)\n"
        "3. Source C, [https://example.test/c](https://example.test/c)\n"
    )
    assert _derive_cited_source_positions(report, sources) == {0, 2}


def test_ambiguous_bibliography_fails_closed():
    report = (
        "This source is cited [cite: 1].\n---\n"
        "1. Two sources, https://example.test/a and https://example.test/b\n"
    )
    assert not _derive_cited_source_positions(report, [_source("a"), _source("b")])


def test_unstructured_link_does_not_authorize_import():
    report = "A report mentions https://example.test/a but provides no citation."
    assert not _derive_cited_source_positions(report, [_source("a")])


def test_deep_start_returns_poll_uuid_not_report_token():
    mixin = ResearchMixin(cookies={"synthetic": "value"}, csrf_token="synthetic")
    mixin._call_rpc = MagicMock(
        return_value=["report-token", "00000000-0000-4000-8000-000000000001"]
    )
    result = mixin.start_research("nb", "query", mode="deep", source="web")
    assert result["task_id"] == "00000000-0000-4000-8000-000000000001"
    assert result["report_id"] == "report-token"


def test_service_rejects_polling_bounds_before_rpc():
    client = MagicMock()
    for interval, wait in [(0, 30), (1, -1)]:
        with pytest.raises(ValidationError):
            poll_research(client, "nb", poll_interval=interval, max_wait=wait)
    client.poll_research.assert_not_called()


def test_existing_task_wide_receipt_blocks_source_scoped_replay():
    client = _Client()
    sent = []
    assert guard.import_once(client, "nb", "task", lambda: sent.append("legacy"))[0]
    assert (
        import_selected_once(client, "nb", "task", [_source("a")], lambda: sent.append("new"))[1]
        == "confirmed"
    )
    assert sent == ["legacy"]


def test_parallel_same_source_cannot_trigger_two_provider_sends():
    from threading import Event, Thread

    client = _Client()
    entered, release = Event(), Event()
    sent = []
    result = []

    def held_send():
        sent.append("first")
        entered.set()
        assert release.wait(5)

    def first():
        result.append(import_selected_once(client, "nb", "task", [_source("a")], held_send))

    worker = Thread(target=first)
    worker.start()
    try:
        assert entered.wait(5)
        duplicate = import_selected_once(
            client, "nb", "task", [_source("a")], lambda: sent.append("duplicate")
        )
        assert duplicate[1] == "unconfirmed"
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert result[0][0] is True
    assert sent == ["first"]
