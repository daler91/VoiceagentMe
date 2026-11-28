"""Your live status: a line about what you're doing right now.

Set it from the terminal, Discord, or anything that can make an HTTP request:

    voiceagentme status "Driving to Dallas, back tonight" --for 3h
    /status set text: In meetings all day  tier: public          (Discord)
    POST /owner/status {"text": "...", "for": "2h"}              (with BRIDGE_TOKEN)

Each line has a tier, so strangers can hear "busy today" while family hears "at the
hospital with Mom". A caller gets the most detailed line their tier allows. The file is
re-read for every call, so a change applies to the next call without a restart.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..knowledge.tiers import CALLER_TIERS, Tier
from .timefmt import ago, when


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
    def __init__(self, path: Path):
        self.path = path

    def current(self, now: datetime | None = None) -> dict[Tier, StatusLine]:
        now = now or datetime.now(UTC)
        return {tier: line for tier, line in self._load().items() if line.active(now)}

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
        line = StatusLine(text=text, tier=tier, set_at=now or datetime.now(UTC), expires_at=expires_at)
        lines = self.current(now)
        lines[tier] = line
        self._save(lines)
        return line

    def clear(self, tier: Tier | None = None) -> int:
        lines = self._load()
        removed = len(lines) if tier is None else int(tier in lines)
        self._save({} if tier is None else {t: line for t, line in lines.items() if t is not tier})
        return removed

    def _load(self) -> dict[Tier, StatusLine]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        lines = {}
        for tier_name, entry in raw.get("lines", {}).items():
            try:
                tier = Tier.parse(tier_name)
                expires = entry.get("expires_at")
                lines[tier] = StatusLine(
                    text=entry["text"],
                    tier=tier,
                    set_at=datetime.fromisoformat(entry["set_at"]),
                    expires_at=datetime.fromisoformat(expires) if expires else None,
                )
            except (KeyError, ValueError):
                continue
        return lines

    def _save(self, lines: dict[Tier, StatusLine]) -> None:
        data = {
            "lines": {
                tier.value: {
                    "text": line.text,
                    "set_at": line.set_at.isoformat(),
                    "expires_at": line.expires_at.isoformat() if line.expires_at else None,
                }
                for tier, line in lines.items()
            }
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic, so a call never reads a half-written file
