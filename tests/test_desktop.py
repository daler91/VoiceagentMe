"""Desktop mode: speaking for you in group voice chats through your own account."""

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from fastapi.testclient import TestClient  # noqa: E402
from helpers import start_call  # noqa: E402
from pipecat.frames.frames import (  # noqa: E402
    InterruptionWorkerFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.tests.utils import run_test  # noqa: E402
from test_channels import FakeLLM, FakeTTS, PassThrough  # noqa: E402

from voiceagentme.agent import VOICE_CHAT, CallSession  # noqa: E402
from voiceagentme.agent.callers import voice_chat_caller  # noqa: E402
from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.channels.bridge import BridgeFrameSerializer  # noqa: E402
from voiceagentme.config import Settings  # noqa: E402
from voiceagentme.desktop.client import DesktopClient  # noqa: E402
from voiceagentme.knowledge import KnowledgeBase, Tier  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402
from voiceagentme.voice.groupchat import (  # noqa: E402
    ChatGate,
    Overheard,
    OverheardLog,
    QuietFilter,
    VoiceChatControls,
    trim_history,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate(
        {"owner": {"name": "Alex Rivera", "short_name": "Alex"}, "llm": {"prewarm": False}, "notify": {"summarize": False}}
    )
    s.root = tmp_path
    return s


@pytest.fixture
def fake_services(monkeypatch):
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **kw: PassThrough())
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: FakeTTS())
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: FakeLLM())


def texts(frames, kind):
    return [f.text for f in frames if type(f) is kind]


def transcripts(frames):
    return [f.message for f in frames if isinstance(f, OutputTransportMessageUrgentFrame)]


# --- group chat processors ---------------------------------------------------------------


async def test_quiet_filter_drops_quiet_replies_and_reports_spoken_ones():
    quiet = [LLMFullResponseStartFrame(), LLMTextFrame(text="[qu"), LLMTextFrame(text="iet]"), LLMFullResponseEndFrame()]
    down, _ = await run_test(QuietFilter(), frames_to_send=quiet)
    assert texts(down, LLMTextFrame) == [] and transcripts(down) == []

    reply = [LLMFullResponseStartFrame(), LLMTextFrame(text="Honestly"), LLMTextFrame(text=", I'm in."), LLMFullResponseEndFrame()]
    down, _ = await run_test(QuietFilter(), frames_to_send=reply)
    assert "".join(texts(down, LLMTextFrame)) == "Honestly, I'm in."
    assert transcripts(down) == [{"type": "transcript", "role": "you", "text": "Honestly, I'm in."}]

    short = [LLMFullResponseStartFrame(), LLMTextFrame(text="["), LLMFullResponseEndFrame()]
    down, _ = await run_test(QuietFilter(), frames_to_send=short)
    assert texts(down, LLMTextFrame) == []  # a lone "[" is a quiet prefix, never spoken


async def test_overheard_log_records_and_reports_the_chat():
    overheard = Overheard()
    frames = [TranscriptionFrame(text="person 1: we're going hiking saturday", user_id="", timestamp="")]
    down, _ = await run_test(OverheardLog(overheard), frames_to_send=frames)
    assert transcripts(down) == [{"type": "transcript", "role": "chat", "text": "person 1: we're going hiking saturday"}]
    assert overheard.take_unseen() == ["person 1: we're going hiking saturday"]
    assert overheard.take_unseen() == []  # each line is shown to the model once


async def test_chat_gate_adds_overheard_context_and_honors_auto_answer():
    overheard = Overheard()
    overheard.add("person 1: we're going hiking saturday")
    overheard.add("person 2: Alex, are you in?")
    context = LLMContext(
        messages=[{"role": "user", "content": "<call_context>...</call_context>"}, {"role": "user", "content": "person 2: Alex, are you in?"}]
    )
    down, _ = await run_test(ChatGate(overheard, VoiceChatControls()), frames_to_send=[LLMContextFrame(context=context)])
    assert any(isinstance(f, LLMContextFrame) for f in down)
    note = context.get_messages()[-1]["content"]
    assert note.startswith("<overheard>") and "hiking saturday" in note
    assert "are you in" not in note  # the line being answered isn't repeated

    off = LLMContext(messages=[{"role": "user", "content": "person 1: Alex?"}])
    down, _ = await run_test(ChatGate(Overheard(), VoiceChatControls(auto_answer=False)), frames_to_send=[LLMContextFrame(context=off)])
    assert not any(isinstance(f, LLMContextFrame) for f in down)  # held: the model doesn't run


