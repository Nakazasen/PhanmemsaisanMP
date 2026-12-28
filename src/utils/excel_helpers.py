"""Các tiện ích Excel dùng chung của MP2027 Manager.

Cung cấp các hàm hỗ trợ đọc và chuẩn hóa sổ làm việc tài chính.
"""
import logging
import pandas as pd
import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.formula import ArrayFormula
import math
from src.services.template_manifest import (
    layout_hub_sheet_name,
    layout_hub_sheet_name_for_output,
    layout_payload_bounds,
)
from src.utils.fiscal_periods import fiscal_month_order, fiscal_periods
from datetime import datetime
from typing import Optional, Any
from pathlib import Path

LOGGER = logging.getLogger(__name__)

# The FORM hub name is resolved only by the approved layout registry.
HUB_SHEET_CANDIDATES: tuple[str, ...] = ()

def get_month_mapping(fiscal_year: int = 2027) -> dict:
    """Returns a mapping of month Index (0-11) to Period String (YYYYMM)."""
    return {index: period for index, period in enumerate(fiscal_periods(fiscal_year))}

def get_fy_months(fiscal_year: int = 2027) -> list:
    """Returns a list of 12 YYYYMM strings for the given fiscal year."""
    return fiscal_periods(fiscal_year)

def get_fy_month_labels(fiscal_year: int = 2027) -> list:
    """Returns a list of 12 numeric month labels (4, 5, ..., 12, 1, 2, 3)."""
    return fiscal_month_order()

def normalize_period(value: Any) -> Optional[str]:
    """Universal period normalizer to YYYYMM format."""
    if pd.isna(value) or value in ('', None): return None
    if isinstance(value, datetime): return value.strftime('%Y%m')
    if hasattr(value, 'year') and hasattr(value, 'month'):
        return f"{int(value.year)}{int(value.month):02d}"
    s = str(value).strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%m/%Y', '%m-%Y', '%Y%m'):
        try: return datetime.strptime(s, fmt).strftime('%Y%m')
        except ValueError: continue
    return None

def find_hub_sheet_name(workbook: openpyxl.Workbook) -> str:
    """Return the canonical hub sheet for a template or its derived output.

    Template admission stays fail-closed in ``resolve_template_layout``. This
    compatibility helper also supports derived workbooks, whose payload and
    dynamic rows legitimately change dimensions and approved-cell values.
    """
    try:
        return layout_hub_sheet_name(workbook)
    except ValueError:
        return layout_hub_sheet_name_for_output(workbook)


FORM_TEMPLATE_INPUT_ROWS = (8, 9, 16, 17, 24, 25)
FORM_TEMPLATE_MONTH_COLUMNS = tuple(range(6, 18))  # F:Q
FORM_TEMPLATE_PAYLOAD_COLUMNS = (2, 19, 20)  # B, S, T
# FORM 2026-07-21 reserves rows 30:37 for QLLN-owned structural data.
# Generated shared-cost rows must start below that protected block.
FORM_SHARED_COST_START_ROW = 38
FORM_TEMPLATE_PAYLOAD_START_ROW = FORM_SHARED_COST_START_ROW

