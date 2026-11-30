"""Your calendar, read from its private iCal link and shown to each caller at their tier.

Where to find the link:
  Google Calendar  Settings > (your calendar) > Integrate calendar > "Secret address in iCal format"
  Outlook          Settings > Calendar > Shared calendars > Publish a calendar > ICS link

Put it in .env as CALENDAR_ICS_URL (comma-separate several calendars). Treat it like a
password: anyone with the link can read the calendar. It never appears in logs.

    detail      what the agent learns (per tier, set in config/agent.yaml)
    none        nothing: your schedule isn't shared with this caller
    free_busy   when you're busy, merged into blocks, no titles
    titles      times and event names; events marked private still show as just "busy"

Cancelled events are skipped, and events marked "free" (all-day reminders, birthdays)
don't count as busy time.
"""

from __future__ import annotations

import hashlib
import os
import time as _time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from loguru import logger

from ..timefmt import clock, day_name, upper_first, zone

if TYPE_CHECKING:
    from ...config import Settings

MAX_ICS_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class Event:
    start: datetime
    end: datetime
    title: str
    all_day: bool
    busy: bool
    private: bool


class CalendarSource:
    def __init__(
        self,
        urls: list[str],
        *,
        tz: ZoneInfo,
        cache_dir: Path,
        refresh_minutes: int = 10,
        lookahead_days: int = 14,
        fetch: Callable[[str], str] | None = None,
    ):
        self.urls = [_https(u) for u in urls]
        self.tz = tz
        self.cache_dir = cache_dir
        self.refresh_seconds = refresh_minutes * 60
        self.lookahead_days = lookahead_days
        self._fetch = fetch or _http_get
        self._calendars: list = []
        self._loaded_at: float | None = None
        self.last_error: str | None = None
        self._load_disk_cache()

    @classmethod
    def from_settings(cls, settings: Settings) -> CalendarSource | None:
        urls = [u.strip() for u in os.environ.get("CALENDAR_ICS_URL", "").split(",") if u.strip()]
        if not urls:
            return None
        cfg = settings.calendar
        return cls(
            urls,
            tz=zone(settings.owner.timezone),
            cache_dir=settings.path(settings.knowledge.cache_dir).parent / "calendar",
            refresh_minutes=cfg.refresh_minutes,
            lookahead_days=cfg.lookahead_days,
        )

    # --- loading -----------------------------------------------------------------------

    @property
    def stale(self) -> bool:
        return self._loaded_at is None or _time.monotonic() - self._loaded_at > self.refresh_seconds

    def refresh(self) -> bool:
        """Fetch every calendar (blocking; run it in a thread from async code).

        A calendar that can't be fetched falls back to its last good copy on disk.
        """
        import icalendar

        calendars, errors = [], []
        for url in self.urls:
            cache = self._cache_path(url)
            try:
                text = self._fetch(url)
                calendars.append(icalendar.Calendar.from_ical(text))
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(text, encoding="utf-8")
            except Exception as e:
                errors.append(f"{_redact(url)}: {e}")
                if cached := self._read_cache(cache):
                    calendars.append(cached)
        if calendars or not self._calendars:  # never swap good data for nothing
            self._calendars = calendars
        self._loaded_at = _time.monotonic()
        self.last_error = "; ".join(errors) or None
        if errors:
            logger.warning(f"Calendar refresh had problems (using cached copies where possible): {self.last_error}")
        return not errors

    def _load_disk_cache(self) -> None:
        self._calendars = [cal for url in self.urls if (cal := self._read_cache(self._cache_path(url)))]

    def _read_cache(self, path: Path):
        import icalendar

        if not path.exists():
            return None
        try:
            return icalendar.Calendar.from_ical(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.ics"

    # --- reading -----------------------------------------------------------------------

    def events(self, start: datetime, end: datetime) -> list[Event]:
        import recurring_ical_events

        found = []
        for cal in self._calendars:
            try:
                # Expand by whole days, then clip precisely below (floating times included).
                components = recurring_ical_events.of(cal).between(
                    start.astimezone(self.tz).date() - timedelta(days=1),
                    end.astimezone(self.tz).date() + timedelta(days=1),
                )
            except Exception as e:
                logger.warning(f"Couldn't read part of your calendar: {e}")
                continue
            for component in components:
                event = self._event(component)
                if event and event.end > start and event.start < end:
                    found.append(event)
        found.sort(key=lambda e: (e.start, e.end, e.title))
        return found

    def _event(self, component) -> Event | None:
        if str(component.get("STATUS", "")).upper() == "CANCELLED":
            return None
        if component.get("DTSTART") is None:
            return None
        start_raw = component.get("DTSTART").dt
        end_raw = component.get("DTEND").dt if component.get("DTEND") is not None else None
        if end_raw is None and component.get("DURATION") is not None:
            end_raw = start_raw + component.get("DURATION").dt
        all_day = not isinstance(start_raw, datetime)
        if all_day:
            start = datetime.combine(start_raw, time(), tzinfo=self.tz)
            last = end_raw if isinstance(end_raw, date) and not isinstance(end_raw, datetime) else start_raw + timedelta(days=1)
            end = datetime.combine(last, time(), tzinfo=self.tz)
        else:
            start = start_raw if start_raw.tzinfo else start_raw.replace(tzinfo=self.tz)
            end = end_raw if isinstance(end_raw, datetime) else start
            end = end if end.tzinfo else end.replace(tzinfo=self.tz)
        return Event(
            start=start.astimezone(self.tz),
            end=end.astimezone(self.tz),
            title=" ".join(str(component.get("SUMMARY", "")).split()) or "(untitled event)",
            all_day=all_day,
            busy=str(component.get("TRANSP", "OPAQUE")).upper() != "TRANSPARENT",
            private=str(component.get("CLASS", "PUBLIC")).upper() in ("PRIVATE", "CONFIDENTIAL"),
        )

    def describe(self, detail: str, first_day: date, days: int, now: datetime) -> str:
        """One line per day, at the given level of detail."""
        if detail == "none":
            return "Your schedule isn't something you share with this caller."
        if not self._calendars:
            return "Your calendar couldn't be loaded right now."
        start = datetime.combine(first_day, time(), tzinfo=self.tz)
        events = self.events(start, start + timedelta(days=days))
        today = now.astimezone(self.tz).date()
        lines = []
        for offset in range(days):
            day = first_day + timedelta(days=offset)
            day_start = datetime.combine(day, time(), tzinfo=self.tz)
            day_end = datetime.combine(day + timedelta(days=1), time(), tzinfo=self.tz)
            on_day = [e for e in events if e.end > day_start and e.start < day_end]
            label = day_name(day, today)
            if label in ("today", "tomorrow", "yesterday"):
                label = f"{upper_first(label)} ({day:%A, %B} {day.day})"
            lines.append(f"- {label}: {self._describe_day(on_day, day_start, day_end, detail)}")
        return "\n".join(lines)

    def context_summary(self, detail: str, days: int, now: datetime) -> str:
        """The schedule lines that go into a call's context."""
        if detail == "none":
            return "Your schedule: not shared with this caller."
        today = now.astimezone(self.tz).date()
        level = "busy times only" if detail == "free_busy" else "with event names"
        return f"Your schedule, from your calendar ({level}):\n{self.describe(detail, today, days, now)}"

    def check(self, detail: str, start_date: str, days: int, now: datetime) -> str:
        """For the check_calendar tool."""
        try:
            first = date.fromisoformat(start_date.strip())
        except ValueError:
            raise ValueError("start_date must look like 2026-11-30.") from None
        today = now.astimezone(self.tz).date()
        if first < today - timedelta(days=7) or first > today + timedelta(days=self.lookahead_days):
            raise ValueError(f"You can only check from a week ago to {self.lookahead_days} days ahead.")
        return self.describe(detail, first, max(1, min(days, 7)), now)

    def _describe_day(self, events: list[Event], day_start: datetime, day_end: datetime, detail: str) -> str:
        if detail == "free_busy":
            busy = [e for e in events if e.busy]
            if any(e.all_day or (e.start <= day_start and e.end >= day_end) for e in busy):
                return "busy all day"
            blocks = _merge([(max(e.start, day_start), min(e.end, day_end)) for e in busy])
            if not blocks:
                return "nothing on your calendar"
            return "busy " + ", ".join(self._span(s, e, day_end) for s, e in blocks)
        items = []
        for e in events:
            name = "busy" if e.private else e.title
            free = "" if e.busy else " (marked free)"
            if e.all_day:
                items.append(f"all day: {name}{free}")
            else:
                items.append(f"{self._span(max(e.start, day_start), min(e.end, day_end), day_end)} {name}{free}")
        return "; ".join(items) or "nothing on your calendar"

    def _span(self, start: datetime, end: datetime, day_end: datetime) -> str:
        finish = "midnight" if end >= day_end else clock(end, self.tz)
        return f"{clock(start, self.tz)} to {finish}"


def _merge(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        elif end > start:
            merged.append((start, end))
    return merged


def _https(url: str) -> str:
    return "https://" + url[len("webcal://") :] if url.lower().startswith("webcal://") else url


def _redact(url: str) -> str:
    return f"{urlparse(url).netloc or 'calendar'}/..."  # the path is the secret part


def _http_get(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "voiceagentme"})
    with urllib.request.urlopen(request, timeout=10) as response:
        body = response.read(MAX_ICS_BYTES + 1)
    if len(body) > MAX_ICS_BYTES:
        raise ValueError("calendar file is too large")
    return body.decode("utf-8", errors="replace")
