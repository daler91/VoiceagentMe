"""Small time helpers: parsing "2h" / "6pm", and wording times the way a person would."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DURATION_RE = re.compile(r"^\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?\s*$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$", re.IGNORECASE)


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def clock(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def day_name(day: date, today: date) -> str:
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    if day == today - timedelta(days=1):
        return "yesterday"
    return f"{day:%A, %B} {day.day}"


def when(dt: datetime, tz: ZoneInfo, now: datetime) -> str:
    """'6:00 PM' today, 'tomorrow at 9:00 AM', or 'Monday, November 30 at 9:00 AM'."""
    local, today = dt.astimezone(tz), now.astimezone(tz).date()
    if local.date() == today:
        return clock(local, tz)
    return f"{day_name(local.date(), today)} at {clock(local, tz)}"


def ago(dt: datetime, now: datetime) -> str:
    seconds = max(0, int((now - dt).total_seconds()))
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} minutes ago"
    if seconds < 2 * 3600:
        return "an hour ago"
    if seconds < 86400:
        return f"{seconds // 3600} hours ago"
    days = seconds // 86400
    return "yesterday" if days == 1 else f"{days} days ago"


def parse_duration(text: str) -> timedelta:
    """'30m', '2h', '1h30m', '1d'. A bare number means minutes."""
    text = text.strip()
    if text.isdigit():
        return timedelta(minutes=int(text))
    match = _DURATION_RE.match(text)
    if not text or not match or not any(match.groups()):
        raise ValueError(f"Can't read {text!r} as a duration; try 30m, 2h, 1h30m, or 1d.")
    days, hours, minutes = (int(g) if g else 0 for g in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes)


def parse_until(text: str, tz: ZoneInfo, now: datetime) -> datetime:
    """'18:00', '6pm', '6:30 pm', 'tomorrow 9am', or '2026-11-28 09:00', in your timezone.

    A time of day that has already passed today means tomorrow.
    """
    text = text.strip().lower()
    local_now = now.astimezone(tz)
    try:
        return datetime.fromisoformat(text).replace(tzinfo=tz) if "-" in text else _clock_time(text, tz, local_now)
    except ValueError as e:
        raise ValueError(f"Can't read {text!r} as a time; try 18:00, 6pm, or tomorrow 9am.") from e


def _clock_time(text: str, tz: ZoneInfo, local_now: datetime) -> datetime:
    tomorrow = text.startswith("tomorrow")
    match = _CLOCK_RE.match(text.removeprefix("tomorrow").strip())
    if not match:
        raise ValueError(text)
    hour, minute, meridiem = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            raise ValueError(text)
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    target = datetime.combine(local_now.date(), time(hour, minute), tzinfo=tz)
    if tomorrow or target <= local_now:
        target += timedelta(days=1)
    return target
