"""Compatibility tests for the GitHub Copilot SDK tool adapter."""

from __future__ import annotations

from copilot.tools import ToolInvocation

from boxagent.tools import ToolContext, ToolDef
from boxagent.tools.adapters.copilot_sdk import _convert


async def test_failed_tool_uses_supported_failure_result_type():
    async def fail(_arguments, _context):
        raise RuntimeError("tool failed")

    tool = _convert(ToolDef(
        name="failing_tool",
        group="base",
        description="Always fails",
        schema={},
        handler=fail,
    ), ToolContext(bot_name="bot", chat_id="chat"))

    result = await tool.handler(ToolInvocation(arguments={}))

    assert result.result_type == "failure"
    assert result.error == "tool failed"
