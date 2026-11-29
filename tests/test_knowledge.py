from pathlib import Path

import pytest

from voiceagentme.config import Settings
from voiceagentme.knowledge import KnowledgeBase, Tier
from voiceagentme.knowledge.chunking import chunk_sections
from voiceagentme.knowledge.loaders import (
    SourceDocument,
    load_documents,
    split_frontmatter,
)
from voiceagentme.knowledge.search import BM25Index
from voiceagentme.knowledge.sections import parse_sections, render_sections, render_toc

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"


def doc(text: str, tier: Tier | None = None, name: str = "about.md") -> SourceDocument:
    return SourceDocument(path=Path(name), title="About", text=text, default_tier=tier)


def test_tier_ordering_and_aliases():
    assert Tier.TRUSTED.can_see(Tier.CONTACTS)
    assert Tier.CONTACTS.can_see(Tier.PUBLIC)
    assert not Tier.PUBLIC.can_see(Tier.CONTACTS)
    assert not Tier.TRUSTED.can_see(Tier.PRIVATE)
    assert Tier.parse("Family") is Tier.TRUSTED
    assert Tier.parse("everyone") is Tier.PUBLIC
    with pytest.raises(ValueError):
        Tier.parse("trustd")


def test_markers_inherit_and_override():
    text = """intro text

# Public stuff <!-- tier: public -->
hello world

# Family
<!-- tier: trusted -->
family details

## Shareable
<!-- tier: public -->
we have a dog

## Siblings
brother Diego

# Untagged
falls back to the file default
"""
    sections = {s.title: s for s in parse_sections(doc(text, Tier.CONTACTS), Tier.PUBLIC)}
    assert sections["about.md"].tier is Tier.CONTACTS  # preamble uses the file default
    assert sections["Public stuff"].tier is Tier.PUBLIC
    assert sections["Family"].tier is Tier.TRUSTED
    assert sections["Shareable"].tier is Tier.PUBLIC  # child overrides parent
    assert sections["Siblings"].tier is Tier.TRUSTED  # child inherits parent
    assert sections["Untagged"].tier is Tier.CONTACTS
    assert "<!--" not in sections["Family"].text
    assert sections["Public stuff"].headings[-1].title == "Public stuff"


def test_unknown_marker_is_an_error():
    with pytest.raises(ValueError, match="trustd"):
        parse_sections(doc("# A\n<!-- tier: trustd -->\nsecret"), Tier.PUBLIC)


def test_a_misplaced_marker_is_an_error_not_a_leak():
    # A marker above a heading belongs to the section before it. Taking it that way would
    # leave "Health" at the file's default tier, so it's refused instead.
    above_the_heading = "## Work\nAt Fieldnote.\n<!-- tier: private -->\n## Health\nSecret.\n"
    with pytest.raises(ValueError, match="'Work': a tier marker after the section's text"):
        parse_sections(doc(above_the_heading), Tier.CONTACTS)
    two = "## Work\n<!-- tier: public -->\n<!-- tier: private -->\nAt Fieldnote.\n"
    with pytest.raises(ValueError, match="2 tier markers in one section"):
        parse_sections(doc(two), Tier.CONTACTS)
    with pytest.raises(ValueError, match="after the section's text"):
        parse_sections(doc("## Work\nAt Fieldnote. <!-- tier: private -->\n"), Tier.CONTACTS)

    # Where it's meant to go: on the heading line, or under it before the text (blank lines are fine).
    fine = "## Work <!-- tier: public -->\nAt Fieldnote.\n\n## Health\n\n<!-- tier: private -->\n\nSecret.\n"
    work, health = parse_sections(doc(fine), Tier.CONTACTS)
    assert (work.tier, health.tier) == (Tier.PUBLIC, Tier.PRIVATE)


def test_headings_inside_code_fences_are_not_sections():
    sections = parse_sections(doc("# Real\n```\n# not a heading\n```\n"), Tier.PUBLIC)
    assert [s.title for s in sections] == ["Real"]


