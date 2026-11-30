"""Your live status: a line about what you're doing right now.

Set it from the terminal, Discord, or anything that can make an HTTP request:

    voiceagentme status "Driving to Dallas, back tonight" --for 3h
    /status set text: In meetings all day  tier: public          (Discord)
    POST /owner/status {"text": "...", "for": "2h"}              (with OWNER_TOKEN)

Each line has a tier, so strangers can hear "busy today" while family hears "at the
hospital with Mom". A caller gets the most detailed line their tier allows. It's read from
the database for every call, so a change applies to the next call without a restart.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ...knowledge.tiers import CALLER_TIERS, Tier
from ...storage import StatusRow, Store
from ..timefmt import ago, when


@dataclass(frozen=True)
class StatusLine:
    text: str
    tier: Tier
    set_at: datetime
    expires_at: datetime | None = None

    def active(self, now: datetime) -> bool:
        return self.expires_at is None or now < self.expires_at

    def describe(self, tz: ZoneInfo, now: datetime) -> str:
        details = [f"set {ago(self.set_at, now)}"]
        if self.expires_at:
            details.append(f"until {when(self.expires_at, tz, now)}")
        return f"Your current status ({', '.join(details)}): {self.text}"


class StatusBoard:
    def __init__(self, store: Store):
        self.store = store

    def current(self, now: datetime | None = None) -> dict[Tier, StatusLine]:
        now = now or datetime.now(UTC)
        return {tier: line for tier, line in self._lines().items() if line.active(now)}

    def for_caller(self, tier: Tier, now: datetime | None = None) -> StatusLine | None:
        """The most detailed status line a caller at `tier` may hear."""
        visible = [line for t, line in self.current(now).items() if tier.can_see(t)]
        return max(visible, key=lambda line: line.tier.rank, default=None)

    def set(self, text: str, tier: Tier, *, expires_at: datetime | None = None, now: datetime | None = None) -> StatusLine:
        if tier not in CALLER_TIERS:
            raise ValueError("A status line is for public, contacts, or trusted callers.")
        text = " ".join(text.split())
        if not text:
            raise ValueError("The status text is empty.")
        if len(text) > 300:
            raise ValueError("Keep the status under 300 characters; it's read on every call.")
        now = now or datetime.now(UTC)
        line = StatusLine(text=text, tier=tier, set_at=now, expires_at=expires_at)
        # Lines that have run out are cleared away while we're here.
        self.store.put_status(StatusRow(tier.value, line.text, line.set_at, line.expires_at), forget_expired_at=now)
        return line

    def clear(self, tier: Tier | None = None) -> int:
        return self.store.clear_status(tier.value if tier else None)

    def _lines(self) -> dict[Tier, StatusLine]:
        lines = {}
        for row in self.store.status():
            try:
                tier = Tier.parse(row.tier)
            except ValueError:
                continue
            lines[tier] = StatusLine(text=row.text, tier=tier, set_at=row.set_at, expires_at=row.expires_at)
        return lines