def test_trim_history_keeps_context_and_cuts_at_a_user_turn():
    messages = [{"role": "user", "content": "<call_context>"}]
    for i in range(40):
        messages += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    assert trim_history(messages[:20], 60) is None
    trimmed = trim_history(messages, 60)
    assert trimmed[0]["content"] == "<call_context>" and trimmed[1]["role"] == "user"
    assert len(trimmed) <= 32 and trimmed[-1]["content"] == "a39"


# --- session and bridge --------------------------------------------------------------------


def test_voice_chat_session(settings):
    session = CallSession(settings, KnowledgeBase.load(settings), voice_chat_caller(Tier.CONTACTS), kind=VOICE_CHAT)
    assert "group voice chat on Alex's own account" in session.system_prompt
    assert "[quiet]" in session.system_prompt and "end_call" not in session.system_prompt
    assert [t.name for t in session.tools] == ["take_message"]
    assert "chosen by the real you" in session.call_context and "Transfer" not in session.call_context
    assert session.greeting == ""  # it joins a conversation already going
    assert settings.voice_chat.names(settings.owner) == ["Alex"]


async def test_bridge_serializer_desktop_messages():
    controls = VoiceChatControls()
    desktop = BridgeFrameSerializer(48000, controls=controls)
    said = await desktop.deserialize(json.dumps({"type": "say", "text": " brb, grabbing food "}))
    assert isinstance(said, TTSSpeakFrame) and said.text == "brb, grabbing food"
    assert await desktop.deserialize(json.dumps({"type": "auto", "enabled": False})) is None and not controls.auto_answer
    assert isinstance(await desktop.deserialize(json.dumps({"type": "interrupt"})), InterruptionWorkerFrame)
    message = OutputTransportMessageUrgentFrame(message={"type": "transcript", "role": "you", "text": "hi"})
    assert json.loads(await desktop.serialize(message))["text"] == "hi"

    discord = BridgeFrameSerializer(48000)  # other bridge clients can't make the agent talk
    assert await discord.deserialize(json.dumps({"type": "say", "text": "hello"})) is None


def test_desktop_bridge_speaks_typed_lines_and_keeps_no_transcript(settings, monkeypatch, fake_services):
    monkeypatch.setenv("OWNER_TOKEN", "right")
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, token="right", channel="desktop", sample_rate=48000, tier="contacts")
        ws.send_bytes(b"\x00\x00" * 960)
        ws.send_text(json.dumps({"type": "say", "text": "Hey everyone, I'm typing tonight"}))
        audio = ws.receive_bytes()
        assert len(audio) > 0
    assert not (settings.root / "data" / "calls").exists()  # friends' conversation isn't stored


# --- the desktop client, end to end ----------------------------------------------------------


class FakeAudio:
    def __init__(self):
        self.played: list[bytes] = []
        self.cleared = 0
        self.error = None

    def start(self, on_frame):
        on_frame(b"\x00\x00" * 960)

    def play(self, pcm):
        self.played.append(pcm)

    def clear(self):
        self.cleared += 1

    def stop(self):
        pass


