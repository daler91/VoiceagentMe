"""When something the agent depends on breaks, nobody is left in silence.

Whole conversations run over the audio bridge with stand-in services that fail on cue:
Claude erroring or hanging, the voice going mute, speech-to-text dropping out, a setup that
can't start. Each test checks what the caller hears, what the client is told, and what
reaches the owner.
"""

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from fastapi.testclient import TestClient  # noqa: E402
from helpers import start_call  # noqa: E402
from voice_fakes import Brain, Ear, Line, Voice  # noqa: E402

from voiceagentme.agent import CALL, VOICE_CHAT, Trouble  # noqa: E402
from voiceagentme.agent.after import Notifier  # noqa: E402
from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.config import ConfigError, Settings  # noqa: E402
from voiceagentme.knowledge.store import KnowledgeProvider  # noqa: E402
from voiceagentme.voice import health as health_module  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
GREETING = "Hey, this is Alex. Who's calling?"
SAY_AGAIN = "Sorry, I missed that. Could you say it again?"
GOODBYE = "Sorry, I'm having technical trouble right now. Please try me again in a bit."
BOB = {"token": "bridge-token", "channel": "discord", "sample_rate": 16000, "caller": {"id": "7", "name": "bob"}}
ME = {"token": "owner-token", "channel": "desktop", "sample_rate": 16000}


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate(
        {"owner": {"name": "Alex Rivera", "short_name": "Alex"}, "llm": {"prewarm": False}, "notify": {"summarize": False}}
    )
    s.root = tmp_path
    return s


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """Real calls give a failing service seconds; tests give it a moment."""
    monkeypatch.setattr(health_module, "SAME_FAILURE_SECONDS", 0.05)
    monkeypatch.setattr(health_module, "SOUND_WITHIN_SECONDS", 0.4)
    monkeypatch.setattr(health_module, "LAST_WORDS_SECONDS", 3.0)
    monkeypatch.setenv("BRIDGE_TOKEN", "bridge-token")
    monkeypatch.setenv("OWNER_TOKEN", "owner-token")


