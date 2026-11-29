"""Conversation types and the tool registry: the structure that keeps them from drifting."""

import re
from pathlib import Path

import pytest
from helpers import use
from test_live import MOM, live_context
from test_model_calls import FakeClient, text_message, tool_message

from voiceagentme.agent import (
    CALL,
    KINDS,
    VOICE_CHAT,
    CallLog,
    CallSession,
    ContactBook,
    simulated_caller,
)
from voiceagentme.agent.callers import ContactsFile, voice_chat_caller
from voiceagentme.agent.chat import TextChat
from voiceagentme.agent.notify import Notifier
from voiceagentme.agent.prompt import core_rules
from voiceagentme.config import Settings
from voiceagentme.knowledge import CALLER_TIERS, KnowledgeBase, Tier

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
ALL_TOOLS = {tool.name for kind in KINDS.values() for tool in kind.tools}
CONTACTS = ContactsFile.model_validate(
    {"contacts": [{"name": "Elena Rivera", "relationship": "mom", "tier": "trusted", "phones": [MOM], "allow_transfer": True}]}
)


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate(
        {
            "owner": {"name": "Alex Rivera", "short_name": "Alex", "timezone": "America/Chicago", "transfer_number": "+15559990000"},
            "notify": {"summarize": False},
        }
    )
    s.root = tmp_path
    return s


@pytest.fixture
def book() -> ContactBook:
    return ContactBook(CONTACTS)


def setups(settings, book, monkeypatch):
    """Every combination that changes the prompt or tools: features on/off, notes small/large."""
    for features in (False, True):
        live = live_context(settings, book, monkeypatch, code_word="blue pineapple" if features else None, calendar=features)
        for limit in (60_000, 100):
            settings.knowledge.full_context_max_tokens = limit
            yield live, KnowledgeBase.load(settings)


def sessions(settings, book, monkeypatch):
    for live, kb in setups(settings, book, monkeypatch):
        for kind in KINDS.values():
            for tier in CALLER_TIERS:
                yield CallSession(settings, kb, kind.test_caller(settings, tier), kind=kind, live=live)


# --- the shared rules can't drift between conversation types --------------------------------


def test_every_conversation_type_carries_the_core_rules(settings, book, monkeypatch):
    for session in sessions(settings, book, monkeypatch):
        kind = session.kind
        rules = core_rules(first="Alex", audience=kind.audience, bounds=kind.bounds)
        for name, rule in rules.items():
            assert rule in session.system_prompt, f"{kind.name} prompt is missing the {name} rule"
        template_gaps = re.findall(r"\{[a-z_]+\}", session.system_prompt)
        assert not template_gaps, f"{kind.name} prompt has unfilled placeholders: {template_gaps}"


def test_prompts_only_mention_tools_the_conversation_has(settings, book, monkeypatch):
    for session in sessions(settings, book, monkeypatch):
        offered = {tool.name for tool in session.tools}
        told_about = {name for name in ALL_TOOLS if name in session.system_prompt + session.call_context}
        assert told_about <= offered, f"{session.kind.name} prompt mentions tools it doesn't have: {told_about - offered}"


