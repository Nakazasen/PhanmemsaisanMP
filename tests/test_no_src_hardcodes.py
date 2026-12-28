from pathlib import Path


PROHIBITED_SRC_TOKENS = (
    "1412000040",
    "16.KDTVN",
    "KDTVN",
    "電気製造技術課",
)


# Product name of the internal AI service shown to users, not a cost center.
ALLOWED_PRODUCT_LABEL = "C-Agent (KDTVN AI)"


def test_src_does_not_contain_gate15_cost_center_hardcodes():
    offenders = []
    for path in Path("src").rglob("*.py"):
        text = path.read_text(encoding="utf-8").replace(ALLOWED_PRODUCT_LABEL, "")
        for token in PROHIBITED_SRC_TOKENS:
            if token in text:
                offenders.append(f"{path}:{token}")

    assert offenders == []
