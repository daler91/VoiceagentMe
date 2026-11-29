"""verify_code_word: let family prove who they are from an unknown or unverified number.

The code word is compared here, on the server. It never appears in a prompt, so the model
can't reveal it. On a match the caller's access is raised for the rest of the call, and
everything they may now hear comes back as the tool's result; the cached system prompt
stays exactly as it was.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...knowledge.chunking import estimate_tokens
from ...knowledge.sections import render_sections
from ...knowledge.tiers import Tier
from ..callers import STIR_VERIFIED, CallerIdentity
from ..live import code_word_matches
from ..prompt import TIER_MEANING
from .base import Tool, ToolError

if TYPE_CHECKING:
    from ..session import CallSession

# Newly allowed notes sent after a successful check, at most. Beyond this the agent gets
# the distilled profile for the new tier instead.
UPGRADE_NOTES_BUDGET = 20_000


def _verify_code_word(session: CallSession, args: dict[str, Any]) -> str:
    if not session.live or not session.live.code_word:
        raise ToolError("There's no code word set up.")
    limit = session.settings.code_word.max_attempts
    if session.code_word_failures >= limit:
        raise ToolError("Too many wrong tries on this call. Don't ask again; offer to take a message.")
    if not code_word_matches(args["code_word"], session.live.code_word):
        session.code_word_failures += 1
        left = limit - session.code_word_failures
        more = f"They can try {left} more time{'s' if left != 1 else ''}." if left else "Don't ask again."
        return f"That's not the code word. Don't reveal anything more. {more}"

    target = _verified_identity(session, args.get("claimed_name", ""))
    if target is not None and target.tier.rank <= session.caller.tier.rank:
        target = None  # verification only ever raises access
    if target is None:
        return (
            "The code word is right, but there's nobody by that name who gets more access, so keep "
            "the current access level. If you don't know who they are, ask their name and check again."
        )
    old_tier = session.caller.tier
    session.caller = target
    session.verified_by_code_word = True
    return _upgrade_briefing(session, old_tier)


def _verified_identity(session: CallSession, claimed_name: str) -> CallerIdentity | None:
    """Who the caller is, now that they've given the code word. None if it changes nothing."""
    contacts = session.live.contacts()
    owner = session.settings.owner
    caller = session.caller
    note = "Verified with the code word."
    if caller.capped:  # their number matched a contact; the code word proves it's them
        if caller.is_owner:
            identity = contacts.identify_owner(caller.channel, caller.caller_id, owner_name=owner.first_name, verified=True)
        else:
            identity = contacts.identify_phone(caller.caller_id, stir_verstat=STIR_VERIFIED, owner_name=owner.first_name)
        return replace(identity, channel=caller.channel, verified=True, tier_note=note)

    name = claimed_name.strip()
    if not name:
        return None
    calling_from = caller.caller_id or "an unknown number"
    if name.lower() in (owner.name.lower(), owner.first_name.lower()):
        identity = contacts.identify_owner(caller.channel, caller.caller_id, owner_name=owner.first_name, verified=True)
        return replace(identity, display=f"you, calling from {calling_from}", tier_note=note)
    contact = contacts.find_by_name(name)
    if contact is None or contact.tier.rank <= caller.tier.rank:
        return None
    identity = contacts.identify_contact(contact, channel=caller.channel, caller_id=caller.caller_id)
    return replace(identity, display=f"{identity.display}, calling from {calling_from}", tier_note=note)


def _upgrade_briefing(session: CallSession, old_tier: Tier) -> str:
    """Everything the newly verified caller may hear that the original prompt left out."""
    new_tier = session.caller.tier
    now = session.now()
    parts = [f"Verified: this is {session.caller.display}. Access level is now {TIER_MEANING[new_tier]}."]
    if session.caller.notes:
        parts.append(f"Your instructions for calls from this person: {session.caller.notes}")
    if session.transfer_available:
        parts.append("Transfer to the real you is now available for genuinely urgent matters.")

    newly_visible = [s for s in session.kb.sections if new_tier.can_see(s.tier) and not old_tier.can_see(s.tier)]
    notes = render_sections(newly_visible, new_tier)
    profile = session.kb.view(new_tier).profile.strip()
    if notes and session.mode == "full" and estimate_tokens(notes) <= UPGRADE_NOTES_BUDGET:
        parts.append(f"Notes you can now share with them:\n<notes>\n{notes}\n</notes>")
    elif profile:
        tail = (
            "Your searches and excerpts now cover everything they may hear."
            if session.mode == "retrieval"
            else "Not every detail is available on this call; offer to follow up on anything you don't know."
        )
        parts.append(f"Your briefing for this access level:\n<profile>\n{profile}\n</profile>\n{tail}")

    live = session.live
    if (status := live.status.for_caller(new_tier, now)) and status != live.status.for_caller(old_tier, now):
        parts.append(status.describe(live.tz, now))
    if live.calendar and live.calendar_detail(new_tier) != live.calendar_detail(old_tier):
        detail = live.calendar_detail(new_tier)
        parts.append(live.calendar.context_summary(detail, session.settings.calendar.context_days, now))
    if history := live.history_for(session.caller, now):
        parts.append(history)
    return "\n\n".join(parts)


VERIFY_CODE_WORD = Tool(
    name="verify_code_word",
    description=(
        "Check the code word a caller says, when they claim to be family or a close friend but "
        "the call context gives them less access (an unknown or unverified number). It's checked "
        "on the server; you never know the code word yourself. If it matches, the result tells "
        "you what you can now share with them."
    ),
    properties={
        "code_word": {"type": "string", "description": "Exactly the words they said as the code word."},
        "claimed_name": {
            "type": "string",
            "description": "Who they say they are, if the call context doesn't already name them.",
        },
    },
    required=("code_word",),
    run=_verify_code_word,
    enabled=lambda session: bool(session.live and session.live.code_word),
    guidance=(
        "Family and close friends know a code word. If someone says they're one of them but the "
        "call context gives them less access (an unknown or unverified number), you can ask for the "
        "code word and check it with verify_code_word, along with the name they gave. Never say, "
        "hint at, or confirm the code word yourself. After two wrong tries, stop asking and offer "
        "to take a message."
    ),
    secret_args=("code_word",),
)