def test_prompt_and_tools_depend_on_the_tier_never_on_the_caller(settings, book, monkeypatch):
    live = live_context(settings, book, monkeypatch, code_word="blue pineapple", calendar=True)
    kb = KnowledgeBase.load(settings)
    trusted = [
        CallSession(settings, kb, simulated_caller(Tier.TRUSTED), live=live),
        CallSession(settings, kb, book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A"), live=live, channel_can_transfer=True),
    ]
    assert trusted[0].system_prompt == trusted[1].system_prompt  # the cached part is shared
    assert [t.anthropic() for t in trusted[0].tools] == [t.anthropic() for t in trusted[1].tools]
    assert trusted[0].call_context != trusted[1].call_context  # who's calling lives here instead


# --- what distinguishes the two types -------------------------------------------------------


def test_call_and_voice_chat_differ_where_they_should(settings, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    kb = KnowledgeBase.load(settings)
    call = CallSession(settings, kb, simulated_caller(Tier.CONTACTS), kind=CALL, live=live)
    chat = CallSession(settings, kb, voice_chat_caller(Tier.CONTACTS), kind=VOICE_CHAT, live=live)

    assert call.greeting and not chat.greeting  # a call is answered; a chat is already going
    assert "end_call" in call.system_prompt and "[quiet]" in chat.system_prompt
    assert "Transfer to the real you" in call.call_context and "Transfer" not in chat.call_context

    listen_call, listen_chat = CALL.listening(settings), VOICE_CHAT.listening(settings)
    assert not listen_call.wake_names and listen_call.idle_seconds == 12 and listen_call.max_minutes == 15
    assert listen_chat.wake_names == ("Alex",) and listen_chat.follow_up_seconds == 20
    assert not listen_chat.idle_seconds and not listen_chat.max_minutes  # silence is normal; no time limit


def test_what_is_kept_afterwards_is_the_conversation_types_call(settings, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    kb = KnowledgeBase.load(settings)
    said = [("caller", "hey Alex, you in?"), ("agent", "For sure.")]

    call = CallSession(settings, kb, simulated_caller(Tier.PUBLIC), kind=CALL, live=live)
    call.finish(said)
    assert call.transcript == said and call.worth_recording

    chat = CallSession(settings, kb, voice_chat_caller(Tier.CONTACTS), kind=VOICE_CHAT, live=live)
    chat.finish(said)
    assert chat.transcript == [] and not chat.worth_recording  # friends' conversation isn't kept...
    use(chat, "take_message", {"message": "Tell Alex the trip moved to Sunday", "urgency": "normal"})
    assert chat.worth_recording  # ...but a message taken for you is

    settings.voice_chat.save_transcripts = True
    kept = CallSession(settings, kb, voice_chat_caller(Tier.CONTACTS), kind=VOICE_CHAT, live=live)
    kept.finish(said)
    assert kept.transcript == said


# --- the text chat runs any conversation type through the same tools ------------------------


def scripted_chat(session, responses, lines, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    chat = TextChat(session.settings, session, show_usage=False)
    chat.client = FakeClient(responses)
    typed = iter(lines)

    def read(prompt=""):
        try:
            return next(typed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", read)
    chat.run()
    return chat


def test_text_chat_as_a_voice_chat(settings, book, monkeypatch, capsys):
    live = live_context(settings, book, monkeypatch)
    session = CallSession(settings, KnowledgeBase.load(settings), VOICE_CHAT.test_caller(settings), kind=VOICE_CHAT, live=live)
    responses = [text_message("[quiet]"), text_message("Honestly, I'm in.")]
    chat = scripted_chat(session, responses, ["person 1: did you see the game?", "person 2: Alex, you in for Saturday?"], monkeypatch)

    first = chat.client.requests[0]
    assert first["system"][0]["text"] == session.system_prompt
    assert [m["role"] for m in first["messages"]] == ["user", "user"]  # context, then the chat: no greeting
    assert [t["name"] for t in first["tools"]] == ["take_message"]
    assert "stays quiet" in capsys.readouterr().out
    assert session.caller.tier is Tier.CONTACTS  # voice_chat.default_tier
    assert session.transcript == []  # not kept for a voice chat


def test_text_chat_and_voice_share_one_tool_implementation(settings, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    kb = KnowledgeBase.load(settings)
    mom = book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A")
    args = {"reason": "her car broke down", "message_to_caller": "Hang on, putting you through."}

    typed = CallSession(settings, kb, mom, live=live, channel_can_transfer=True)
    chat = scripted_chat(typed, [tool_message("transfer_call", args)], ["It's urgent, my car broke down"], monkeypatch)
    in_chat = chat.messages[-1]["content"][0]

    direct = CallSession(settings, kb, mom, live=live, channel_can_transfer=True)
    outcome = use(direct, "transfer_call", args)

    assert in_chat["content"] == outcome.result and "is_error" not in in_chat
    assert typed.transfer_to == direct.transfer_to == "+15559990000"
    assert typed.outcome == direct.outcome == "transferred to the real you (her car broke down)"
    assert len(chat.client.requests) == 1  # the conversation was over: no further model turn


def test_recording_a_chat_goes_through_the_sessions_notifier(settings, book, monkeypatch):
    live = live_context(settings, book, monkeypatch)
    kb = KnowledgeBase.load(settings)
    caller = book.identify_phone(MOM, stir_verstat="TN-Validation-Passed-A")
    message = {"message": "Call me when you land", "urgency": "normal"}

    unrecorded = CallSession(settings, kb, caller, live=live)
    scripted_chat(unrecorded, [tool_message("take_message", message), text_message("Got it.")], ["tell Alex to call me"], monkeypatch)
    log = CallLog(settings)
    assert log.recent() == [] and not (settings.root / "data" / "calls").exists()

    recorded = CallSession(settings, kb, caller, live=live, notifier=Notifier(settings))
    scripted_chat(recorded, [tool_message("take_message", message), text_message("Got it.")], ["tell Alex to call me"], monkeypatch)
    [record] = (settings.root / "data" / "calls").rglob("*.md")
    assert "Call me when you land" in record.read_text()
    assert [m.text for m in log.open_messages()] == ["Call me when you land"]
    assert [(call.caller_name, call.channel, call.remembered) for call in log.recent()] == [("Elena Rivera", "phone", True)]


# --- command line -----------------------------------------------------------------------------


def test_cli_inspects_any_conversation_type(tmp_path, capsys, monkeypatch):
    from voiceagentme.cli import main

    monkeypatch.delenv("CODE_WORD", raising=False)
    monkeypatch.delenv("CALENDAR_ICS_URL", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    config = tmp_path / "config" / "agent.yaml"
    config.write_text("owner:\n  name: Alex Rivera\n  short_name: Alex\n")
    run = lambda *args: main(["--config", str(config), *args])  # noqa: E731

    run("inspect", "--prompt", "public")
    assert "answering Alex's phone and voice calls" in capsys.readouterr().out
    run("inspect", "--prompt", "contacts", "--kind", "voice_chat")
    out = capsys.readouterr().out
    assert "in a group voice chat on Alex's own account" in out and "Fieldnote" in out

    with pytest.raises(SystemExit):
        run("inspect", "--prompt", "public", "--kind", "seance")
    assert "call, voice_chat" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run("chat", "--kind", "voice_chat", "--caller", "Elena")
    assert "can't tell who's speaking" in capsys.readouterr().err
