"""Logging setup (loguru, which Pipecat also uses)."""

from __future__ import annotations

import contextvars
import sys

from loguru import logger

# Set while a call pre-warms the prompt cache with a zero-token request. Pipecat logs
# that request as "stopped for max_tokens", which is expected there, so it's filtered.
PREWARMING: contextvars.ContextVar[bool] = contextvars.ContextVar("voiceagentme_prewarming", default=False)


def setup_logging(level: str = "INFO") -> None:
    def keep(record) -> bool:
        message = record["message"]
        if PREWARMING.get() and "max_tokens" in message:
            return False
        # Pipecat logs the whole system prompt at debug level - that's your entire
        # context document. Keep it out of the logs even with --verbose.
        if record["name"].startswith("pipecat") and "system instruction" in message.lower():
            return False
        return True

    logger.remove()
    logger.add(sys.stderr, level=level, filter=keep)
