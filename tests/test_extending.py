"""The app grows by adding, not editing.

A new tool and a new conversation type are defined below, in this test file. They then run
through the text chat, the voice tool handler, the turn-taking setup, and a whole call over
the bridge, without any change to the library. If one of these tests needs a library edit
to pass, a seam has closed up.
"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from pipecat.frames.frames import EndWorkerFrame, TTSSpeakFrame  # noqa: E402
from test_channels import FakeLLM, FakeParams, FakeTTS, PassThrough  # noqa: E402
from test_conversations import scripted_chat  # noqa: E402
from test_model_calls import text_message, tool_message  # noqa: E402

from voiceagentme.agent import (  # noqa: E402
    VOICE_CHAT,
    CallSession,
    Conversation,
    Listening,
    Tool,
    ToolOutcome,
    simulated_caller,
)
from voiceagentme.agent.prompt import core_rules  # noqa: E402
from voiceagentme.agent.tools import END_CALL, TAKE_MESSAGE  # noqa: E402
from voiceagentme.channels import bridge as bridge_module  # noqa: E402
from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.config import Settings  # noqa: E402
from voiceagentme.knowledge import KnowledgeBase, Tier  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402
from voiceagentme.voice.groupchat import (  # noqa: E402
    ChatGate,
    OverheardLog,
    QuietFilter,
)
from voiceagentme.voice.pipeline import tool_handler, tools_schema  # noqa: E402
from voiceagentme.voice.turns import (  # noqa: E402
    AddressedByName,
    EveryUtterance,
    turn_taking,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"


# --- a new tool: async, with its own instruction, defined in one place ----------------------


async def _check_weather(session: CallSession, args: dict) -> str:
    await asyncio.sleep(0)  # stands in for a call to a weather service
    return f"Sunny and 72 in {args['city']}."


CHECK_WEATHER = Tool(
    name="check_weather",
    description="Look up today's weather in a city.",
    properties={"city": {"type": "string", "description": "The city to check."}},
    required=("city",),
    run=_check_weather,
    guidance="If the caller asks about the weather, look it up with check_weather instead of guessing.",
    filler=True,
)

# One that says something and lets the conversation carry on.
PLEASE_HOLD = Tool(
    name="please_hold",
    description="Ask the caller to hold for a moment.",
    properties={},
    required=(),
    run=lambda session, args: ToolOutcome("They're holding.", say="One moment, please."),
)

# One that's only offered when the setup has it switched on.
SECRET_MENU = Tool(
    name="secret_menu",
    description="Read out the secret menu.",
    properties={},
    required=(),
    run=lambda session, args: "Off-menu tacos.",
    enabled=lambda session: session.settings.owner.speaking_style == "taqueria",
)


# --- a new conversation type: a voicemail box -------------------------------------------------


class Voicemail(Conversation):
    name = "voicemail"
    persona = """\
You are {name}'s voicemail. {never_human} {plain_speech}

# What you know
{already_filtered}
- {no_inventing} say you'll pass the question on.
- {stay_in_bounds}

# Limits
{no_commitments} {no_codes}

# What to do
- Take a message with take_message, then finish with end_call.{tool_notes}

