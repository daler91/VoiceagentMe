"""Noticing that the agent has gone deaf, blank, or mute, and doing something about it.

A live conversation leans on three outside services: speech-to-text to hear, Claude to
think, text-to-speech to speak. Any of them can fail mid-call: a key expires, a provider
has an outage, a request hangs. Left alone, the caller just gets silence.

`CallHealth` watches the frames moving between the pipeline's stages. It's a Pipecat
observer, not a stage, so a stage that's stuck can't block it. It keeps a count of
failures in a row for each part:

    hear    speech-to-text reported an error
    think   Claude reported an error, timed out, or hadn't answered in time
    speak   text-to-speech reported an error, or text went in and no sound came out

A part that works again (a transcript arrives, Claude answers, audio plays) clears its
count. What a failure leads to is up to the conversation type (agent/conversations: Trouble):

    a call        The first failure: ask the caller to say it again. A second in a row,
                  or a service that reports it can't work at all: end the call, so the
                  channel can do better by the caller. The phone line offers voicemail.
    a voice chat  Carry on and tell your client, so you can type what to say instead.

Why it ended is left in `session.failure`, in words you can act on. It reaches the call
record, your notification, and the client (`{"type": "error", ...}` on the audio bridge).
"""

from __future__ import annotations

import asyncio
import time

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    EndWorkerFrame,
    ErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallsStartedFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMTextFrame,
    LLMThoughtStartFrame,
    LLMThoughtTextFrame,
    OutputTransportMessageUrgentFrame,
    StopFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.utils.errors import ErrorCategory

from ..agent.conversations import Trouble
from ..agent.session import CallSession

HEAR, THINK, SPEAK = "hear", "think", "speak"

WHAT = {
    HEAR: "Speech-to-text isn't working, so the agent can't hear",
    THINK: "Claude isn't answering",
    SPEAK: "Text-to-speech isn't working, so the agent can't speak",
}
WHY = {
    ErrorCategory.AUTHENTICATION: "its API key was rejected",
    ErrorCategory.AUTHORIZATION: "its API key isn't allowed to do this",
    ErrorCategory.INVALID_REQUEST: "it rejected the request",
    ErrorCategory.RATE_LIMIT: "it's rate limited",
    ErrorCategory.QUOTA: "the account is out of quota or credit",
    ErrorCategory.CONNECTIVITY: "it couldn't be reached",
    ErrorCategory.SERVER: "the service is having problems",
}

# Once text reaches text-to-speech, sound should follow about this soon.
SOUND_WITHIN_SECONDS = 6.0
# One failure often shows up as several errors. Within this window they count once.
SAME_FAILURE_SECONDS = 1.5
# How long the goodbye gets before the conversation is cut off regardless: this long to
# start, plus the time it takes to say.
LAST_WORDS_SECONDS = 6.0
SPOKEN_CHARACTERS_PER_SECOND = 12


def client_error(message: str, *, fatal: bool) -> OutputTransportMessageUrgentFrame:
    """A message telling the client something went wrong. Channels whose wire can't carry
    it (a phone line) drop it in their serializer."""
    return OutputTransportMessageUrgentFrame(message={"type": "error", "message": message, "fatal": fatal})


