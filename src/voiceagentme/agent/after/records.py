"""The call log: what happened on every call.

When a conversation ends it's saved twice. The database holds it for the app: your list of
open messages, what the agent is told about a caller's past calls, searching, and whatever
comes later. A Markdown file in data/calls/ holds the same thing for you to read. The
database is the one that counts; the file is a copy, written from the same record.

To remove a call for good, delete it here (`voiceagentme calls --delete ID`), which takes
the database entry and the file together.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from ...config import Settings
from ...storage import Call, Message, OpenMessage, StorageError, Store
from ..database import open_store

if TYPE_CHECKING:
    from ..session import CallSession


class CallLog:
    def __init__(self, settings: Settings, store: Store | None = None, *, on_problem: Callable[[str], object] | None = None):
        self.settings = settings
        self.store = store or open_store(settings)
        self._on_problem = on_problem
        self.folder = settings.path(settings.notify.calls_dir)

    # --- writing -----------------------------------------------------------------------

    def save(self, session: CallSession, summary: str | None = None) -> Call:
        """Record a finished conversation, and return the record.

        Never raises. The two places it's kept don't depend on each other: a database that
        can't be written (a full disk, a lock that won't clear) still leaves the Markdown
        page, and the other way round. Either way the owner is told.
        """
        call = describe(session, summary, remembered=self.settings.memory.enabled and worth_remembering(session))
        path = self.copy_of(call)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render(call), encoding="utf-8")
            logger.info(f"Call record written to {path}")
        except OSError as e:
            self._trouble(f"The Markdown copies of your calls can't be written to {self.folder} ({e}).")
        try:
            call = self.store.save_call(call)
        except StorageError as e:
            self._trouble(
                f"Calls aren't being saved to the database ({e}). Each one still gets its record in "
                f"{self.folder}, but new messages won't show up in your messages list until this is fixed."
            )
        return call

    def _trouble(self, problem: str) -> None:
        logger.error(problem)
        if self._on_problem:
            self._on_problem(problem)

    def copy_of(self, call: Call) -> Path:
        """Where the Markdown copy of a call is (or would be)."""
        return self.folder / (call.record_path or f"{call.id}.md")

    def delete(self, call_id: str) -> Call | None:
        """Remove a call for good: the database entry, what was said, its messages, and the Markdown copy."""
        call = self.store.delete_call(call_id)
        if call and call.record_path:
            self.copy_of(call).unlink(missing_ok=True)
        return call

    # --- reading -----------------------------------------------------------------------

    def recent(self, *, search: str | None = None, limit: int = 20) -> list[Call]:
        return self.store.calls(search=search, limit=limit)

    def find(self, call_id: str) -> Call | None:
        """A call by its ID, or by the start of it."""
        return self.store.call(call_id)

    def similar_ids(self, start: str) -> list[str]:
        return self.store.matching_ids(start)

    def text(self, call: Call) -> str:
        """The full record of a call, as Markdown."""
        copy = self.copy_of(call)
        if call.record_path and copy.is_file():
            return copy.read_text(encoding="utf-8")
        return render(call)

    # --- messages ----------------------------------------------------------------------

    def open_messages(self) -> list[OpenMessage]:
        """Messages you haven't dealt with yet, oldest first."""
        return self.store.open_messages()

    def mark_done(self, ids: list[str] | None = None) -> int:
        """Mark messages handled. `ids=None` marks every open message."""
        return self.store.mark_done(ids)


def worth_remembering(session: CallSession) -> bool:
    """Whether a conversation becomes part of what the agent is told about this caller
    next time (agent/live/memory.py reads it back)."""
    if not session.caller.key:
        return False  # nobody to file it under: a blocked number, a group, a test call
    return session.caller.contact_tier is not None or bool(session.messages)


def describe(session: CallSession, summary: str | None, *, remembered: bool) -> Call:
    """A finished conversation as the record that gets kept."""
    caller = session.caller
    started = session.started_at.astimezone()
    who = caller.name or caller.caller_id or "unknown"
    slug = re.sub(r"[^a-z0-9]+", "-", who.lower()).strip("-") or "unknown"
    return Call(
        id=session.id,
        started_at=session.started_at,
        duration_seconds=session.duration_seconds,
        kind=session.kind.name,
        channel=caller.channel,
        caller_key=caller.key,
        caller_name=caller.name,
        caller_id=caller.caller_id,
        caller=caller.display,
        tier=caller.tier.value,
        tier_note=caller.tier_note,
        outcome=session.outcome,
        problem=session.failure,
        code_word_verified=session.verified_by_code_word,
        code_word_failures=session.code_word_failures,
        summary=summary,
        remembered=remembered,
        test=caller.is_test,
        record_path=f"{started:%Y-%m-%d}/{started:%H%M%S}-{slug}-{session.id}.md",
        turns=tuple(session.transcript),
        messages=tuple(
            Message(text=m.message, from_name=m.caller_name, urgency=m.urgency, callback=m.callback_number, link=m.link)
            for m in session.messages
        ),
    )


def title(call: Call) -> str:
    who = call.caller_name or call.caller_id or "an unknown caller"
    return f"Call from {who} ({call.channel})"


def render(call: Call) -> str:
    """A call as a Markdown page."""
    started = call.started_at.astimezone()
    lines = [
        f"# {title(call)}",
        "",
        f"- When: {started:%A %B %d, %Y at %H:%M}",
        f"- Channel: {call.channel}" + (f" ({call.caller_id})" if call.caller_id else ""),
        f"- Caller: {call.caller}",
        f"- Access level: {call.tier}" + (f" ({call.tier_note})" if call.tier_note else ""),
        f"- Duration: {call.duration_seconds // 60}m {call.duration_seconds % 60}s",
        f"- Outcome: {call.outcome}",
    ]
    if call.problem:
        lines.append(f"- Problem: {call.problem}")
    if call.code_word_verified:
        lines.append("- Code word: verified")
    elif call.code_word_failures:
        lines.append(f"- Code word: {call.code_word_failures} wrong attempt(s)")
    lines.append("")
    if call.summary:
        lines += ["## Summary", "", call.summary, ""]
    if call.messages:
        lines += ["## Messages", ""]
        for m in call.messages:
            callback = f" (call back: {m.callback})" if m.callback else ""
            link = f" {m.link}" if m.link else ""
            lines.append(f"- **{m.urgency}** from {m.from_name}: {m.text}{link}{callback}")
        lines.append("")
    lines += ["## Transcript", ""]
    caller_label = call.caller_name.split()[0] if call.caller_name else "Caller"
    for role, text in call.turns:
        speaker = caller_label if role == "caller" else "You (AI)"
        lines.append(f"**{speaker}:** {text}")
        lines.append("")
    return "\n".join(lines)