# Rows 31:36 are an output contract owned by QLLN.  Two FORM variants have
# circulated in production: one contains these values and one contains blank
# account cells plus lookup formulas.  Generated MP workbooks must be identical
# regardless of which filename or local copy was selected.
FORM_QLNN_PROTECTED_VALUES = (
    (31, 9114120018, "部内間接経費", "部内間接経費"),
    (32, 9114120029, "部外間接経費1", "部外間接経費1"),
    (33, 9114120030, "部外間接経費2", "部外間接経費2"),
    (34, 9114120021, "工場間接経費", "工場間接経費"),
    (35, "\u00a0", "\u00a0", "\u00a0"),
    (36, 9114120009, "社内金利（在庫）", "在庫金利"),
)
FORM_PROFIT_SHEET_NAME = "採算表(VND)"
FORM_PROFIT_USD_SHEET_NAME = "採算表(USD)"
FORM_PROFIT_LOOKUP_KEY_ALIASES = {
    "部外間接1経費": "部外間接経費1",
    "部外間接2経費": "部外間接経費2",
}
FORM_TEMPLATE_MIN_COLUMNS = 19  # A:S (description column is S)
FORM_TEMPLATE_TOTAL_HEADER = "合計"
_ROW3_PROFIT_VLOOKUP_OLD = 'VLOOKUP($D$5&"経費",'
_ROW3_PROFIT_VLOOKUP_NEW = (
    'VLOOKUP(IF($D$5="部外間接1","部外間接経費1",'
    'IF($D$5="部外間接2","部外間接経費2",$D$5&"経費")),'
)


def _formula_text(value: Any) -> str | None:
    if isinstance(value, ArrayFormula):
        return value.text if isinstance(value.text, str) else None
    if isinstance(value, str):
        return value
    return None


def _is_formula_cell(cell: Any) -> bool:
    value = cell.value
    if isinstance(value, ArrayFormula):
        return True
    return getattr(cell, "data_type", None) == "f" or (
        isinstance(value, str) and value.lstrip().startswith("=")
    )


def _as_month_header_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _cell_contains_ref_error(value: Any) -> bool:
    text = _formula_text(value)
    return bool(text and "#REF!" in text)


def normalize_form_output_contract(workbook: openpyxl.Workbook) -> dict[str, int | bool]:
    """Repair stable FORM-owned cells on a copied output workbook.

    This intentionally runs only for a real MP FORM with its supporting master
    sheets.  It never mutates the selected template itself; callers invoke it
    after copying the template to the temporary output path.
    """
    required_sheets = {FORM_PROFIT_SHEET_NAME, "勘定科目", "原価センタ"}
    if not required_sheets.issubset(workbook.sheetnames):
        return {
            "form_contract_detected": False,
            "qlnn_cells_repaired": 0,
            "profit_lookup_keys_repaired": 0,
            "row3_lookup_formulas_repaired": 0,
        }

    worksheet = workbook[find_hub_sheet_name(workbook)]
    qlnn_cells_repaired = 0
    for row, account, name, group in FORM_QLNN_PROTECTED_VALUES:
        row_has_live_lookup = _is_formula_cell(worksheet.cell(row=row, column=3)) and _is_formula_cell(
            worksheet.cell(row=row, column=4)
        )
        for column, expected in ((2, account), (3, name), (4, group)):
            cell = worksheet.cell(row=row, column=column)
            if column in (3, 4) and _is_formula_cell(cell):
                continue
            if row == 35 and column == 2 and cell.value is None and row_has_live_lookup:
                continue
            if cell.value != expected:
                cell.value = expected
                qlnn_cells_repaired += 1

    profit_lookup_keys_repaired = 0
    for profit_name in (FORM_PROFIT_SHEET_NAME, FORM_PROFIT_USD_SHEET_NAME):
        if profit_name not in workbook.sheetnames:
            continue
        profit_sheet = workbook[profit_name]
        for row in range(1, int(profit_sheet.max_row or 0) + 1):
            cell = profit_sheet.cell(row=row, column=2)
            replacement = FORM_PROFIT_LOOKUP_KEY_ALIASES.get(cell.value)
            if replacement is not None:
                cell.value = replacement
                profit_lookup_keys_repaired += 1

    # Row-3 CHECK formulas compute `$D$5&"経費"` which yields `部外間接1経費` /
    # `部外間接2経費` for indirect CCs.  Map those two keys to the canonical
    # `勘定科目` / SUMIF labels (`部外間接経費1` / `部外間接経費2`) so both
    # manufacturing SUMIF and indirect row-3 CHECK succeed without #N/A.
    row3_lookup_formulas_repaired = 0
    for column in FORM_TEMPLATE_MONTH_COLUMNS:
        cell = worksheet.cell(row=3, column=column)
        value = cell.value
        if (
            isinstance(value, ArrayFormula)
            and isinstance(value.text, str)
            and _ROW3_PROFIT_VLOOKUP_OLD in value.text
        ):
            cell.value = ArrayFormula(
                ref=value.ref,
                text=value.text.replace(_ROW3_PROFIT_VLOOKUP_OLD, _ROW3_PROFIT_VLOOKUP_NEW),
            )
            row3_lookup_formulas_repaired += 1
        elif isinstance(value, str) and _ROW3_PROFIT_VLOOKUP_OLD in value:
            cell.value = value.replace(_ROW3_PROFIT_VLOOKUP_OLD, _ROW3_PROFIT_VLOOKUP_NEW)
            row3_lookup_formulas_repaired += 1

    calculation = getattr(workbook, "calculation", None)
    if calculation is not None:
        calculation.calcMode = "auto"
        calculation.fullCalcOnLoad = True
        calculation.forceFullCalc = True

    return {
        "form_contract_detected": True,
        "qlnn_cells_repaired": qlnn_cells_repaired,
        "profit_lookup_keys_repaired": profit_lookup_keys_repaired,
        "row3_lookup_formulas_repaired": row3_lookup_formulas_repaired,
    }


