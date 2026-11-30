"""lookup_about_me: search your notes, when they're too long to sit in the prompt.

Every conversation type gets this one automatically (conversations/base.py), because the
prompt's shared "About you" section is what tells the agent to use it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import Tool

if TYPE_CHECKING:
    from ..session import CallSession


def _lookup_about_me(session: CallSession, args: dict[str, Any]) -> str:
    return session.lookup(args["query"])


LOOKUP_ABOUT_ME = Tool(
    name="lookup_about_me",
    description=(
        "Search your own notes about your life (work, people, plans, preferences, history) "
        "for details you don't already have in front of you. Use it before telling a caller "
        "you don't know something about yourself. Returns matching excerpts, or says the "
        "notes don't cover it."
    ),
    properties={
        "query": {
            "type": "string",
            "description": "What to look for, in a few keywords, e.g. 'brother college' or 'weekend plans'.",
        }
    },
    required=("query",),
    run=_lookup_about_me,
    # Only when the notes for this tier don't fit in the prompt (see knowledge/store.py).
    enabled=lambda session: session.mode == "retrieval",
    filler=True,
)
