"""The desktop client: your voice in group voice chats, through your own account.

It connects your computer's audio to the agent over the bridge protocol (channel
"desktop"). It hears the chat from your headphones, plays the agent's voice into the
virtual cable Discord uses as your microphone, and lets you type lines to say.

While it runs:
    any text      says it out loud in your voice
    /auto off     stops answering on its own (typed lines still work); /auto on resumes
    /stop         stops it talking right now
    /quit         leaves
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from .audio import RATE

PROTOCOL_VERSION = 1  # the bridge protocol this client speaks (see channels/bridge.py)
HELP = "Type to speak. /auto off|on (answering on its own), /stop (stop talking), /quit"
LABELS = {"chat": "chat", "you": "you, AI", "typed": "you, typed", "system": "--"}


class DesktopClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        tier: str,
        audio,
        auto_answer: bool = True,
        read_line: Callable[[], Awaitable[str]] | None = None,
        out: Callable[[str], None] = print,
    ):
        self.url = url
        self.token = token
        self.tier = tier
        self.audio = audio
        self.auto_answer = auto_answer
        self._read_line = read_line  # None: an interactive prompt (prompt_toolkit)
        self._out = out
        self._ws = None
        # Whether the current connection has worked: the agent accepted it and nothing
        # has ended it over a problem. Decides how soon to try again.
        self._healthy = False
        self._quit: asyncio.Event | None = None
        self._frames: asyncio.Queue[bytes] | None = None

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        self._quit = asyncio.Event()
        self._frames = asyncio.Queue(maxsize=50)  # one second of audio while (re)connecting
        self.audio.start(lambda pcm: loop.call_soon_threadsafe(self._enqueue, pcm))
        patch = contextlib.nullcontext()
        if self._read_line is None:
            from prompt_toolkit.patch_stdout import patch_stdout

            patch = patch_stdout()  # chat lines print above the line you're typing
        with patch:
            typing = asyncio.create_task(self._typing_loop())
            try:
                await self._connection_loop()
            finally:
                typing.cancel()
                self.audio.stop()

    # --- connection --------------------------------------------------------------------

    async def _connection_loop(self) -> None:
        delay = 1.0
        while not self._quit.is_set():
            self._healthy = False
            try:
                async with connect(self.url, max_size=None, open_timeout=10) as ws:
                    self._ws = ws
                    await ws.send(
                        json.dumps(
                            {
                                "type": "start",
                                "v": PROTOCOL_VERSION,
                                "token": self.token,
                                "channel": "desktop",
                                "sample_rate": RATE,
                                "tier": self.tier,
                                "auto_answer": self.auto_answer,
                            }
                        )
                    )
                    await self._session(ws)
            except ConnectionClosed as e:
                if e.rcvd is not None and e.rcvd.code == 1008:  # refused: retrying won't help
                    self._show("system", f"The agent refused the connection: {e.rcvd.reason or 'check OWNER_TOKEN'}")
                    return
                self._show("system", "Lost the connection to the agent.")
            except (OSError, InvalidHandshake, InvalidURI, TimeoutError) as e:
                self._show("system", f"Can't reach the agent at {self.url} ({e}).")
            finally:
                self._ws = None
            if self._quit.is_set():
                return
            # A connection that worked gets a quick retry. One that didn't (refused to
            # start, ended over a problem) will likely do the same again, so wait longer
            # each time.
            delay = 1.0 if self._healthy else min(delay * 2, 30.0)
            self._show("system", f"Reconnecting in {delay:.0f}s...")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._quit.wait(), timeout=delay)

    async def _session(self, ws) -> None:
        sender = asyncio.create_task(self._send_audio(ws))
        receiver = asyncio.create_task(self._receive(ws))
        quitter = asyncio.create_task(self._quit.wait())
        try:
            done, _ = await asyncio.wait({receiver, quitter}, return_when=asyncio.FIRST_COMPLETED)
            if receiver in done:
                receiver.result()  # re-raise ConnectionClosed and friends
        finally:
            for task in (sender, receiver, quitter):
                task.cancel()

    def _enqueue(self, pcm: bytes) -> None:
        if self._frames.full():  # stale audio is worse than missing audio
            self._frames.get_nowait()
        self._frames.put_nowait(pcm)

    async def _send_audio(self, ws) -> None:
        while True:
            await ws.send(await self._frames.get())

    async def _receive(self, ws) -> None:
        async for message in ws:
            if isinstance(message, bytes):
                self.audio.play(message)
                continue
            data = json.loads(message)
            kind = data.get("type")
            if kind == "ready":
                self._healthy = True
                mode = "answering when someone says your name" if self.auto_answer else "auto-answer is off"
                self._show("system", f"Connected ({mode}). {HELP}")
            elif kind == "clear":
                self.audio.clear()
            elif kind == "transcript":
                self._show(data.get("role", "chat"), data.get("text", ""))
            elif kind == "error":
                if data.get("fatal"):
                    self._healthy = False
                    self._show("system", f"Problem: {data.get('message', 'unknown')}")
                else:
                    self._show("system", f"Problem: {data.get('message', 'unknown')}. You can still type what to say.")
            elif kind == "end":
                self._show("system", "The agent session ended.")
            if getattr(self.audio, "error", None):
                self._show("system", self.audio.error)
                self.audio.error = None

    # --- typing ------------------------------------------------------------------------

    async def _typing_loop(self) -> None:
        read = self._read_line or _interactive_reader()
        while not self._quit.is_set():
            try:
                line = await read()
            except (EOFError, KeyboardInterrupt):
                self._quit.set()
                return
            await self.handle_line(line)

    async def handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        if line in ("/quit", "/exit"):
            self._quit.set()
            if self._ws is not None:
                await self._ws.close()
        elif line.startswith("/auto"):
            self.auto_answer = line.split()[-1].lower() != "off"
            await self._send({"type": "auto", "enabled": self.auto_answer})
            self._show("system", "Auto-answer on." if self.auto_answer else "Auto-answer off: it only says what you type.")
        elif line == "/stop":
            self.audio.clear()
            await self._send({"type": "interrupt"})
        elif line in ("/help", "/?"):
            self._show("system", HELP)
        elif line.startswith("/"):
            self._show("system", f"Unknown command. {HELP}")
        elif await self._send({"type": "say", "text": line}):
            self._show("typed", line)

    async def _send(self, message: dict) -> bool:
        if self._ws is None:
            self._show("system", "Not connected right now, so that wasn't sent.")
            return False
        try:
            await self._ws.send(json.dumps(message))
            return True
        except ConnectionClosed:
            self._show("system", "Not connected right now, so that wasn't sent.")
            return False

    def _show(self, role: str, text: str) -> None:
        self._out(f"[{LABELS.get(role, role)}] {text}")


def _interactive_reader() -> Callable[[], Awaitable[str]]:
    from prompt_toolkit import PromptSession

    session = PromptSession()

    async def read() -> str:
        return await session.prompt_async("type> ")

    return read
