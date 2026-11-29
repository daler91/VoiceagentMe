"""KnowledgeBase: everything the agent knows about you, viewed per caller tier.

Parsing your documents is fast and deterministic, so it happens on every load; only
the expensive results (distilled profiles, exact token counts) are cached on disk,
keyed by a hash of the content they came from. Edit your notes and the stale entries
simply stop matching.

For each caller tier the knowledge base picks one of two context strategies:

  full       Everything that tier may hear fits under knowledge.full_context_max_tokens,
             so all of it goes into the system prompt. The prompt is cached, so every
             turn after the first reads it at a fraction of the cost and latency.
  retrieval  Too big for that. The prompt carries the distilled profile and a table of
             contents; each caller turn gets the best-matching excerpts added, and the
             agent can search with the lookup_about_me tool.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from loguru import logger

from .chunking import Chunk, chunk_sections, estimate_tokens
from .distill import distill_profiles, profile_key, tier_blocks
from .loaders import SourceDocument, iter_source_files, load_documents
from .search import BM25Index
from .sections import Section, parse_sections, render_sections, render_toc
from .tiers import CALLER_TIERS, Tier

if TYPE_CHECKING:
    from ..config import Settings

Mode = Literal["full", "retrieval"]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class KnowledgeCache:
    """A JSON file of distilled profiles and exact token counts, keyed by content hash."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {"profiles": {}, "token_counts": {}}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                logger.warning(f"Ignoring unreadable knowledge cache at {path}")

    def profile(self, key: str) -> str | None:
        entry = self.data["profiles"].get(key)
        return entry["text"] if entry else None

    def set_profile(self, key: str, tier: Tier, text: str, model: str) -> None:
        self.data["profiles"][key] = {"tier": tier.value, "model": model, "text": text, "created": int(time.time())}

    def token_count(self, model: str, text: str) -> int | None:
        return self.data["token_counts"].get(f"{model}:{sha(text)}")

    def set_token_count(self, model: str, text: str, count: int) -> None:
        self.data["token_counts"][f"{model}:{sha(text)}"] = count

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")


@dataclass
class TierView:
    tier: Tier
    notes: str  # everything this tier may hear, rendered with document structure
    toc: str
    chunks: list[Chunk]
    index: BM25Index
    tokens: int
    tokens_exact: bool
    profile: str  # distilled profile, "" if not distilled yet
    mode: Mode


class KnowledgeBase:
    def __init__(self, settings: Settings, documents: list[SourceDocument], sections: list[Section], cache: KnowledgeCache):
        self.settings = settings
        self.documents = documents
        self.sections = sections
        self.cache = cache
        self._views: dict[Tier, TierView] = {}

    @classmethod
    def load(cls, settings: Settings) -> KnowledgeBase:
        kcfg = settings.knowledge
        source_dir = settings.path(kcfg.source_dir)
        documents = load_documents(source_dir)
        sections: list[Section] = []
        for doc in documents:
            sections.extend(parse_sections(doc, kcfg.default_tier, start_order=len(sections)))
        cache = KnowledgeCache(settings.path(kcfg.cache_dir) / "cache.json")
        if not documents:
            logger.warning(f"No context documents found in {source_dir}. See me/README.md.")
        return cls(settings, documents, sections, cache)

    # --- per-tier views ----------------------------------------------------------------

    def view(self, tier: Tier) -> TierView:
        if tier not in self._views:
            self._views[tier] = self._build_view(tier)
        return self._views[tier]

    def _build_view(self, tier: Tier) -> TierView:
        kcfg = self.settings.knowledge
        notes = render_sections(self.sections, tier)
        exact = self.cache.token_count(self.settings.llm.model, notes) if notes else 0
        tokens = exact if exact is not None else estimate_tokens(notes)
        chunks = [c for c in chunk_sections(self.sections, kcfg.chunk_tokens) if tier.can_see(c.tier)]
        key = profile_key(
            tier_blocks(self.tier_only_text(), tier),
            owner=self.settings.owner.name,
            model=kcfg.distill_model,
            effort=kcfg.distill_effort,
        )
        mode: Mode = "full" if tokens <= kcfg.full_context_max_tokens else "retrieval"
        return TierView(
            tier=tier,
            notes=notes,
            toc=render_toc(self.sections, tier),
            chunks=chunks,
            index=BM25Index([c.render() for c in chunks]),
            tokens=tokens,
            tokens_exact=exact is not None,
            profile=self.cache.profile(key) or "",
            mode=mode,
        )

    def search(self, query: str, tier: Tier, k: int = 4) -> list[Chunk]:
        view = self.view(tier)
        return [view.chunks[i] for i, _ in view.index.search(query, k)]

    def tier_only_text(self) -> dict[Tier, str]:
        """Notes marked exactly each tier (not cumulative), for distillation."""
        return {
            tier: render_sections([s for s in self.sections if s.tier is tier], tier) for tier in CALLER_TIERS
        }

    def summary(self) -> list[dict]:
        rows = []
        for tier in CALLER_TIERS:
            v = self.view(tier)
            rows.append(
                {
                    "tier": tier.value,
                    "sections": sum(1 for s in self.sections if tier.can_see(s.tier)),
                    "tokens": v.tokens,
                    "exact": v.tokens_exact,
                    "mode": v.mode,
                    "profile": bool(v.profile),
                }
            )
        return rows


