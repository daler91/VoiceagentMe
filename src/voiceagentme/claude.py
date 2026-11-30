"""How this app talks to Claude: what every request has in common.

Four places ask Claude for something, and each knows what it's asking:

    live calls       voice/services.py, through Pipecat
    terminal chat    agent/chat.py
    call summaries   agent/after/notify.py
    your profile     knowledge/distill.py, during `voiceagentme ingest`

This module holds the parts they must agree on, so a change is made once: how the client
is made, how long a live request may take, how refusal fallbacks are asked for, and how
the prompt cache is marked.
"""

from __future__ import annotations

from typing import Any

# If Claude declines a request, the API re-runs it on a fallback model inside the same
# request, so the caller gets an answer instead of silence.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Someone is waiting on the line. A live request that hangs has to give up soon enough for
# the call to recover (voice/health.py); the SDK's defaults of ten minutes and two retries
# suit batch work, not a conversation.
LIVE_TIMEOUT_SECONDS = 30.0
LIVE_CONNECT_SECONDS = 5.0
LIVE_RETRIES = 1


def client():
    """A client for work nobody is waiting on in real time: chat, summaries, distilling.

    With no arguments the SDK finds ANTHROPIC_API_KEY, or an `ant auth login` profile.
    """
    import anthropic

    return anthropic.Anthropic()


def live_client():
    """A client for live calls: asynchronous, and quick to give up."""
    import anthropic

    return anthropic.AsyncAnthropic(
        # The SDK's own Timeout type: it rejects one from another HTTP library.
        timeout=anthropic.Timeout(LIVE_TIMEOUT_SECONDS, connect=LIVE_CONNECT_SECONDS),
        max_retries=LIVE_RETRIES,
    )


def with_fallbacks(params: dict[str, Any], enabled: bool = True) -> dict[str, Any]:
    """`params` for a `client.beta.messages` request, asking for refusal fallbacks too.

    Returns a new dict. Betas already in `params` are kept.
    """
    if not enabled:
        return dict(params)
    betas = [*params.get("betas", [])]
    if FALLBACK_BETA not in betas:
        betas.append(FALLBACK_BETA)
    return {**params, "betas": betas, "fallbacks": "default"}


def cache_point(ttl: str = "5m") -> dict[str, str]:
    """Marks the end of a part of the prompt worth caching."""
    return {"type": "ephemeral", "ttl": "1h"} if ttl == "1h" else {"type": "ephemeral"}


def refused(message) -> bool:
    return message.stop_reason == "refusal"


def text_of(message) -> str:
    """What Claude wrote, without thinking or tool calls."""
    return "".join(block.text for block in message.content if block.type == "text").strip()