def is_form_template_payload_value(cell: Any) -> bool:
    """Return whether a cell contains a concrete value rather than a formula."""
    value = cell.value
    if value is None or (isinstance(value, str) and not value.strip()):
        return False
    return getattr(cell, "data_type", None) != "f" and not (
        isinstance(value, str) and value.lstrip().startswith("=")
    )


def find_form_template_structure_issues(
    workbook: openpyxl.Workbook,
    *,
    limit: int = 12,
) -> tuple[str, ...]:
    """Validate mandatory FORM column structure and fail closed on #REF! errors.

    Checks the 12 fiscal-month headers ``F4:Q4`` (4..12, 1..3), total header
    ``R4 == '合計'``, ``#REF!`` errors within the calculation area ``A:R`` of
    the hub sheet (ignoring unreferenced decorative note header cells such as
    ``S5`` and far-right auxiliary columns such as ``BF:BK``), and ``#REF!``
    errors on ``採算表(VND)`` and ``採算表(USD)``.  Does not require
    ``S7 == '備考'`` because valid QLLN forms can leave it blank.
    """
    max_issues = max(int(limit), 1)
    worksheet = workbook[find_hub_sheet_name(workbook)]
    issues: list[str] = []

    if int(worksheet.max_column or 0) < FORM_TEMPLATE_MIN_COLUMNS:
        issues.append(
            f"{worksheet.title} thiếu cột bắt buộc "
            f"(tối thiểu {FORM_TEMPLATE_MIN_COLUMNS} cột A:S, hiện có {worksheet.max_column})"
        )
        if len(issues) >= max_issues:
            return tuple(issues)

    header_rows = list(
        worksheet.iter_rows(min_row=4, max_row=4, min_col=6, max_col=18, values_only=True)
    )
    header_values = list(header_rows[0]) if header_rows else []
    while len(header_values) < 13:
        header_values.append(None)

    expected_months = tuple(fiscal_month_order())
    actual_months = tuple(_as_month_header_int(value) for value in header_values[:12])
    if actual_months != expected_months:
        issues.append(
            f"{worksheet.title}!F4:Q4 thiếu hoặc sai thứ tự 12 cột tháng 4..3 "
            f"(hiện có: {header_values[:12]})"
        )
        if len(issues) >= max_issues:
            return tuple(issues)

    total_header = str(header_values[12] or "").strip()
    if total_header != FORM_TEMPLATE_TOTAL_HEADER:
        issues.append(
            f"{worksheet.title}!R4 phải là '{FORM_TEMPLATE_TOTAL_HEADER}' "
            f"(hiện có: {header_values[12]!r})"
        )
        if len(issues) >= max_issues:
            return tuple(issues)

    hub_ref_count = 0
    hub_ref_samples: list[str] = []
    max_hub_row = int(worksheet.max_row or 0)
    if max_hub_row >= 1:
        for row_index, row in enumerate(
            worksheet.iter_rows(
                min_row=1,
                max_row=max_hub_row,
                min_col=1,
                max_col=min(int(worksheet.max_column or 18), 18),
                values_only=True,
            ),
            start=1,
        ):
            for col_index, value in enumerate(row, start=1):
                if _cell_contains_ref_error(value):
                    hub_ref_count += 1
                    if len(hub_ref_samples) < 6:
                        hub_ref_samples.append(
                            f"{get_column_letter(col_index)}{row_index}"
                        )
    if hub_ref_count:
        issues.append(
            f"{worksheet.title}!A:R chứa {hub_ref_count} ô lỗi #REF! "
            f"(VD: {', '.join(hub_ref_samples)})"
        )
        if len(issues) >= max_issues:
            return tuple(issues)

    for profit_name in (FORM_PROFIT_SHEET_NAME, FORM_PROFIT_USD_SHEET_NAME):
        if profit_name not in workbook.sheetnames:
            continue
        profit_sheet = workbook[profit_name]
        profit_ref_count = 0
        profit_ref_samples: list[str] = []
        for row_index, row in enumerate(profit_sheet.iter_rows(values_only=True), start=1):
            for col_index, value in enumerate(row, start=1):
                if _cell_contains_ref_error(value):
                    profit_ref_count += 1
                    if len(profit_ref_samples) < 6:
                        profit_ref_samples.append(
                            f"{get_column_letter(col_index)}{row_index}"
                        )
        if profit_ref_count:
            issues.append(
                f"{profit_name} chứa {profit_ref_count} ô lỗi #REF! "
                f"(VD: {', '.join(profit_ref_samples)})"
            )
            if len(issues) >= max_issues:
                return tuple(issues)

    return tuple(issues[:max_issues])


