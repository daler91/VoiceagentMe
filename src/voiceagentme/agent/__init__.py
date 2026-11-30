"""The persona: who is calling, what they may hear, the prompt, tools, and call records.

    callers.py       who is calling, and what tier that gives them
    conversations/   the kinds of conversation (a call, a group voice chat): prompt, tools, manners
    tools/           what the agent can do, each defined once
    session.py       one conversation's state, and the single place tools are run from
    live/            what's true right now: status, calendar, memory of past calls, the code word
    after/           once it's over: the call log, the summary, your notification
"""

from .after import CallLog, Notifier
from .callers import CallerIdentity, ContactBook, simulated_caller
from .conversations import CALL, KINDS, VOICE_CHAT, Conversation, Listening, Trouble
from .session import CallSession, transcript_from_messages
from .tools import TakenMessage, Tool, ToolError, ToolOutcome

__all__ = [
    "CALL",
    "KINDS",
    "VOICE_CHAT",
    "CallLog",
    "CallSession",
    "CallerIdentity",
    "ContactBook",
    "Conversation",
    "Listening",
    "Notifier",
    "TakenMessage",
    "Tool",
    "ToolError",
    "ToolOutcome",
    "Trouble",
    "simulated_caller",
    "transcript_from_messages",
]
