"""Live context: what's true right now, beyond your notes.

  status     what you're doing right now (agent/status.py)
  calendar   your schedule from a private iCal link (agent/calendar.py)
  memory     each caller's recent calls and open messages (agent/memory.py)
  code word  lets family on an unverified number prove who they are

None of it touches the cached system prompt: it goes into each call's context (and into
tool results), filtered by the caller's tier like everything else.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Callable
from datetime import datetime

from loguru import logger

from ..config import Settings
from ..knowledge.tiers import Tier
from ..storage import StorageError, Store
from .calendar import CalendarSource
from .callers import CallerIdentity, ContactBook
from .database import open_store
from .memory import CallMemory
from .status import StatusBoard
from .timefmt import zone


class LiveContext:
    def __init__(self, settings: Settings, contacts: Callable[[], ContactBook], store: Store | None = None):
        self.settings = settings
        self.tz = zone(settings.owner.timezone)
        store = store or open_store(settings)
        self.status = StatusBoard(store)
        self.calendar = CalendarSource.from_settings(settings)
        self.memory = (
            CallMemory(store, max_calls=settings.memory.max_calls, days=settings.memory.days)
            if settings.memory.enabled
            else None
        )
        self.contacts = contacts
        self.code_word = (os.environ.get("CODE_WORD") or "").strip() or None

    def calendar_detail(self, tier: Tier) -> str:
        return getattr(self.settings.calendar.detail, tier.value)

    def lines_for(self, caller: CallerIdentity, now: datetime) -> list[str]:
        """Status, schedule, and call history for one caller's call context.

        A call can go ahead without any of it, so a database that can't be read costs
        this call its status line and history, not the call.
        """
        lines = []
        try:
            if status := self.status.for_caller(caller.tier, now):
                lines.append(status.describe(self.tz, now))
        except StorageError as e:
            logger.error(f"Answering without your status: {e}")
        if self.calendar:
            lines.append(self.calendar.context_summary(self.calendar_detail(caller.tier), self.settings.calendar.context_days, now))
        if history := self.history_for(caller, now):
            lines.append(history)
        return lines

    def history_for(self, caller: CallerIdentity, now: datetime) -> str | None:
        if not self.memory or not caller.key:
            return None
        if self.settings.memory.require_verified and not caller.verified:
            return None
        try:
            return self.memory.context_for(caller.key, self.tz, now)
        except StorageError as e:
            logger.error(f"Answering without this caller's history: {e}")
            return None


def normalize_words(text: str) -> str:
    """Lowercase words only, so "Blue pineapple!" and "blue  pineapple" compare equal."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def code_word_matches(given: str, expected: str) -> bool:
    return hmac.compare_digest(normalize_words(given).encode(), normalize_words(expected).encode())


def redact_code_word(text: str, code_word: str | None) -> str:
    """Replace the code word in transcripts and records, however it was punctuated."""
    words = normalize_words(code_word or "").split()
    if not words:
        return text
    pattern = r"\b" + r"[\W_]+".join(re.escape(w) for w in words) + r"\b"
    return re.sub(pattern, "[code word]", text, flags=re.IGNORECASE)
