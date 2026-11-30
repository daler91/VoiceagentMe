"""Turn-taking: how the pipeline decides the agent is being spoken to.

A conversation type says what it wants as plain data (`Listening`, in the agent layer).
This module turns that into Pipecat pieces, so the pipeline never asks what kind of
conversation it's in. Two ways exist so far:

    EveryUtterance    a call: whatever the caller says is for the agent
    AddressedByName   a group chat: only speech that names you, and follow-ups to it

Each offers the same five things: options for speech-to-text, the turn settings, and the
stages to add before the turn aggregator, before the model, and after the model. A new way
of taking turns is a new class here plus a line in `turn_taking`.
"""

from __future__ import annotations

from typing import Any

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.processors.aggregators.llm_response_universal import (
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.turns.user_start.wake_phrase_user_turn_start_strategy import (
    WakePhraseUserTurnStartStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from ..agent.conversations import Listening
from .groupchat import ChatGate, Overheard, OverheardLog, QuietFilter, VoiceChatControls


class EveryUtterance:
    """A call: everything the other side says is addressed to the agent."""

    def __init__(self, listening: Listening):
        self.listening = listening

    def stt_options(self) -> dict[str, Any]:
        return {}

    def user_params(self) -> LLMUserAggregatorParams:
        return LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer(), user_idle_timeout=self.listening.idle_seconds)

    def before_aggregator(self) -> list[FrameProcessor]:
        return []

    def before_llm(self) -> list[FrameProcessor]:
        return []

    def after_llm(self) -> list[FrameProcessor]:
        return []


class AddressedByName(EveryUtterance):
    """A group chat: a turn starts only when someone says one of your names, and for a
    while afterwards. The agent also keeps a log of what it overheard, for context."""

    def __init__(
        self,
        listening: Listening,
        *,
        controls: VoiceChatControls | None = None,
        quiet_marker: str | None = None,
        max_messages: int = 60,  # older conversation is trimmed from the model's context
    ):
        super().__init__(listening)
        self.controls = controls or VoiceChatControls()
        self.quiet_marker = quiet_marker
        self.max_messages = max_messages
        self.overheard = Overheard()

    def stt_options(self) -> dict[str, Any]:
        # Boosting your names helps speech-to-text hear them right, which is what wakes the agent.
        return {"keyterms": list(self.listening.wake_names), "label_speakers": self.listening.label_speakers}

    def user_params(self) -> LLMUserAggregatorParams:
        wake = WakePhraseUserTurnStartStrategy(
            phrases=list(self.listening.wake_names), timeout=self.listening.follow_up_seconds
        )
        return LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(),
            user_idle_timeout=self.listening.idle_seconds,
            user_turn_strategies=UserTurnStrategies(start=[wake]),
        )

    def before_aggregator(self) -> list[FrameProcessor]:
        return [OverheardLog(self.overheard)]

    def before_llm(self) -> list[FrameProcessor]:
        return [ChatGate(self.overheard, self.controls, max_messages=self.max_messages)]

    def after_llm(self) -> list[FrameProcessor]:
        return [QuietFilter(self.quiet_marker)] if self.quiet_marker else []


def turn_taking(
    listening: Listening, *, controls: VoiceChatControls | None = None, quiet_marker: str | None = None
) -> EveryUtterance:
    if listening.wake_names:
        return AddressedByName(listening, controls=controls, quiet_marker=quiet_marker)
    return EveryUtterance(listening)
