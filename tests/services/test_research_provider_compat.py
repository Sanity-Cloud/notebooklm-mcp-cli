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


def _claim_for(source):
    import hashlib
    import json

    fence = guard._claim_path(_Client(), "nb", "task")
    identity = json.dumps(
        ["source-selection-v1", "nb", "task", source["url"]],
        separators=(",", ":"),
    )
    return fence.parent / (hashlib.sha256(identity.encode()).hexdigest() + ".json")


def test_partial_acquisition_collision_releases_only_our_first_reservation(monkeypatch):
    import json
    import os

    from notebooklm_tools.services import _research_import_selection as selection

    sources = sorted([_source("a"), _source("b")], key=lambda src: _claim_for(src))
    first, last = sources
    collision = _claim_for(last)
    original_open = os.open
    intercepted = False

    def racing_open(path, flags, mode=0o777, **kwargs):
        nonlocal intercepted
        if str(path) == str(collision) and flags & os.O_EXCL and not intercepted:
            intercepted = True
            collision.write_text(json.dumps({"state": "pending"}), encoding="utf-8")
        return original_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(selection.os, "open", racing_open)
    sent = []
    result = selection.import_selected_once(
        _Client(), "nb", "task", sources, lambda: sent.append("bad")
    )
    assert result[1] == "guard_unavailable"
    assert result[2] == "import_reservation_conflict"
    assert not _claim_for(first).exists()
    assert collision.exists()
    assert sent == []
    assert selection.import_selected_once(
        _Client(), "nb", "task", [first], lambda: sent.append("good")
    )[0]
    assert sent == ["good"]


def test_second_reservation_oserror_cleans_first_without_provider_send(monkeypatch):
    import os

    from notebooklm_tools.services import _research_import_selection as selection

    sources = sorted([_source("a"), _source("b"), _source("c")], key=lambda src: _claim_for(src))
    original_open = os.open
    blocked = str(_claim_for(sources[1]))

    def fail_open(path, flags, mode=0o777, **kwargs):
        if str(path) == blocked and flags & os.O_EXCL:
            raise PermissionError("synthetic access denied")
        return original_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(selection.os, "open", fail_open)
    sent = []
    result = selection.import_selected_once(
        _Client(), "nb", "task", sources, lambda: sent.append("bad")
    )
    assert result[:2] == (None, "guard_unavailable")
    assert not _claim_for(sources[0]).exists()
    assert sent == []


@pytest.mark.parametrize("failure", ["dump", "fsync", "sync_parent"])
def test_receipt_persist_failure_cleans_before_dispatch(monkeypatch, failure):
    from notebooklm_tools.services import _research_import_selection as selection

    sources = [_source("a"), _source("b")]
    sent = []
    if failure == "dump":
        real_dump = selection.json.dump
        failed = False

        def bad_dump(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("synthetic write failure")
            return real_dump(*args, **kwargs)

        monkeypatch.setattr(selection.json, "dump", bad_dump)
    elif failure == "fsync":
        real_fsync = selection.os.fsync
        failed = False

        def bad_fsync(fd):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("synthetic fsync failure")
            return real_fsync(fd)

        monkeypatch.setattr(selection.os, "fsync", bad_fsync)
    else:
        real_sync = selection._sync_parent
        failed = False

        def bad_sync(path):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("synthetic directory fsync failure")
            return real_sync(path)

        monkeypatch.setattr(selection, "_sync_parent", bad_sync)
    result = selection.import_selected_once(
        _Client(), "nb", "task", sources, lambda: sent.append("bad")
    )
    assert result[1] == "guard_unavailable"
    assert sent == []
    assert all(not _claim_for(source).exists() for source in sources)


def test_provider_callback_error_keeps_all_claims_pending():
    sources = [_source("a"), _source("b")]
    sent = []

    def failed_send():
        sent.append("attempted")
        raise RuntimeError("provider result unknown")

    result = import_selected_once(_Client(), "nb", "task", sources, failed_send)
    assert result[1] == "unconfirmed"
    assert all(_claim_for(source).exists() for source in sources)
    assert (
        import_selected_once(_Client(), "nb", "task", sources, lambda: sent.append("retry"))[1]
        == "unconfirmed"
    )
    assert sent == ["attempted"]


def test_cleanup_failure_is_guard_error_not_unknown_provider_write(monkeypatch):
    import os

    from notebooklm_tools.services import _research_import_selection as selection

    sources = sorted([_source("a"), _source("b")], key=lambda source: _claim_for(source))
    second_path = str(_claim_for(sources[1]))
    real_open = os.open

    def late_failure(path, flags, mode=0o777, **kwargs):
        if str(path) == second_path and flags & os.O_EXCL:
            raise PermissionError("synthetic collision")
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(selection.os, "open", late_failure)
    monkeypatch.setattr(selection, "_release_unsubmitted_reservations", lambda owned: False)
    calls = []
    result = selection.import_selected_once(
        _Client(), "nb", "task", sources, lambda: calls.append("bad")
    )
    assert result == (None, "guard_unavailable", "import_reservation_cleanup_failed")
    assert _claim_for(sources[0]).exists()
    assert calls == []


def test_simultaneous_overlapping_multi_source_requests_do_not_poison_c(monkeypatch):
    from threading import Event, Thread

    a, b, c = _source("a"), _source("b"), _source("c")
    entered, release = Event(), Event()
    sent = []
    outcomes = []

    def first_callback():
        sent.append("ab")
        entered.set()
        assert release.wait(5)

    worker = Thread(
        target=lambda: outcomes.append(
            import_selected_once(_Client(), "nb", "task", [a, b], first_callback)
        )
    )
    worker.start()
    try:
        assert entered.wait(5)
        second = import_selected_once(_Client(), "nb", "task", [b, c], lambda: sent.append("bc"))
        assert second[0] is None
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert outcomes[0][0] is True
    assert import_selected_once(_Client(), "nb", "task", [c], lambda: sent.append("c"))[0]
    assert sent == ["ab", "c"]
