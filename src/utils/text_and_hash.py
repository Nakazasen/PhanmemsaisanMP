"""Shared helpers that used to be copied into several modules.

Only byte-for-byte equivalent copies were merged here. Modules that still have
their own normalizer (for example ``src.db.loader``) compare text differently.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any
import unicodedata


def normalize_match_text(value: Any) -> str:
    """Accent-free, lower-case, single-spaced text for comparing source labels."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("\n", " ").replace("\u3000", " ").strip().lower()
    return " ".join(text.split())


def normalize_query_text(text: str) -> str:
    """Lower-case NFC text that keeps Vietnamese accents, for chatbot matching."""
    return unicodedata.normalize("NFC", text).lower().strip()


def cell_text(value: Any) -> str:
    """Trimmed text of a worksheet value; empty for ``None``."""
    return "" if value is None else str(value).strip()


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Return a streaming SHA-256 without loading the file into memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
