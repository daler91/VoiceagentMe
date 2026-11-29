"""Conversation types: what kind of exchange the agent is in.

A phone call and a group voice chat need different instructions, different tools, and
different manners. Each type is one object that answers those questions in one place:

    persona             the system prompt for this kind of conversation
    tools               what the agent can do in it
    call_context()      what it's told about this particular conversation
    greeting()          what it says first, if anything
    listening()         when speech counts as addressed to it (the voice layer acts on this)
    trouble()           what to do when the agent can't hear, think, or speak
    keeps_transcript()  whether what was said is kept afterwards

Everything else (the text chat, the voice pipeline, the channels) asks the conversation
type instead of checking which one it is. To add a type, subclass `Conversation` in a new
module and add it to KINDS in __init__.py. See docs/extending.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...config import Settings
from ...knowledge.store import TierView
from ...knowledge.tiers import Tier
from ..callers import CallerIdentity, simulated_caller
from ..prompt import (
    CHANNEL_LABEL,
    STYLE_NOTE,
    TIER_MEANING,
    core_rules,
    local_time,
    render_knowledge,
)
from ..tools.base import Tool
from ..tools.notes import LOOKUP_ABOUT_ME

if TYPE_CHECKING:
    from ..session import CallSession


@dataclass(frozen=True)
class Listening:
    """When the agent should treat speech as addressed to it.

    Plain data, so this layer needs no audio code: voice/turns.py turns it into a pipeline.
    """

    # Answer only when one of these names is said. Empty: everything said is for the agent.
    wake_names: tuple[str, ...] = ()
    # After being addressed, keep listening this long for follow-ups that don't use the name.
    follow_up_seconds: float = 0.0
    # Tell speakers apart in what the agent hears ("person 1: ...").
    label_speakers: bool = False
    # Ask "are you still there?" after this much silence, then hang up. 0 = never.
    idle_seconds: float = 0.0
    # End the conversation after this long. 0 = no limit.
    max_minutes: float = 0.0


@dataclass(frozen=True)
class Trouble:
    """What to do when the agent can't hear, think, or speak: a provider is down, say.

    Plain data, like Listening. voice/health.py watches the conversation and acts on it.
    The default suits a conversation where silence is fine and the client is the owner's
    own: carry on, and tell the client what's wrong.
    """

    # No answer this long after the other side stops talking counts as a failure.
    # 0 = staying silent can be the answer.
    answer_seconds: float = 0.0
    # Said after one failure, to get the conversation going again. Empty: say nothing.
    retry_line: str = ""
    # End the conversation after this many failures in a row. 0 = never.
    give_up_after: int = 0
    # Said before ending, if the voice still works and the channel has nowhere better to
    # send the caller (a phone line goes to voicemail instead).
    goodbye: str = ""


class Conversation:
    """Base class. A subclass sets the attributes and overrides what differs."""

    name: str = ""
    # The system prompt template. Placeholders: {name}, {first}, {style}, {knowledge},
    # {tool_notes}, {quiet}, every key of prompt.CORE_RULES, and whatever prompt_extras() adds.
    persona: str = ""
    # Every tool this type can offer, in a fixed order. Each tool's own `enabled` check
    # decides whether a given setup has it (calendar connected, code word set, ...).
    # Searching your notes isn't listed here: every type gets it, see enabled_tools().
    tools: tuple[Tool, ...] = ()
    # Wording for the shared rules: who the notes were filtered for, and what limits sharing.
    audience: str = "this caller"
    bounds: str = "the call context"
    # Wording for the call context.
    context_source: str = "This comes from the phone system, not from the caller."
    who_label: str = "Caller"
    # A reply of exactly this means "say nothing". None: the agent always answers.
    quiet_marker: str | None = None
    # Write a record afterwards even if nothing was said or noted.
    always_recorded: bool = True
    # Whether the channel tells the agent who it's talking to (a phone number, a Discord
    # account). False when it can't know, as with everyone mixed together in a voice chat.
    identifies_caller: bool = True

    # --- the cached part: tools and system prompt ----------------------------------------

    def enabled_tools(self, session: CallSession) -> list[Tool]:
        # When your notes are too big for the prompt, its "About you" section tells the
        # agent to search them. That section is shared by every type, so the search tool
        # is too: a type can't end up told to use a tool it doesn't have.
        tools: dict[str, Tool] = {}
        for tool in (LOOKUP_ABOUT_ME, *self.tools):
            if tool.enabled(session):
                tools.setdefault(tool.name, tool)
        return list(tools.values())

    def system_prompt(self, settings: Settings, view: TierView, tools: list[Tool]) -> str:
        owner = settings.owner
        first = owner.first_name
        style = owner.speaking_style.strip()
        values = {
            "name": owner.name,
            "first": first,
            "style": STYLE_NOTE.format(first=first, style=style) if style else "",
            "knowledge": render_knowledge(view),
            "tool_notes": "".join(f"\n- {tool.guidance}" for tool in tools if tool.guidance),
            "quiet": self.quiet_marker or "",
            **core_rules(first=first, audience=self.audience, bounds=self.bounds),
            **self.prompt_extras(settings),
        }
        return self.persona.format(**values)

    def prompt_extras(self, settings: Settings) -> dict[str, str]:
        """Values for any placeholders of its own that this type's persona uses."""
        return {}

    # --- per conversation: context and greeting ------------------------------------------

    def call_context(self, session: CallSession) -> str:
        """What the agent is told about this conversation. Sent as the first message."""
        caller = session.caller
        now = session.now()
        lines = [
            "<call_context>",
            self.context_source,
            f"Channel: {CHANNEL_LABEL.get(caller.channel, caller.channel)}",
            f"{self.who_label}: {caller.display}",
            self.access_line(caller),
        ]
        if caller.tier_note:
            lines.append(f"Note: {caller.tier_note}")
        if caller.notes:
            lines.append(f"Your instructions for calls from this person: {caller.notes}")
        lines.append(f"Your local time: {local_time(session.settings.owner.timezone, now)}")
        lines.extend(self.context_lines(session))
        if session.live:  # status, schedule, call history: filtered for this caller
            lines.extend(session.live.lines_for(caller, now))
        lines.append("</call_context>")
        return "\n".join(lines)

    def access_line(self, caller: CallerIdentity) -> str:
        return f"Access level: {TIER_MEANING[caller.tier]}"

    def context_lines(self, session: CallSession) -> list[str]:
        """Extra context lines for this type of conversation."""
        return []

    def greeting(self, settings: Settings, caller: CallerIdentity) -> str:
        """The agent's first words. Empty: it waits to be spoken to."""
        return ""

    def test_caller(self, settings: Settings, tier: Tier | None = None) -> CallerIdentity:
        """A stand-in for the other side, for trying this type out in the terminal."""
        return simulated_caller(tier or Tier.TRUSTED, channel="text")

    # --- behavior --------------------------------------------------------------------------

    def listening(self, settings: Settings) -> Listening:
        return Listening()

    def trouble(self, settings: Settings) -> Trouble:
        return Trouble()

    def keeps_transcript(self, settings: Settings) -> bool:
        return True

    def __repr__(self) -> str:
        return f"<Conversation {self.name}>"