def test_render_hides_content_and_headings_above_viewer():
    text = """# Health <!-- tier: private -->
surgery in January

## Gym <!-- tier: public -->
I lift on Mondays

# Work
I design things
"""
    sections = parse_sections(doc(text, Tier.CONTACTS), Tier.CONTACTS)
    public = render_sections(sections, Tier.PUBLIC)
    assert "Mondays" in public
    assert "Health" not in public and "surgery" not in public  # private heading not leaked
    assert "design" not in public
    trusted = render_sections(sections, Tier.TRUSTED)
    assert "design" in trusted and "surgery" not in trusted
    toc = render_toc(sections, Tier.PUBLIC)
    assert "Gym" in toc and "Health" not in toc


def test_frontmatter_and_folder_tiers(tmp_path):
    (tmp_path / "trusted").mkdir()
    (tmp_path / "trusted" / "family.md").write_text("# Mom\nElena")
    (tmp_path / "notes.md").write_text("---\ntier: public\n---\n# Hi\nthere")
    (tmp_path / "README.md").write_text("# not loaded")
    (tmp_path / "x.example.md").write_text("# not loaded")
    docs = {d.path.as_posix(): d for d in load_documents(tmp_path)}
    assert set(docs) == {"trusted/family.md", "notes.md"}
    assert docs["trusted/family.md"].default_tier is Tier.TRUSTED
    assert docs["notes.md"].default_tier is Tier.PUBLIC
    assert split_frontmatter("no frontmatter") == ({}, "no frontmatter")


def test_chunks_respect_size_and_tier():
    body = "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(12))
    sections = parse_sections(doc(f"# Big\n{body}\n\n# Secret <!-- tier: private -->\nhidden"), Tier.PUBLIC)
    chunks = chunk_sections(sections, max_tokens=120)
    assert len(chunks) > 3
    assert all(c.tier is Tier.PUBLIC for c in chunks)  # private never chunked
    assert all("hidden" not in c.text for c in chunks)


def test_bm25_ranks_relevant_text_first():
    index = BM25Index(["I climb at Crux on Saturdays", "My dog Biscuit is a corgi", "I work at Fieldnote"])
    assert index.search("where do you work?")[0][0] == 2
    assert index.search("tell me about your dog")[0][0] == 1
    assert index.search("um hi") == []


def make_settings(tmp_path: Path, **knowledge) -> Settings:
    settings = Settings.model_validate({"owner": {"name": "Alex Rivera"}, "knowledge": knowledge})
    settings.root = tmp_path
    return settings


def test_knowledge_base_on_example(tmp_path):
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    kb = KnowledgeBase.load(make_settings(tmp_path))

    public = kb.view(Tier.PUBLIC)
    assert "product designer" in public.notes
    assert "Fieldnote" not in public.notes  # work is contacts-tier (file default)
    assert "Biscuit" not in public.notes

    contacts = kb.view(Tier.CONTACTS)
    assert "Fieldnote" in contacts.notes
    assert "I have a partner named Sam" in contacts.notes
    assert "Biscuit" not in contacts.notes  # family is trusted

    trusted = kb.view(Tier.TRUSTED)
    assert "Biscuit" in trusted.notes
    assert "surgery" not in trusted.notes  # private is never included

    assert all(v.mode == "full" for v in (public, contacts, trusted))
    assert all("January 14" not in c.text for c in kb.search("knee surgery", Tier.TRUSTED))
    assert any("Crux" in c.text for c in kb.search("climbing on weekends", Tier.CONTACTS))


def test_large_notes_switch_to_retrieval(tmp_path):
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    kb = KnowledgeBase.load(make_settings(tmp_path, full_context_max_tokens=200))
    assert kb.view(Tier.PUBLIC).mode == "retrieval"
    assert "Work" in kb.view(Tier.CONTACTS).toc