def ingest(settings: Settings, *, distill: bool = True, count_tokens: bool = True) -> KnowledgeBase:
    """Parse your documents, count tokens exactly, and distill per-tier profiles."""
    kb = KnowledgeBase.load(settings)
    if not kb.documents or not (distill or count_tokens):
        return kb

    import anthropic

    client = anthropic.Anthropic()
    if count_tokens:
        model = settings.llm.model
        for tier in CALLER_TIERS:
            notes = kb.view(tier).notes
            if notes and kb.cache.token_count(model, notes) is None:
                result = client.messages.count_tokens(model=model, messages=[{"role": "user", "content": notes}])
                kb.cache.set_token_count(model, notes, result.input_tokens)
        kb.cache.save()

    if distill and settings.knowledge.distill:
        kcfg = settings.knowledge
        profiles = distill_profiles(
            kb.tier_only_text(),
            owner=settings.owner.name,
            model=kcfg.distill_model,
            effort=kcfg.distill_effort,
            client=client,
            cached=kb.cache.profile,
            use_fallbacks=settings.llm.refusal_fallback,
        )
        for tier, (key, text) in profiles.items():
            if text:
                kb.cache.set_profile(key, tier, text, kcfg.distill_model)
        kb.cache.save()

    return KnowledgeBase.load(settings)


class KnowledgeProvider:
    """Hands out a KnowledgeBase, reloading it when your notes or the cache change.

    Lets you edit me/ while the server runs; the next call picks up the changes. An edit
    that can't be loaded (a tier marker with a typo, say) doesn't take calls down: the last
    good copy stays in use, and `on_problem` is told.
    """

    def __init__(self, settings: Settings, *, on_problem: Callable[[str], object] | None = None):
        self.settings = settings
        self._on_problem = on_problem
        self._fingerprint: tuple | None = None
        self._kb: KnowledgeBase | None = None

    def _current_fingerprint(self) -> tuple:
        kcfg = self.settings.knowledge
        files = iter_source_files(self.settings.path(kcfg.source_dir))
        cache_file = self.settings.path(kcfg.cache_dir) / "cache.json"
        stats = [(str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files]
        if cache_file.exists():
            stats.append((str(cache_file), cache_file.stat().st_mtime_ns, cache_file.stat().st_size))
        return tuple(stats)

    def get(self) -> KnowledgeBase:
        if self._kb is None:  # first load: nothing to fall back on, so let it fail loudly
            self._fingerprint = self._current_fingerprint()
            self._kb = KnowledgeBase.load(self.settings)
            return self._kb
        try:
            fingerprint = self._current_fingerprint()
            if fingerprint != self._fingerprint:
                # Remembered either way, so a broken edit is reported once, not on every call.
                self._fingerprint = fingerprint
                logger.info("Context documents changed; reloading knowledge base")
                self._kb = KnowledgeBase.load(self.settings)
        except Exception as e:
            problem = f"Your context documents changed and couldn't be reloaded, so calls are using the last good copy: {e}"
            logger.error(problem)
            if self._on_problem:
                self._on_problem(problem)
        return self._kb