@pytest.fixture
def pushed(monkeypatch) -> list[tuple[str, str]]:
    """Notifications the owner would have received."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(Notifier, "_push", lambda self, title, body: sent.append((title, body)))
    return sent


def services(monkeypatch, *, ear=None, brain=None, voice=None):
    ear, brain, voice = ear or Ear(), brain or Brain(), voice or Voice()
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **options: ear)
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: brain)
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: voice)
    return ear, brain, voice


def record(settings) -> str:
    [path] = (settings.root / "data" / "calls").rglob("*.md")
    return path.read_text()


def says(line, ear, text="hello there"):
    """The caller says something."""
    ear.hears(text)
    line.tick()


# --- Claude ---------------------------------------------------------------------------------


def test_claude_failing_twice_ends_the_call_with_an_apology(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, brain=Brain("error", "error"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait(lambda: line.audio, "the greeting")

        says(line, ear)
        line.wait(lambda: SAY_AGAIN in voice.said, "being asked to repeat")
        assert not line.of_type("error") and line.closed is None  # one failure is forgiven

        time.sleep(0.1)
        says(line, ear)
        line.wait_closed()

    assert voice.said == [GREETING, SAY_AGAIN, GOODBYE]
    assert brain.asked == 2
    kinds = [m["type"] for m in line.messages if m["type"] != "clear"]
    assert kinds == ["error", "end"]  # told why, then hung up on
    # The apology is heard to the end before the line drops. (The stand-in voice makes 50 ms
    # of sound per word, and this line carries 16 kHz audio: 3200 bytes a word.)
    assert line.audio - line.audio_before["error"] >= 3200 * len(GOODBYE.split()) * 0.95
    assert line.of_type("error") == [{"type": "error", "message": "Claude isn't answering", "fatal": True}]

    written = record(settings)
    assert "- Outcome: cut short by a technical problem" in written
    assert "- Problem: Claude isn't answering" in written
    # Bob isn't a contact and left no message, so normally nobody would be told about
    # his call. A call that failed is different.
    [(title, body)] = pushed
    assert "Call from" in title and "Problem: Claude isn't answering" in body


def test_one_bad_answer_is_forgiven_each_time(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, brain=Brain("error", "answer", "error", "answer"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        for expected in (2, 3, 4, 5):  # greeting, then one line per turn
            line.wait(lambda n=expected: len(voice.said) >= n - 1 and line.audio, "the previous line")
            time.sleep(0.1)
            says(line, ear)
            line.wait(lambda n=expected: len(voice.said) >= n, f"line {expected}")
        assert line.closed is None and not line.of_type("error")

    # The failures weren't in a row: an answer in between starts the count again.
    assert voice.said == [GREETING, SAY_AGAIN, "Sure thing.", SAY_AGAIN, "Sure thing."]
    assert "Problem" not in record(settings) and pushed == []


def test_a_rejected_api_key_ends_the_call_at_once(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, brain=Brain("rejected"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait(lambda: line.audio, "the greeting")
        says(line, ear)
        line.wait_closed()

    # Asking the caller to repeat can't help when the key is wrong.
    assert voice.said == [GREETING, GOODBYE]
    [error] = line.of_type("error")
    assert error["message"] == "Claude isn't answering (its API key was rejected)" and error["fatal"]
    assert "its API key was rejected" in record(settings)


@pytest.mark.parametrize(
    "script, why",
    [(("hang", "hang"), "Claude isn't answering (nothing after 0.3 seconds)"), (("timeout", "timeout"), "Claude isn't answering (the request timed out)")],
)
def test_claude_never_answering_is_a_failure_too(settings, monkeypatch, pushed, script, why):
    settings.trouble.answer_timeout_seconds = 0.3
    ear, brain, voice = services(monkeypatch, brain=Brain(*script))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait(lambda: line.audio, "the greeting")
        says(line, ear)
        line.wait(lambda: SAY_AGAIN in voice.said, "being asked to repeat")
        time.sleep(0.1)
        says(line, ear)
        line.wait_closed()

    assert voice.said == [GREETING, SAY_AGAIN, GOODBYE]
    assert line.of_type("error")[0]["message"] == why


# --- the voice ------------------------------------------------------------------------------


def test_a_voice_that_cannot_work_ends_the_call_without_a_goodbye(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, voice=Voice("dead"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait_closed()

    assert voice.said == [GREETING] and line.audio == 0  # it never tried to say sorry with a dead voice
    reason = "Text-to-speech isn't working, so the agent can't speak"
    assert line.of_type("error") == [{"type": "error", "message": reason, "fatal": True}]
    assert f"- Problem: {reason}" in record(settings)
    assert pushed and reason in pushed[0][1]


@pytest.mark.parametrize("trouble", ["mute", "error"])
def test_a_voice_that_stays_silent_is_noticed(settings, monkeypatch, pushed, trouble):
    ear, brain, voice = services(monkeypatch, voice=Voice(trouble, trouble))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait_closed()

    # The greeting was lost, so it's the greeting that's tried again. Then the call ends.
    assert voice.said == [GREETING, GREETING]
    assert line.audio == 0 and line.of_type("error")[0]["message"].startswith("Text-to-speech isn't working")


def test_a_voice_that_recovers_carries_on(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, voice=Voice("error"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait(lambda: line.audio, "the greeting, second time lucky")
        says(line, ear)
        line.wait(lambda: "Sure thing." in voice.said, "an answer")
        assert line.closed is None and not line.of_type("error")
    assert voice.said == [GREETING, GREETING, "Sure thing."]
    assert "Problem" not in record(settings)


# --- hearing --------------------------------------------------------------------------------


def test_going_deaf_twice_in_a_row_ends_the_call(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch)
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait(lambda: line.audio, "the greeting")

        ear.fails()
        line.tick()
        time.sleep(0.2)
        assert voice.said == [GREETING] and line.closed is None  # a dropped connection reconnects quietly
        says(line, ear)
        line.wait(lambda: "Sure thing." in voice.said, "an answer: it can hear again")

        for _ in range(2):  # now it drops and stays down
            time.sleep(0.1)
            ear.fails()
            line.tick()
        line.wait_closed()

    assert voice.said == [GREETING, "Sure thing.", GOODBYE]
    assert line.of_type("error")[0]["message"] == "Speech-to-text isn't working, so the agent can't hear"
    assert brain.asked == 1


# --- a setup that can't start ---------------------------------------------------------------


def test_a_call_that_cannot_start_says_why(settings, monkeypatch, pushed):
    def no_voice(cfg):
        raise ConfigError("CARTESIA_API_KEY is not set; it's needed for text-to-speech with Cartesia. Add it to your .env file.")

    services(monkeypatch)
    monkeypatch.setattr(pipeline_module, "make_tts", no_voice)
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait_closed()

    [error, end] = line.messages
    assert error["type"] == "error" and error["fatal"] and end == {"type": "end"}
    assert error["message"].startswith("The agent isn't set up to talk: CARTESIA_API_KEY is not set")
    assert "- Problem: The agent isn't set up to talk: CARTESIA_API_KEY" in record(settings)
    assert len(pushed) == 1 and "CARTESIA_API_KEY" in pushed[0][1]

    # A second caller hits the same problem. It's on record, but the owner isn't told twice.
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        Line(ws).wait_closed()
    assert len(list((settings.root / "data" / "calls").rglob("*.md"))) == 2
    assert len(pushed) == 1


def test_a_crash_is_reported_without_its_internals(settings, monkeypatch, pushed):
    def explode(cfg, **options):
        raise RuntimeError("secret-internal-detail")

    services(monkeypatch)
    monkeypatch.setattr(pipeline_module, "make_stt", explode)
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **BOB)
        line = Line(ws)
        line.wait_closed()
    [error] = line.of_type("error")
    assert "internal error" in error["message"] and "secret-internal-detail" not in json.dumps(line.messages)
    assert "secret-internal-detail" not in record(settings)


# --- a voice chat carries on ----------------------------------------------------------------


def test_a_voice_chat_carries_on_and_tells_you(settings, monkeypatch, pushed):
    ear, brain, voice = services(monkeypatch, brain=Brain("error", "error", "answer"), voice=Voice("ok", "ok", "dead"))
    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        start_call(ws, **ME)
        line = Line(ws)

        for attempt in (1, 2):  # a friend asks twice; Claude fails both times
            time.sleep(0.1)
            says(line, ear, "Alex, are you coming on Saturday?")
            line.wait(lambda n=attempt: len(line.of_type("error")) >= n, f"problem {attempt}")
        assert line.of_type("error") == [{"type": "error", "message": "Claude isn't answering", "fatal": False}] * 2
        assert line.closed is None and voice.said == []  # no "say that again?" in front of your friends

        ws.send_text(json.dumps({"type": "say", "text": "I'm in, see you Saturday"}))  # you can still type
        line.wait(lambda: line.audio, "the typed line, spoken")

        ear.fails(for_good=True)  # then it goes deaf for good: you're told, and typing still works
        line.tick()
        line.wait(lambda: len(line.of_type("error")) == 3, "being told it can't hear")
        assert line.of_type("error")[-1] == {"type": "error", "message": "Speech-to-text isn't working, so the agent can't hear", "fatal": False}
        heard = line.audio
        ws.send_text(json.dumps({"type": "say", "text": "Sorry, my setup is acting up"}))
        line.wait(lambda: line.audio > heard, "another typed line")

        ws.send_text(json.dumps({"type": "say", "text": "Can anyone hear me?"}))  # the voice itself dies
        line.wait_closed()

    assert line.of_type("error")[-1] == {"type": "error", "message": "Text-to-speech isn't working, so the agent can't speak", "fatal": True}
    assert line.messages[-1] == {"type": "end"}
    assert not (settings.root / "data" / "calls").exists()  # a friends' chat still isn't written down
    assert pushed == []  # and you were there: no need to notify you


# --- counting failures ------------------------------------------------------------------------


async def test_a_failure_right_after_a_recovery_still_counts(settings):
    """Several errors from one failure count once. A failure after the service has worked
    again is a new one, even a moment later."""
    from types import SimpleNamespace

    session = SimpleNamespace(id="c1", greeting=GREETING, failure=None, fail=lambda reason: None)
    hear, think, speak = object(), object(), object()
    health = health_module.CallHealth(session, CALL.trouble(settings), hear=hear, think=think, speak=speak)

    health._failed(health_module.SPEAK)
    health._failed(health_module.SPEAK)  # the same failure, reported twice
    assert health._failures[health_module.SPEAK] == 1
    health._works(health_module.SPEAK)  # sound came out
    assert health._failures[health_module.SPEAK] == 0
    health._failed(health_module.SPEAK)  # and then it broke again straight away
    assert health._failures[health_module.SPEAK] == 1
    health.close()


# --- what each conversation type asks for ---------------------------------------------------


def test_the_conversation_type_decides_what_trouble_means(settings):
    call = CALL.trouble(settings)
    assert call == Trouble(answer_seconds=10.0, retry_line=SAY_AGAIN, give_up_after=2, goodbye=GOODBYE)
    assert VOICE_CHAT.trouble(settings) == Trouble()  # silence is fine, never gives up, says nothing

    settings.trouble.say_again = "Come again?"
    settings.trouble.answer_timeout_seconds = 4
    assert CALL.trouble(settings).retry_line == "Come again?" and CALL.trouble(settings).answer_seconds == 4


# --- the notes: a bad edit doesn't take calls down --------------------------------------------


def test_notes_that_stop_loading_keep_the_last_good_copy(settings):
    reported: list[str] = []
    provider = KnowledgeProvider(settings, on_problem=reported.append)
    good = provider.get()
    notes = settings.root / "me" / "about-me.md"

    notes.write_text(notes.read_text() + "\n## Oops\n<!-- tier: freinds -->\nA typo in the marker above.\n")
    assert provider.get() is good and provider.get() is good  # still answering calls
    assert len(reported) == 1 and "last good copy" in reported[0] and "freinds" in reported[0]

    notes.write_text(EXAMPLE.read_text() + "\n## New\nFixed now.\n")
    fixed = provider.get()
    assert fixed is not good and len(reported) == 1

    notes.write_text("# Broken from the start\n<!-- tier: freinds -->\nNo good.\n")
    with pytest.raises(ValueError, match="freinds"):  # at startup there's nothing to fall back on
        KnowledgeProvider(settings).get()