def find_form_template_hygiene_issues(
    workbook: openpyxl.Workbook,
    *,
    limit: int = 12,
    allow_prefilled_cost_center: bool = True,
) -> tuple[str, ...]:
    """List concrete department data that must not ship in a reusable FORM.

    Structural labels in rows 1–29, formulas, styles and master sheets are not
    considered contamination.  A pre-filled cost center code in ``B5`` is
    allowed by default because ``HubBuilder`` always overwrites ``B5`` with the
    target cost center on the copied output workbook without mutating the
    template.  The bounded result is suitable for user-facing preflight
    messages without dumping workbook contents.
    """
    worksheet = workbook[find_hub_sheet_name(workbook)]
    layout_payload_start, layout_payload_columns = layout_payload_bounds(workbook)
    issue_cells: list[str] = []

    def record(cell: Any) -> bool:
        if is_form_template_payload_value(cell):
            issue_cells.append(cell.coordinate)
        return len(issue_cells) >= max(int(limit), 1)

    if not allow_prefilled_cost_center and record(worksheet["B5"]):
        return tuple(issue_cells)

    for row_index in FORM_TEMPLATE_INPUT_ROWS:
        for column_index in FORM_TEMPLATE_MONTH_COLUMNS:
            if record(worksheet.cell(row=row_index, column=column_index)):
                return tuple(issue_cells)

    # In read-only mode, repeated worksheet.cell() calls can seek through the
    # worksheet XML for every coordinate. Read the bounded B:S range once and
    # inspect only the non-contiguous payload columns B, S and T in memory.
    payload_start = layout_payload_start
    payload_end = max(payload_start - 1, worksheet.max_row)
    payload_column_offsets = {
        column_index: column_index - 2
        for column_index in layout_payload_columns
    }
    for row in worksheet.iter_rows(
        min_row=payload_start,
        max_row=payload_end,
        min_col=2,
        max_col=max(layout_payload_columns),
        values_only=False,
    ):
        for column_index, offset in payload_column_offsets.items():
            if record(row[offset]):
                return tuple(issue_cells)
    return tuple(issue_cells)


