"""Tests for the CDP profile-lifecycle helpers ported from
``fix/cdp-profile-lifecycle-20260917`` (commit b441cf0) onto the v0.20.1
integration line.

Ported functions:
- ``_is_reusable_startup_page`` — recognizes Chrome's blank/new-tab startup
  pages (with normalization) so they can be navigated instead of opening a
  second tab.
- ``ensure_notebooklm_page`` — thin wrapper over
  ``find_or_create_notebooklm_page`` used by interactive ``launch_chrome``.
- ``cleanup_stale_cdp_port_map`` — public wrapper over
  ``_kill_stale_nlm_browsers``.

Deliberate deviation from b441cf0: the startup-page reuse stays in the
*fallback* path of ``find_or_create_notebooklm_page_by_cdp_url`` (after the
PUT /json/new attempts). Commit 2e8ebd8 ("fix: harden CDP auth and Windows
tests") intentionally made target creation precede blank-page reuse, and
tests/test_cdp_url_check.py asserts that order, so the port must not reverse
it — only broaden which pages count as reusable in the fallback.
"""

from __future__ import annotations

import types

import pytest

from notebooklm_tools.utils import cdp


@pytest.mark.parametrize(
    "url, expected",
    [
        ("about:blank", True),
        ("about:blank/", True),
        ("  about:blank  ", True),
        ("chrome://newtab", True),
        ("chrome://newtab/", True),
        ("chrome://new-tab-page", True),
        ("chrome://new-tab-page/", True),
        ("https://notebooklm.google.com/", False),
        ("https://accounts.google.com/v3/signin/identifier", False),
        ("chrome://extensions", False),
        ("", False),
        (None, False),
    ],
)
def test_is_reusable_startup_page(url: str | None, expected: bool) -> None:
    assert cdp._is_reusable_startup_page(url) is expected


def test_fallback_reuses_new_tab_page_variant_when_creation_fails(monkeypatch) -> None:
    """The blank-page fallback now accepts chrome://new-tab-page (previously
    only the literal about:blank / chrome://newtab/ pair matched)."""
    pages = [
        {
            "type": "page",
            "url": "chrome://new-tab-page",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/blank",
        }
    ]
    navigated: list[tuple[str, str]] = []

    class FailResponse:
        status_code = 500
        text = ""

        @staticmethod
        def json() -> dict:
            raise ValueError("no json")

    monkeypatch.setattr(cdp, "get_pages_by_cdp_url", lambda _: pages)
    monkeypatch.setattr(cdp, "navigate_to_url", lambda ws, url: navigated.append((ws, url)))
    monkeypatch.setattr(cdp.httpx_client, "put", lambda *_, **__: FailResponse())

    page = cdp.find_or_create_notebooklm_page_by_cdp_url("http://127.0.0.1:9223")

    assert page is not None
    assert page["url"] == "chrome://new-tab-page"
    assert navigated == [("ws://127.0.0.1:9223/devtools/page/blank", cdp.get_notebooklm_url())]


def test_creation_still_precedes_startup_page_reuse(monkeypatch) -> None:
    """Guard for the deliberate 2e8ebd8 ordering: PUT /json/new wins over
    navigating the startup page when creation succeeds."""
    pages = [
        {
            "type": "page",
            "url": "about:blank",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/blank",
        }
    ]
    calls: list[str] = []
    navigated: list[tuple[str, str]] = []

    class Response:
        status_code = 200
        text = '{"url":"https://notebooklm.google.com/"}'

        @staticmethod
        def json() -> dict[str, str]:
            return {
                "url": "https://notebooklm.google.com/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/new",
            }

    monkeypatch.setattr(cdp, "get_pages_by_cdp_url", lambda _: pages)
    monkeypatch.setattr(cdp, "navigate_to_url", lambda ws, url: navigated.append((ws, url)))

    def fake_put(url: str, **_kwargs):
        calls.append(url)
        return Response()

    monkeypatch.setattr(cdp.httpx_client, "put", fake_put)

    page = cdp.find_or_create_notebooklm_page_by_cdp_url("http://127.0.0.1:9223")

    assert page is not None
    assert calls and calls[0].startswith("http://127.0.0.1:9223/json/new?")
    assert navigated == []


def test_ensure_notebooklm_page_delegates(monkeypatch) -> None:
    sentinel = {"url": "https://notebooklm.google.com/"}
    seen: list[int] = []

    def fake_find(port: int = 9222) -> dict:
        seen.append(port)
        return sentinel

    monkeypatch.setattr(cdp, "find_or_create_notebooklm_page", fake_find)

    assert cdp.ensure_notebooklm_page(9223) is sentinel
    assert seen == [9223]


def test_cleanup_stale_cdp_port_map_delegates(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cdp, "_kill_stale_nlm_browsers", lambda: calls.append("called"))

    cdp.cleanup_stale_cdp_port_map()

    assert calls == ["called"]


def test_launch_chrome_interactive_opens_notebooklm_page(monkeypatch) -> None:
    """Interactive launches navigate to NotebookLM once CDP is reachable."""
    opened: list[int] = []
    monkeypatch.setattr(
        cdp, "launch_chrome_process", lambda *a, **k: types.SimpleNamespace(pid=4242)
    )
    monkeypatch.setattr(cdp, "_write_port_map", lambda *a, **k: None)
    monkeypatch.setattr(
        cdp, "get_debugger_url", lambda *a, **k: "ws://127.0.0.1:9223/devtools/browser/1"
    )
    monkeypatch.setattr(cdp, "ensure_notebooklm_page", lambda port=9222: opened.append(port))

    assert cdp.launch_chrome(port=9223, headless=False) is True
    assert opened == [9223]


def test_launch_chrome_headless_skips_notebooklm_page(monkeypatch) -> None:
    opened: list[int] = []
    monkeypatch.setattr(
        cdp, "launch_chrome_process", lambda *a, **k: types.SimpleNamespace(pid=4242)
    )
    monkeypatch.setattr(cdp, "_write_port_map", lambda *a, **k: None)
    monkeypatch.setattr(cdp, "ensure_notebooklm_page", lambda port=9222: opened.append(port))

    assert cdp.launch_chrome(port=9223, headless=True) is True
    assert opened == []


def test_launch_chrome_interactive_without_cdp_skips_navigation(monkeypatch) -> None:
    """If the debugger endpoint never comes up, no navigation is attempted."""
    opened: list[int] = []
    monkeypatch.setattr(
        cdp, "launch_chrome_process", lambda *a, **k: types.SimpleNamespace(pid=4242)
    )
    monkeypatch.setattr(cdp, "_write_port_map", lambda *a, **k: None)
    monkeypatch.setattr(cdp, "get_debugger_url", lambda *a, **k: None)
    monkeypatch.setattr(cdp, "ensure_notebooklm_page", lambda port=9222: opened.append(port))

    assert cdp.launch_chrome(port=9223, headless=False) is True
    assert opened == []
