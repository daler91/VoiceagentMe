"""Memory across calls: what the agent is told about its earlier calls with this person.

Nothing is stored here. It's a reading of the call log (agent/records.py): a caller's
recent calls with what each was about, and the messages they left that you haven't dealt
with yet, so the agent can say "I got your message, I haven't gotten to it yet".

Contacts are known by name, so a phone call and a Discord call from the same person are
one history. Unknown callers are known by their number or platform ID, and only become
part of this history when they leave a message, so spam calls don't pile up in it.

You mark messages done with `voiceagentme messages --done ID` (or `--done all`), or through
the owner API.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ..storage import Call, Store
from .timefmt import day_name, upper_first, when

if TYPE_CHECKING:
    from .session import CallSession


def worth_remembering(session: CallSession) -> bool:
    """Whether a conversation becomes part of what the agent knows about this caller."""
    if not session.caller.key:
        return False  # nobody to file it under: a blocked number, a group, a test call
    return session.caller.contact_tier is not None or bool(session.messages)


class CallMemory:
    def __init__(self, store: Store, *, max_calls: int = 5, days: int = 30):
        self.store = store
        self.max_calls = max_calls
        self.days = days

    def recent_calls(self, key: str, now: datetime) -> list[Call]:
        """This caller's latest remembered calls, newest first."""
        return self.store.calls(caller_key=key, remembered_only=True, since=now - timedelta(days=self.days), limit=self.max_calls)

    def context_for(self, key: str, tz: ZoneInfo, now: datetime) -> str | None:
        """What the agent should know about past calls with this person."""
        calls = self.recent_calls(key, now)
        open_messages = self.store.open_messages(caller_key=key, remembered_only=True)
        if not calls and not open_messages:
            return None
        lines = []
        if calls:
            lines.append("Your recent calls with them (newest first, from the notes written after each call):")
            for call in calls:
                lines.append(f"- {upper_first(when(call.started_at, tz, now))}, {call.channel}: {call.summary or _without_summary(call)}")
        if open_messages:
            lines.append("Messages they left that you haven't dealt with yet:")
            today = now.astimezone(tz).date()
            for m in open_messages:
                lines.append(f'- "{m.text}" (left {day_name(m.at.astimezone(tz).date(), today)})')
        elif any(call.messages for call in calls):
            lines.append("You've dealt with the messages they left.")
        return "\n".join(lines)


def _without_summary(call: Call) -> str:
    if call.messages:
        return "Left a message: " + " / ".join(m.text for m in call.messages)
    minutes = max(1, round(call.duration_seconds / 60))
    return f"A call of about {minutes} minute{'s' if minutes != 1 else ''}; no summary was written."
