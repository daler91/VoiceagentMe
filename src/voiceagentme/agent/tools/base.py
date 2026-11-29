"""Tools: the things the agent can do during a conversation, each defined once.

A tool is what the model is told about it (name, description, arguments) together with the
function that carries it out. The text chat and the voice pipeline both run tools through
`CallSession.run_tool` and act on the `ToolOutcome` it returns, so a tool behaves the same
in the terminal as on a live call.

To add one, write the function, wrap it in a `Tool`, and list it in the conversation types
that should offer it (agent/conversations/). Nothing else changes. See docs/extending.md.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from ..session import CallSession


class ToolError(Exception):
    """Raise from a tool to refuse or fail; the message goes back to the model."""


@dataclass(frozen=True)
class ToolOutcome:
    """What a tool did. `result` goes back to the model; the rest tells the channel what to do."""

    result: str
    is_error: bool = False
    # A line said to the other side right away, word for word (a goodbye, "putting you through").
    say: str | None = None
    # After `say`, the conversation is over: the channel hangs up or hands the call off.
    ends_conversation: bool = False
    # Slow follow-up work (a push notification, an HTTP call) run off the conversation's
    # hot path, so the reply isn't held up by it.
    background: Callable[[], None] | None = None


ToolFunction = Callable[["CallSession", dict[str, Any]], "ToolOutcome | str | Awaitable[ToolOutcome | str]"]


def _always(session: CallSession) -> bool:
    return True


@dataclass(frozen=True, eq=False)
class Tool:
    name: str
    description: str  # tells the model what it does and when to use it
    properties: dict[str, Any]  # JSON-schema properties of its arguments
    required: tuple[str, ...]
    # Carries it out. Gets the session and the validated arguments; returns a ToolOutcome,
    # or just the result text. May be a plain function or an async one.
    run: ToolFunction
    # Whether this setup offers the tool at all. It may look at settings and at what's
    # connected (session.settings, session.live, session.mode), but never at who is
    # calling: the tool list is part of the cached prompt, shared by everyone on a tier.
    enabled: Callable[[CallSession], bool] = _always
    # An optional instruction added to the persona while the tool is enabled.
    guidance: str = ""
    # Voice: say a short filler ("One sec.") while this runs and the model answers.
    filler: bool = False
    # Arguments that are never echoed to the terminal or logs.
    secret_args: tuple[str, ...] = ()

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
        clean: dict[str, Any] = {}
        for key, schema in self.properties.items():
            value = args.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                if key in self.required:
                    raise ValueError(f"{self.name} needs a value for '{key}'")
                continue
            if schema.get("type") == "integer":
                if isinstance(value, str) and value.strip().isdigit():
                    value = int(value)
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError(f"'{key}' must be a whole number")
                if not schema.get("minimum", value) <= value <= schema.get("maximum", value):
                    raise ValueError(f"'{key}' must be between {schema.get('minimum')} and {schema.get('maximum')}")
            elif not isinstance(value, str):
                raise ValueError(f"'{key}' must be a string")
            if "enum" in schema and value not in schema["enum"]:
                raise ValueError(f"'{key}' must be one of {schema['enum']}")
            clean[key] = value
        return clean

    def redact(self, args: Any) -> Any:
        """The arguments with secret ones masked, for showing in the terminal or logs."""
        if not isinstance(args, dict):
            return args
        return {key: ("***" if key in self.secret_args else value) for key, value in args.items()}


def run_in_background(work: Callable[[], None]) -> None:
    """Run a tool's follow-up work on its own thread. A failure there is logged, not raised."""

    def guarded() -> None:
        try:
            work()
        except Exception:
            logger.exception("A tool's background work failed")

    # Not a daemon: a terminal chat that quits right away still gets its push sent.
    threading.Thread(target=guarded, name="voiceagentme-tool", daemon=False).start()
