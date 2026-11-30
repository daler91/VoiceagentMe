"""Live context: what's true right now, beyond your notes.

    status.py     what you're doing right now
    calendar.py   your schedule, from a private iCal link
    memory.py     what the agent is told about its earlier calls with this caller
    code_word.py  lets family on an unverified number prove who they are
    context.py    LiveContext: all of the above, filtered for one caller

None of it touches the cached system prompt: it goes into each call's context (and into
tool results), filtered by the caller's tier like everything else.
"""

from .code_word import code_word_matches, normalize_words, redact_code_word
from .context import LiveContext

__all__ = ["LiveContext", "code_word_matches", "normalize_words", "redact_code_word"]
