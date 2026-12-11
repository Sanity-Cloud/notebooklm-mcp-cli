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


def _claim_state(source):
    import sqlite3

    from notebooklm_tools.services import _research_import_selection as selection

    db = guard._claim_path(_Client(), "nb", "task").parent / "research-source-claims-v2.sqlite3"
    if not db.exists():
        return None
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT state FROM claims WHERE claim_id=?",
            (selection._claim_id("nb", "task", source),),
        ).fetchone()
    return row[0] if row else None


def test_atomic_selection_overlap_never_poison_unselected_sources():
    a, b, c = _source("a"), _source("b"), _source("c")
    sent = []
    assert import_selected_once(_Client(), "nb", "task", [a, b], lambda: sent.append("ab"))[0]
    result = import_selected_once(_Client(), "nb", "task", [b, c], lambda: sent.append("bc"))
    assert result == (None, "partial", "import_selection_partially_confirmed")
    assert _claim_state(c) is None
    assert import_selected_once(_Client(), "nb", "task", [c], lambda: sent.append("c"))[0]
    assert sent == ["ab", "c"]


def test_sqlite_mid_selection_failure_rolls_back_all_inserts(monkeypatch):
    import sqlite3
    import time

    from notebooklm_tools.services import _research_import_selection as selection

    first, second = _source("a"), _source("b")
    real_reserve = selection._reserve_selection
    sent = []

    def inject_failure(conn, claim_ids, operation_id):
        conn.execute(
            "INSERT INTO claims(claim_id,state,operation_id,created_at) VALUES(?, 'pending', ?, ?)",
            (claim_ids[0], operation_id, int(time.time())),
        )
        raise sqlite3.OperationalError("synthetic storage failure after first insert")

    monkeypatch.setattr(selection, "_reserve_selection", inject_failure)
    result = import_selected_once(
        _Client(), "nb", "task", [first, second], lambda: sent.append("bad")
    )
    assert result == (None, "guard_unavailable", "import_reservation_failed")
    assert _claim_state(first) is None
    assert _claim_state(second) is None
    assert sent == []
    monkeypatch.setattr(selection, "_reserve_selection", real_reserve)
    assert import_selected_once(_Client(), "nb", "task", [first], lambda: sent.append("good"))[0]
    assert sent == ["good"]


def test_no_pathname_unlink_is_used_on_conflict(monkeypatch):
    from pathlib import Path

    a, b, c = _source("a"), _source("b"), _source("c")
    assert import_selected_once(_Client(), "nb", "task", [a, b], lambda: None)[0]

    def forbid_unlink(self, *args, **kwargs):
        raise AssertionError("Source claims must never be deleted by pathname")

    monkeypatch.setattr(Path, "unlink", forbid_unlink)
    result = import_selected_once(_Client(), "nb", "task", [b, c], lambda: None)
    assert result == (None, "partial", "import_selection_partially_confirmed")
    assert _claim_state(c) is None


def test_unknown_provider_result_preserves_all_selected_claims():
    a, b = _source("a"), _source("b")
    sent = []

    def bad_callback():
        sent.append("sent")
        raise TimeoutError("unknown provider outcome")

    assert import_selected_once(_Client(), "nb", "task", [a, b], bad_callback)[1] == "unconfirmed"
    assert _claim_state(a) == "pending"
    assert _claim_state(b) == "pending"
    assert (
        import_selected_once(_Client(), "nb", "task", [a], lambda: sent.append("retry"))[1]
        == "unconfirmed"
    )
    assert sent == ["sent"]


def test_readonly_legacy_json_claim_blocks_new_sqlite_import():
    from notebooklm_tools.services import _research_import_selection as selection

    a = _source("a")
    root = guard._claim_path(_Client(), "nb", "task").parent
    old_path = root / (selection._claim_id("nb", "task", a) + ".json")
    old_path.write_text('{"state": "pending"}', encoding="utf-8")
    sent = []
    assert (
        import_selected_once(_Client(), "nb", "task", [a], lambda: sent.append("bad"))[1]
        == "unconfirmed"
    )
    assert sent == []


