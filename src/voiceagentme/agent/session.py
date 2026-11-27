"""One call: who it's with, what the agent may know on it, and what happened."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from typing import Any

from ..config import Settings
from ..knowledge.store import KnowledgeBase
from .callers import CallerIdentity
from .prompt import build_call_context, build_greeting, build_system_prompt
from .tools import ToolSpec, tools_for

RETRIEVED_TAG = "<retrieved_notes>"


class ToolError(Exception):
    """A tool call the agent can't do; the message goes back to the model."""


@dataclass
class TakenMessage:
    caller_name: str
    message: str
    callback_number: str
    urgency: str
    taken_at: datetime


class CallSession:
    def __init__(
        self,
        settings: Settings,
        kb: KnowledgeBase,
        caller: CallerIdentity,
        *,
        call_id: str | None = None,
        transfer_available: bool = False,
        now: datetime | None = None,
    ):
        self.settings = settings
        self.kb = kb
        self.caller = caller
        self.id = call_id or uuid.uuid4().hex[:12]
        self.started_at = datetime.now(UTC)
        self.ended_at: datetime | None = None

        view = kb.view(caller.tier)
        self.mode = view.mode
        self.system_prompt = build_system_prompt(settings, view)
        self.tools: list[ToolSpec] = tools_for(view.mode)
        self.transfer_available = transfer_available and bool(settings.owner.transfer_number)
        self.call_context = build_call_context(settings, caller, transfer_available=self.transfer_available, now=now)
        self.greeting = build_greeting(settings, caller)

        self.messages: list[TakenMessage] = []
        self.transcript: list[tuple[str, str]] = []
        self.outcome = "caller hung up"
        self.transfer_to: str | None = None
        self._injected_chunks: set[int] = set()

    def tool(self, name: str) -> ToolSpec:
        for spec in self.tools:
            if spec.name == name:
                return spec
        raise ToolError(f"There is no tool named {name}.")

    # --- knowledge -------------------------------------------------------------------

    def lookup(self, query: str) -> str:
        chunks = self.kb.search(query, self.caller.tier, k=self.settings.knowledge.retrieve_k)
        if not chunks:
            return "Your notes don't cover that."
        return "\n\n".join(c.render() for c in chunks)

    def retrieval_note(self, utterance: str) -> str | None:
        """Excerpts to add to a caller turn in retrieval mode, skipping ones already added."""
        if self.mode != "retrieval" or not self.settings.knowledge.auto_retrieve or not utterance.strip():
            return None
        fresh = [
            c
            for c in self.kb.search(utterance, self.caller.tier, k=self.settings.knowledge.retrieve_k)
            if c.id not in self._injected_chunks
        ]
        if not fresh:
            return None
        self._injected_chunks.update(c.id for c in fresh)
        body = "\n\n".join(c.render() for c in fresh)
        return f"{RETRIEVED_TAG}\n{body}\n</retrieved_notes>"

    # --- tool actions ------------------------------------------------------------------

    def take_message(self, args: dict[str, Any]) -> TakenMessage:
        args = self.tool("take_message").validate(args)
        message = TakenMessage(
            caller_name=(args.get("caller_name") or self.caller.name or "Unknown caller").strip(),
            message=args["message"].strip(),
            callback_number=(args.get("callback_number") or self.caller.caller_id or "").strip(),
            urgency=args.get("urgency", "normal"),
            taken_at=datetime.now(UTC),
        )
        self.messages.append(message)
        return message

    def end(self, args: dict[str, Any]) -> str:
        args = self.tool("end_call").validate(args)
        self.outcome = "ended by the agent"
        return args["goodbye"].strip()

    def transfer(self, args: dict[str, Any]) -> str:
        """Returns the line to say before transferring. Raises ToolError if not allowed."""
        args = self.tool("transfer_call").validate(args)
        if not self.transfer_available:
            raise ToolError("Transfer isn't available on this call. Offer to take a message instead.")
        if not self.caller.allow_transfer:
            raise ToolError("This caller can't be transferred. Take a message and mark it urgent if it is.")
        self.transfer_to = self.settings.owner.transfer_number
        self.outcome = f"transferred to the real you ({args['reason'].strip()})"
        return args["message_to_caller"].strip()

    def finish(self, transcript: list[tuple[str, str]]) -> None:
        self.transcript = transcript
        self.ended_at = datetime.now(UTC)

    @property
    def duration_seconds(self) -> int:
        end = self.ended_at or datetime.now(UTC)
        return int((end - self.started_at).total_seconds())


def transcript_from_messages(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Caller/agent lines from a conversation, without call context or retrieved notes.

    Accepts both Pipecat's context messages and Anthropic-format messages.
    """
    lines: list[tuple[str, str]] = []
    for msg in messages:
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content")
        parts = [content] if isinstance(content, str) else [
            _part_text(p) for p in (content or []) if _part_text(p) is not None
        ]
        for text in parts:
            text = (text or "").strip()
            if not text or text.startswith(("<call_context>", RETRIEVED_TAG)) or text == ".":
                continue
            lines.append(("caller" if role == "user" else "agent", text))
    return lines


def _part_text(part: Any) -> str | None:
    if isinstance(part, dict):
        return part.get("text") if part.get("type") == "text" else None
    if getattr(part, "type", None) == "text":
        return getattr(part, "text", None)
    return None
