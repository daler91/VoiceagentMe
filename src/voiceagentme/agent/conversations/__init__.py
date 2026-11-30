"""The kinds of conversation the agent can be in. See base.py, and docs/extending.md to add one."""

from .base import Conversation, Listening, Trouble
from .call import Call
from .voice_chat import VoiceChat

CALL = Call()
VOICE_CHAT = VoiceChat()

KINDS: dict[str, Conversation] = {kind.name: kind for kind in (CALL, VOICE_CHAT)}

__all__ = ["CALL", "KINDS", "VOICE_CHAT", "Call", "Conversation", "Listening", "Trouble", "VoiceChat"]
