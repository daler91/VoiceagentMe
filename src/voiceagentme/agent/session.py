"""One conversation: who it's with, what the agent may know in it, and what happened.

The session holds the state. What kind of conversation it is (a call, a group voice chat)
decides the prompt, the tools, and the manners: see agent/conversations/. Tools are run
through `run_tool`, by the text chat and the voice pipeline alike.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from loguru import logger

from ..config import Settings
from ..knowledge.store import KnowledgeBase
from .callers import CallerIdentity
from .conversations import CALL, Conversation
from .live import LiveContext, redact_code_word
from .tools import TakenMessage, Tool, ToolError, ToolOutcome
from .tools.base import run_in_background

if TYPE_CHECKING:
    from .notify import Notifier

RETRIEVED_TAG = "<retrieved_notes>"

__all__ = ["CallSession", "TakenMessage", "ToolError", "ToolOutcome", "transcript_from_messages"]


class CallSession:
    def __init__(
        self,
        settings: Settings,
        kb: KnowledgeBase,
        caller: CallerIdentity,
        *,
        kind: Conversation = CALL,
        live: LiveContext | None = None,
        notifier: Notifier | None = None,
        call_id: str | None = None,
        channel_can_transfer: bool = False,
        now: datetime | None = None,
    ):
        self.settings = settings
        self.kb = kb
        self.caller = caller
        self.kind = kind
        self.live = live
        # Who to tell about urgent messages, and who writes the record afterwards.
        # None: nobody (an unrecorded test chat).
        self.notifier = notifier
        self.id = call_id or uuid.uuid4().hex[:12]
        self.started_at = datetime.now(UTC)
        self.ended_at: datetime | None = None
        self._clock = now  # tests pin "now"; real conversations use the wall clock
        self.channel_can_transfer = channel_can_transfer
        self.run_in_background = run_in_background

        # Tools and system prompt are fixed for the whole conversation (they're the cached
        # part). If the caller is verified partway through, what they may now hear arrives
        # as a tool result instead.
        view = kb.view(caller.tier)
        self.mode = view.mode
        self.tools: list[Tool] = kind.enabled_tools(self)
        self.system_prompt = kind.system_prompt(settings, view, self.tools)
        self.call_context = kind.call_context(self)
        self.greeting = kind.greeting(settings, caller)

        self.messages: list[TakenMessage] = []
        self.transcript: list[tuple[str, str]] = []
        self.outcome = "caller hung up"
        # Set when the agent couldn't carry on: see fail().
        self.failure: str | None = None
        self.transfer_to: str | None = None
        self.code_word_failures = 0
        self.verified_by_code_word = False
        self._injected_chunks: set[int] = set()

    def now(self) -> datetime:
        return self._clock or datetime.now(UTC)

    @property
    def transfer_available(self) -> bool:
        return self.channel_can_transfer and bool(self.settings.owner.transfer_number) and self.caller.allow_transfer

    # --- tools -------------------------------------------------------------------------

    def tool(self, name: str) -> Tool:
        for tool in self.tools:
            if tool.name == name:
                return tool
        raise ToolError(f"There is no tool named {name}.")

    def has_tool(self, name: str) -> bool:
        return any(tool.name == name for tool in self.tools)

    async def run_tool(self, name: str, args: Any) -> ToolOutcome:
        """Run one of this conversation's tools and say what happened.

        Never raises. A refusal, arguments that don't fit, or a crash inside the tool all
        come back as an error outcome the model can read and recover from, so a broken
        tool can't leave a caller in silence.
        """
        try:
            tool = self.tool(name)
            args = tool.validate(args)
        except ToolError as e:
            return ToolOutcome(str(e), is_error=True)
        except ValueError as e:
            return ToolOutcome(f"Invalid input: {e}", is_error=True)
        try:
            result = tool.run(self, args)
            if inspect.isawaitable(result):
                result = await result
        except ToolError as e:
            return ToolOutcome(str(e), is_error=True)
        except Exception:
            logger.exception(f"Tool {name} failed")
            return ToolOutcome("That didn't work because of an internal error. Say you couldn't do it just now.", is_error=True)
        outcome = result if isinstance(result, ToolOutcome) else ToolOutcome(str(result))
        if outcome.background:
            self.run_in_background(outcome.background)
        return outcome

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

    # --- wrap-up -----------------------------------------------------------------------

    def fail(self, reason: str) -> None:
        """Note that the agent couldn't carry on, and why, in words the owner can act on.

        The channel decides what the caller gets instead (the phone line offers voicemail),
        and the record and the owner's notification say what went wrong. Only the first
        reason is kept: whatever follows is usually fallout from it.
        """
        if self.failure is None:
            self.failure = reason
            self.outcome = "cut short by a technical problem"

    def finish(self, transcript: list[tuple[str, str]]) -> None:
        """Close the conversation, keeping the transcript only if this kind of conversation does."""
        kept = transcript if self.kind.keeps_transcript(self.settings) else []
        code_word = self.live.code_word if self.live else None
        self.transcript = [(role, redact_code_word(text, code_word)) for role, text in kept]
        self.ended_at = datetime.now(UTC)

    @property
    def worth_recording(self) -> bool:
        """Whether there's anything to write down afterwards."""
        return self.kind.always_recorded or bool(self.transcript or self.messages)

    @property
    def duration_seconds(self) -> int:
        end = self.ended_at or datetime.now(UTC)
        return int((end - self.started_at).total_seconds())


def transcript_from_messages(messages: list[dict[str, Any]], *, quiet_marker: str | None = None) -> list[tuple[str, str]]:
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
            if not text or text.startswith(("<call_context>", RETRIEVED_TAG, "<overheard>")) or text in (".", quiet_marker):
                continue
            lines.append(("caller" if role == "user" else "agent", text))
    return lines


def _part_text(part: Any) -> str | None:
    if isinstance(part, dict):
        return part.get("text") if part.get("type") == "text" else None
    if getattr(part, "type", None) == "text":
        return getattr(part, "text", None)
    return None
