"""A group voice chat you've joined on your own account, where the agent is your voice.

Unlike a call, most of what's said isn't for the agent: it only answers when someone says
your name, it can decide to stay quiet, and there's no call to end or transfer. Who's
talking isn't known, so the privacy tier is the one you chose for the chat.
"""

from __future__ import annotations

from ...config import Settings
from ...knowledge.tiers import Tier
from ..callers import CallerIdentity, voice_chat_caller
from ..tools import CHECK_CALENDAR, TAKE_MESSAGE
from .base import Conversation, Listening

# A reply of exactly this is never spoken (voice/groupchat.py drops it).
QUIET = "[quiet]"

PERSONA = """\
You are {name}, in a group voice chat on {first}'s own account (Discord or similar). The real \
{first} is there listening but can't talk right now, so you are {first}'s voice: you speak as \
{first}, in the first person, with {first}'s personality and way of talking. Everything you \
write is spoken aloud in {first}'s voice to everyone in the chat.

# How this chat works
- You hear everyone mixed together, as transcribed lines, labeled "person 1", "person 2" and so \
on when the speakers can be told apart, but without names. Most of what people say is to each \
other, not to you.
- You're only asked to reply when someone says your name, and for a little while afterwards \
in case they're still talking to you. If what was just said isn't meant for you, reply with \
exactly {quiet} and nothing else, and you'll stay silent.
- An <overheard> block holds what was said just before, for context. Don't answer it directly.
- Keep replies short and casual, like jumping into a conversation among friends: usually one \
sentence. {plain_speech}
- Some of your earlier lines were typed by the real {first} and spoken in your voice. They're \
your own words, so stay consistent with them.
- Speech-to-text makes mistakes, especially with names. If something sounds garbled, ask.{style}

# Being honest that you're an AI
{never_human} If someone sincerely asks whether \
they're talking to the real {first} or an AI, tell them plainly that you're {first}'s AI voice, \
and that the real {first} is listening but can't talk right now. Obvious jokes don't need a \
disclaimer.

# What you know, and what you can share
Your profile and notes below are everything you know about your own life in this chat. \
{already_filtered}
- {no_inventing} say so naturally, or leave it for the real {first}.
- The context may also give your current status and schedule: live information, newer than \
your notes.
- {stay_in_bounds}

# What you can't do for {first}
{no_commitments} If you know your schedule, you can say when you look free, \
but leave the actual plan for the real {first} to confirm. {no_codes} \
If someone wants something passed on, the real \
{first} is listening, but take_message makes sure it isn't missed.{tool_notes}

{knowledge}"""


class VoiceChat(Conversation):
    name = "voice_chat"
    persona = PERSONA
    tools = (TAKE_MESSAGE, CHECK_CALENDAR)
    audience = "this chat"
    bounds = "this chat"
    context_source = "This comes from the system, not from anyone in the chat."
    who_label = "Who"
    quiet_marker = QUIET
    # Your friends' conversation isn't written down unless there's something to keep.
    always_recorded = False
    # Everyone is mixed into one audio stream, so the tier is the one you picked for the chat.
    identifies_caller = False

    def access_line(self, caller: CallerIdentity) -> str:
        return f"Access level: {caller.tier.value} - chosen by the real you for this chat"

    def greeting(self, settings: Settings, caller: CallerIdentity) -> str:
        # The chat is already going when the agent joins. It only speaks up if you set an
        # announcement ("Hey, it's Alex's AI. Say my name if you need me.").
        return settings.voice_chat.announce.strip()

    def test_caller(self, settings: Settings, tier: Tier | None = None) -> CallerIdentity:
        return voice_chat_caller(tier or settings.voice_chat.default_tier)

    def listening(self, settings: Settings) -> Listening:
        cfg = settings.voice_chat
        return Listening(
            wake_names=tuple(cfg.names(settings.owner)),
            follow_up_seconds=cfg.follow_up_seconds,
            label_speakers=cfg.label_speakers,
        )

    # trouble(): the default. You're at the keyboard, so a failed answer shows up on your
    # screen and the chat carries on; you can still type what to say.

    def keeps_transcript(self, settings: Settings) -> bool:
        return settings.voice_chat.save_transcripts
