"""A phone call the agent can't take, or can't finish, goes to voicemail instead of dead air.

Twilio is played by the test: the signed webhooks, the media stream, and the questions it
asks afterwards ("the stream ended, now what?", "here's a recording").
"""

import base64
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from fastapi.testclient import TestClient  # noqa: E402
from pipecat.frames.frames import (  # noqa: E402
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
)
from test_channels import AUTH_TOKEN, BASE, sign  # noqa: E402
from voice_fakes import Brain, Ear, Line, Voice  # noqa: E402

from voiceagentme.agent import ContactBook  # noqa: E402
from voiceagentme.agent.after import Notifier  # noqa: E402
from voiceagentme.agent.database import open_store  # noqa: E402
from voiceagentme.agent.live.memory import CallMemory  # noqa: E402
from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.channels.twilio import PhoneSerializer, _length  # noqa: E402
from voiceagentme.config import Settings  # noqa: E402
from voiceagentme.knowledge.store import KnowledgeProvider  # noqa: E402
from voiceagentme.voice import health as health_module  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
MOM = "+15551112222"
RECORDING = "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE123"
PROMPT = "<Say>Sorry, Alex can&#x27;t take your call right now. Please leave a message after the beep.</Say>"
VOICEMAIL = PROMPT + f'<Record action="{BASE}/twilio/voicemail" maxLength="120" playBeep="true"/><Hangup/>'


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "contacts.yaml").write_text(
        f"contacts:\n  - name: Elena Rivera\n    relationship: mom\n    tier: trusted\n    phones: ['{MOM}']\n"
    )
    s = Settings.model_validate(
        {
            "owner": {"name": "Alex Rivera", "short_name": "Alex"},
            "phone": {"public_base_url": BASE},
            "llm": {"prewarm": False},
            "notify": {"summarize": False},
        }
    )
    s.root = tmp_path
    return s


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(health_module, "SAME_FAILURE_SECONDS", 0.05)
    monkeypatch.setattr(health_module, "SOUND_WITHIN_SECONDS", 0.4)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", AUTH_TOKEN)
    monkeypatch.setenv("OWNER_TOKEN", "owner-token")
    monkeypatch.delenv("CODE_WORD", raising=False)
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)


@pytest.fixture
def pushed(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(Notifier, "_push", lambda self, title, body: sent.append((title, body)))
    return sent


def services(monkeypatch, *, brain=None, voice=None):
    ear, brain, voice = Ear(), brain or Brain(), voice or Voice()
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **options: ear)
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: brain)
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: voice)
    return ear, brain, voice


def twilio(client, path: str, **form):
    """A webhook from Twilio, signed the way Twilio signs them."""
    return client.post(path, data=form, headers={"X-Twilio-Signature": sign(BASE + path, form)})


def ring(client, call_sid: str, number: str = MOM) -> str:
    """Twilio tells the agent a call is coming in. Returns the one-time token for its media stream."""
    answer = twilio(client, "/twilio/voice", CallSid=call_sid, From=number, To="+15559998888", StirVerstat="TN-Validation-Passed-A")
    return re.search(r'name="session_token" value="([\w-]+)"', answer.text).group(1)


