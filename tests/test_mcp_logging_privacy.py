"""Debug MCP logging must not serialize notebook data or tool arguments."""

import logging
import re

import pytest

from notebooklm_tools.mcp.tools import _utils


@pytest.fixture
def capture_tool_logs(caplog, monkeypatch):
    monkeypatch.setattr(_utils, "maybe_attach_mcp_notice", lambda _result: None)
    monkeypatch.setattr(_utils, "maybe_attach_active_profile_note", lambda *_args: None)
    caplog.set_level(logging.DEBUG, logger="notebooklm_tools.mcp")
    original_count = len(_utils._tool_registry)
    yield caplog
    del _utils._tool_registry[original_count:]


def assert_safe_metadata(logs: str, tool: str, expected_outcome: str):
    assert f"MCP Request: {tool}" in logs
    assert f"MCP Response: {tool} outcome={expected_outcome}" in logs
    assert len(re.findall(f"MCP Response: {tool}", logs)) == 1
    duration = re.search(r"duration_ms=([0-9]+\.[0-9]+)", logs)
    assert duration, logs
    assert float(duration.group(1)) >= 0


def test_sync_tool_debug_never_logs_inputs_or_response(capture_tool_logs):
    @_utils.logged_tool()
    def sensitive_tool(source_text: str):
        return {"status": "success", "body": "PRIVATE_NOTEBOOK_CONTENT"}

    result = sensitive_tool("PRIVATE_QUESTION")
    assert result["body"] == "PRIVATE_NOTEBOOK_CONTENT"
    logs = capture_tool_logs.text
    assert_safe_metadata(logs, "sensitive_tool", "completed")
    assert "PRIVATE_NOTEBOOK_CONTENT" not in logs
    assert "PRIVATE_QUESTION" not in logs


@pytest.mark.asyncio
async def test_async_tool_debug_never_logs_inputs_or_error_payload(capture_tool_logs):
    @_utils.logged_tool()
    async def sensitive_chat(prompt: str):
        return {"status": "error", "error": "PRIVATE_ERROR_RESPONSE"}

    assert (await sensitive_chat("SECRET_PROMPT"))["status"] == "error"
    logs = capture_tool_logs.text
    assert_safe_metadata(logs, "sensitive_chat", "error")
    assert "SECRET_PROMPT" not in logs
    assert "PRIVATE_ERROR_RESPONSE" not in logs


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.asyncio
async def test_exceptions_are_logged_without_error_text(capture_tool_logs, is_async):
    if is_async:

        @_utils.logged_tool()
        async def throws_secret(prompt: str):
            raise RuntimeError("DO_NOT_LOG_PRIVATE_RAISED_MESSAGE")

        with pytest.raises(RuntimeError):
            await throws_secret("SECRET_INPUT")
    else:

        @_utils.logged_tool()
        def throws_secret(prompt: str):
            raise RuntimeError("DO_NOT_LOG_PRIVATE_RAISED_MESSAGE")

        with pytest.raises(RuntimeError):
            throws_secret("SECRET_INPUT")
    logs = capture_tool_logs.text
    assert_safe_metadata(logs, "throws_secret", "error")
    assert "DO_NOT_LOG_PRIVATE_RAISED_MESSAGE" not in logs
    assert "SECRET_INPUT" not in logs


def test_untrusted_status_value_and_result_str_not_logged(capture_tool_logs):
    class ResultObject:
        def __str__(self):
            raise AssertionError("must not stringify tool results")

    @_utils.logged_tool()
    def returns_status(status: str):
        return {"status": status, "payload": ResultObject()}

    assert returns_status("USER_CONTROLLED_STATUS_SHOULD_NOT_APPEAR")
    logs = capture_tool_logs.text
    assert_safe_metadata(logs, "returns_status", "completed")
    assert "USER_CONTROLLED_STATUS_SHOULD_NOT_APPEAR" not in logs


def test_in_progress_uses_fixed_outcome_token(capture_tool_logs):
    @_utils.logged_tool()
    def still_running():
        return {"status": "in_progress", "title": "PRIVATE_TITLE"}

    assert still_running()["status"] == "in_progress"
    logs = capture_tool_logs.text
    assert_safe_metadata(logs, "still_running", "in_progress")
    assert "PRIVATE_TITLE" not in logs


# Preserve original fork privacy regressions alongside stronger upstream cases.
def test_sync_tool_debug_logging_is_metadata_only(caplog, monkeypatch):
    monkeypatch.setattr(_utils, "maybe_attach_mcp_notice", lambda _: None)
    monkeypatch.setattr(_utils, "maybe_attach_active_profile_note", lambda *_: None)
    caplog.set_level(logging.DEBUG, logger="notebooklm_tools.mcp")
    initial_count = len(_utils._tool_registry)
    try:

        @_utils.logged_tool()
        def private_source(source_text: str):
            return {"status": "success", "content": "PRIVATE_SOURCE_BODY"}

        assert private_source("CONFIDENTIAL_QUESTION")["content"] == "PRIVATE_SOURCE_BODY"
    finally:
        del _utils._tool_registry[initial_count:]
    assert "MCP Request: private_source" in caplog.text
    assert "outcome=completed" in caplog.text
    assert "CONFIDENTIAL_QUESTION" not in caplog.text
    assert "PRIVATE_SOURCE_BODY" not in caplog.text


@pytest.mark.asyncio
async def test_async_tool_debug_logging_is_metadata_only(caplog, monkeypatch):
    monkeypatch.setattr(_utils, "maybe_attach_mcp_notice", lambda _: None)
    monkeypatch.setattr(_utils, "maybe_attach_active_profile_note", lambda *_: None)
    caplog.set_level(logging.DEBUG, logger="notebooklm_tools.mcp")
    initial_count = len(_utils._tool_registry)
    try:

        @_utils.logged_tool()
        async def private_chat(prompt: str):
            return {"status": "error", "error": "PRIVATE_RESPONSE"}

        assert (await private_chat("PRIVATE_PROMPT"))["status"] == "error"
    finally:
        del _utils._tool_registry[initial_count:]
    assert "outcome=error" in caplog.text
    assert "PRIVATE_PROMPT" not in caplog.text
    assert "PRIVATE_RESPONSE" not in caplog.text
