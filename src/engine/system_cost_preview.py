"""Xem trước chỉ đọc thứ tự tệp chi phí hệ thống cho MP2027."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import unicodedata
import xlrd
from src.engine.cost_center_context import require_cost_center
from src.utils.excel_helpers import normalize_cc_code
from src.utils.fiscal_periods import fiscal_periods, map_system_source_periods

SUMMARY_SHEET = '部門別サマリー(VND)'

@dataclass(frozen=True)
class SystemCostPreviewItem:
    item_id: str
    display_name: str
    source_files: tuple[str, ...]
    source_evidence: tuple[str, ...]
    month_values: tuple[Any, ...]
    planned_row: int
    formula_policy: str
    confidence: str
    note: str

@dataclass(frozen=True)
class SystemCostFileOrderPreview:
    cost_center: str
    planned_start_row: int
    planned_end_row: int
    blank_row_after: int
    items: tuple[SystemCostPreviewItem, ...]

def _norm_cc(value: Any) -> str:
    return normalize_cc_code(value) or ""

def _norm_header(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return text.replace("\n", "").replace("\r", "").replace(" ", "").lower()

def _summary_columns(sh) -> tuple[int, int]:
    """Locate (cc_col, total_vnd_col) from the summary header; fall back to legacy (1, 11)."""
    cc_col = 1
    total_col: int | None = None
    fallback_total_col: int | None = None
    for r in range(min(sh.nrows, 10)):
        headers = [_norm_header(sh.cell_value(r, c)) for c in range(sh.ncols)]
        for c, text in enumerate(headers):
            if "原価センター" in text or "costcenter" in text:
                cc_col = c
            if "課金振替額" in text and "vnd" in text:
                total_col = c
            elif "課金振替額" in text and total_col is None:
                total_col = c
            elif ("合計" in text or "total" in text) and "vnd" in text and fallback_total_col is None:
                fallback_total_col = c
        if total_col is not None:
            return cc_col, total_col
    return cc_col, (fallback_total_col if fallback_total_col is not None else 11)

def _summary_total_for_cc(path: str | Path, cost_center: str) -> tuple[float | None, str]:
    book = xlrd.open_workbook(str(path))
    sh = book.sheet_by_name(SUMMARY_SHEET)
    cc_col, total_col = _summary_columns(sh)
    target_cc = _norm_cc(cost_center)
    required_len = max(cc_col, total_col) + 1
    for r in range(sh.nrows):
        vals = [sh.cell_value(r, c) for c in range(sh.ncols)]
        if len(vals) >= required_len and _norm_cc(vals[cc_col]) == target_cc:
            total = vals[total_col]
            try:
                return float(total), f"{Path(path).name}|{SUMMARY_SHEET}|row={r+1}|cc={_norm_cc(vals[cc_col])}|total_vnd={total}"
            except Exception:
                return None, f"{Path(path).name}|{SUMMARY_SHEET}|row={r+1}|cc={_norm_cc(vals[cc_col])}|total_vnd={total}"
    return None, f"{Path(path).name}|{SUMMARY_SHEET}|cc_not_found"

def preview_system_cost_file_order(
    system_source_paths,
    *,
    fiscal_year: int,
    cost_center: str | int | None = None,
    start_row: int = 211,
):
    cc_key = require_cost_center(cost_center, context="System Cost preview")
    source_list = tuple(system_source_paths)
    assignments = map_system_source_periods(
        source_list,
        fiscal_year,
        require_complete=False,
        allow_single_full_fy=len(source_list) == 1,
    )
    period_indexes = {
        period: index for index, period in enumerate(fiscal_periods(fiscal_year))
    }
    values = [None] * 12
    evidence = []
    for assignment in assignments:
        path = Path(assignment.path)
        total, ev = _summary_total_for_cc(path, cc_key)
        evidence.append(ev)
        for period in assignment.periods:
            values[period_indexes[period]] = total
    confidence = 'HIGH' if all(value is not None for value in values) else 'UNKNOWN'
    item = SystemCostPreviewItem(
        item_id='system_cost_combined',
        display_name='System Cost / システム課金',
        source_files=tuple(assignment.path for assignment in assignments),
        source_evidence=tuple(evidence),
        month_values=tuple(values),
        planned_row=start_row,
        formula_policy='COPY_SUMMARY_VND_TOTAL_BY_PERIOD' if confidence == 'HIGH' else 'UNKNOWN',
        confidence=confidence,
        note='Ánh xạ kỳ từ tên từng file System Cost; không phụ thuộc thứ tự file.',
    )
    return SystemCostFileOrderPreview(cc_key, start_row, start_row, start_row + 1, (item,))
