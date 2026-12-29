"""Rows 1322-1353: PLM, Copilot and AMS terms of the FY2028 System Cost workbook."""

from __future__ import annotations

import pandas as pd
import pytest

from src.parsers.it_sim import COMPONENT_SHEETS, _find_matching_sheet, _parse_component_sheet

RATE = 26080
CC = "1412000039"
READ, EDIT = 312.7318209704406, 336.91744980479643


def _parse(rows):
    amounts, terms = _parse_component_sheet(pd.DataFrame(rows))
    return amounts, {
        cc: [(t["quantity"], round(t["unit_price_usd"], 6)) for t in values] for cc, values in terms.items()
    }


def _vnd(terms):
    return round(sum(quantity * unit for quantity, unit in terms) * RATE)


def test_plm_merged_total_is_split_by_licence_price():
    head = ["LOGIN_ID", "LOGIN_NAME", "部門", "原価センター", "ライセンスタイプ", "数",
            "課金単価(円）", "課金単価(USD）", "課金金額(USD)", "課金金額(VNĐ)", None, RATE]
    prices = [READ, READ, EDIT, EDIT, EDIT]
    rows = [["ＰＬＭ"] + [None] * 11, head]
    for index, price in enumerate(prices):
        total = [sum(prices), 42672513] if index == 0 else [None, None]
        rows.append([f"User{index}", "", "製造技術管理課", int(CC), "参照", 1, 1, price, *total, None, None])

    amounts, terms = _parse(rows)

    assert terms[CC] == [(2, round(READ, 6)), (3, round(EDIT, 6))]
    assert _vnd(terms[CC]) == 42672513
    assert amounts[CC]["amount_vnd"] == 42672513


def test_unexplained_merged_total_keeps_the_source_total():
    """If the listed prices do not add up, never invent a split."""
    head = ["部門", "原価センター", "課金単価(USD）", "課金金額(USD）", "課金金額（VND）"]
    _amounts, terms = _parse([["QLIK"] + [None] * 4, head, ["a", int(CC), 28.45, 100.0, 2608000], ["a", int(CC), 45.77, None, None]])
    assert _vnd(terms[CC]) == 2608000


def test_copilot_uses_count_times_unit_and_matches_source_vnd():
    head = ["LOGIN_ID", "LOGIN_NAME", "メール", "部門", "原価センター", None, "課別使用ID数",
            "課金単価(円）", "課金金額(円）", "課金金額(USD）", "課金金額（VND）", "Yen", 161.32]
    rows = [
        ["Copilot ", 204] + [None] * 9 + ["USD", RATE],
        head,
        ["a", "a", "a", "x", int(CC), 1, 2, None, 9540, 59.01, 1538993, None, None],
        ["b", "b", "b", "x", int(CC), 1, None, None, None, None, None, None, None],
    ]
    _amounts, terms = _parse(rows)
    assert [quantity for quantity, _unit in terms[CC]] == [2]
    assert _vnd(terms[CC]) == 1538993


def test_ams_without_usd_total_is_not_dropped():
    head = ["部門", "原価センター", "課金単価(円）", "課金単価(USD）", "課金金額（VND）", None, RATE]
    amounts, terms = _parse([["AMS"] + [None] * 6, head, ["x", 1412000004, 1169867, 7236.31, 188722965, None, None]])
    assert terms["1412000004"] == [(1, 7236.31)]
    assert amounts["1412000004"]["amount_usd"] == pytest.approx(7236.31, abs=0.01)


def test_copilot_sheet_is_a_registered_component():
    assert _find_matching_sheet(["AMS明細", "Copilot", "VPS明細"], COMPONENT_SHEETS["copilot"]) == "Copilot"
