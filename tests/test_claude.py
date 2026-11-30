"""Every route to Claude asks for the same things the same way, and the live-call route,
which leans on a part of Pipecat that isn't promised to stay, is checked against Pipecat itself."""

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from voiceagentme import claude
from voiceagentme.config import Settings

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"


def test_fallbacks_are_added_without_losing_what_was_there():
    request = {"model": "m", "betas": ["interleaved-thinking-2025-05-14"]}
    asked = claude.with_fallbacks(request)
    assert asked == {"model": "m", "betas": ["interleaved-thinking-2025-05-14", claude.FALLBACK_BETA], "fallbacks": "default"}
    assert request == {"model": "m", "betas": ["interleaved-thinking-2025-05-14"]}  # the caller's dict is left alone
    assert claude.with_fallbacks(asked) == asked  # asking twice doesn't repeat the beta
    assert claude.with_fallbacks({"model": "m"})["betas"] == [claude.FALLBACK_BETA]
    off = claude.with_fallbacks(request, enabled=False)
    assert off == request and off is not request


def test_cache_points_and_reading_a_reply():
    assert claude.cache_point() == claude.cache_point("5m") == {"type": "ephemeral"}
    assert claude.cache_point("1h") == {"type": "ephemeral", "ttl": "1h"}
    reply = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="thinking", thinking="hmm"), SimpleNamespace(type="text", text=" Hey "), SimpleNamespace(type="text", text="there. ")],
    )
    assert claude.text_of(reply) == "Hey there." and not claude.refused(reply)
    assert claude.refused(SimpleNamespace(stop_reason="refusal", content=[]))


def test_a_live_call_gives_up_on_claude_in_seconds(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    live, batch = claude.live_client(), claude.client()
    assert live.timeout.read == claude.LIVE_TIMEOUT_SECONDS == 30 and live.timeout.connect == 5
    assert live.max_retries == 1
    assert batch.max_retries >= 2  # work nobody is waiting on keeps the SDK's patience


def test_no_route_sets_these_options_on_its_own():
    """Whoever adds a fifth place that calls Claude should find the shared module first."""
    source = Path(claude.__file__).parent
    for path in source.rglob("*.py"):
        if path.name == "claude.py":
            continue
        text = path.read_text()
        assert "server-side-fallback" not in text, f"{path.name} names the fallback beta itself"
        assert "anthropic.Anthropic(" not in text and "AsyncAnthropic(" not in text, f"{path.name} makes its own client"


# --- the live-call route, against Pipecat itself --------------------------------------------------


class FakeStream:
    def __init__(self, events):
        self._events = iter(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._events)
        except StopIteration:
            raise StopAsyncIteration from None


class FakeAnthropic:
    """Stands in for the SDK client Pipecat is handed: records each request, streams a short reply."""

    def __init__(self):
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **params):
        self.requests.append(params)
        return FakeStream([SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(text="Hey, it's Alex."))])


def settings_for(tmp_path, **llm) -> Settings:
    (tmp_path / "me").mkdir(exist_ok=True)
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate({"owner": {"name": "Alex Rivera"}, "llm": llm})
    s.root = tmp_path
    return s


@pytest.mark.parametrize("fallback", [True, False])
async def test_live_call_requests_carry_the_shared_options(tmp_path, monkeypatch, fallback):
    pytest.importorskip("pipecat")
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.tests.utils import run_test

    from voiceagentme.voice import services

    client = FakeAnthropic()
    monkeypatch.setattr(claude, "live_client", lambda: client)
    settings = settings_for(tmp_path, refusal_fallback=fallback, cache_ttl="1h", effort="low", model="claude-haiku-5-5")
    llm = services.make_llm(settings, "You are Alex Rivera.")

    context = LLMContext(messages=[{"role": "user", "content": "<call_context>...</call_context>"}, {"role": "user", "content": "hi, who's this?"}])
    down, _ = await run_test(llm, frames_to_send=[LLMContextFrame(context=context)])

    # Pipecat really did go through this class: the reply came out the other end...
    assert "".join(f.text for f in down if isinstance(f, LLMTextFrame)) == "Hey, it's Alex."
    # ...and the one request it made is the one the rest of the app would make.
    [request] = client.requests
    assert request["model"] == "claude-haiku-5-5" and request["stream"] is True
    assert request["output_config"] == {"effort": "low"}
    system = request["system"]
    assert system[0]["text"] == "You are Alex Rivera." and system[0]["cache_control"] == claude.cache_point("1h")
    if fallback:
        assert claude.FALLBACK_BETA in request["betas"] and request["fallbacks"] == "default"
        assert len(request["betas"]) > 1  # added to Pipecat's own, not instead of them
    else:
        assert claude.FALLBACK_BETA not in request["betas"] and "fallbacks" not in request


def test_the_real_services_can_be_built(tmp_path, monkeypatch):
    """What every call does first, with nothing replaced but the keys. Other tests swap these
    factories for stand-ins, which is how a broken one once went unnoticed."""
    pytest.importorskip("pipecat")
    from voiceagentme.voice import services

    for key in ("ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.setenv(key, "test-key")
    settings = settings_for(tmp_path)
    settings.voice.tts.voice_id = "voice-123"

    llm = services.make_llm(settings, "You are Alex Rivera.")
    assert llm._client.timeout.read == claude.LIVE_TIMEOUT_SECONDS and llm._client.max_retries == claude.LIVE_RETRIES
    assert services.make_stt(settings.voice.stt, keyterms=["Alex"], label_speakers=True) is not None
    assert services.make_tts(settings.voice.tts) is not None
    settings.voice.tts.provider = "elevenlabs"
    assert services.make_tts(settings.voice.tts) is not None


def test_pipecat_still_has_the_seam_the_fallback_hangs_on():
    """A Pipecat upgrade that renames or reshapes this method should fail here, by name,
    and not show up months later as a caller hearing silence after a refusal."""
    pytest.importorskip("pipecat")
    from pipecat.services.anthropic.llm import AnthropicLLMService

    from voiceagentme.voice.services import PersonaLLMService

    seam = getattr(AnthropicLLMService, "_create_message_stream", None)
    assert seam is not None and inspect.iscoroutinefunction(seam)
    assert list(inspect.signature(seam).parameters) == ["self", "api_call", "params"]
    assert PersonaLLMService._create_message_stream is not seam
    assert "_create_message_stream(self._client.beta.messages.create, params)" in inspect.getsource(AnthropicLLMService._process_context)
