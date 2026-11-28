"""Split sections into retrieval-sized chunks. Each chunk keeps its section's tier."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .sections import Section
from .tiers import Tier

_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def estimate_tokens(text: str) -> int:
    """Rough token count (~3.5 characters per token for English).

    Good enough for chunk sizing. `voiceagentme ingest` replaces it with exact counts
    from the token-counting API when deciding what fits in the prompt.
    """
    return max(1, math.ceil(len(text) / 3.5))


@dataclass(frozen=True)
class Chunk:
    id: int
    doc: str
    breadcrumb: tuple[str, ...]
    text: str
    tier: Tier

    def render(self) -> str:
        where = " > ".join(self.breadcrumb) or self.doc
        return f"[{where}]\n{self.text}"


def chunk_sections(sections: list[Section], max_tokens: int = 350) -> list[Chunk]:
    chunks: list[Chunk] = []
    for section in sections:
        if section.tier is Tier.PRIVATE:
            continue
        # Only headings visible at the section's own tier, so a public chunk under a
        # private heading doesn't carry that heading into any caller's results.
        breadcrumb = tuple(h.title for h in section.visible_headings(section.tier))
        for text in _pack(_pieces(section.text, max_tokens), max_tokens):
            chunks.append(
                Chunk(id=len(chunks), doc=section.doc, breadcrumb=breadcrumb, text=text, tier=section.tier)
            )
    return chunks


def _pieces(text: str, max_tokens: int) -> list[str]:
    pieces: list[str] = []
    for paragraph in (p.strip() for p in _PARAGRAPH_SPLIT.split(text)):
        if not paragraph:
            continue
        if estimate_tokens(paragraph) <= max_tokens:
            pieces.append(paragraph)
            continue
        for sentence in _SENTENCE_SPLIT.split(paragraph):
            if estimate_tokens(sentence) <= max_tokens:
                pieces.append(sentence)
            else:  # one enormous "sentence": hard-wrap it
                width = int(max_tokens * 3.5)
                pieces.extend(sentence[i : i + width] for i in range(0, len(sentence), width))
    return pieces


def _pack(pieces: list[str], max_tokens: int) -> list[str]:
    """Greedily join pieces up to max_tokens, carrying one short piece over as overlap."""
    out: list[str] = []
    buf: list[str] = []
    for piece in pieces:
        if buf and estimate_tokens("\n\n".join(buf + [piece])) > max_tokens:
            out.append("\n\n".join(buf))
            last = buf[-1]
            buf = [last] if estimate_tokens(last) < max_tokens // 3 else []
        buf.append(piece)
    if buf:
        joined = "\n\n".join(buf)
        if not out or joined != out[-1]:
            out.append(joined)
    return out
