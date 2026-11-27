"""Your computer's audio: hear the voice chat, and speak into it as your microphone.

On Windows (setup in docs/desktop.md):
  - VB-Audio Virtual Cable adds a playback device "CABLE Input" and a recording device
    "CABLE Output": whatever plays into the first comes out of the second.
  - Discord's input device is set to "CABLE Output", and the agent plays its voice into
    "CABLE Input". To Discord, that's simply your microphone.
  - The agent hears the chat by recording what plays on your headphones ("loopback").
    Discord never plays your own microphone back to you, so it doesn't hear itself.

Audio moves in 20 ms frames of 48 kHz mono 16-bit PCM, the format the bridge expects.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable

RATE = 48000
FRAME = 960  # 20 ms
DEFAULT_OUTPUT = "CABLE Input"


class AudioDeviceError(RuntimeError):
    pass


class DesktopAudio:
    def __init__(self, *, listen: str | None = None, speak_into: str | None = None):
        try:
            import soundcard
        except ImportError as e:
            raise ImportError("Desktop mode needs the desktop extra: pip install -e '.[voice,desktop]'") from e
        self._sc = soundcard
        listen_device = self._find_speaker(listen) if listen else soundcard.default_speaker()
        self.listen_name = listen_device.name
        self._output = self._find_speaker(speak_into or DEFAULT_OUTPUT)
        self.output_name = self._output.name
        if self.listen_name == self.output_name:
            raise AudioDeviceError("The agent would hear itself: --listen and --speak-into are the same device.")
        self._loopback_mic = self._loopback()  # fail now, not later in a background thread
        self.error: str | None = None  # set if a background audio thread stops
        self._out: queue.Queue[bytes] = queue.Queue()
        self._running = threading.Event()
        self._threads: list[threading.Thread] = []

    @staticmethod
    def devices() -> list[str]:
        import soundcard

        return [speaker.name for speaker in soundcard.all_speakers()]

    def _find_speaker(self, name: str):
        # Strict, case-insensitive matching. soundcard's own lookup falls back to fuzzy
        # matching, which could send the agent's voice to your speakers if the cable
        # isn't installed.
        speakers = self._sc.all_speakers()
        wanted = name.strip().lower()
        for speaker in speakers:
            if speaker.name.lower() == wanted:
                return speaker
        matches = [s for s in speakers if wanted in s.name.lower()]
        if len(matches) == 1:
            return matches[0]
        hint = " Install VB-Audio Virtual Cable (see docs/desktop.md)." if name == DEFAULT_OUTPUT else ""
        problem = "Several playback devices match" if matches else "No playback device matches"
        raise AudioDeviceError(f"{problem} {name!r}.{hint} Devices: {', '.join(s.name for s in speakers)}")

    def _loopback(self):
        for mic in self._sc.all_microphones(include_loopback=True):
            if getattr(mic, "isloopback", False) and mic.name == self.listen_name:
                return mic
        raise AudioDeviceError(f"Windows doesn't offer a loopback recording of {self.listen_name!r}.")

    def start(self, on_frame: Callable[[bytes], None]) -> None:
        """Start hearing the chat (on_frame gets 20 ms of PCM) and speaking into the cable."""
        self._running.set()
        self._threads = [
            threading.Thread(target=self._capture, args=(on_frame,), name="voiceagentme-capture", daemon=True),
            threading.Thread(target=self._playback, name="voiceagentme-playback", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def play(self, pcm: bytes) -> None:
        self._out.put(pcm)

    def clear(self) -> None:
        """Drop the agent's speech that hasn't played yet (someone talked over it)."""
        while True:
            try:
                self._out.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        self._running.clear()
        for thread in self._threads:
            thread.join(timeout=2)

    def _capture(self, on_frame: Callable[[bytes], None]) -> None:
        import numpy as np

        try:
            with self._loopback_mic.recorder(samplerate=RATE) as recorder:
                while self._running.is_set():
                    # Blocks for 20 ms of audio; during silence soundcard fills in zeros.
                    block = recorder.record(numframes=FRAME)
                    mono = block.mean(axis=1) if block.ndim == 2 else block
                    on_frame((np.clip(mono, -1.0, 1.0) * 32767).astype("<i2").tobytes())
        except Exception as e:  # e.g. the headphones were unplugged
            self.error = f"Stopped hearing the chat: {e}"

    def _playback(self) -> None:
        import numpy as np

        try:
            # A small buffer, so an interruption stops the voice within a few tens of ms.
            # With nothing queued, the device plays silence on its own.
            with self._output.player(samplerate=RATE, blocksize=FRAME) as player:
                while self._running.is_set():
                    try:
                        pcm = self._out.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    player.play(np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0)
        except Exception as e:
            self.error = f"Stopped speaking into {self.output_name}: {e}"