def open_stream(ws, call_sid: str, token: str) -> Line:
    ws.send_text(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
    ws.send_text(
        json.dumps(
            {"event": "start", "streamSid": "MZ1", "start": {"streamSid": "MZ1", "callSid": call_sid, "customParameters": {"session_token": token}}}
        )
    )
    silence = base64.b64encode(b"\xff" * 160).decode()  # 20 ms of mu-law silence
    return Line(ws, tick=lambda: ws.send_text(json.dumps({"event": "media", "streamSid": "MZ1", "media": {"payload": silence}})))


def wait_until(condition, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Timed out waiting for {what}"
        time.sleep(0.02)


def records(settings) -> list[str]:
    return [p.read_text() for p in sorted((settings.root / "data" / "calls").rglob("*.md"))]


# --- the whole story ------------------------------------------------------------------------


def test_a_call_claude_cannot_answer_goes_to_voicemail(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, brain=Brain("error", "error"))
    client = TestClient(server_module.create_app(settings))

    token = ring(client, "CA777")
    with client.websocket_connect("/twilio/stream") as ws:
        line = open_stream(ws, "CA777", token)
        line.wait(lambda: any(m.get("event") == "media" for m in line.messages), "the greeting on the phone line")
        for expected in ("Sorry, I missed that. Could you say it again?", None):
            time.sleep(0.1)
            ear.hears("hi sweetie, it's mom")
            line.tick()
            if expected:
                line.wait(lambda line_said=expected: line_said in voice.said, "being asked to repeat")
        line.wait_closed()

    # On the phone the agent doesn't say goodbye itself: voicemail takes it from here.
    assert voice.said == ["Hey Elena! What's up?", "Sorry, I missed that. Could you say it again?"]
    # And nothing but Twilio's own kinds of message went down the phone line.
    assert {m.get("event") for m in line.messages} <= {"media", "clear", "mark"} and not line.of_type("error")

    # Twilio: "the stream ended and she's still on the line. Now what?"
    after = twilio(client, "/twilio/after-stream", CallSid="CA777", CallStatus="in-progress")
    assert VOICEMAIL in after.text
    assert twilio(client, "/twilio/after-stream", CallSid="CA777", CallStatus="in-progress").text == after.text  # asked twice, same answer

    # She leaves a message and hangs up. Twilio: "here's the recording."
    done = twilio(
        client, "/twilio/voicemail", CallSid="CA777", From=MOM, To="+15559998888", CallStatus="completed",
        RecordingUrl=RECORDING, RecordingDuration="65", Digits="hangup",
    )  # fmt: skip
    assert "<Say>Thanks. Your message has been saved. Goodbye.</Say><Hangup/>" in done.text
    wait_until(lambda: len(records(settings)) == 2, "the voicemail to be filed")

    [failed] = [r for r in records(settings) if "voicemail" not in r]
    [voicemail] = [r for r in records(settings) if "voicemail" in r]
    assert "- Problem: Claude isn't answering" in failed and "- Outcome: cut short by a technical problem" in failed
    assert "- Outcome: left a voicemail" in voicemail and "Problem" not in voicemail
    assert f"from Elena Rivera: Left a voicemail (1 minute 5 seconds). {RECORDING}.mp3 (call back: {MOM})" in voicemail

    # You hear about both: that a call failed, and that there's a voicemail to listen to.
    wait_until(lambda: len(pushed) == 2, "both notifications")
    assert "Problem: Claude isn't answering" in pushed[0][1]
    assert f"Left a voicemail (1 minute 5 seconds). {RECORDING}.mp3" in pushed[1][1]

    # It's an open message like any other, with the recording to open...
    [message] = client.get("/owner/messages", headers={"Authorization": "Bearer owner-token"}).json()["messages"]
    assert message["from"] == "Elena Rivera" and message["link"] == f"{RECORDING}.mp3"
    assert message["text"] == "Left a voicemail (1 minute 5 seconds)."
    # ...and next time she calls, the agent knows she left one, but is never handed the link.
    key = ContactBook.load(settings.root / "config" / "contacts.yaml").identify_phone(MOM).key
    memory = CallMemory(open_store(settings))
    context = memory.context_for(key, datetime.now(UTC).astimezone().tzinfo, datetime.now(UTC))
    assert '"Left a voicemail (1 minute 5 seconds)."' in context and "http" not in context


def test_a_call_that_cannot_even_start_goes_to_voicemail(settings, monkeypatch, pushed):
    from voiceagentme.config import ConfigError

    def no_ears(cfg, **options):
        raise ConfigError("DEEPGRAM_API_KEY is not set; it's needed for speech-to-text. Add it to your .env file.")

    services(monkeypatch)
    monkeypatch.setattr(pipeline_module, "make_stt", no_ears)
    client = TestClient(server_module.create_app(settings))
    token = ring(client, "CA1")
    with client.websocket_connect("/twilio/stream") as ws:
        line = open_stream(ws, "CA1", token)
        line.wait_closed()  # the stream is closed straight away, which sends Twilio to after-stream
    assert line.messages == []
    assert VOICEMAIL in twilio(client, "/twilio/after-stream", CallSid="CA1", CallStatus="in-progress").text
    [written] = records(settings)
    assert "- Problem: The agent isn't set up to talk: DEEPGRAM_API_KEY is not set" in written
    assert len(pushed) == 1 and "DEEPGRAM_API_KEY" in pushed[0][1]


# --- what Twilio is told after the stream ---------------------------------------------------


def test_a_call_this_server_never_saw_gets_voicemail(settings, monkeypatch, pushed):
    """The server restarted mid-call, or the media stream couldn't reach it."""
    client = TestClient(server_module.create_app(settings))
    assert VOICEMAIL in twilio(client, "/twilio/after-stream", CallSid="CA404", CallStatus="in-progress").text
    wait_until(lambda: pushed, "the owner to be told")
    assert "no conversation for it" in pushed[0][1] and "/twilio/stream" in pushed[0][1]

    # The caller already hung up: nothing to offer.
    gone = twilio(client, "/twilio/after-stream", CallSid="CA405", CallStatus="completed").text
    assert "<Hangup/>" in gone and "<Record" not in gone

    settings.phone.voicemail.enabled = False
    off = twilio(client, "/twilio/after-stream", CallSid="CA406", CallStatus="in-progress").text
    assert "<Hangup/>" in off and "<Record" not in off


def test_a_call_that_went_fine_is_just_hung_up(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch)
    client = TestClient(server_module.create_app(settings))
    token = ring(client, "CA2")
    with client.websocket_connect("/twilio/stream") as ws:
        line = open_stream(ws, "CA2", token)
        line.wait(lambda: any(m.get("event") == "media" for m in line.messages), "the greeting")
        ear.hears("just checking in")
        line.tick()
        line.wait(lambda: "Sure thing." in voice.said, "an answer")
    after = twilio(client, "/twilio/after-stream", CallSid="CA2", CallStatus="in-progress").text
    assert "<Hangup/>" in after and "<Record" not in after and "<Say" not in after
    wait_until(lambda: records(settings), "the call record")
    assert "Problem" not in records(settings)[0]


def test_a_transfer_you_do_not_pick_up_goes_to_voicemail(settings, monkeypatch, pushed):
    from pipecat.frames.frames import EndWorkerFrame, TTSSpeakFrame

    settings.owner.transfer_number = "+15559990000"
    contacts = settings.root / "config" / "contacts.yaml"
    contacts.write_text(contacts.read_text() + "    allow_transfer: true\n")

    class Transferring(Brain):
        """Decides straight away that this is urgent, as the model would with transfer_call."""

        async def process_frame(self, frame, direction):
            from pipecat.frames.frames import LLMContextFrame
            from pipecat.processors.frame_processor import FrameProcessor

            if isinstance(frame, LLMContextFrame):
                await FrameProcessor.process_frame(self, frame, direction)
                outcome = await self.session.run_tool("transfer_call", {"reason": "her car broke down", "message_to_caller": "Hang on, putting you through."})
                await self.push_frame(TTSSpeakFrame(outcome.say))
                await self.push_frame(EndWorkerFrame(reason="transfer_call"))
                return
            await super().process_frame(frame, direction)

    brain = Transferring()
    ear, _, voice = services(monkeypatch, brain=brain)
    real_run_call = pipeline_module.run_call

    async def run_call(transport, session, **options):  # hand the stand-in model its session
        brain.session = session
        await real_run_call(transport, session, **options)

    monkeypatch.setattr("voiceagentme.channels.twilio.run_call", run_call)
    client = TestClient(server_module.create_app(settings))
    token = ring(client, "CA8")
    with client.websocket_connect("/twilio/stream") as ws:
        line = open_stream(ws, "CA8", token)
        line.wait(lambda: any(m.get("event") == "media" for m in line.messages), "the greeting")
        ear.hears("my car broke down, I need you")
        line.tick()
        line.wait_closed()
    assert voice.said[-1] == "Hang on, putting you through."

    after = twilio(client, "/twilio/after-stream", CallSid="CA8", CallStatus="in-progress").text
    assert f'<Dial action="{BASE}/twilio/after-transfer">+15559990000</Dial>' in after

    # You pick up: nothing more to do when that call ends.
    answered = twilio(client, "/twilio/after-transfer", CallSid="CA8", CallStatus="in-progress", DialCallStatus="completed").text
    assert "<Hangup/>" in answered and "<Record" not in answered
    # You don't (or your phone forwards it straight back, which this number rejects as busy).
    for status in ("no-answer", "busy", "failed"):
        missed = twilio(client, "/twilio/after-transfer", CallSid="CA8", CallStatus="in-progress", DialCallStatus=status).text
        assert VOICEMAIL in missed, status
    # The caller gave up while it rang.
    gone = twilio(client, "/twilio/after-transfer", CallSid="CA8", CallStatus="completed", DialCallStatus="no-answer").text
    assert "<Record" not in gone


def test_voicemail_wording_and_voice_are_yours_to_set(settings, monkeypatch):
    cfg = settings.phone.voicemail
    cfg.prompt, cfg.thanks = "{owner} is out <fishing>. Leave a message.", "Got it & thanks."
    cfg.voice, cfg.language, cfg.max_seconds = "Polly.Joanna-Neural", "en-US", 45
    client = TestClient(server_module.create_app(settings))
    after = twilio(client, "/twilio/after-stream", CallSid="CA9", CallStatus="in-progress").text
    assert '<Say voice="Polly.Joanna-Neural" language="en-US">Alex is out &lt;fishing&gt;. Leave a message.</Say>' in after
    assert 'maxLength="45"' in after
    done = twilio(client, "/twilio/voicemail", CallSid="CA9", From=MOM)  # silence: nothing was recorded
    assert '<Say voice="Polly.Joanna-Neural" language="en-US">Got it &amp; thanks.</Say><Hangup/>' in done.text
    assert not (settings.root / "data").exists()


# --- when even filing the voicemail goes wrong ------------------------------------------------


def test_a_voicemail_that_cannot_be_filed_still_reaches_you(settings, monkeypatch, pushed):
    def broken(self):
        raise RuntimeError("the notes can't be read")

    monkeypatch.setattr(KnowledgeProvider, "get", broken)
    client = TestClient(server_module.create_app(settings))
    twilio(client, "/twilio/voicemail", CallSid="CA5", From="+15557778888", RecordingUrl=RECORDING, RecordingDuration="8")
    wait_until(lambda: pushed, "the fallback notification")
    [(title, body)] = pushed
    assert title == "VoiceagentMe has a problem"
    assert "+15557778888" in body and f"{RECORDING}.mp3" in body


# --- webhooks that aren't from Twilio -----------------------------------------------------------


def test_refused_webhooks_are_reported_once(settings, monkeypatch, pushed):
    client = TestClient(server_module.create_app(settings))
    form = {"CallSid": "CA6", "From": MOM}
    for _ in range(3):  # a misconfigured address makes every real call look forged
        assert client.post("/twilio/voice", data=form, headers={"X-Twilio-Signature": "bogus"}).status_code == 403
    wait_until(lambda: pushed, "the owner to be told")
    time.sleep(0.2)
    assert len(pushed) == 1 and "phone.public_base_url" in pushed[0][1]
    # Something that isn't shaped like a Twilio request at all is refused quietly.
    assert client.post("/twilio/voice", data={"x": "1"}).status_code == 403
    assert client.post("/twilio/voicemail", data=form, headers={"X-Twilio-Signature": "bogus"}).status_code == 403

    monkeypatch.delenv("TWILIO_AUTH_TOKEN")
    assert client.post("/twilio/voice", data=form, headers={"X-Twilio-Signature": "bogus"}).status_code == 500
    wait_until(lambda: len(pushed) == 2, "the missing-token report")
    assert "TWILIO_AUTH_TOKEN isn't set" in pushed[1][1]


# --- small pieces -------------------------------------------------------------------------------


async def test_phone_line_only_carries_twilio_messages():
    serializer = PhoneSerializer(stream_sid="MZ1", call_sid="CA1", params=PhoneSerializer.InputParams(auto_hang_up=False))
    note = OutputTransportMessageUrgentFrame(message={"type": "error", "message": "Claude isn't answering", "fatal": True})
    assert await serializer.serialize(note) is None

    class Setup:
        audio_in_sample_rate = 8000
        audio_out_sample_rate = 8000

    await serializer.setup(Setup())
    audio = await serializer.serialize(OutputAudioRawFrame(audio=b"\x00\x00" * 160, sample_rate=8000, num_channels=1))
    assert json.loads(audio)["event"] == "media"  # the voice itself still goes through


def test_recording_lengths_read_naturally():
    assert _length("65") == " (1 minute 5 seconds)"
    assert _length("120") == " (2 minutes)" and _length("1") == " (1 second)"
    assert _length("0") == _length(None) == _length("soon") == ""
