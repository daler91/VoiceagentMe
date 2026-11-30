"""Shared test helpers."""

import asyncio
import json

from voiceagentme.agent import CallSession, ToolOutcome


def use(session: CallSession, tool: str, args: dict | None = None) -> ToolOutcome:
    """Run one of the session's tools, through the same call the chat and the voice pipeline make."""
    return asyncio.run(session.run_tool(tool, args or {}))


def start_call(ws, **start) -> dict:
    """Open a conversation on the audio bridge the way a client does. Returns the agent's "ready"."""
    ws.send_text(json.dumps({"type": "start", "v": 1, **start}))
    ready = ws.receive_json()
    assert ready["type"] == "ready" and ready["v"] == 1, ready
    return ready
