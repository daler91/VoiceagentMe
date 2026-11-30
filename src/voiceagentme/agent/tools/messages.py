"""take_message: write down a message for the real you."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from .base import Tool, ToolOutcome

if TYPE_CHECKING:
    from ..session import CallSession


@dataclass
class TakenMessage:
    caller_name: str
    message: str
    callback_number: str
    urgency: str
    taken_at: datetime
    # Something to open with the message, such as a voicemail recording. Shown to you,
    # never to the agent.
    link: str = ""


def _take_message(session: CallSession, args: dict[str, Any]) -> ToolOutcome:
    message = TakenMessage(
        caller_name=(args.get("caller_name") or session.caller.name or "Unknown caller").strip(),
        message=args["message"].strip(),
        callback_number=(args.get("callback_number") or session.caller.caller_id or "").strip(),
        urgency=args["urgency"],
        taken_at=datetime.now(UTC),
    )
    session.messages.append(message)
    push = None
    if message.urgency == "urgent" and session.notifier:
        # Tell the real you now, without making the caller wait on the notification.
        push = partial(session.notifier.urgent_message, session, message)
    return ToolOutcome("Message saved. Briefly confirm that you've got it.", background=push)


TAKE_MESSAGE = Tool(
    name="take_message",
    description=(
        "Write down a message for the real you to read after the call. Use it when the caller "
        "wants to leave a message or needs something only the real you can handle. Include "
        "every detail that matters; you won't get another chance to ask."
    ),
    properties={
        "caller_name": {"type": "string", "description": "Who the message is from, as best you know."},
        "message": {
            "type": "string",
            "description": "What they want, with any names, dates, times, places, or numbers they gave.",
        },
        "callback_number": {
            "type": "string",
            "description": "A number to call them back on, if they gave one, e.g. +15551234567.",
        },
        "urgency": {
            "type": "string",
            "enum": ["low", "normal", "urgent"],
            "description": "urgent = they need the real you today; you get notified right away.",
        },
    },
    required=("message", "urgency"),
    run=_take_message,
)