def test_store_open_failure_blocks_before_provider_mutation(monkeypatch):
    from notebooklm_tools.services import _research_import_selection as selection

    def bad_store(path):
        raise OSError("synthetic store unavailable")

    monkeypatch.setattr(selection, "_open_claim_store", bad_store)
    sent = []
    assert (
        import_selected_once(_Client(), "nb", "task", [_source("a")], lambda: sent.append("bad"))[1]
        == "guard_unavailable"
    )
    assert sent == []


def test_concurrent_overlapping_multi_source_imports_never_double_send():
    from threading import Event, Thread

    a, b, c = _source("a"), _source("b"), _source("c")
    entered, release = Event(), Event()
    sent = []
    results = []

    def first_callback():
        sent.append("ab")
        entered.set()
        assert release.wait(5)

    worker = Thread(
        target=lambda: results.append(
            import_selected_once(_Client(), "nb", "task", [a, b], first_callback)
        )
    )
    worker.start()
    try:
        assert entered.wait(5)
        overlapping = import_selected_once(
            _Client(), "nb", "task", [b, c], lambda: sent.append("bc")
        )
        assert overlapping[0] is None
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert results[0][0] is True
    assert _claim_state(c) is None
    assert import_selected_once(_Client(), "nb", "task", [c], lambda: sent.append("c"))[0]
    assert sent == ["ab", "c"]


def test_all_confirmed_sources_report_confirmed_without_second_send():
    a, b = _source("a"), _source("b")
    sent = []
    assert import_selected_once(_Client(), "nb", "task", [a, b], lambda: sent.append("first"))[0]
    assert import_selected_once(_Client(), "nb", "task", [a, b], lambda: sent.append("repeat")) == (
        True,
        "confirmed",
        None,
    )
    assert sent == ["first"]


def test_mixed_pending_and_unclaimed_does_not_send_or_claim_remainder():
    a, b, c = _source("a"), _source("b"), _source("c")
    sent = []

    def unknown():
        sent.append("attempt")
        raise TimeoutError("provider unknown")

    assert import_selected_once(_Client(), "nb", "task", [a, b], unknown)[1] == "unconfirmed"
    assert import_selected_once(
        _Client(), "nb", "task", [b, c], lambda: sent.append("overlap")
    ) == (None, "unconfirmed", "import_unconfirmed")
    assert _claim_state(c) is None
    assert sent == ["attempt"]


def test_mixed_confirmed_and_unclaimed_blocks_without_bogus_success():
    a, b, c = _source("a"), _source("b"), _source("c")
    sent = []
    assert import_selected_once(_Client(), "nb", "task", [a, b], lambda: sent.append("ab"))[0]
    assert import_selected_once(_Client(), "nb", "task", [b, c], lambda: sent.append("bc")) == (
        None,
        "partial",
        "import_selection_partially_confirmed",
    )
    assert _claim_state(c) is None
    assert sent == ["ab"]


def test_windows_raced_claim_root_is_not_taken_over(monkeypatch):
    import os

    if os.name != "nt":
        pytest.skip("Windows contested directory ownership only")
    import win32api
    import win32con
    import win32file
    import win32security

    from notebooklm_tools.services import _research_import_selection as selection

    root = guard.get_storage_dir() / "research-auto-import-claims"
    assert not root.exists()
    original_create = win32file.CreateDirectory
    sent = []
    owner_before = []

    def raced_create(path, attributes):
        if path == str(root):
            root.mkdir(parents=False, exist_ok=False)
            (root / "research-source-claims-v2.sqlite3").write_bytes(b"foreign database")
            token = win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
            owner = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            everyone = win32security.CreateWellKnownSid(win32security.WinWorldSid, None)
            dacl = win32security.ACL()
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, owner)
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_WRITE, everyone)
            sd = win32security.SECURITY_DESCRIPTOR()
            sd.SetSecurityDescriptorDacl(True, dacl, False)
            win32security.SetFileSecurity(
                str(root),
                win32security.DACL_SECURITY_INFORMATION
                | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
                sd,
            )
            owner_before.append(
                win32security.ConvertSidToStringSid(
                    win32security.GetFileSecurity(
                        str(root), win32security.OWNER_SECURITY_INFORMATION
                    ).GetSecurityDescriptorOwner()
                )
            )
        return original_create(path, attributes)

    monkeypatch.setattr(win32file, "CreateDirectory", raced_create)
    result = selection.import_selected_once(
        _Client(), "nb", "task", [_source("a")], lambda: sent.append("bad")
    )
    assert result[1] == "guard_unavailable"
    assert not sent and len(owner_before) == 1
    assert (root / "research-source-claims-v2.sqlite3").read_bytes() == b"foreign database"
    acl_sd = win32security.GetFileSecurity(
        str(root),
        win32security.DACL_SECURITY_INFORMATION | win32security.OWNER_SECURITY_INFORMATION,
    )
    assert acl_sd.GetSecurityDescriptorDacl().GetAceCount() == 2
    assert (
        win32security.ConvertSidToStringSid(acl_sd.GetSecurityDescriptorOwner()) == owner_before[0]
    )
    # Only the disposable fixture is cleaned up, after proving the guard
    # itself neither repaired nor opened a contested foreign directory.
    (root / "research-source-claims-v2.sqlite3").unlink()
    root.rmdir()


