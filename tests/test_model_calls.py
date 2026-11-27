"""Distillation, ingest caching, and the text-chat tool loop, against a scripted fake Claude client."""

from pathlib import Path
from types import SimpleNamespace

import anthropic
import pytest

from voiceagentme.agent import CallSession, simulated_caller
from voiceagentme.agent.chat import TextChat
from voiceagentme.config import Settings
from voiceagentme.knowledge import KnowledgeBase, Tier, ingest
from voiceagentme.knowledge.distill import distill_profiles, profile_key, tier_blocks

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"


def usage():
    return SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)


def text_message(text, stop="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=usage())


def tool_message(name, args, tool_id="toolu_1"):
    return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=tool_id, name=name, input=args)], stop_reason="tool_use", usage=usage())


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for block in self.message.content:
            if block.type == "text":
                yield SimpleNamespace(type="text", text=block.text)

    def get_final_message(self):
        return self.message


class FakeClient:
    def __init__(self, responses=None, token_count=1234):
        self.responses = list(responses or [])
        self.requests = []
        self.token_requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))
        self.messages = SimpleNamespace(count_tokens=self._count)
        self._token_count = token_count

    def _stream(self, **kwargs):
        # Snapshot the conversation: the caller keeps appending to the same list.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return FakeStream(self.responses.pop(0))

    def _count(self, **kwargs):
        self.token_requests.append(kwargs)
        return SimpleNamespace(input_tokens=self._token_count)


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate({"owner": {"name": "Alex Rivera"}, "notify": {"summarize": False}})
    s.root = tmp_path
    return s


def test_distill_builds_each_tier_from_its_own_notes():
    client = FakeClient([text_message("public profile"), text_message("contacts profile")])
    out = distill_profiles(
        {Tier.PUBLIC: "PUBLIC NOTES", Tier.CONTACTS: "CONTACT NOTES", Tier.TRUSTED: ""},
        owner="Alex",
        model="claude-opus-5-5",
        effort="high",
        client=client,
    )
    assert out[Tier.PUBLIC][1] == "public profile"
    assert out[Tier.CONTACTS][1] == "contacts profile"
    assert out[Tier.TRUSTED][1] == "contacts profile"  # nothing trusted-only: reused, no third call
    assert len(client.requests) == 2

    public_req, contacts_req = client.requests
    public_text = str(public_req["messages"])
    assert "PUBLIC NOTES" in public_text and "CONTACT NOTES" not in public_text
    blocks = contacts_req["messages"][0]["content"]
    assert [b.get("cache_control") for b in blocks[:2]] == [{"type": "ephemeral"}] * 2  # shared prefix cached
    assert contacts_req["output_config"] == {"effort": "high"}
    assert contacts_req["fallbacks"] == "default"


def test_distill_skips_cached_profiles():
    notes = {Tier.PUBLIC: "P", Tier.CONTACTS: "C", Tier.TRUSTED: ""}
    public_key = profile_key(tier_blocks(notes, Tier.PUBLIC), owner="Alex", model="m", effort="high")
    client = FakeClient([text_message("contacts profile")])
    out = distill_profiles(
        notes,
        owner="Alex",
        model="m",
        effort="high",
        client=client,
        cached={public_key: "cached public"}.get,
    )
    assert out[Tier.PUBLIC] == (public_key, "cached public")
    assert out[Tier.CONTACTS][1] == "contacts profile"
    assert len(client.requests) == 1  # only the uncached tier called the model


def test_ingest_caches_token_counts_and_profiles(settings, monkeypatch):
    responses = [text_message(f"{tier} profile") for tier in ("public", "contacts", "trusted")]
    fake = FakeClient(responses, token_count=777)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: fake)

    kb = ingest(settings)
    assert len(fake.requests) == 3 and len(fake.token_requests) == 3
    view = kb.view(Tier.CONTACTS)
    assert view.tokens == 777 and view.tokens_exact
    assert view.profile == "contacts profile"

    # A fresh load reads both from the cache; a second ingest makes no model calls.
    assert KnowledgeBase.load(settings).view(Tier.TRUSTED).profile == "trusted profile"
    ingest(settings)
    assert len(fake.requests) == 3 and len(fake.token_requests) == 3

    # Editing the notes invalidates the affected entries.
    path = settings.root / "me" / "about-me.md"
    path.write_text(path.read_text().replace("Biscuit", "Waffles"))
    assert KnowledgeBase.load(settings).view(Tier.TRUSTED).profile == ""
    assert KnowledgeBase.load(settings).view(Tier.PUBLIC).profile == "public profile"


def test_text_chat_runs_tools_and_hangs_up(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    kb = KnowledgeBase.load(settings)
    session = CallSession(settings, kb, simulated_caller(Tier.PUBLIC))
    chat = TextChat(settings, session, show_usage=False)
    chat.client = FakeClient(
        [
            tool_message("take_message", {"caller_name": "Bob", "message": "Call Bob about the bike", "urgency": "normal"}),
            text_message("Got it, I'll pass that along."),
            tool_message("end_call", {"goodbye": "Alright, talk soon!"}, tool_id="toolu_2"),
        ]
    )
    lines = iter(["Hi, it's Bob. Can you tell Alex to call me about the bike?", "Thanks, bye!"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(lines))
    chat.run()

    assert [m.message for m in session.messages] == ["Call Bob about the bike"]
    assert session.outcome == "ended by the agent"
    first = chat.client.requests[0]
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert first["system"][0]["text"] == session.system_prompt
    assert all(t["eager_input_streaming"] for t in first["tools"])
    assert first["messages"][0]["content"] == session.call_context
    second = chat.client.requests[1]
    assert second["messages"][-1]["content"][0]["type"] == "tool_result"
    assert len(chat.client.requests) == 3  # nothing sent after end_call


def test_text_chat_reports_bad_tool_input_to_the_model(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    session = CallSession(settings, KnowledgeBase.load(settings), simulated_caller(Tier.PUBLIC))
    chat = TextChat(settings, session, show_usage=False)
    chat.client = FakeClient([tool_message("take_message", {"message": "hi"}), text_message("Sorry, one more time?")])
    lines = iter(["leave a message"])

    def fake_input(prompt=""):
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", fake_input)
    chat.run()
    result = chat.client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and "urgency" in result["content"]
    assert session.messages == []
