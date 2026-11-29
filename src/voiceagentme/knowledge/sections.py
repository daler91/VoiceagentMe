"""Split documents into heading-delimited sections and resolve each one's privacy tier.

Mark a section (and everything nested under it) with an HTML comment, either on the
heading line or under it, before the section's text:

    ## Family <!-- tier: trusted -->

    ## Health
    <!-- tier: private -->

Nested sections inherit their parent's tier unless they carry their own marker, so a
public subsection can live under a private heading. When rendering for a caller, any
heading the caller can't see is left out too, so headings never leak private topics.

An unknown tier name is an error rather than a warning: silently ignoring a typo like
`trustd` could expose the section at its parent's (possibly public) tier.

So is a marker in the wrong place. One written after a section's text, such as just above
the next heading, belongs to the section it follows, not the one it was probably meant
for, which would be left at a more open tier. Rather than guess, a marker after the text
and a second marker in the same section are both rejected with the place to fix.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .loaders import SourceDocument
from .tiers import Tier

HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
TIER_MARKER_RE = re.compile(r"<!--\s*tier\s*:\s*([^>]*?)\s*-->", re.IGNORECASE)


@dataclass(frozen=True)
class Heading:
    title: str
    level: int
    tier: Tier


@dataclass(frozen=True)
class Section:
    doc: str  # source file, relative to the source folder
    headings: tuple[Heading, ...]  # trail from the outermost heading to this section's own
    text: str  # body, without the heading line or tier markers
    tier: Tier
    order: int  # global position; keeps rendering deterministic (and prompt caching stable)

    @property
    def title(self) -> str:
        return self.headings[-1].title if self.headings else self.doc

    def visible_headings(self, viewer: Tier) -> tuple[Heading, ...]:
        return tuple(h for h in self.headings if viewer.can_see(h.tier))


@dataclass
class _Open:
    level: int
    title: str | None
    heading_line: str
    lines: list[str] = field(default_factory=list)


def _marker_after_text(lines: list[str]) -> bool:
    """Whether a tier marker comes after (or on the same line as) any of the section's text."""
    seen_text = False
    for line in lines:
        text = TIER_MARKER_RE.sub("", line).strip()
        if TIER_MARKER_RE.search(line) and (seen_text or text):
            return True
        seen_text = seen_text or bool(text)
    return False


def parse_sections(doc: SourceDocument, default_tier: Tier, start_order: int = 0) -> list[Section]:
    doc_name = doc.path.as_posix()
    doc_tier = doc.default_tier or default_tier
    sections: list[Section] = []
    stack: list[Heading] = []  # finalized ancestors of the open section
    current = _Open(level=0, title=None, heading_line="")
    in_fence = False

    def finalize(open_section: _Open) -> None:
        raw = "\n".join(open_section.lines)
        markers = TIER_MARKER_RE.findall(open_section.heading_line) + TIER_MARKER_RE.findall(raw)
        parent_tier = stack[-1].tier if stack else doc_tier
        tier = parent_tier
        where = open_section.title or "(top of file)"
        if len(markers) > 1 or _marker_after_text(open_section.lines):
            problem = f"{len(markers)} tier markers in one section" if len(markers) > 1 else "a tier marker after the section's text"
            raise ValueError(
                f"{doc_name}, section {where!r}: {problem}. A marker covers the section it's written in, so "
                "put it on the heading line or right under the heading it's for, never above a heading."
            )
        if markers:
            try:
                tier = Tier.parse(markers[0])
            except ValueError as e:
                raise ValueError(f"{doc_name}, section {where!r}: {e}") from None
        heading = None
        if open_section.level > 0 and open_section.title is not None:
            title = TIER_MARKER_RE.sub("", open_section.title).strip()
            heading = Heading(title=title, level=open_section.level, tier=tier)
        body = TIER_MARKER_RE.sub("", raw).strip()
        if body:
            trail = tuple(stack) + ((heading,) if heading else ())
            sections.append(
                Section(
                    doc=doc_name,
                    headings=trail,
                    text=body,
                    tier=tier,
                    order=start_order + len(sections),
                )
            )
        if heading:
            stack.append(heading)

    for line in doc.text.splitlines():
        if FENCE_RE.match(line):
            in_fence = not in_fence
        match = None if in_fence else HEADING_RE.match(line)
        if match is None:
            current.lines.append(line)
            continue
        finalize(current)
        level = len(match.group(1))
        while stack and stack[-1].level >= level:
            stack.pop()
        current = _Open(level=level, title=match.group(2), heading_line=line)
    finalize(current)
    return sections


def render_sections(sections: list[Section], viewer: Tier) -> str:
    """Render the sections a caller at `viewer` may hear, keeping document structure."""
    out: list[str] = []
    current_doc: str | None = None
    emitted: tuple[str, ...] = ()
    for section in sections:
        if not viewer.can_see(section.tier):
            continue
        if section.doc != current_doc:
            if current_doc is not None:
                out.append("</document>")
            out.append(f'<document name="{section.doc}">')
            current_doc = section.doc
            emitted = ()
        titles = tuple(h.title for h in section.headings)
        for depth, heading in enumerate(section.headings):
            prefix = titles[: depth + 1]
            if emitted[: depth + 1] == prefix:
                continue
            if viewer.can_see(heading.tier):
                out.append(f"{'#' * heading.level} {heading.title}")
        emitted = titles
        out.append(section.text)
    if current_doc is not None:
        out.append("</document>")
    return "\n\n".join(out)


def render_toc(sections: list[Section], viewer: Tier) -> str:
    """An indented outline of the topics a caller at `viewer` may hear about."""
    lines: list[str] = []
    seen: set[tuple[str, ...]] = set()
    docs = {s.doc for s in sections if viewer.can_see(s.tier)}
    for section in sections:
        if not viewer.can_see(section.tier):
            continue
        visible = section.visible_headings(viewer)
        base = (section.doc,) if len(docs) > 1 else ()
        if base and base not in seen:
            seen.add(base)
            lines.append(f"- {section.doc}")
        for depth, heading in enumerate(visible):
            key = base + tuple(h.title for h in visible[: depth + 1])
            if key in seen:
                continue
            seen.add(key)
            lines.append("  " * (depth + len(base)) + f"- {heading.title}")
    return "\n".join(lines)