def test_windows_claim_creation_never_resecures_by_path(monkeypatch):
    import os

    if os.name != "nt":
        pytest.skip("Windows atomic CreateDirectory security only")
    import win32security

    def forbidden_post_create_acl_write(*_args):
        pytest.fail("Post-create pathname security mutation is not permitted")

    monkeypatch.setattr(win32security, "SetFileSecurity", forbidden_post_create_acl_write)
    root = guard._claim_path(_Client(), "nb", "task").parent
    assert root.is_dir()
    sd = win32security.GetFileSecurity(
        str(root),
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
    )
    assert sd.GetSecurityDescriptorOwner() is not None
    assert sd.GetSecurityDescriptorDacl().GetAceCount() == 1
    control, _revision = sd.GetSecurityDescriptorControl()
    assert control & win32security.SE_DACL_PROTECTED


def test_new_windows_claim_root_has_token_user_owner():
    import os

    if os.name != "nt":
        pytest.skip("Windows owner SID semantics only")
    import win32api
    import win32con
    import win32security

    root = guard._claim_path(_Client(), "nb", "task").parent
    actual = win32security.GetFileSecurity(
        str(root), win32security.OWNER_SECURITY_INFORMATION
    ).GetSecurityDescriptorOwner()
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    expected = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    assert win32security.ConvertSidToStringSid(actual) == win32security.ConvertSidToStringSid(
        expected
    )


def test_windows_database_handle_blocks_path_replacement():
    import os

    if os.name != "nt":
        pytest.skip("Windows kernel file share semantics only")
    from notebooklm_tools.services import _research_import_selection as selection

    root = guard._claim_path(_Client(), "nb", "task").parent
    db = root / "research-source-claims-v2.sqlite3"
    conn, fd, lock = selection._open_claim_store(db)
    replacement = db.with_suffix(".replacement")
    try:
        with pytest.raises(OSError):
            db.rename(replacement)
        assert db.exists()
        assert not replacement.exists()
        assert selection._verify_bound_path(db, fd) is None
    finally:
        conn.close()
        os.close(fd)
        lock.Close()


def test_existing_broad_windows_claim_root_fails_closed_before_send():
    import os

    if os.name != "nt":
        pytest.skip("Windows DACL validation only")
    import win32con
    import win32security

    from notebooklm_tools.services import _research_import_selection as selection

    # Give Everyone write to THIS DISPOSABLE test root, not the user's store.
    root = guard.get_storage_dir() / "research-auto-import-claims"
    root.mkdir(parents=True, exist_ok=True)
    current = win32security.GetFileSecurity(
        str(root), win32security.OWNER_SECURITY_INFORMATION
    ).GetSecurityDescriptorOwner()
    everyone = win32security.CreateWellKnownSid(win32security.WinWorldSid, None)
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, current)
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_WRITE, everyone)
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(True, dacl, False)
    win32security.SetFileSecurity(
        str(root),
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        sd,
    )
    sent = []
    result = selection.import_selected_once(
        _Client(), "nb", "task", [_source("a")], lambda: sent.append("bad")
    )
    assert result[1] == "guard_unavailable"
    assert sent == []
