"""Stand-ins for speech-to-text, Claude, and text-to-speech that a test can tell to misbehave,
and a test's end of a conversation on the audio bridge."""

import json
import threading
import time

from pipecat.frames.frames import (
    InputAudioRawFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.utils.errors import ErrorCategory
from pipecat.utils.time import time_now_iso8601
from test_channels import FakeLLM, FakeTTS, PassThrough

QUIET = b"\x00\x00" * 320  # 20 ms of silence at 16 kHz


class Ear(PassThrough):
    """Speech-to-text. `hears()` and `fails()` take effect on the next audio that arrives."""

    def __init__(self):
        super().__init__()
        self._cued: list[tuple[str, object]] = []

    def hears(self, text: str = "hello there") -> None:
        self._cued.append(("text", text))

    def fails(self, *, for_good: bool = False) -> None:
        self._cued.append(("error", for_good))

    async def process_frame(self, frame, direction):
        await FrameProcessor.process_frame(self, frame, direction)
        if isinstance(frame, InputAudioRawFrame) and self._cued:
            kind, value = self._cued.pop(0)
            if kind == "text":
                await self.push_frame(TranscriptionFrame(value, "caller", time_now_iso8601()))
            else:
                await self.push_error("connection error: the line dropped", force_treat_as_permanent=bool(value))
        await self.push_frame(frame, direction)


class Brain(FakeLLM):
    """Claude. Each time it's asked for an answer it does the next thing in its script:
    "answer", "error", "rejected" (a bad API key), "timeout", or "hang". Then it answers."""

    def __init__(self, *script: str):
        super().__init__()
        self.script = list(script)
        self.asked = 0

    async def process_frame(self, frame, direction):
        await FrameProcessor.process_frame(self, frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        self.asked += 1
        step = self.script.pop(0) if self.script else "answer"
        if step == "answer":
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMTextFrame("Sure thing."))
            await self.push_frame(LLMFullResponseEndFrame())
        elif step == "error":
            await self.push_error("Unknown error occurred: Overloaded")
        elif step == "rejected":
            await self.push_error("Unknown error occurred: invalid x-api-key", category=ErrorCategory.AUTHENTICATION)
        elif step == "timeout":
            await self._call_event_handler("on_completion_timeout")
        # "hang": nothing comes back


class Voice(FakeTTS):
    """Text-to-speech. Each line it's given does the next thing in its script: "ok", "error",
    "dead" (it won't work again), or "mute" (no error, but no sound). Then it speaks."""

    def __init__(self, *script: str):
        super().__init__()
        self.script = list(script)
        self.said: list[str] = []

    async def run_tts(self, text, context_id):
        step = self.script.pop(0) if self.script else "ok"
        self.said.append(text)
        if step == "error":
            await self.push_error("Error: the voice isn't available right now")
        elif step == "dead":
            await self.push_error("Error: the voice service hung up for good", force_treat_as_permanent=True)
        elif step == "ok":
            samples = int(self.sample_rate * 0.05) * max(1, len(text.split()))
            yield TTSAudioRawFrame(audio=b"\x00\x00" * samples, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)


class Line:
    """The test's end of a conversation on the audio bridge: everything the agent sends is
    collected as it arrives, so a test can wait for what it expects."""

    def __init__(self, ws, *, tick=None):
        self.ws = ws
        self._tick = tick or (lambda: ws.send_bytes(QUIET))  # how this kind of line carries audio
        self.messages: list[dict] = []
        self.audio = 0  # bytes of the agent's voice received
        self.audio_before: dict[str, int] = {}  # ...and how much of it had arrived before each kind of message
        self.closed: int | None = None  # the close code, once the agent has hung up
        self.reason = ""
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while True:
            try:
                message = self.ws.receive()
            except Exception:
                self.closed = self.closed or 1006
                return
            if message["type"] == "websocket.close":
                self.closed, self.reason = message.get("code", 1000), message.get("reason", "")
                return
            if message.get("text") is not None:
                parsed = json.loads(message["text"])
                self.audio_before.setdefault(parsed.get("type") or parsed.get("event"), self.audio)
                self.messages.append(parsed)
            elif message.get("bytes") is not None:
                self.audio += len(message["bytes"])

    def tick(self) -> None:
        """A moment of the caller's audio, which is what makes the fake ear act."""
        self._tick()

    def wait(self, condition, what: str = "", timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError(f"Timed out waiting for {what or 'a condition'}. Got: {self.messages}, closed={self.closed}")
            time.sleep(0.01)

    def wait_closed(self, timeout: float = 10.0) -> None:
        self.wait(lambda: self.closed is not None, "the agent to hang up", timeout)

    def of_type(self, kind: str) -> list[dict]:
        return [m for m in self.messages if m.get("type") == kind]