{knowledge}"""
    tools = (TAKE_MESSAGE, END_CALL, CHECK_WEATHER, PLEASE_HOLD, SECRET_MENU)
    bounds = "this voicemail box"

    def greeting(self, settings, caller) -> str:
        return f"You've reached {settings.owner.first_name}'s voicemail."

    def listening(self, settings) -> Listening:
        return Listening(idle_seconds=5, max_minutes=2)


VOICEMAIL = Voicemail()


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
def session(settings) -> CallSession:
    return CallSession(settings, KnowledgeBase.load(settings), simulated_caller(Tier.PUBLIC), kind=VOICEMAIL)


def test_new_type_gets_the_shared_rules_and_its_tools_instructions(session):
    for rule in core_rules(first="Alex", audience="this caller", bounds="this voicemail box").values():
        assert rule in session.system_prompt
    assert "look it up with check_weather" in session.system_prompt  # the tool brought its own instruction
    assert [t.name for t in session.tools] == ["take_message", "end_call", "check_weather", "please_hold"]
    assert session.greeting == "You've reached Alex's voicemail."

    session.settings.owner.speaking_style = "taqueria"  # the setup now switches the extra tool on
    assert CallSession(session.settings, session.kb, session.caller, kind=VOICEMAIL).has_tool("secret_menu")


def test_new_type_can_search_notes_without_asking_for_it(settings):
    settings.knowledge.full_context_max_tokens = 100  # notes too big for the prompt
    session = CallSession(settings, KnowledgeBase.load(settings), simulated_caller(Tier.CONTACTS), kind=VOICEMAIL)
    # The prompt's shared "About you" section says to search, so the tool has to be there.
    assert "search with lookup_about_me" in session.system_prompt
    assert session.tools[0].name == "lookup_about_me"
    assert [t.name for t in session.tools].count("lookup_about_me") == 1


def test_new_tool_and_type_in_the_text_chat(session, monkeypatch, capsys):
    responses = [
        tool_message("check_weather", {"city": "Austin"}),
        text_message("It's sunny and 72."),
        tool_message("end_call", {"goodbye": "Thanks for calling!"}, tool_id="toolu_2"),
    ]
    chat = scripted_chat(session, responses, ["what's the weather in Austin?", "ok bye"], monkeypatch)

    weather_result = chat.client.requests[1]["messages"][-1]["content"][0]
    assert weather_result["content"] == "Sunny and 72 in Austin."
    assert [t["name"] for t in chat.client.requests[0]["tools"]] == ["take_message", "end_call", "check_weather", "please_hold"]
    out = capsys.readouterr().out
    assert "You've reached Alex's voicemail." in out and "Thanks for calling!" in out
    assert session.outcome == "ended by the agent"


async def test_new_tool_on_a_live_call(session):
    schema = tools_schema(session)
    assert "check_weather" in [f.name for f in schema.standard_tools]

    asked = FakeParams({"city": "Austin"})
    await tool_handler(session, session.tool("check_weather"))(asked)
    assert asked.results == [("Sunny and 72 in Austin.", None)] and asked.frames == []
    assert session.tool("check_weather").filler  # the pipeline covers the pause with "One sec."

    held = FakeParams({})
    await tool_handler(session, session.tool("please_hold"))(held)
    assert [type(f) for f in held.frames] == [TTSSpeakFrame] and held.frames[0].text == "One moment, please."
    assert held.results == [("They're holding.", None)]  # and the model carries on

    bye = FakeParams({"goodbye": "Thanks for calling!"})
    await tool_handler(session, session.tool("end_call"))(bye)
    assert [type(f) for f in bye.frames] == [TTSSpeakFrame, EndWorkerFrame]


def test_turn_taking_follows_each_types_listening_policy(settings):
    answering = turn_taking(VOICEMAIL.listening(settings))
    assert type(answering) is EveryUtterance and answering.stt_options() == {}
    assert answering.user_params().user_idle_timeout == 5
    assert answering.before_aggregator() == answering.before_llm() == answering.after_llm() == []

    in_a_group = turn_taking(VOICE_CHAT.listening(settings), quiet_marker=VOICE_CHAT.quiet_marker)
    assert type(in_a_group) is AddressedByName
    assert in_a_group.stt_options() == {"keyterms": ["Alex"], "label_speakers": True}
    assert in_a_group.user_params().user_idle_timeout == 0
    stages = [*in_a_group.before_aggregator(), *in_a_group.before_llm(), *in_a_group.after_llm()]
    assert [type(stage) for stage in stages] == [OverheardLog, ChatGate, QuietFilter]


def test_new_type_runs_a_whole_call_over_the_bridge(settings, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **options: PassThrough())
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: FakeTTS())
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: FakeLLM())
    monkeypatch.setenv("BRIDGE_TOKEN", "right")
    # The only wiring a new kind of client needs: one row in the bridge's table.
    monkeypatch.setitem(bridge_module.PROFILES, "voicemail", replace(bridge_module.DEFAULT_PROFILE, kind=VOICEMAIL))

    client = TestClient(server_module.create_app(settings))
    with client.websocket_connect("/bridge/ws") as ws:
        ws.send_text(json.dumps({"type": "start", "token": "right", "channel": "voicemail", "sample_rate": 16000, "caller": {"id": "7", "name": "bob"}}))
        ws.send_bytes(b"\x00\x00" * 320)
        assert len(ws.receive_bytes()) > 0  # the voicemail greeting, spoken

    # The call was written up like any other. (The test hangs up mid-greeting, so there's
    # no transcript to check: a line only counts as said once it has finished playing.)
    [record] = (settings.root / "data" / "calls").rglob("*.md")
    assert "- Channel: voicemail (7)" in record.read_text()
