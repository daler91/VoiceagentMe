"""Memory across calls: what each person talked about before, and messages still open.

One JSON file per caller in data/memory/. Contacts are keyed by name, so a phone call and
a Discord call from the same person share one history. Unknown callers are keyed by their
number or platform ID, and only remembered when they leave a message (so spam calls don't
pile up here).

You mark messages done with `voiceagentme messages --done ID` (or `--done all`), or through
the owner API. Until then, the agent can tell that person "I got your message, I haven't
gotten to it yet."
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .timefmt import day_name, upper_first, when

if TYPE_CHECKING:
    from .session import CallSession

MAX_STORED_CALLS = 200


@dataclass(frozen=True)
class OpenMessage:
    id: str
    key: str
    caller: str
    text: str
    urgency: str
    callback: str
    at: datetime
    link: str = ""  # e.g. a voicemail recording; for you, not shown to the agent


class CallMemory:
    def __init__(self, directory: Path, *, max_calls: int = 5, days: int = 30):
        self.directory = directory
        self.max_calls = max_calls
        self.days = days

    # --- writing -----------------------------------------------------------------------

    def remember(self, session: CallSession, summary: str | None) -> None:
        key = session.caller.key
        if not key:
            return
        if session.caller.contact_tier is None and not session.messages:
            return  # unknown callers are only worth remembering if they left a message
        data = self._load(key)
        data["name"] = session.caller.name or session.caller.display
        data["calls"].append(
            {
                "id": session.id,
                "at": session.started_at.isoformat(),
                "channel": session.caller.channel,
                "summary": summary or _fallback_summary(session),
                "messages": [
                    {
                        "id": secrets.token_hex(3),
                        "text": m.message,
                        "urgency": m.urgency,
                        "callback": m.callback_number,
                        "done": False,
                        **({"link": m.link} if m.link else {}),
                    }
                    for m in session.messages
                ],
            }
        )
        data["calls"] = data["calls"][-MAX_STORED_CALLS:]
        self._save(key, data)

    def mark_done(self, ids: list[str] | None = None) -> int:
        """Mark messages handled. `ids=None` marks every open message."""
        wanted = None if ids is None else set(ids)
        changed = 0
        for path in self._files():
            key, data = self._read(path)
            touched = False
            for call in data["calls"]:
                for message in call.get("messages", []):
                    if not message.get("done") and (wanted is None or message["id"] in wanted):
                        message["done"] = True
                        touched = True
                        changed += 1
            if touched:
                self._save(key, data)
        return changed

    # --- reading -----------------------------------------------------------------------

    def recent_calls(self, key: str, now: datetime) -> list[dict]:
        cutoff = now - timedelta(days=self.days)
        calls = [c for c in self._load(key)["calls"] if datetime.fromisoformat(c["at"]) >= cutoff]
        return list(reversed(calls))[: self.max_calls]

    def open_messages(self, key: str | None = None) -> list[OpenMessage]:
        paths = [self._path(key)] if key else self._files()
        found = []
        for path in paths:
            if not path.exists():
                continue
            file_key, data = self._read(path)
            for call in data["calls"]:
                for message in call.get("messages", []):
                    if not message.get("done"):
                        found.append(
                            OpenMessage(
                                id=message["id"],
                                key=file_key,
                                caller=data.get("name") or file_key,
                                text=message["text"],
                                urgency=message.get("urgency", "normal"),
                                callback=message.get("callback", ""),
                                at=datetime.fromisoformat(call["at"]),
                                link=message.get("link", ""),
                            )
                        )
        return sorted(found, key=lambda m: m.at)

    def context_for(self, key: str, tz: ZoneInfo, now: datetime) -> str | None:
        """What the agent should know about past calls with this person."""
        calls = self.recent_calls(key, now)
        open_messages = self.open_messages(key)
        if not calls and not open_messages:
            return None
        lines = []
        if calls:
            lines.append("Your recent calls with them (newest first, from the notes written after each call):")
            for call in calls:
                at = datetime.fromisoformat(call["at"])
                lines.append(f"- {upper_first(when(at, tz, now))}, {call['channel']}: {call['summary']}")
        if open_messages:
            lines.append("Messages they left that you haven't dealt with yet:")
            today = now.astimezone(tz).date()
            for m in open_messages:
                lines.append(f'- "{m.text}" (left {day_name(m.at.astimezone(tz).date(), today)})')
        elif any(call.get("messages") for call in calls):
            lines.append("You've dealt with the messages they left.")
        return "\n".join(lines)

    # --- storage -----------------------------------------------------------------------

    def _path(self, key: str) -> Path:
        return self.directory / f"{re.sub(r'[^A-Za-z0-9+_.-]', '_', key)}.json"

    def _files(self) -> list[Path]:
        return sorted(self.directory.glob("*.json")) if self.directory.exists() else []

    def _load(self, key: str) -> dict:
        path = self._path(key)
        return self._read(path)[1] if path.exists() else {"key": key, "calls": []}

    def _read(self, path: Path) -> tuple[str, dict]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = {}
        data.setdefault("calls", [])
        return data.get("key", path.stem), data

    def _save(self, key: str, data: dict) -> None:
        data["key"] = key
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def _fallback_summary(session: CallSession) -> str:
    if session.messages:
        return "Left a message: " + " / ".join(m.message for m in session.messages)
    minutes = max(1, round(session.duration_seconds / 60))
    return f"A call of about {minutes} minute{'s' if minutes != 1 else ''}; no summary was written."