def validate_exchange_rate(value: Any) -> float:
    """Return a safe USD/VND rate or raise instead of silently substituting one."""
    if isinstance(value, str):
        value = value.strip().replace(",", "")
    try:
        rate = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Tỷ giá USD/VND phải là một số hợp lệ.") from exc
    if not math.isfinite(rate) or rate <= 0 or rate > 1_000_000:
        raise ValueError("Tỷ giá USD/VND phải lớn hơn 0 và không vượt quá 1,000,000.")
    return rate


def read_exchange_rate_from_form(form_path: str) -> float:
    """Read the USD/VND rate from the selected FORM hub-sheet B2 cell."""
    path = Path(form_path)
    if not path.exists(): raise FileNotFoundError(f'Không tìm thấy FORM.xlsx tại {path}')
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet_name = find_hub_sheet_name(wb)
        return validate_exchange_rate(wb[sheet_name]['B2'].value)
    finally: wb.close()


def write_exchange_rate_to_workbook(
    workbook: openpyxl.Workbook,
    exchange_rate: Any,
    *,
    sheet_name: str | None = None,
) -> float:
    """Set the effective rate in an already-open copied output workbook."""
    rate = validate_exchange_rate(exchange_rate)
    target_sheet = (
        sheet_name
        if sheet_name and sheet_name in workbook.sheetnames
        else find_hub_sheet_name(workbook)
    )
    workbook[target_sheet]['B2'].value = rate
    return rate


def write_exchange_rate_to_form(form_path: str, exchange_rate: Any) -> float:
    """Set the effective rate in a copied output FORM without mutating its template."""
    rate = validate_exchange_rate(exchange_rate)
    path = Path(form_path)
    if not path.exists():
        raise FileNotFoundError(f'Không tìm thấy FORM.xlsx tại {path}')
    wb = openpyxl.load_workbook(path)
    try:
        write_exchange_rate_to_workbook(wb, rate)
        wb.save(path)
    finally:
        wb.close()
    return rate

import re

CC_CODE_PATTERNS = (
    r"\b\d{4}[A-Za-z]\d{5,}\b",
    r"\b\d{4,10}\b",
)


def normalize_cc_code(val: Any) -> Optional[str]:
    """Normalize cost center code from raw Excel/csv values."""
    if pd.isna(val) or val is None:
        return None

    if isinstance(val, (int, float)):
        try:
            number = int(float(val))
            if number >= 1000:
                return str(number)
        except Exception:
            LOGGER.debug("Ignored error in normalize_cc_code", exc_info=True)

    s = str(val).strip()
    if not s:
        return None

    compact = s.replace(" ", "")
    for pattern in CC_CODE_PATTERNS:
        direct_match = re.fullmatch(pattern, compact)
        if direct_match:
            return direct_match.group(0).upper()

    for pattern in CC_CODE_PATTERNS:
        match = re.search(pattern, s)
        if match:
            return match.group(0).upper()
    return None


def extract_cc_code(val: Any) -> Optional[str]:
    """Backward-compatible alias for normalized cost center extraction."""
    return normalize_cc_code(val)

def safe_float(val: Any) -> float:
    """Convert a value to float, returning 0.0 for invalid values."""
    if pd.isna(val) or val is None: return 0.0
    try: return float(val)
    except (ValueError, TypeError): return 0.0

def normalize_text(value: str) -> str:
    """Normalize text for consistent mapping."""
    text = str(value or '').replace('\n', ' ').replace('\u3000', ' ')
    return ' '.join(text.split()).strip().lower()

def item_key(value: str) -> str:
    """Generate a lookup key from item description."""
    return normalize_text(str(value or '').split('\n')[0].strip())
