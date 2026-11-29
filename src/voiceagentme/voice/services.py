"""Pipecat services: speech-to-text, text-to-speech, and Claude.

Swapping a provider is a change here plus a new option in config.py; the rest of the
pipeline doesn't care which one is used. Pipecat supports many more:
https://docs.pipecat.ai/server/services/supported-services
"""

from __future__ import annotations

import os

import anthropic
import httpx
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService

from ..config import ConfigError, Settings, STTConfig, TTSConfig, env

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Someone is waiting on the line. A request that hangs has to give up soon enough for the
# call to recover (see health.py); the SDK's defaults of ten minutes and two retries suit
# batch work, not a conversation.
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
REQUEST_RETRIES = 1


class PersonaLLMService(AnthropicLLMService):
    """Pipecat's Claude service, plus server-side refusal fallbacks.

    If Claude declines a turn, the API re-runs it on a fallback model inside the same
    request, so the caller hears an answer instead of silence. Pipecat sets `betas`
    right before each streaming request (after applying settings.extra), so the
    fallback beta is added at that last step instead.
    """

    def __init__(self, *, refusal_fallback: bool, **kwargs):
        super().__init__(**kwargs)
        self._refusal_fallback = refusal_fallback

    async def _create_message_stream(self, api_call, params):
        if self._refusal_fallback:
            params = {**params, "betas": [*params.get("betas", []), FALLBACK_BETA], "fallbacks": "default"}
        return await super()._create_message_stream(api_call, params)


def make_llm(settings: Settings, system_prompt: str) -> PersonaLLMService:
    llm = settings.llm
    return PersonaLLMService(
        # A zero-argument client resolves ANTHROPIC_API_KEY or an `ant auth login` profile.
        api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        client=anthropic.AsyncAnthropic(timeout=REQUEST_TIMEOUT, max_retries=REQUEST_RETRIES),
        refusal_fallback=llm.refusal_fallback,
        settings=AnthropicLLMService.Settings(
            model=llm.model,
            system_instruction=system_prompt,
            max_tokens=llm.max_tokens,
            effort=llm.effort,
            # Caches tools + the persona prompt (incl. your notes) once per tier, and the
            # growing conversation turn by turn.
            enable_prompt_caching=True,
            system_prompt_cache_ttl="1h" if llm.cache_ttl == "1h" else None,
        ),
    )


def make_stt(cfg: STTConfig, *, keyterms: list[str] | None = None, label_speakers: bool = False) -> DeepgramSTTService:
    extra: dict = {}
    if keyterms and cfg.model.startswith("nova-3"):
        extra["keyterm"] = keyterms  # helps it hear your name right, which wakes the agent
    if label_speakers:
        extra.update(diarize=True, speaker_format="person {speaker_number}: {text}")
    return DeepgramSTTService(
        api_key=env("DEEPGRAM_API_KEY", "speech-to-text"),
        settings=DeepgramSTTService.Settings(model=cfg.model, language=cfg.language, **extra),
    )


def make_tts(cfg: TTSConfig) -> CartesiaTTSService | ElevenLabsTTSService:
    if not cfg.voice_id:
        raise ConfigError(
            "voice.tts.voice_id is empty in config/agent.yaml. Pick a voice in your TTS provider's "
            "dashboard (or clone your own) and paste its ID there."
        )
    extra = {"model": cfg.model} if cfg.model else {}
    if cfg.provider == "cartesia":
        return CartesiaTTSService(
            api_key=env("CARTESIA_API_KEY", "text-to-speech with Cartesia"),
            settings=CartesiaTTSService.Settings(voice=cfg.voice_id, **extra),
        )
    return ElevenLabsTTSService(
        api_key=env("ELEVENLABS_API_KEY", "text-to-speech with ElevenLabs"),
        settings=ElevenLabsTTSService.Settings(voice=cfg.voice_id, **extra),
    )
