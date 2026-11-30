"""end_call and transfer_call: ways a call finishes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import Tool, ToolError, ToolOutcome

if TYPE_CHECKING:
    from ..session import CallSession


def _end_call(session: CallSession, args: dict[str, Any]) -> ToolOutcome:
    session.outcome = "ended by the agent"
    return ToolOutcome("Call ended.", say=args["goodbye"].strip(), ends_conversation=True)


END_CALL = Tool(
    name="end_call",
    description=(
        "Say goodbye and hang up. Use it when the conversation is finished, the caller says "
        "goodbye, or it's a sales, robocall, or scam call. Your goodbye line is spoken right "
        "before the call ends, so don't also say it in your reply."
    ),
    properties={
        "goodbye": {"type": "string", "description": "Your last line, e.g. \"Alright, talk soon!\""},
    },
    required=("goodbye",),
    run=_end_call,
)


def _transfer_call(session: CallSession, args: dict[str, Any]) -> ToolOutcome:
    if not (session.channel_can_transfer and session.settings.owner.transfer_number):
        raise ToolError("Transfer isn't available on this call. Offer to take a message instead.")
    if not session.caller.allow_transfer:
        raise ToolError("This caller can't be transferred. Take a message and mark it urgent if it is.")
    # The channel reads transfer_to once the agent's side of the call ends, and connects them.
    session.transfer_to = session.settings.owner.transfer_number
    session.outcome = f"transferred to the real you ({args['reason'].strip()})"
    return ToolOutcome("Transferring.", say=args["message_to_caller"].strip(), ends_conversation=True)


# Offered on every call, whoever is calling, so the tool list (part of the cached prompt)
# stays the same. It refuses when this caller or channel can't be transferred.
TRANSFER_CALL = Tool(
    name="transfer_call",
    description=(
        "Put the caller through to the real you on your actual phone. Only for genuinely "
        "urgent matters, and only when the call context says transfer is available. If the "
        "real you doesn't pick up, the call ends, so take a message first if it matters."
    ),
    properties={
        "reason": {"type": "string", "description": "Why this needs the real you right now."},
        "message_to_caller": {
            "type": "string",
            "description": "What to say before transferring, e.g. \"Hang on, let me put you through.\"",
        },
    },
    required=("reason", "message_to_caller"),
    run=_transfer_call,
)
