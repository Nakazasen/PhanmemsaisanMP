"""Row 1296-1320: a newly assigned Japanese employee must carry new-hire costs."""

from __future__ import annotations

import sqlite3

import pytest

from src.db.schema import create_schema, init_sys_params
from src.engine.allocator import AllocationEngine
from src.utils.fiscal_periods import fiscal_baseline_period, fiscal_periods

FY = 2028
CC = "1412000040"
APRIL = "202704"

CARD = "社員証（新入社員用・再発行時、写真含む）\nThẻ từ chấm công + ảnh"
CARD_CASE = "社員証用ケース Vỏ thẻ + móc thẻ"
PEN = "ペン Bút"
NOTE_WORKER = "ノート Sổ (G7)"
NOTE_STAFF = "ノート Sổ (G6)"
PHILOSOPHY = "フィロソフィ手帳1 Sổ tay philosophy quyển 1"
CALENDAR = "ポケットカレンダー Lịch bỏ túi"
CALENDAR_POSTING = "入社月\n入社月の翌月\n11月"
CALENDAR_DRIVER = "前月16日から当月15日までの新入社員と支給依頼者の配布数は当月振替\n※11月：全員に新年のポケットカレンダーを配布する。"
HEALTH = "採用時健診\nKhám sức khỏe khi tuyển dụng"


