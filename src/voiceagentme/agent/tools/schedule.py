"""check_calendar: look up your schedule beyond the days already in the call context."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import Tool, ToolError

if TYPE_CHECKING:
    from ..session import CallSession


def _check_calendar(session: CallSession, args: dict[str, Any]) -> str:
    if not session.live or not session.live.calendar:
        raise ToolError("Your calendar isn't connected.")
    detail = session.live.calendar_detail(session.caller.tier)
    try:
        return session.live.calendar.check(detail, args["start_date"], int(args.get("days") or 1), session.now())
    except ValueError as e:
        raise ToolError(str(e)) from None


CHECK_CALENDAR = Tool(
    name="check_calendar",
    description=(
        "Look up your own schedule for specific days, at the level of detail this caller is "
        "allowed to hear. The next couple of days are already in the call context; use this "
        "for other dates. You can say when you look free, but leave making actual plans to "
        "the real you: take a message."
    ),
    properties={
        "start_date": {"type": "string", "description": "First day to check, as YYYY-MM-DD."},
        "days": {
            "type": "integer",
            "minimum": 1,
            "maximum": 7,
            "description": "How many days to check, from 1 to 7. Defaults to 1.",
        },
    },
    required=("start_date",),
    run=_check_calendar,
    enabled=lambda session: bool(session.live and session.live.calendar),
)
