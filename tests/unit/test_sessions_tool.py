"""Regression tests for the sessions_list built-in tool."""

import asyncio
import time

from boxagent.tools import ToolContext
from boxagent.tools.builtin.sessions import sessions_list


async def test_sessions_list_keeps_event_loop_responsive(monkeypatch):
    def slow_format_sessions_list(**_kwargs):
        time.sleep(0.2)
        return "done"

    monkeypatch.setattr(
        "boxagent.sessions.browser.format_sessions_list",
        slow_format_sessions_list,
    )
    context = ToolContext(bot_name="bot", chat_id="chat")

    started_at = asyncio.get_running_loop().time()
    task = asyncio.create_task(sessions_list({}, context))
    await asyncio.sleep(0.02)
    elapsed = asyncio.get_running_loop().time() - started_at

    assert elapsed < 0.1
    assert await task == "done"


def test_copilot_backend_filter_skips_codex_history(monkeypatch):
    codex_history_created = False

    class UnexpectedCodexHistory:
        def __init__(self, **_kwargs):
            nonlocal codex_history_created
            codex_history_created = True

    class EmptyClaudeHistory:
        def list_projects_sync(self):
            return []

    class Storage:
        def list_session_history(self):
            return [{
                "session_id": "copilot-session",
                "backend": "agent-sdk-copilot",
                "workspace": "/work",
            }]

    monkeypatch.setattr(
        "boxagent.sessions.browser.loaders.CodexAgentHistory",
        UnexpectedCodexHistory,
    )
    monkeypatch.setattr(
        "boxagent.sessions.browser.loaders.ClaudeAgentHistory",
        EmptyClaudeHistory,
    )

    from boxagent.sessions.browser import format_sessions_list

    result = format_sessions_list(
        query="backend:agent-sdk-copilot",
        storage=Storage(),
        workspace="/work",
    )

    assert codex_history_created is False
    assert "copilot-session" in result
