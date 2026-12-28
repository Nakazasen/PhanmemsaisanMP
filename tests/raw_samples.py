"""Locate private sample workbooks that are never committed to Git."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIRS = ("raw", "docs/MP2027")


def raw_sample(name: str) -> Path:
    """Return the sample path, or skip the calling test module or test when it is absent."""
    for directory in SAMPLE_DIRS:
        relative = Path(directory) / name
        if (REPO_ROOT / relative).is_file():
            return relative
    pytest.skip(f"Thiếu tệp mẫu nội bộ: {name}", allow_module_level=True)
