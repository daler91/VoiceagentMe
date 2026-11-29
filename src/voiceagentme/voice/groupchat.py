"""Group voice chats: the pipeline stages for speaking in a channel full of people.

Most of what's said in a group chat isn't for the agent, so these stages are added when a
conversation type asks to be addressed by name (see turns.py: AddressedByName):

  - Pipecat's wake-phrase strategy only starts a turn when someone says your name, then
    keeps listening for follow-ups for a while. Side chatter neither triggers a reply nor
    cuts the agent off mid-sentence.
  - That strategy drops whatever was said before your name, so OverheardLog keeps its own
    rolling log of the chat, and ChatGate hands the recent part to the model as <overheard>.
  - In the follow-up window, the model may decide something wasn't for it and answer with
    the conversation type's quiet marker; QuietFilter makes sure that's never spoken.
  - VoiceChatControls is flipped from the owner's client: auto-answer on or off.
  - Both filters send transcript lines to the client, so you can see what's said and what
    the agent said for you.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..agent.conversations.voice_chat import QUIET

OVERHEARD_TAG = "<overheard>"


@dataclass
class VoiceChatControls:
    """Settings the owner's client can change mid-session."""

    auto_answer: bool = True


class Overheard:
    """A rolling log of what's been said in the chat."""

    def __init__(self, max_lines: int = 30, max_age_seconds: float = 300.0):
        self._lines: deque[tuple[float, str]] = deque(maxlen=max_lines)
        self._max_age = max_age_seconds
        self._seen_until = 0.0

    def add(self, text: str, now: float | None = None) -> None:
        self._lines.append((now if now is not None else time.monotonic(), text))

    def take_unseen(self, exclude: str = "", now: float | None = None) -> list[str]:
        """Lines not yet shown to the model, oldest first, minus the ones in `exclude`."""
        now = now if now is not None else time.monotonic()
        lines = [
            text
            for stamp, text in self._lines
            if stamp > self._seen_until and now - stamp <= self._max_age and text not in exclude
        ]
        if self._lines:
            self._seen_until = self._lines[-1][0]
        return lines


def transcript_message(role: str, text: str) -> OutputTransportMessageUrgentFrame:
    return OutputTransportMessageUrgentFrame(message={"type": "transcript", "role": role, "text": text})


class OverheardLog(FrameProcessor):
    """Records every final transcription (before the wake strategy can drop it)."""

    def __init__(self, overheard: Overheard, *, send_transcripts: bool = True):
        super().__init__()
        self._overheard = overheard
        self._send_transcripts = send_transcripts

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and frame.text.strip():
            text = frame.text.strip()
            self._overheard.add(text)
            if self._send_transcripts:
                await self.push_frame(transcript_message("chat", text))
        await self.push_frame(frame, direction)


class ChatGate(FrameProcessor):
    """Between the user aggregator and the LLM: adds context, honors auto-answer, trims history."""

    def __init__(self, overheard: Overheard, controls: VoiceChatControls, *, max_messages: int = 60):
        super().__init__()
        self._overheard = overheard
        self._controls = controls
        self._max_messages = max_messages

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
            if not self._controls.auto_answer:
                return  # auto-answer is off: hold the turn, the model doesn't run
            messages = frame.context.get_messages()
            current = last_utterance(messages)
            earlier = self._overheard.take_unseen(exclude=current)
            if earlier:
                lines = "\n".join(f"- {line}" for line in earlier)
                frame.context.add_message(
                    {
                        "role": "user",
                        "content": f"{OVERHEARD_TAG}\nSaid in the chat just before this, oldest first "
                        f"(not necessarily to you):\n{lines}\n</overheard>",
                    }
                )
            trimmed = trim_history(frame.context.get_messages(), self._max_messages)
            if trimmed is not None:
                frame.context.set_messages(trimmed)
        await self.push_frame(frame, direction)


class QuietFilter(FrameProcessor):
    """Between the LLM and TTS: drops replies that are just the quiet marker, reports what was said."""

    def __init__(self, marker: str = QUIET, *, send_transcripts: bool = True):
        super().__init__()
        self._marker = marker.lower()
        self._send_transcripts = send_transcripts
        self._reset()

    def _reset(self) -> None:
        self._state = "idle"  # deciding -> speaking | dropping
        self._buffer = ""
        self._spoken: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, InterruptionFrame):
            self._reset()
        elif isinstance(frame, LLMFullResponseStartFrame):
            self._reset()
            self._state = "deciding"
        elif isinstance(frame, LLMTextFrame):
            await self._text(frame)
            return
        elif isinstance(frame, LLMFullResponseEndFrame):
            pending = self._buffer.strip().lower()
            # A reply that ends partway into the marker (or is it) stays unspoken.
            if self._state == "deciding" and pending and not self._is_quiet(pending) and not self._marker.startswith(pending):
                await self._flush()
            if self._spoken and self._send_transcripts:
                await self.push_frame(transcript_message("you", "".join(self._spoken).strip()))
            self._reset()
        await self.push_frame(frame, direction)

    async def _text(self, frame: LLMTextFrame) -> None:
        if self._state == "dropping":
            return
        if self._state != "deciding":  # speaking, or text outside a response
            self._spoken.append(frame.text)
            await self.push_frame(frame)
            return
        self._buffer += frame.text
        probe = self._buffer.lstrip().lower()
        if self._is_quiet(probe):
            self._state = "dropping"
        elif not self._marker.startswith(probe):
            await self._flush()

    def _is_quiet(self, text: str) -> bool:
        return text.strip().lower().startswith(self._marker)

    async def _flush(self) -> None:
        self._state = "speaking"
        self._spoken.append(self._buffer)
        await self.push_frame(LLMTextFrame(text=self._buffer))
        self._buffer = ""


def trim_history(messages: list, max_messages: int) -> list | None:
    """Once the conversation passes max_messages, keep the call context and the newest half.

    Trimming in big steps means the cached conversation prefix only breaks occasionally,
    not on every turn. Returns None when nothing needs trimming. The kept part always
    starts on a user turn, never on a tool result without its tool call.
    """
    if len(messages) <= max_messages + 1:
        return None
    for cut in range(len(messages) - max(2, max_messages // 2), len(messages)):
        message = messages[cut]
        if isinstance(message, dict) and message.get("role") == "user":
            return [messages[0], *messages[cut:]]
    return None


def last_utterance(messages: list) -> str:
    """The latest thing actually said, skipping notes the agent added (<overheard>, excerpts)."""
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        text = content if isinstance(content, str) else " ".join(
            p.get("text", "") for p in content or [] if isinstance(p, dict) and p.get("type") == "text"
        )
        if text.lstrip().startswith((OVERHEARD_TAG, "<retrieved_notes>")):
            continue
        return text
    return ""
