"""Distill a compact "who you are" profile from your notes, once per privacy tier.

This runs offline during `voiceagentme ingest`, not during calls. Each tier gets its own
profile built only from the notes that tier may see, so a public caller's prompt can
never contain a summary of trusted-only material.

The calls go public -> contacts -> trusted, and each one sends the previous tiers' notes
first with cache breakpoints, so the later calls read the shared part from the prompt
cache instead of paying for it again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from loguru import logger

from .tiers import CALLER_TIERS, Tier

# Bump when the prompt below changes, so cached profiles are regenerated.
DISTILL_VERSION = "1"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_PROMPT = """\
You write the self-knowledge briefing for a voice agent that answers phone and Discord \
calls for {owner}. The agent speaks AS {owner}, in the first person, so the briefing is \
written to the agent in the second person ("You live in...", "You usually say...").

The agent reads this briefing at the start of every call, so it has to be compact and \
easy to use mid-conversation. Callers will ask it everyday things - what you've been up \
to, whether you're free, how your family is, what you think about something - and it has \
to answer the way {owner} would, without inventing anything."""

INSTRUCTIONS = """\
Write {owner}'s briefing from the notes above.

Use these headings, in this order, and leave out any heading the notes say nothing about:
## Identity
## How you talk
## People in your life
## Work
## Everyday life and availability
## Interests, tastes, and opinions
## How you want calls handled
## Quick answers

Guidance:
- Use only what the notes say. Don't infer or guess at facts, and don't add general \
knowledge about places or employers. If something matters but is ambiguous, say it's \
unclear rather than picking an answer.
- Keep specifics: names, relationships, places, dates, recurring plans, preferences. \
Specifics are what make the agent sound like {owner} rather than a generic assistant.
- "How you talk" is the most important section for sounding right. Describe tone, \
formality, humor, pace, favorite expressions, how {owner} greets people and signs off, \
and quote real phrases from the notes where there are any.
- "How you want calls handled" collects every instruction in the notes about calls, \
messages, scheduling, money, or particular people, stated as rules.
- "Quick answers" lists the questions callers are most likely to ask, each with a short \
spoken-style answer drawn from the notes.
- Aim for at most about 1,500 words; when you have to choose, keep what callers are most \
likely to need and what most shapes how {owner} sounds.
- Output only the briefing, starting with the first heading."""


def profile_key(blocks: list[str], *, owner: str, model: str, effort: str) -> str:
    payload = json.dumps([DISTILL_VERSION, owner, model, effort, blocks], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def tier_blocks(tier_only_text: dict[Tier, str], upto: Tier) -> list[str]:
    """The notes blocks sent when distilling the profile for `upto`, in tier order."""
    return [tier_only_text[t] for t in CALLER_TIERS if t.rank <= upto.rank and tier_only_text.get(t, "").strip()]


def distill_profiles(
    tier_only_text: dict[Tier, str],
    *,
    owner: str,
    model: str,
    effort: str,
    client,
    cached: Callable[[str], str | None] = lambda key: None,
    use_fallbacks: bool = True,
) -> dict[Tier, tuple[str, str]]:
    """Return {tier: (cache_key, profile)} for every caller tier.

    `tier_only_text` maps each tier to the notes marked exactly that tier (not cumulative).
    `cached(key)` returns a previously distilled profile for an identical input, if any.
    """
    results: dict[Tier, tuple[str, str]] = {}
    previous_blocks: list[str] | None = None
    for tier in CALLER_TIERS:
        blocks = tier_blocks(tier_only_text, tier)
        key = profile_key(blocks, owner=owner, model=model, effort=effort)
        if not blocks:
            results[tier] = (key, "")
            continue
        if blocks == previous_blocks:  # this tier adds nothing new: reuse the profile
            results[tier] = (key, results[_previous(tier)][1])
            continue
        previous_blocks = blocks
        if (text := cached(key)) is not None:
            logger.info(f"Profile for {tier} callers: unchanged, using cache")
            results[tier] = (key, text)
            continue
        logger.info(f"Distilling profile for {tier} callers with {model}...")
        results[tier] = (key, _distill_one(blocks, owner=owner, model=model, effort=effort, client=client, use_fallbacks=use_fallbacks))
    return results


def _previous(tier: Tier) -> Tier:
    return CALLER_TIERS[CALLER_TIERS.index(tier) - 1]


def _distill_one(blocks: list[str], *, owner: str, model: str, effort: str, client, use_fallbacks: bool) -> str:
    content = [
        # A breakpoint after each tier's block: the next tier's request shares this prefix.
        {"type": "text", "text": f"<notes>\n{block}\n</notes>", "cache_control": {"type": "ephemeral"}}
        for block in blocks
    ]
    content.append({"type": "text", "text": INSTRUCTIONS.format(owner=owner)})
    kwargs = {}
    if use_fallbacks:
        kwargs = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
    # Streaming keeps long inputs (large documents) clear of HTTP timeouts.
    with client.beta.messages.stream(
        model=model,
        max_tokens=32000,
        system=SYSTEM_PROMPT.format(owner=owner),
        messages=[{"role": "user", "content": content}],
        output_config={"effort": effort},
        **kwargs,
    ) as stream:
        message = stream.get_final_message()
    if message.stop_reason == "refusal":
        raise RuntimeError("Claude declined to distill these notes. Try --no-distill, or review the notes.")
    text = "".join(block.text for block in message.content if block.type == "text").strip()
    if message.stop_reason == "max_tokens":
        logger.warning("Profile was cut off at max_tokens; it may be incomplete.")
    usage = message.usage
    logger.info(
        f"  done: {usage.output_tokens} output tokens, "
        f"{usage.cache_read_input_tokens or 0} read from cache, "
        f"{usage.cache_creation_input_tokens or 0} written to cache"
    )
    return text