def _engine(changes, *, cc=CC, entitlements=(), start=(0, 17, 5), calendar_posting=CALENDAR_POSTING):
    """Seed FY2028 staffing; ``changes`` maps period to (expat, staff, worker) deltas."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    create_schema(conn)
    init_sys_params(conn, fiscal_year=FY)
    conn.execute(
        "INSERT INTO dim_cost_centers(code,name_jp,seq_no,saisan_type,cost_type) VALUES(?,'T',1,'x','製造')",
        (cc,),
    )
    expat, staff, worker = start
    baseline = fiscal_baseline_period(FY)
    for period in (baseline, *fiscal_periods(FY)):
        delta = changes.get(period, (0, 0, 0))
        expat, staff, worker = expat + delta[0], staff + delta[1], worker + delta[2]
        conn.execute(
            """INSERT INTO fact_monthly_headcount
               (period,cc_code,headcount_all,headcount_expat,headcount_staff,headcount_worker,
                headcount_local_total,source,split_status) VALUES(?,?,?,?,?,?,?,?,'READY')""",
            (period, cc, expat + staff + worker, expat, staff, worker, staff + worker,
             "manual" if period == baseline else "department_plan"),
        )
    items = [
        (CARD, "入社月", 58000, "headcount_all"),
        (CARD_CASE, "入社月", 3600, "headcount_all"),
        (PEN, "入社月", 3000, "headcount_all"),
        (NOTE_WORKER, "入社月", 4000, "headcount_worker"),
        (NOTE_STAFF, "入社月", 9100, "headcount_staff"),
        (PHILOSOPHY, "入社月", 18000, "headcount_all"),
        (CALENDAR, calendar_posting, 760, "headcount_all"),
        (HEALTH, "入社月の翌月", 266250, "headcount_worker"),
        ("制服（冬） Đồng phục dài tay", "毎月", 175000, "headcount_all"),
        ("帽子（白） Mũ trắng", "毎月", 33500, "headcount_all"),
        ("帽子（カラー） Mũ màu", "毎月", 39000, "headcount_all"),
        ("折りたたみコップ Cốc xếp", "毎月\n2月\n8月", 8500, "headcount_worker"),
    ]
    for name, posting, price, driver in items:
        conn.execute(
            """INSERT INTO map_allocation_rules
               (source_dept,item_name,account_name,mfg_account,ga_account,sales_account,
                posting_month,unit_price,unit,driver_type,driver_raw)
               VALUES('GA',?,'t',5001,5001,5001,?,?,'/x',?,?)""",
            (name, posting, price, driver, CALENDAR_DRIVER if name == CALENDAR else "x"),
        )
    for key in entitlements:
        conn.execute(
            """INSERT INTO map_cost_center_uniform_items
               (cc_code,item_key,item_name,eligible,source_file,source_sheet,source_cell)
               VALUES(?,?,?,1,'p.xlsx','原価センタ','H1')""",
            (cc, key, key),
        )
    conn.commit()
    engine = AllocationEngine(conn)
    engine._process_allocation_rules()
    return conn


def _amounts(conn, period):
    result = {}
    for row in conn.execute(
        "SELECT description,amount_vnd FROM fact_input_data WHERE period=? AND source LIKE 'alloc_%' AND amount_vnd>0",
        (period,),
    ):
        name = row["description"].removeprefix("Alloc: ").split("|")[0]
        result[name] = result.get(name, 0) + row["amount_vnd"]
    return result


def test_new_expat_gets_card_case_calendar_and_uniform_only():
    conn = _engine({APRIL: (1, 0, 0)}, entitlements=("long_sleeve", "collapsible_cup"))

    assert _amounts(conn, APRIL) == {
        CARD_CASE: 3600,
        CALENDAR: 760,
        "制服（冬） Đồng phục dài tay": 175000 * 2,
    }
    assert HEALTH not in _amounts(conn, "202705")
    audit = conn.execute(
        "SELECT * FROM audit_uniform_cup_calculation WHERE period=? AND item_key='long_sleeve'", (APRIL,)
    ).fetchone()
    assert (audit["new_staff"], audit["new_worker"], audit["total_new_hires"]) == (0, 0, 1)
    assert audit["issue_quantity"] == 2


def test_expat_and_vietnamese_hires_are_added_without_offsetting():
    conn = _engine({APRIL: (1, 2, 0), "202706": (-1, 1, 0), "202707": (1, -1, 0)})

    april = _amounts(conn, APRIL)
    assert april[CARD_CASE] == 3 * 3600
    assert april[CALENDAR] == 3 * 760
    assert april[PEN] == 2 * 3000
    assert april[NOTE_STAFF] == 2 * 9100
    assert april[PHILOSOPHY] == 2 * 18000
    assert april[CARD] == 2 * 58000
    # An expat leaving must not cancel a Vietnamese hire, nor the reverse.
    assert _amounts(conn, "202706")[CARD_CASE] == 3600
    july = _amounts(conn, "202707")
    assert july[CARD_CASE] == 3600
    assert PEN not in july


def test_existing_expat_is_not_treated_as_new():
    conn = _engine({}, start=(2, 17, 5), entitlements=("long_sleeve",))
    assert _amounts(conn, APRIL) == {}
    # November hands a calendar to everyone, expats included.
    assert _amounts(conn, "202711") == {CALENDAR: 24 * 760}


@pytest.mark.parametrize(
    ("delta", "expected"),
    [((1, 0, 0), {"帽子（白） Mũ trắng": 33500 * 2}), ((0, 0, 1), {"帽子（カラー） Mũ màu": 39000 * 2})],
)
def test_role_split_hat_department_gives_expat_the_office_staff_hat(delta, expected):
    conn = _engine({APRIL: delta}, cc="1412000019", entitlements=("white_hat", "color_hat"))
    hats = {name: value for name, value in _amounts(conn, APRIL).items() if "帽子" in name}
    assert hats == expected


@pytest.mark.parametrize("posting", [CALENDAR_POSTING, "毎月\n11月"])
def test_calendar_covers_monthly_new_hires_and_everyone_in_november(posting):
    """Row 1304: the FY2028 table writes the same rule as ``毎月 / 11月``."""
    conn = _engine({APRIL: (1, 0, 0), "202706": (0, 2, 0)}, calendar_posting=posting)
    paid = {p: _amounts(conn, p)[CALENDAR] for p in fiscal_periods(FY) if CALENDAR in _amounts(conn, p)}
    assert paid == {APRIL: 760, "202706": 2 * 760, "202711": 25 * 760}
