"""Server and channel tests. Real speech/LLM services are swapped for fakes, so these run offline."""

import base64
import hashlib
import hmac
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from fastapi.testclient import TestClient  # noqa: E402
from loguru import logger  # noqa: E402
from pipecat.frames.frames import (  # noqa: E402
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameProcessor  # noqa: E402
from pipecat.services.settings import TTSSettings  # noqa: E402
from pipecat.services.tts_service import TTSService  # noqa: E402

from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.channels.bridge import BridgeFrameSerializer  # noqa: E402
from voiceagentme.channels.twilio import twilio_signature_ok  # noqa: E402
from voiceagentme.config import Settings  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
AUTH_TOKEN = "twilio-test-token"
BASE = "https://agent.example.com"


class PassThrough(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class FakeLLM(PassThrough):
    def __init__(self):
        super().__init__()
        self._register_event_handler("on_function_calls_started")


class FakeTTS(TTSService):
    def __init__(self):
        super().__init__(settings=TTSSettings(model=None, voice=None, language=None))

    async def run_tts(self, text, context_id):
        samples = int(self.sample_rate * 0.05) * max(1, len(text.split()))
        yield TTSAudioRawFrame(audio=b"\x00\x00" * samples, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "contacts.yaml").write_text(
        "contacts:\n  - name: Elena Rivera\n    relationship: mom\n    tier: trusted\n    phones: ['+15551112222']\n    discord_ids: ['42']\n"
    )
    s = Settings.model_validate(
        {
            "owner": {"name": "Alex Rivera"},
            "phone": {"public_base_url": BASE},
            "llm": {"prewarm": False},
            "notify": {"summarize": False},
        }
    )
    s.root = tmp_path
    return s


@pytest.fixture
def fake_services(monkeypatch):
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg: PassThrough())
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: FakeTTS())
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: FakeLLM())


@pytest.fixture
def warnings():
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(m.record["message"]), level="WARNING")
    yield seen
    logger.remove(sink)


def sign(url: str, params: dict) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(AUTH_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()).decode()


def test_twilio_signature_helper():
    params = {"CallSid": "CA1", "From": "+1"}
    assert twilio_signature_ok(AUTH_TOKEN, BASE + "/x", params, sign(BASE + "/x", params))
    assert not twilio_signature_ok(AUTH_TOKEN, BASE + "/x", params, "bogus")