@pytest.fixture
def live_server(settings, monkeypatch, fake_services):
    import uvicorn

    monkeypatch.setenv("OWNER_TOKEN", "right")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(server_module.create_app(settings), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"ws://127.0.0.1:{port}/bridge/ws"
    server.should_exit = True
    thread.join(timeout=10)


async def wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError
        await asyncio.sleep(0.05)


async def test_desktop_client_end_to_end(live_server):
    lines: asyncio.Queue[str] = asyncio.Queue()
    shown: list[str] = []
    audio = FakeAudio()
    client = DesktopClient(live_server, "right", tier="contacts", audio=audio, read_line=lines.get, out=shown.append)
    task = asyncio.create_task(client.run())

    await wait_for(lambda: any("Connected" in line for line in shown))
    await lines.put("Hey everyone, typing tonight")
    await wait_for(lambda: audio.played)  # the typed line came back as speech for the cable
    await lines.put("/auto off")
    await lines.put("/quit")
    await asyncio.wait_for(task, timeout=10)

    assert "[you, typed] Hey everyone, typing tonight" in shown
    assert any("Auto-answer off" in line for line in shown)


async def test_desktop_client_stops_when_refused(live_server):
    shown: list[str] = []
    never: asyncio.Queue[str] = asyncio.Queue()
    client = DesktopClient(live_server, "wrong", tier="contacts", audio=FakeAudio(), read_line=never.get, out=shown.append)
    await asyncio.wait_for(client.run(), timeout=10)
    assert any("refused" in line for line in shown)


def test_desktop_command_needs_your_name(tmp_path, capsys):
    from voiceagentme.cli import main

    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Your Name\n  short_name: You\n")
    with pytest.raises(SystemExit):
        main(["--config", str(config), "desktop"])
    assert "your name is what wakes the agent" in capsys.readouterr().err


def test_desktop_command_checks_what_it_needs_before_starting(tmp_path, capsys, monkeypatch):
    from voiceagentme.cli import main

    for key in ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "OWNER_TOKEN", "BRIDGE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Alex Rivera\n")

    # Running the agent on this computer: a missing key is found now, not mid-chat.
    with pytest.raises(SystemExit):
        main(["--config", str(config), "desktop"])
    err = capsys.readouterr().err
    assert "DEEPGRAM_API_KEY isn't set" in err and "voice.tts.voice_id is empty" in err
    assert "TWILIO" not in err and "BRIDGE_TOKEN" not in err  # only what a voice chat uses

    # Using an agent that runs elsewhere: it's your client, so it needs the owner token.
    monkeypatch.setenv("BRIDGE_TOKEN", "not-this-one")
    with pytest.raises(SystemExit):
        main(["--config", str(config), "desktop", "--server", "wss://agent.example.com/bridge/ws"])
    assert "Set OWNER_TOKEN" in capsys.readouterr().err


async def test_desktop_client_shows_a_problem_and_carries_on():
    """Claude failing in a voice chat isn't the end of it: you're told, and you can type."""

    class Chat:  # stands in for the connection: one message from the agent, then silence
        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return json.dumps({"type": "error", "message": "Claude isn't answering", "fatal": False})

        sent = False

    shown: list[str] = []
    client = DesktopClient("ws://unused", "t", tier="contacts", audio=FakeAudio(), out=shown.append)
    client._healthy = True
    await client._receive(Chat())
    assert shown == ["[--] Problem: Claude isn't answering. You can still type what to say."]
    assert client._healthy  # the connection itself is fine


async def test_desktop_client_backs_off_from_an_agent_that_cannot_talk(live_server, monkeypatch):
    from voiceagentme.config import ConfigError

    def no_voice(cfg):
        raise ConfigError("CARTESIA_API_KEY is not set; it's needed for text-to-speech with Cartesia.")

    monkeypatch.setattr(pipeline_module, "make_tts", no_voice)
    lines: asyncio.Queue[str] = asyncio.Queue()
    shown: list[str] = []
    client = DesktopClient(live_server, "right", tier="contacts", audio=FakeAudio(), read_line=lines.get, out=shown.append)
    task = asyncio.create_task(client.run())

    await wait_for(lambda: any("Reconnecting" in line for line in shown))
    await asyncio.sleep(1.2)  # long enough for a second try, if it were retrying every second
    await lines.put("/quit")
    await asyncio.wait_for(task, timeout=10)

    problems = [line for line in shown if "Problem:" in line]
    assert problems == ["[--] Problem: The agent isn't set up to talk: CARTESIA_API_KEY is not set; it's needed for text-to-speech with Cartesia."]
    assert "[--] Reconnecting in 2s..." in shown  # not hammering an agent that will fail the same way


class TranscribingSTT(PassThrough):
    """Pretends a friend spoke: the first bit of audio comes out as one transcription."""

    def __init__(self):
        super().__init__()
        self._done = False

    async def process_frame(self, frame, direction):
        from pipecat.frames.frames import InputAudioRawFrame

        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame) and not self._done:
            self._done = True
            await self.push_frame(TranscriptionFrame(text="person 1: we're going hiking saturday", user_id="", timestamp=""))


def test_chat_transcripts_reach_the_desktop_client(settings, monkeypatch, fake_services):
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **kw: TranscribingSTT())
    monkeypatch.setenv("OWNER_TOKEN", "right")
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, token="right", channel="desktop", sample_rate=48000)
        ws.send_bytes(b"\x00\x00" * 960)
        message = ws.receive_json()
        assert message == {"type": "transcript", "role": "chat", "text": "person 1: we're going hiking saturday"}
