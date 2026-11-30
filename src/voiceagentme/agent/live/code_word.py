"""The code word: how family on an unverified number proves who they are.

The word itself is CODE_WORD in .env. It's compared here, on the server, and never put in
front of the model. The tool that asks for it is agent/tools/code_word.py.
"""

from __future__ import annotations

import hmac
import re


def normalize_words(text: str) -> str:
    """Lowercase words only, so "Blue pineapple!" and "blue  pineapple" compare equal."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def code_word_matches(given: str, expected: str) -> bool:
    return hmac.compare_digest(normalize_words(given).encode(), normalize_words(expected).encode())


def redact_code_word(text: str, code_word: str | None) -> str:
    """Replace the code word in transcripts and records, however it was punctuated."""
    words = normalize_words(code_word or "").split()
    if not words:
        return text
    pattern = r"\b" + r"[\W_]+".join(re.escape(w) for w in words) + r"\b"
    return re.sub(pattern, "[code word]", text, flags=re.IGNORECASE)