def test_twilio_webhook_returns_stream_twiml(settings, monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", AUTH_TOKEN)
    client = TestClient(server_module.create_app(settings))
    params = {"CallSid": "CA123", "From": "+15551112222", "To": "+15559998888", "StirVerstat": "TN-Validation-Passed-A"}

    bad = client.post("/twilio/voice", data=params, headers={"X-Twilio-Signature": "nope"})
    assert bad.status_code == 403

    ok = client.post("/twilio/voice", data=params, headers={"X-Twilio-Signature": sign(BASE + "/twilio/voice", params)})
    assert ok.status_code == 200
    assert '<Stream url="wss://agent.example.com/twilio/stream">' in ok.text
    assert 'action="https://agent.example.com/twilio/after-stream"' in ok.text
    assert re.search(r'name="session_token" value="[\w-]{20,}"', ok.text)

    after = {"CallSid": "CA123"}
    done = client.post("/twilio/after-stream", data=after, headers={"X-Twilio-Signature": sign(BASE + "/twilio/after-stream", after)})
    assert "<Hangup/>" in done.text

    looped = {"CallSid": "CA9", "From": "+15559998888", "To": "+15559998888"}
    assert "<Reject/>" in client.post("/twilio/voice", data=looped, headers={"X-Twilio-Signature": sign(BASE + "/twilio/voice", looped)}).text


def test_twilio_stream_without_valid_token_is_rejected(settings, monkeypatch):
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/twilio/stream") as ws:
        ws.send_text(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
        ws.send_text(json.dumps({"event": "start", "streamSid": "MZ1", "start": {"streamSid": "MZ1", "callSid": "CA1", "customParameters": {"session_token": "forged"}}}))
        with pytest.raises(Exception):
            ws.receive_text()


def test_bridge_rejects_wrong_token(settings, monkeypatch, fake_services):
    monkeypatch.setenv("BRIDGE_TOKEN", "right")
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        ws.send_text(json.dumps({"type": "start", "token": "wrong", "channel": "discord"}))
        with pytest.raises(Exception):
            ws.receive_bytes()


def test_bridge_call_end_to_end(settings, monkeypatch, fake_services, warnings):
    monkeypatch.setenv("BRIDGE_TOKEN", "right")
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        ws.send_text(json.dumps({"type": "start", "token": "right", "channel": "discord", "sample_rate": 48000, "caller": {"id": "42", "name": "elena"}}))
        ws.send_bytes(b"\x00\x00" * 960)  # 20 ms of caller silence
        audio = ws.receive_bytes()  # the greeting, spoken by the fake TTS
        assert len(audio) > 0 and len(audio) % 2 == 0
    calls = list((settings.root / "data" / "calls").rglob("*.md"))
    assert len(calls) == 1
    record = calls[0].read_text()
    assert "Elena Rivera (your mom)" in record and "trusted" in record
    assert not [w for w in warnings if "not registered" in w], warnings  # every event name exists


async def test_bridge_serializer_audio_and_control():
    serializer = BridgeFrameSerializer(48000)
    await serializer.setup(_setup(16000))
    frame = await serializer.deserialize(b"\x01\x00" * 4800 + b"\x00")  # 100 ms at 48 kHz, plus a stray byte
    assert isinstance(frame, InputAudioRawFrame) and frame.sample_rate == 16000
    out = await serializer.serialize(OutputAudioRawFrame(audio=b"\x00\x00" * 2400, sample_rate=24000, num_channels=1))
    assert isinstance(out, bytes)
    assert json.loads(await serializer.serialize(InterruptionFrame())) == {"type": "clear"}
    assert json.loads(await serializer.serialize(EndFrame())) == {"type": "end"}
    assert await serializer.deserialize('{"type": "anything"}') is None


def _setup(rate: int):
    class _Setup:
        audio_in_sample_rate = rate

    return _Setup()


class FakeParams:
    """Stands in for Pipecat's FunctionCallParams: records results and pushed frames."""

    def __init__(self, arguments):
        self.arguments = arguments
        self.results = []
        self.frames = []
        self.llm = self

    async def result_callback(self, result, properties=None):
        self.results.append((result, properties))

    async def push_frame(self, frame, direction=None):
        self.frames.append(frame)


def _tools(settings, transfer=False, tier="trusted"):
    from voiceagentme.agent import CallSession, ContactBook, Notifier
    from voiceagentme.knowledge import KnowledgeBase
    from voiceagentme.voice.pipeline import CallTools

    book = ContactBook.load(settings.root / "config" / "contacts.yaml")
    caller = book.identify_platform("discord", "42" if tier == "trusted" else "999")
    session = CallSession(settings, KnowledgeBase.load(settings), caller, channel_can_transfer=transfer)
    return session, CallTools(session, Notifier(settings))


async def test_end_call_speaks_goodbye_then_ends(settings):
    from pipecat.frames.frames import EndWorkerFrame, TTSSpeakFrame

    session, tools = _tools(settings)
    params = FakeParams({"goodbye": "Alright, talk soon!"})
    await tools.end_call(params)
    (result, props), = params.results
    assert result == {"ok": True} and props.run_llm is False  # don't generate another reply
    assert [type(f) for f in params.frames] == [TTSSpeakFrame, EndWorkerFrame]  # goodbye first
    assert params.frames[0].text == "Alright, talk soon!"
    assert session.outcome == "ended by the agent"

    bad = FakeParams({})
    await tools.end_call(bad)
    assert "error" in bad.results[0][0] and bad.frames == []  # model gets the error, call continues


async def test_take_message_and_transfer_handlers(settings):
    session, tools = _tools(settings)
    params = FakeParams({"message": "Call me back", "urgency": "low"})
    await tools.take_message(params)
    assert params.results[0][0]["saved"] and session.messages[0].caller_name == "Elena Rivera"

    refused = FakeParams({"reason": "urgent", "message_to_caller": "One sec"})
    await tools.transfer_call(refused)  # no transfer number configured / not available
    assert "error" in refused.results[0][0] and refused.frames == []
    assert session.transfer_to is None


async def test_lookup_handler_searches_only_the_callers_tier(settings):
    session, tools = _tools(settings, tier="public")
    params = FakeParams({"query": "partner Sam dog Biscuit"})
    await tools.lookup_about_me(params)
    assert "Biscuit" not in str(params.results[0][0])  # trusted-only, caller is public


def test_owner_api_status_and_messages(settings, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "right")
    monkeypatch.delenv("CODE_WORD", raising=False)
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    (settings.root / "config" / "contacts.yaml").write_text("owner:\n  discord_ids: ['7']\ncontacts: []\n")
    client = TestClient(server_module.create_app(settings))
    auth = {"Authorization": "Bearer right"}

    assert client.get("/owner/status").status_code == 401
    assert client.get("/owner/status", headers={"Authorization": "Bearer wrong"}).status_code == 401

    set_trusted = client.post("/owner/status", json={"text": "At the hospital", "for": "2h", "tier": "family"}, headers=auth)
    assert set_trusted.status_code == 200 and set_trusted.json()["tier"] == "trusted"
    assert "until" in set_trusted.json()["described"]

    # The Discord bridge forwards who ran /status; only the owner may.
    stranger = {**auth, "X-Discord-User-Id": "999"}
    assert client.post("/owner/status", json={"text": "hacked"}, headers=stranger).status_code == 403
    assert client.get("/owner/status", headers=stranger).status_code == 403
    owner = {**auth, "X-Discord-User-Id": "7"}
    assert client.post("/owner/status", json={"text": "Busy today", "tier": "public"}, headers=owner).status_code == 200

    lines = client.get("/owner/status", headers=auth).json()["lines"]
    assert [(line["tier"], line["text"]) for line in lines] == [("public", "Busy today"), ("trusted", "At the hospital")]
    assert client.post("/owner/status", json={"text": "x", "for": "soonish"}, headers=auth).status_code == 400
    assert client.delete("/owner/status?tier=public", headers=auth).json()["cleared"] == 1
    assert client.delete("/owner/status", headers=auth).json()["cleared"] == 1

    assert client.get("/owner/messages", headers=auth).json() == {"messages": []}
    assert client.post("/owner/messages/done", json={}, headers=auth).status_code == 400
    assert client.post("/owner/messages/done", json={"all": True}, headers=auth).json()["marked"] == 0


async def test_code_word_and_calendar_handlers(settings, monkeypatch):
    from voiceagentme.agent import CallSession, ContactBook, Notifier
    from voiceagentme.agent.live import LiveContext
    from voiceagentme.knowledge import KnowledgeBase, Tier
    from voiceagentme.voice.pipeline import CallTools

    monkeypatch.setenv("CODE_WORD", "blue pineapple")
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    (settings.root / "config" / "contacts.yaml").write_text(
        "contacts:\n  - name: Elena Rivera\n    tier: trusted\n    phones: ['+15551112222']\n"
    )
    book = ContactBook.load(settings.root / "config" / "contacts.yaml")
    live = LiveContext(settings, contacts=lambda: book)
    caller = book.identify_phone("+15551112222", stir_verstat="TN-Validation-Passed-C")
    session = CallSession(settings, KnowledgeBase.load(settings), caller, live=live)
    tools = CallTools(session, Notifier(settings))
    assert "verify_code_word" in [t.name for t in session.tools]
    assert "verify_code_word" in tools.handlers() and "check_calendar" in tools.handlers()

    wrong = FakeParams({"code_word": "red apple"})
    await tools.verify_code_word(wrong)
    assert "not the code word" in wrong.results[0][0]

    right = FakeParams({"code_word": "Blue pineapple"})
    await tools.verify_code_word(right)
    assert right.results[0][0].startswith("Verified") and session.caller.tier is Tier.TRUSTED

    no_calendar = FakeParams({"start_date": "2026-12-01"})
    await tools.check_calendar(no_calendar)  # not a declared tool without a calendar
    assert "error" in no_calendar.results[0][0]
