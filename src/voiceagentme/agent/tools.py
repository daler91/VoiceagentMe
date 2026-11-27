"""Tool definitions, shared by the voice pipeline and the text chat.

Each channel decides how a tool *acts* (on a phone call, end_call speaks the goodbye and
hangs up; in the terminal it prints it), but the definitions live here once. The list is
deterministic per context mode, because tools are part of the cached prompt prefix.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..knowledge.store import Mode


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]

    def anthropic(self, *, eager_input_streaming: bool = False) -> dict[str, Any]:
        tool: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
            },
        }
        if eager_input_streaming:
            tool["eager_input_streaming"] = True
        return tool

    def validate(self, args: Any) -> dict[str, Any]:
        """Check model-supplied arguments; raises ValueError with a message for the model."""
        if not isinstance(args, dict):
            raise ValueError(f"{self.name} expects an object of arguments")
        for key in self.required:
            if not isinstance(args.get(key), str) or not args[key].strip():
                raise ValueError(f"{self.name} needs a non-empty string for '{key}'")
        for key, schema in self.properties.items():
            value = args.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(f"'{key}' must be a string")
            if "enum" in schema and value not in schema["enum"]:
                raise ValueError(f"'{key}' must be one of {schema['enum']}")
        return {k: v for k, v in args.items() if k in self.properties}


LOOKUP_ABOUT_ME = ToolSpec(
    name="lookup_about_me",
    description=(
        "Search your own notes about your life (work, people, plans, preferences, history) "
        "for details you don't already have in front of you. Use it before telling a caller "
        "you don't know something about yourself. Returns matching excerpts, or says the "
        "notes don't cover it."
    ),
    properties={
        "query": {
            "type": "string",
            "description": "What to look for, in a few keywords, e.g. 'brother college' or 'weekend plans'.",
        }
    },
    required=("query",),
)

TAKE_MESSAGE = ToolSpec(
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
)

END_CALL = ToolSpec(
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
)

TRANSFER_CALL = ToolSpec(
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
)


def tools_for(mode: Mode) -> list[ToolSpec]:
    tools = [TAKE_MESSAGE, END_CALL, TRANSFER_CALL]
    if mode == "retrieval":
        tools.insert(0, LOOKUP_ABOUT_ME)
    return tools
