from datetime import UTC, datetime
from pathlib import Path

import pytest
from helpers import use

from voiceagentme.agent import (
    CallSession,
    ContactBook,
    simulated_caller,
    transcript_from_messages,
)
from voiceagentme.agent.callers import ContactsFile, normalize_phone
from voiceagentme.agent.notify import Notifier
from voiceagentme.config import Settings
from voiceagentme.knowledge import KnowledgeBase, Tier

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"

CONTACTS = ContactsFile.model_validate(
    {
        "owner": {"phones": ["+15550000000"], "discord_ids": ["999"]},
        "contacts": [
            {"name": "Elena Rivera", "relationship": "mom", "tier": "family", "phones": ["(555) 111-2222"], "allow_transfer": True, "notes": "Ask about her garden."},
            {"name": "Priya Shah", "relationship": "coworker", "phones": ["+15553334444"], "discord_ids": ["123"], "ids": {"myapp": ["p@x.com"]}},
        ],
    }
)


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate(
        {
            "owner": {"name": "Alex Rivera", "timezone": "America/Chicago", "transfer_number": "+15559990000"},
            "notify": {"summarize": False},
        }
    )
    s.root = tmp_path
    return s


@pytest.fixture
def kb(settings) -> KnowledgeBase:
    return KnowledgeBase.load(settings)


def test_phone_normalization():
    assert normalize_phone("(555) 111-2222") == "+15551112222"
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"
    assert normalize_phone("") == ""


def test_identify_phone_caps_unverified_callers():
    book = ContactBook(CONTACTS)
    verified = book.identify_phone("+15551112222", stir_verstat="TN-Validation-Passed-A")
    assert verified.tier is Tier.TRUSTED and verified.name == "Elena Rivera"
    spoofable = book.identify_phone("+15551112222", stir_verstat="TN-Validation-Passed-C")
    assert spoofable.tier is Tier.CONTACTS and "isn't carrier-verified" in spoofable.tier_note
    relaxed = book.identify_phone("+15551112222", unverified_max_tier=Tier.TRUSTED)
    assert relaxed.tier is Tier.TRUSTED
    stranger = book.identify_phone("+15557778888", stir_verstat="TN-Validation-Passed-A")
    assert stranger.tier is Tier.PUBLIC and stranger.name is None
    owner = book.identify_phone("+15550000000", stir_verstat="TN-Validation-Passed-A")
    assert owner.is_owner and owner.tier is Tier.TRUSTED


def test_identify_platform_and_groups():
    book = ContactBook(CONTACTS)
    assert book.identify_platform("discord", "123", "priya").name == "Priya Shah"
    assert book.identify_platform("discord", "555", "rando").tier is Tier.PUBLIC
    assert book.identify_platform("myapp", "p@x.com").name == "Priya Shah"
    assert book.identify_platform("myapp", "123").name is None  # IDs are per platform
    group = book.identify_group("discord", [("999", "me"), ("555", "rando")])
    assert group.tier is Tier.PUBLIC  # lowest tier wins


def test_system_prompt_is_stable_and_tier_filtered(settings, kb):
    book = ContactBook(CONTACTS)
    public = CallSession(settings, kb, simulated_caller(Tier.PUBLIC)).system_prompt
    # Cacheable: a different public caller, on a different channel, gets the same bytes.
    assert public == CallSession(settings, kb, book.identify_phone("+15557778888"), channel_can_transfer=True).system_prompt
    assert "You are Alex Rivera" in public
    assert "never claim to be human" in public
    assert "Fieldnote" not in public and "Biscuit" not in public
    trusted = CallSession(settings, kb, simulated_caller(Tier.TRUSTED)).system_prompt
    assert "Biscuit" in trusted and "January 14" not in trusted


def test_call_context_and_greeting(settings, kb):
    book = ContactBook(CONTACTS)
    mom = book.identify_phone("+15551112222", stir_verstat="TN-Validation-Passed-A")
    when = datetime(2026, 11, 27, 21, 42, tzinfo=UTC)
    session = CallSession(settings, kb, mom, channel_can_transfer=True, now=when)
    assert session.greeting == "Hey Elena! What's up?"
    assert "Elena Rivera (your mom)" in session.call_context
    assert "Ask about her garden." in session.call_context
    assert "3:42 PM" in session.call_context  # converted to America/Chicago
    assert "Transfer to the real you: available" in session.call_context
    assert session.system_prompt not in session.call_context  # per-call data stays out of the prompt

    stranger = CallSession(settings, kb, book.identify_phone("+15557778888"))
    assert stranger.greeting == "Hey, this is Alex. Who's calling?"


