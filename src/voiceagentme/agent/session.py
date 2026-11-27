"""One call: who it's with, what the agent may know on it, and what happened."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..config import Settings
from ..knowledge.chunking import estimate_tokens
from ..knowledge.sections import render_sections
from ..knowledge.store import KnowledgeBase
from ..knowledge.tiers import Tier
from .callers import STIR_VERIFIED, CallerIdentity
from .prompt import (
    TIER_MEANING,
    build_call_context,
    build_greeting,
    build_system_prompt,
)
from .tools import ToolSpec, tools_for

if TYPE_CHECKING:
    from .live import LiveContext

RETRIEVED_TAG = "<retrieved_notes>"
# Newly allowed notes sent in a code-word upgrade, at most. Beyond this the agent gets the
# distilled profile for the new tier instead.
UPGRADE_NOTES_BUDGET = 20_000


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
        live: LiveContext | None = None,
        call_id: str | None = None,
        channel_can_transfer: bool = False,
        voice_chat: bool = False,
        now: datetime | None = None,
    ):
        self.settings = settings
        self.kb = kb
        self.caller = caller
        self.live = live
        self.id = call_id or uuid.uuid4().hex[:12]
        self.started_at = datetime.now(UTC)
        self.ended_at: datetime | None = None
        self._clock = now  # tests pin "now"; real calls use the wall clock
        self.channel_can_transfer = channel_can_transfer

        # The prompt is fixed for the whole call (it's the cached part). If the caller is
        # verified mid-call, what they may now hear arrives as a tool result instead.
        view = kb.view(caller.tier)
        self.mode = view.mode
        self.voice_chat = voice_chat
        has_code_word = bool(live and live.code_word) and not voice_chat
        self.system_prompt = build_system_prompt(settings, view, code_word=has_code_word, voice_chat=voice_chat)
        self.tools: list[ToolSpec] = tools_for(
            view.mode, calendar=bool(live and live.calendar), code_word=has_code_word, voice_chat=voice_chat
        )
        extra = live.lines_for(caller, self.now()) if live else []
        if caller.capped and has_code_word:
            extra.insert(0, "If they need more than this access level allows, you can ask for the code word and check it with verify_code_word.")
        self.call_context = build_call_context(
            settings,
            caller,
            transfer_available=self.transfer_available,
            now=self.now(),
            extra=extra,
        )
        # A voice chat is already going when the agent joins: it only speaks up if you
        # configured an announcement.
        self.greeting = settings.voice_chat.announce.strip() if voice_chat else build_greeting(settings, caller)

        self.messages: list[TakenMessage] = []
        self.transcript: list[tuple[str, str]] = []
        self.outcome = "caller hung up"
        self.transfer_to: str | None = None
        self.code_word_failures = 0
        self.verified_by_code_word = False
        self._injected_chunks: set[int] = set()

    def now(self) -> datetime:
        return self._clock or datetime.now(UTC)

    @property
    def transfer_available(self) -> bool:
        return self.channel_can_transfer and bool(self.settings.owner.transfer_number) and self.caller.allow_transfer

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
        if not (self.channel_can_transfer and self.settings.owner.transfer_number):
            raise ToolError("Transfer isn't available on this call. Offer to take a message instead.")
        if not self.caller.allow_transfer:
            raise ToolError("This caller can't be transferred. Take a message and mark it urgent if it is.")
        self.transfer_to = self.settings.owner.transfer_number
        self.outcome = f"transferred to the real you ({args['reason'].strip()})"
        return args["message_to_caller"].strip()

    def check_calendar(self, args: dict[str, Any]) -> str:
        args = self.tool("check_calendar").validate(args)
        if not self.live or not self.live.calendar:
            raise ToolError("Your calendar isn't connected.")
        detail = self.live.calendar_detail(self.caller.tier)
        try:
            return self.live.calendar.check(detail, args["start_date"], int(args.get("days") or 1), self.now())
        except ValueError as e:
            raise ToolError(str(e)) from None

    def verify_code_word(self, args: dict[str, Any]) -> str:
        """Check a spoken code word on the server and, if it matches, raise the caller's tier."""
        from .live import code_word_matches

        args = self.tool("verify_code_word").validate(args)
        if not self.live or not self.live.code_word:
            raise ToolError("There's no code word set up.")
        limit = self.settings.code_word.max_attempts
        if self.code_word_failures >= limit:
            raise ToolError("Too many wrong tries on this call. Don't ask again; offer to take a message.")
        if not code_word_matches(args["code_word"], self.live.code_word):
            self.code_word_failures += 1
            left = limit - self.code_word_failures
            more = f"They can try {left} more time{'s' if left != 1 else ''}." if left else "Don't ask again."
            return f"That's not the code word. Don't reveal anything more. {more}"

        target = self._verified_identity(args.get("claimed_name", ""))
        if target is not None and target.tier.rank <= self.caller.tier.rank:
            target = None  # verification only ever raises access
        if target is None:
            return (
                "The code word is right, but there's nobody by that name who gets more access, so keep "
                "the current access level. If you don't know who they are, ask their name and check again."
            )
        old_tier = self.caller.tier
        self.caller = target
        self.verified_by_code_word = True
        return self._upgrade_briefing(old_tier)

    def _verified_identity(self, claimed_name: str) -> CallerIdentity | None:
        assert self.live is not None
        contacts = self.live.contacts()
        owner = self.settings.owner
        note = "Verified with the code word."
        if self.caller.capped:  # their number matched a contact; the code word proves it's them
            if self.caller.is_owner:
                identity = contacts.identify_owner(self.caller.channel, self.caller.caller_id, owner_name=owner.first_name, verified=True)
            else:
                identity = contacts.identify_phone(self.caller.caller_id, stir_verstat=STIR_VERIFIED, owner_name=owner.first_name)
            return replace(identity, channel=self.caller.channel, verified=True, tier_note=note)

        name = claimed_name.strip()
        if not name:
            return None
        calling_from = self.caller.caller_id or "an unknown number"
        if name.lower() in (owner.name.lower(), owner.first_name.lower()):
            identity = contacts.identify_owner(self.caller.channel, self.caller.caller_id, owner_name=owner.first_name, verified=True)
            return replace(identity, display=f"you, calling from {calling_from}", tier_note=note)
        contact = contacts.find_by_name(name)
        if contact is None or contact.tier.rank <= self.caller.tier.rank:
            return None
        identity = contacts.identify_contact(contact, channel=self.caller.channel, caller_id=self.caller.caller_id)
        return replace(identity, display=f"{identity.display}, calling from {calling_from}", tier_note=note)

    def _upgrade_briefing(self, old_tier: Tier) -> str:
        """Everything the newly verified caller may hear that the original prompt left out."""
        new_tier = self.caller.tier
        now = self.now()
        parts = [f"Verified: this is {self.caller.display}. Access level is now {TIER_MEANING[new_tier]}."]
        if self.caller.notes:
            parts.append(f"Your instructions for calls from this person: {self.caller.notes}")
        if self.transfer_available:
            parts.append("Transfer to the real you is now available for genuinely urgent matters.")

        newly_visible = [s for s in self.kb.sections if new_tier.can_see(s.tier) and not old_tier.can_see(s.tier)]
        notes = render_sections(newly_visible, new_tier)
        profile = self.kb.view(new_tier).profile.strip()
        if notes and self.mode == "full" and estimate_tokens(notes) <= UPGRADE_NOTES_BUDGET:
            parts.append(f"Notes you can now share with them:\n<notes>\n{notes}\n</notes>")
        elif profile:
            tail = (
                "Your searches and excerpts now cover everything they may hear."
                if self.mode == "retrieval"
                else "Not every detail is available on this call; offer to follow up on anything you don't know."
            )
            parts.append(f"Your briefing for this access level:\n<profile>\n{profile}\n</profile>\n{tail}")

        if self.live:
            if (status := self.live.status.for_caller(new_tier, now)) and status != self.live.status.for_caller(old_tier, now):
                parts.append(status.describe(self.live.tz, now))
            if self.live.calendar and self.live.calendar_detail(new_tier) != self.live.calendar_detail(old_tier):
                detail = self.live.calendar_detail(new_tier)
                parts.append(self.live.calendar.context_summary(detail, self.settings.calendar.context_days, now))
            if history := self.live.history_for(self.caller, now):
                parts.append(history)
        return "\n\n".join(parts)

    # --- wrap-up -----------------------------------------------------------------------

    def finish(self, transcript: list[tuple[str, str]]) -> None:
        from .live import redact_code_word

        code_word = self.live.code_word if self.live else None
        self.transcript = [(role, redact_code_word(text, code_word)) for role, text in transcript]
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
            if not text or text.startswith(("<call_context>", RETRIEVED_TAG, "<overheard>")) or text == ".":
                continue
            lines.append(("caller" if role == "user" else "agent", text))
    return lines


def _part_text(part: Any) -> str | None:
    if isinstance(part, dict):
        return part.get("text") if part.get("type") == "text" else None
    if getattr(part, "type", None) == "text":
        return getattr(part, "text", None)
    return None
