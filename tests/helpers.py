"""Shared test helpers."""

import asyncio

from voiceagentme.agent import CallSession, ToolOutcome


def use(session: CallSession, tool: str, args: dict | None = None) -> ToolOutcome:
    """Run one of the session's tools, through the same call the chat and the voice pipeline make."""
    return asyncio.run(session.run_tool(tool, args or {}))