def test_upfront_disclosure_greeting(settings, kb):
    settings.policy.disclosure = "upfront"
    session = CallSession(settings, kb, simulated_caller(Tier.PUBLIC))
    assert "AI" in session.greeting
    assert "already said in your greeting" in session.system_prompt


def test_tools_messages_and_transfer_rules(settings, kb):
    book = ContactBook(CONTACTS)
    mom = CallSession(settings, kb, book.identify_phone("+15551112222", stir_verstat="TN-Validation-Passed-A"), channel_can_transfer=True)
    saved = use(mom, "take_message", {"message": "Call me about Sunday dinner", "urgency": "normal"})
    assert not saved.is_error and not saved.ends_conversation
    [msg] = mom.messages
    assert msg.caller_name == "Elena Rivera" and msg.callback_number == "+15551112222"
    bad = use(mom, "take_message", {"message": "x", "urgency": "whenever"})
    assert bad.is_error and "urgency" in bad.result and len(mom.messages) == 1  # told why; nothing saved
    transfer = {"reason": "urgent", "message_to_caller": "Hang on"}
    put_through = use(mom, "transfer_call", transfer)
    assert put_through.say == "Hang on" and put_through.ends_conversation
    assert mom.transfer_to == "+15559990000"

    coworker = CallSession(settings, kb, book.identify_phone("+15553334444"), channel_can_transfer=True)
    refused = use(coworker, "transfer_call", transfer)  # not marked allow_transfer
    assert refused.is_error and not refused.ends_conversation and coworker.transfer_to is None
    discord = CallSession(settings, kb, book.identify_platform("discord", "123"), channel_can_transfer=False)
    assert "transfer_call" in [t.name for t in discord.tools]  # same tool list, so the prompt prefix caches
    assert use(discord, "transfer_call", transfer).is_error

    goodbye = use(discord, "end_call", {"goodbye": "Alright, talk soon!"})
    assert goodbye.say == "Alright, talk soon!" and goodbye.ends_conversation
    assert discord.outcome == "ended by the agent"
    assert use(discord, "no_such_tool").is_error


def test_retrieval_mode_tools_and_notes(settings):
    settings.knowledge.full_context_max_tokens = 100
    kb = KnowledgeBase.load(settings)
    session = CallSession(settings, kb, simulated_caller(Tier.CONTACTS))
    assert session.mode == "retrieval"
    assert session.tools[0].name == "lookup_about_me"
    assert "<topics>" in session.system_prompt and "<notes>" not in session.system_prompt
    note = session.retrieval_note("what are you up to on saturday?")
    assert note and "Crux" in note
    assert session.retrieval_note("saturday climbing at crux") is None  # not repeated
    assert "Crux" in use(session, "lookup_about_me", {"query": "climbing gym"}).result
    assert session.tool("lookup_about_me").filler  # voice says "one sec" while it runs


def test_transcript_and_record(settings, kb, tmp_path):
    session = CallSession(settings, kb, simulated_caller(Tier.PUBLIC, channel="web"))
    messages = [
        {"role": "user", "content": session.call_context},
        {"role": "assistant", "content": session.greeting},
        {"role": "user", "content": [{"type": "text", "text": "hi it's Bob"}, {"type": "text", "text": "<retrieved_notes>x</retrieved_notes>"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Hey Bob!"}]},
        {"role": "tool", "content": "ignored"},
    ]
    transcript = transcript_from_messages(messages)
    assert transcript == [("agent", session.greeting), ("caller", "hi it's Bob"), ("agent", "Hey Bob!")]
    use(session, "take_message", {"message": "Call Bob back", "urgency": "low", "caller_name": "Bob"})
    session.finish(transcript)
    path = Notifier(settings).call_finished(session)
    text = path.read_text()
    assert "Call Bob back" in text and "hi it's Bob" in text
    assert path.is_relative_to(tmp_path / "data" / "calls")
