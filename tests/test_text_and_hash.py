import hashlib

import pytest

from src.db.loader import _normalize_text as loader_normalize
from src.utils.text_and_hash import cell_text, normalize_match_text, normalize_query_text, sha256_file


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, ""), (0, ""), ("  Đồng\u3000Phục\nMới ", "đong phuc moi"), ("ﾕﾆﾌｫｰﾑ", "ユニフォーム"), ("ガイド", "カイト")],
)
def test_match_text(raw, expected):
    assert normalize_match_text(raw) == expected


def test_variants_that_must_stay_different():
    assert loader_normalize("Phòng") == "phòng"
    assert normalize_match_text("Phòng") == "phong"
    assert normalize_query_text(" PHÒNG ") == "phòng"
    assert cell_text(0) == "0"
    assert cell_text(None) == ""


def test_sha256_file(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"a" * 3_000_000)
    assert sha256_file(path) == hashlib.sha256(b"a" * 3_000_000).hexdigest()
