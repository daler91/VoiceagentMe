"""Read context documents from disk as Markdown-ish text.

Supported: .md / .markdown / .txt natively, .pdf and .docx with the `docs` extra.

Three ways to set the privacy tier of a whole file (most specific wins):
  1. YAML frontmatter at the top of a Markdown/text file:  `tier: trusted`
  2. The folder it lives in:  me/public/..., me/contacts/..., me/trusted/..., me/private/...
  3. knowledge.default_tier from the config.
Sections inside a file can override it with `<!-- tier: ... -->` (see sections.py).

Skipped: README*, anything starting with "." or "_", and *.example.* / *.template.* files.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .tiers import Tier

TEXT_SUFFIXES = {".md", ".markdown", ".txt"}
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | {".pdf", ".docx"}


@dataclass(frozen=True)
class SourceDocument:
    path: Path  # relative to the source folder
    title: str
    text: str
    default_tier: Tier | None  # from frontmatter or folder; None = use the config default


def iter_source_files(source_dir: Path) -> list[Path]:
    if not source_dir.exists():
        return []
    files = []
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        rel = path.relative_to(source_dir)
        if any(part.startswith((".", "_")) for part in rel.parts):
            continue
        name = path.name.lower()
        if name.startswith("readme") or ".example." in name or ".template." in name:
            continue
        files.append(path)
    return files


def load_documents(source_dir: Path) -> list[SourceDocument]:
    docs = []
    for path in iter_source_files(source_dir):
        rel = path.relative_to(source_dir)
        text = _read(path)
        meta: dict = {}
        if path.suffix.lower() in TEXT_SUFFIXES:
            meta, text = split_frontmatter(text)
        tier = _folder_tier(rel)
        if meta.get("tier"):
            tier = Tier.parse(str(meta["tier"]))
        title = str(meta.get("title") or path.stem.replace("-", " ").replace("_", " ").strip())
        docs.append(SourceDocument(path=rel, title=title, text=text, default_tier=tier))
    return docs


def split_frontmatter(text: str) -> tuple[dict, str]:
    """Split a leading `---` YAML block from the body. Returns ({}, text) if there is none."""
    text = text.lstrip("﻿")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            try:
                meta = yaml.safe_load("\n".join(lines[1:i])) or {}
            except yaml.YAMLError:
                return {}, text
            if not isinstance(meta, dict):
                return {}, text
            return meta, "\n".join(lines[i + 1 :])
    return {}, text


def _folder_tier(rel: Path) -> Tier | None:
    tier = None
    for part in rel.parts[:-1]:  # innermost matching folder wins
        try:
            tier = Tier.parse(part)
        except ValueError:
            continue
    return tier


def _read(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".pdf":
        return _read_pdf(path)
    if suffix == ".docx":
        return _read_docx(path)
    raise ValueError(f"Unsupported file type: {path}")


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise ImportError(f"Reading {path.name} needs pypdf: pip install -e '.[docs]'") from e
    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    return "\n\n".join(p for p in pages if p)


def _read_docx(path: Path) -> str:
    try:
        import docx
    except ImportError as e:
        raise ImportError(f"Reading {path.name} needs python-docx: pip install -e '.[docs]'") from e
    document = docx.Document(str(path))
    lines = []
    for para in document.paragraphs:
        text = para.text.strip()
        if not text:
            lines.append("")
            continue
        style = (para.style.name or "").lower() if para.style is not None else ""
        if style == "title":
            lines.append(f"# {text}")
        elif style.startswith("heading"):
            level = "".join(ch for ch in style if ch.isdigit()) or "1"
            lines.append(f"{'#' * min(int(level), 6)} {text}")
        else:
            lines.append(text)
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    return "\n".join(lines)