class CallHealth(BaseObserver):
    def __init__(
        self,
        session: CallSession,
        trouble: Trouble,
        *,
        hear: FrameProcessor,
        think: FrameProcessor,
        speak: FrameProcessor,
        hand_off: bool = False,
    ):
        # Every push is observed, not just each frame's first: what matters here is which
        # stage a frame came from and which one it reached.
        super().__init__(observe_every_push=True)
        self.session = session
        self.trouble = trouble
        self._parts = {hear: HEAR, think: THINK, speak: SPEAK}
        self._hear, self._think, self._speak = hear, think, speak
        # The channel takes over a conversation that fails (voicemail), so no goodbye here.
        self._hand_off = hand_off
        self._worker: PipelineWorker | None = None
        self._failures = {HEAR: 0, THINK: 0, SPEAK: 0}
        self._failed_at: dict[str, float] = {}
        self._broken: set[str] = set()
        self._waits: dict[str, asyncio.Task] = {}
        self._errors_seen: set[int] = set()
        self._speaking = False
        self._has_spoken = False
        self._over = False
        self._closed = asyncio.Event()  # set once the pipeline has stopped
        self._jobs: set[asyncio.Task] = set()

    def attach(self, worker: PipelineWorker) -> None:
        self._worker = worker

    def close(self) -> None:
        """The conversation is over: stop watching."""
        self._over = True
        self._closed.set()
        for part in list(self._waits):
            self._stop_waiting(part)

    # --- watching ------------------------------------------------------------------------

    async def on_push_frame(self, data: FramePushed):
        if self._over:
            return
        frame, source, destination = data.frame, data.source, data.destination

        if isinstance(frame, ErrorFrame):
            self._error(frame, source)
        elif isinstance(frame, (EndFrame, CancelFrame, StopFrame)):
            self.close()
        elif not data.first_push:
            # The moments below happen once, when the frame is first pushed. The same frame
            # then travels on through every stage, and by the time it has, the conversation
            # may have moved on: an interruption still making its way down the pipeline
            # mustn't cancel the wait for the answer to the turn that followed it.
            pass
        elif isinstance(frame, InterruptionFrame):
            # They started talking: whatever was about to be said is dropped, and their
            # next turn starts the clock again.
            self._stop_waiting(THINK)
            self._stop_waiting(SPEAK)
        elif isinstance(frame, BotStartedSpeakingFrame):
            self._speaking = self._has_spoken = True
            self._works(SPEAK)
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._speaking = False

        # One push can matter twice: Claude's text leaving it is also text reaching the voice.
        if source is self._hear and isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)):
            self._works(HEAR)
        if destination is self._think and isinstance(frame, LLMContextFrame):
            self._wait_for(THINK, self.trouble.answer_seconds)  # Claude was just asked for an answer
        if source is self._think:
            if isinstance(frame, (LLMThoughtStartFrame, LLMThoughtTextFrame)):
                self._wait_for(THINK, self.trouble.answer_seconds)  # working on it: keep waiting
            elif isinstance(frame, (LLMTextFrame, FunctionCallsStartedFrame, FunctionCallInProgressFrame)):
                self._works(THINK)
        if destination is self._speak and isinstance(frame, (LLMTextFrame, TTSSpeakFrame)):
            # While it's already talking, new text just joins the queue, so there's no
            # telling when its sound is due.
            spoken = frame.text.strip() and not getattr(frame, "skip_tts", False)
            if spoken and not self._speaking and SPEAK not in self._waits:
                self._wait_for(SPEAK, SOUND_WITHIN_SECONDS)

    def timed_out(self) -> None:
        """Claude's request timed out. (Pipecat reports that as an event, not an error.)"""
        self._failed(THINK, "the request timed out")

    def _error(self, frame: ErrorFrame, source: FrameProcessor) -> None:
        # An error travels up through every stage; handle it once.
        if frame.id in self._errors_seen:
            return
        self._errors_seen.add(frame.id)
        processor = frame.processor or source
        part = self._parts.get(processor)
        if part is None:
            # Not one of the three services. Pipecat has logged it, and if it leaves the
            # caller in silence, the waits above notice.
            return
        why = WHY.get(frame.category, "")
        if processor.is_usable:
            self._failed(part, why)
        else:
            self._cannot_work(part, why)  # it has given up: this won't fix itself

    def _wait_for(self, part: str, seconds: float) -> None:
        self._stop_waiting(part)
        if seconds > 0 and not self._over:
            self._waits[part] = asyncio.create_task(self._wait(part, seconds))

    async def _wait(self, part: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self._waits.pop(part, None)
        self._failed(part, f"nothing after {seconds:g} seconds")

    def _stop_waiting(self, part: str) -> None:
        if task := self._waits.pop(part, None):
            task.cancel()

    def _works(self, part: str) -> None:
        self._failures[part] = 0
        # Whatever fails after this is a new failure, however soon it comes.
        self._failed_at.pop(part, None)
        self._stop_waiting(part)

    # --- deciding ------------------------------------------------------------------------

    def _failed(self, part: str, why: str = "") -> None:
        """One failure the part might recover from."""
        now = time.monotonic()
        if self._over or now - self._failed_at.get(part, float("-inf")) < SAME_FAILURE_SECONDS:
            return
        self._failed_at[part] = now
        self._failures[part] += 1
        self._stop_waiting(part)
        reason = _reason(part, why)
        logger.warning(f"Call {self.session.id}: {reason} (failure {self._failures[part]} in a row)")

        limit = self.trouble.give_up_after
        if limit and self._failures[part] >= limit:
            self._give_up(reason)
        elif limit:
            if part == HEAR:
                return  # nothing was necessarily said; the service reconnects on its own
            # Saying something gets the conversation moving, and shows whether the voice works.
            greeting_lost = part == SPEAK and not self._has_spoken and self.session.greeting
            line = self.session.greeting if greeting_lost else self.trouble.retry_line
            if line:
                self._do(self._queue(TTSSpeakFrame(line)))
        elif part != HEAR or self._failures[part] == 1:
            self._do(self._queue(client_error(reason, fatal=False)))

    def _cannot_work(self, part: str, why: str = "") -> None:
        """The part has reported that it can't do its job any more."""
        if self._over or part in self._broken:
            return
        self._broken.add(part)
        self._stop_waiting(part)
        reason = _reason(part, why)
        # Without a voice there's no conversation of any kind. Otherwise a conversation
        # that carries on through trouble still can: its owner can type.
        if self.trouble.give_up_after or part == SPEAK:
            self._give_up(reason)
        else:
            logger.error(f"Call {self.session.id}: {reason}")
            self._do(self._queue(client_error(reason, fatal=False)))

    def _give_up(self, reason: str) -> None:
        self._over = True
        for part in list(self._waits):
            self._stop_waiting(part)
        self.session.fail(reason)
        logger.error(f"Call {self.session.id} can't go on: {reason}")
        self._do(self._end(reason))

    # --- acting --------------------------------------------------------------------------
    # Always from a task of its own: this object is called from inside the pipeline, which
    # these actions are about to end.

    def _do(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    async def _queue(self, *frames) -> None:
        if self._worker and not self._worker.has_finished():
            await self._worker.queue_frames(frames)

    async def _end(self, reason: str) -> None:
        worker = self._worker
        if worker is None or worker.has_finished():
            return
        await self._queue(client_error(reason, fatal=True))
        goodbye = "" if self._hand_off else self.trouble.goodbye
        voice_works = SPEAK not in self._broken and not self._failures[SPEAK]
        if goodbye and voice_works:
            await self._queue(TTSSpeakFrame(goodbye, append_to_context=False), EndWorkerFrame(reason="failure"))
            # The pipeline now ends by itself once the goodbye has played. If the goodbye
            # is stuck behind whatever broke, don't hold the line for it.
            try:
                patience = LAST_WORDS_SECONDS + len(goodbye) / SPOKEN_CHARACTERS_PER_SECOND
                await asyncio.wait_for(self._closed.wait(), patience)
            except TimeoutError:
                pass
        if not worker.has_finished():
            await worker.cancel(reason="failure")


def _reason(part: str, why: str) -> str:
    return f"{WHAT[part]} ({why})" if why else WHAT[part]
