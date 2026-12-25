"""Keep user-selected output cost-row order independent from row position.

The workbook stores ownership per cost row in a very-hidden sheet.  Therefore a
manual row may be displayed between common rows without becoming generator
owned on a later run.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import copy
from dataclasses import dataclass
from pathlib import Path

import openpyxl
from openpyxl.formula.translate import Translator

from src.engine.complete_v1_source_order_writer import (
    SOURCE_NOTE_RE,
    SOURCE_ORDER_METADATA_SHEET,
    is_template_formula_cell,
    restore_manual_section_template_formulas,
)
from src.utils import excel_helpers as helpers


OUTPUT_COST_ROW_ORDER_METADATA_SHEET = "_mp2027_output_cost_row_order"
OUTPUT_COST_ROW_ORDER_SCHEMA_VERSION = 1
LEGACY_MANUAL_METADATA_SHEETS = (
    "_mp2027_manual_cost_meta",
    "_mp2027_manual_special_cost_meta",
)
MANUAL_METADATA_SHEET = LEGACY_MANUAL_METADATA_SHEETS[0]
INVALID_LEGACY_MANUAL_METADATA_SHEET = LEGACY_MANUAL_METADATA_SHEETS[1]
DEFAULT_MANUAL_SEPARATOR_TEXT = "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
FIRST_COST_ROW = helpers.FORM_SHARED_COST_START_ROW
FIRST_COST_COLUMN = 1
LAST_COST_COLUMN = 20
ACCOUNT_COLUMN = 2
MONEY_FIRST_COLUMN = 6
MONEY_LAST_COLUMN = 18
DESCRIPTION_COLUMN = 19
NOTE_COLUMN = 20
MAX_HEAL_BLANK_ROWS = 50
ROW_ORDER_HEADERS = (
    "cc_code", "sheet_name", "row_id", "row_kind", "signature",
    "sort_order", "current_row", "schema_version",
)
MANUAL_META_HEADERS = (
    "sheet_name",
    "fiscal_year",
    "cc_code",
    "common_end_row",
    "manual_start_row",
    "manual_end_row",
    "schema_version",
)


class OutputCostRowOrderError(ValueError):
    """Raised when an output layout cannot be safely identified."""


@dataclass(frozen=True)
class CostRow:
    row_id: str
    row_kind: str
    description: str
    account_code: object
    current_row: int


@dataclass(frozen=True)
class _CellSnapshot:
    value: object
    font: object
    fill: object
    border: object
    alignment: object
    protection: object
    number_format: str
    comment: object
    hyperlink: object


@dataclass(frozen=True)
class _RowStyleTemplate:
    cells: tuple[tuple[object, object, object, object, object, str], ...]
    height: float | None


@dataclass(frozen=True)
class _RowSnapshot:
    row_id: str
    row_kind: str
    signature: str
    source_row: int
    cells: tuple[_CellSnapshot, ...]
    height: float | None
    hidden: bool
    source_file: str = ""
    source_order_note: str = ""


def reorder_row_ids_by_delta(
    row_ids: list[str],
    selected_ids: Iterable[str],
    delta: int,
) -> list[str]:
    """Shift one or more selected row IDs up (delta < 0) or down (delta > 0).

    Preserves relative order for single, contiguous, and non-contiguous
    selections, and stops cleanly at list boundaries.
    """
    items = list(row_ids)
    selected_set = {str(item) for item in selected_ids if item in items}
    if not items or not selected_set or delta == 0:
        return items
    step = -1 if delta < 0 else 1
    steps = abs(int(delta))
    for _ in range(steps):
        positions = {idx for idx, item in enumerate(items) if item in selected_set}
        changed = False
        if step < 0:
            for idx in sorted(positions):
                if idx > 0 and (idx - 1) not in positions:
                    items[idx - 1], items[idx] = items[idx], items[idx - 1]
                    positions.remove(idx)
                    positions.add(idx - 1)
                    changed = True
        else:
            for idx in sorted(positions, reverse=True):
                if idx < len(items) - 1 and (idx + 1) not in positions:
                    items[idx + 1], items[idx] = items[idx], items[idx + 1]
                    positions.remove(idx)
                    positions.add(idx + 1)
                    changed = True
        if not changed:
            break
    return items


def reorder_row_ids_by_drop(
    row_ids: list[str],
    dragged_ids: Iterable[str],
    target_id: str,
) -> list[str]:
    """Move one or more dragged row IDs as a preserved-order block to target_id."""
    items = list(row_ids)
    dragged_set = {str(item) for item in dragged_ids}
    if not items or not dragged_set or target_id not in items or target_id in dragged_set:
        return items
    moving = [item for item in items if item in dragged_set]
    if not moving:
        return items
    first_idx = items.index(moving[0])
    last_idx = items.index(moving[-1])
    target_orig_idx = items.index(target_id)
    remaining = [item for item in items if item not in dragged_set]
    target_rem_idx = remaining.index(target_id)
    insert_at = target_rem_idx + 1 if target_orig_idx > last_idx else target_rem_idx
    if first_idx < target_orig_idx < last_idx:
        insert_at = target_rem_idx
    remaining[insert_at:insert_at] = moving
    return remaining


def _normalise(value: object) -> str:
    return " ".join(str(value or "").strip().split())


def _cc(value: object) -> str:
    return str(value or "").strip()


def _hub_sheet(workbook):
    try:
        return workbook[helpers.find_hub_sheet_name(workbook)]
    except ValueError:
        return workbook.active


def _row_has_content(worksheet, row: int) -> bool:
    for column in range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1):
        cell = worksheet.cell(row, column)
        if cell.comment is not None:
            return True
        if cell.value not in (None, "") and not is_template_formula_cell(column, cell.value):
            return True
    return False


def _is_separator(worksheet, row: int) -> bool:
    return _normalise(worksheet.cell(row, DESCRIPTION_COLUMN).value).upper().startswith("CHI PHÍ RIÊNG")


def _last_cost_row(worksheet) -> int:
    for row in range(int(worksheet.max_row or 0), FIRST_COST_ROW - 1, -1):
        if _row_has_content(worksheet, row):
            return row
    return FIRST_COST_ROW - 1


def _business_rows(worksheet) -> list[int]:
    return [
        row
        for row in range(FIRST_COST_ROW, _last_cost_row(worksheet) + 1)
        if _row_has_content(worksheet, row) and not _is_separator(worksheet, row)
    ]


def _signature(worksheet, row: int, seen: dict[str, int]) -> str:
    base = "|".join((_normalise(worksheet.cell(row, ACCOUNT_COLUMN).value), _normalise(worksheet.cell(row, DESCRIPTION_COLUMN).value)))
    if base == "|":
        raise OutputCostRowOrderError(f"Dòng {row} không có mã hoặc mô tả chi phí để nhận dạng an toàn.")
    seen[base] = seen.get(base, 0) + 1
    return f"{base}|{seen[base]}"


def _legacy_manual_bounds(workbook, cc_code: str) -> tuple[str, int, int] | None:
    for metadata_sheet in LEGACY_MANUAL_METADATA_SHEETS:
        if metadata_sheet not in workbook.sheetnames:
            continue
        metadata = workbook[metadata_sheet]
        for row in range(2, int(metadata.max_row or 1) + 1):
            if _cc(metadata.cell(row, 3).value) != cc_code:
                continue
            sheet_name = str(metadata.cell(row, 1).value or "").strip()
            common_end = int(metadata.cell(row, 4).value or 0)
            manual_start = int(metadata.cell(row, 5).value or 0)
            manual_end = int(metadata.cell(row, 6).value or 0)
            schema_version = int(metadata.cell(row, 7).value or 0)
            if schema_version != 1 or not sheet_name or manual_start <= common_end or manual_end < manual_start - 1:
                raise OutputCostRowOrderError(f"Dấu mốc chi phí riêng của CC {cc_code} không hợp lệ.")
            return sheet_name, manual_start, manual_end
    return None


def _metadata_sheet(workbook, *, create: bool = False):
    if OUTPUT_COST_ROW_ORDER_METADATA_SHEET in workbook.sheetnames:
        return workbook[OUTPUT_COST_ROW_ORDER_METADATA_SHEET]
    if not create:
        return None
    sheet = workbook.create_sheet(OUTPUT_COST_ROW_ORDER_METADATA_SHEET)
    sheet.sheet_state = "veryHidden"
    sheet.append(ROW_ORDER_HEADERS)
    return sheet


def _migrate_legacy_manual_metadata(workbook) -> None:
    """Replace the pre-fix 32-character metadata title before saving."""
    if INVALID_LEGACY_MANUAL_METADATA_SHEET not in workbook.sheetnames:
        return
    legacy = workbook[INVALID_LEGACY_MANUAL_METADATA_SHEET]
    if MANUAL_METADATA_SHEET not in workbook.sheetnames:
        migrated = workbook.create_sheet(MANUAL_METADATA_SHEET)
        migrated.sheet_state = "veryHidden"
        for row in legacy.iter_rows(values_only=True):
            migrated.append(row)
    workbook.remove(legacy)


def _read_records(workbook, cc_code: str) -> list[dict[str, object]] | None:
    metadata = _metadata_sheet(workbook)
    if metadata is None:
        return None
    records: list[dict[str, object]] = []
    for row in range(2, int(metadata.max_row or 1) + 1):
        if _cc(metadata.cell(row, 1).value) != cc_code:
            continue
        record = {
            "cc_code": cc_code,
            "sheet_name": str(metadata.cell(row, 2).value or "").strip(),
            "row_id": str(metadata.cell(row, 3).value or "").strip(),
            "row_kind": str(metadata.cell(row, 4).value or "").strip(),
            "signature": str(metadata.cell(row, 5).value or "").strip(),
            "sort_order": int(metadata.cell(row, 6).value or 0),
            "current_row": int(metadata.cell(row, 7).value or 0),
            "schema_version": int(metadata.cell(row, 8).value or 0),
        }
        if (
            record["schema_version"] != OUTPUT_COST_ROW_ORDER_SCHEMA_VERSION
            or not record["sheet_name"]
            or not record["row_id"]
            or record["row_kind"] not in {"common", "manual"}
            or record["sort_order"] < 1
            or record["current_row"] < FIRST_COST_ROW
        ):
            raise OutputCostRowOrderError(f"Metadata thứ tự dòng của CC {cc_code} không hợp lệ.")
        records.append(record)
    if not records:
        return None
    if len({str(record["row_id"]) for record in records}) != len(records):
        raise OutputCostRowOrderError(f"Metadata thứ tự dòng của CC {cc_code} có mã dòng trùng.")
    if len({int(record["sort_order"]) for record in records}) != len(records):
        raise OutputCostRowOrderError(f"Metadata thứ tự dòng của CC {cc_code} có thứ tự trùng.")
    return sorted(records, key=lambda record: int(record["sort_order"]))


def _records_from_legacy(workbook, worksheet, cc_code: str) -> list[dict[str, object]]:
    bounds = _legacy_manual_bounds(workbook, cc_code)
    if bounds is None:
        raise OutputCostRowOrderError(
            f"Workbook CC {cc_code} chưa có dấu mốc chi phí riêng. Hãy xác nhận dòng bắt đầu chi phí riêng trước khi sắp xếp."
        )
    sheet_name, manual_start, manual_end = bounds
    if sheet_name != worksheet.title:
        raise OutputCostRowOrderError(f"Dấu mốc chi phí riêng của CC {cc_code} trỏ tới sheet không đúng.")
    seen: dict[str, int] = {}
    records: list[dict[str, object]] = []
    manual_index = 0
    for sort_order, row in enumerate(_business_rows(worksheet), start=1):
        if row >= manual_start:
            manual_index += 1
            row_kind = "manual"
            signature = f"manual|{manual_index}"
            row_id = f"manual:{manual_index}"
        else:
            row_kind = "common"
            signature = _signature(worksheet, row, seen)
            row_id = f"common:{signature}"
        records.append({
            "cc_code": cc_code, "sheet_name": worksheet.title, "row_id": row_id,
            "row_kind": row_kind, "signature": signature, "sort_order": sort_order,
            "current_row": row, "schema_version": OUTPUT_COST_ROW_ORDER_SCHEMA_VERSION,
        })
    return records


def _records_for_generated_common(worksheet, cc_code: str) -> list[dict[str, object]]:
    seen: dict[str, int] = {}
    return [
        {
            "cc_code": cc_code, "sheet_name": worksheet.title,
            "row_id": f"common:{signature}", "row_kind": "common", "signature": signature,
            "sort_order": index, "current_row": row,
            "schema_version": OUTPUT_COST_ROW_ORDER_SCHEMA_VERSION,
        }
        for index, (row, signature) in enumerate(
            ((row, _signature(worksheet, row, seen)) for row in _business_rows(worksheet)), start=1
        )
    ]


def _fill_rgb(cell) -> str:
    fill = getattr(cell, "fill", None)
    if fill is None or not fill.fill_type:
        return ""
    color = getattr(fill, "fgColor", None)
    if color is not None and getattr(color, "type", None) == "rgb":
        return str(color.rgb or "").upper()
    return ""


def _cell_has_any_border(cell) -> bool:
    border = getattr(cell, "border", None)
    if border is None:
        return False
    return any(
        getattr(getattr(border, side, None), "style", None) is not None
        for side in ("left", "right", "top", "bottom")
    )


def _capture_row_style_template(worksheet, row: int) -> _RowStyleTemplate:
    cells = tuple(
        (
            copy(worksheet.cell(row, column).font),
            copy(worksheet.cell(row, column).fill),
            copy(worksheet.cell(row, column).border),
            copy(worksheet.cell(row, column).alignment),
            copy(worksheet.cell(row, column).protection),
            worksheet.cell(row, column).number_format,
        )
        for column in range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1)
    )
    return _RowStyleTemplate(cells=cells, height=worksheet.row_dimensions[row].height)


def _find_blank_row_template(worksheet, last_row: int) -> tuple[_RowStyleTemplate | None, int | None]:
    """Locate an intact blank FORM row whose #CCFFFF/border styles can be reused."""
    max_row = int(worksheet.max_row or 0)
    search_end = min(max_row, max(last_row, FIRST_COST_ROW) + 200)
    for row in range(max(last_row + 1, FIRST_COST_ROW), search_end + 1):
        if _row_has_content(worksheet, row):
            continue
        if _fill_rgb(worksheet.cell(row, MONEY_FIRST_COLUMN)).endswith("CCFFFF"):
            return _capture_row_style_template(worksheet, row), row

    for row in range(FIRST_COST_ROW, min(max_row, FIRST_COST_ROW + 300) + 1):
        if _row_has_content(worksheet, row):
            continue
        if _fill_rgb(worksheet.cell(row, MONEY_FIRST_COLUMN)).endswith("CCFFFF"):
            return _capture_row_style_template(worksheet, row), row

    for row in range(max(last_row + 1, FIRST_COST_ROW), search_end + 1):
        if _row_has_content(worksheet, row):
            continue
        probe = worksheet.cell(row, MONEY_FIRST_COLUMN)
        if _fill_rgb(probe) or _cell_has_any_border(probe):
            return _capture_row_style_template(worksheet, row), row

    return None, None


def _is_stripped_blank_row(worksheet, row: int) -> bool:
    if _row_has_content(worksheet, row):
        return False
    probe = worksheet.cell(row, MONEY_FIRST_COLUMN)
    fill = getattr(probe, "fill", None)
    return (fill is None or not fill.fill_type) and not _cell_has_any_border(probe)


def _read_source_order_notes(workbook, sheet_name: str) -> dict[int, str]:
    if SOURCE_ORDER_METADATA_SHEET not in workbook.sheetnames:
        return {}
    sheet = workbook[SOURCE_ORDER_METADATA_SHEET]
    notes: dict[int, str] = {}
    for meta_row in range(2, int(sheet.max_row or 1) + 1):
        if sheet.cell(meta_row, 1).value != sheet_name:
            continue
        row_number = int(sheet.cell(meta_row, 2).value or 0)
        note = str(sheet.cell(meta_row, 3).value or "").strip()
        if row_number >= FIRST_COST_ROW and note:
            notes[row_number] = note
    return notes


def _sync_source_order_notes(workbook, sheet_name: str, notes_by_row: dict[int, str]) -> None:
    if SOURCE_ORDER_METADATA_SHEET not in workbook.sheetnames:
        return
    sheet = workbook[SOURCE_ORDER_METADATA_SHEET]
    retained: list[tuple[object, object, object]] = []
    for meta_row in range(2, int(sheet.max_row or 1) + 1):
        meta_sheet = sheet.cell(meta_row, 1).value
        row_number = int(sheet.cell(meta_row, 2).value or 0)
        if meta_sheet != sheet_name or row_number < FIRST_COST_ROW:
            retained.append(
                (meta_sheet, sheet.cell(meta_row, 2).value, sheet.cell(meta_row, 3).value)
            )
    sheet.delete_rows(1, int(sheet.max_row or 1))
    sheet.append(("sheet", "row", "note"))
    for entry in retained:
        sheet.append(entry)
    for row_number in sorted(notes_by_row):
        note = notes_by_row[row_number]
        if note:
            sheet.append((sheet_name, int(row_number), note))
    sheet.sheet_state = "veryHidden"


def _source_file_from_note(note: str, worksheet=None, row: int | None = None) -> str:
    candidates = [note]
    if worksheet is not None and row is not None:
        cell = worksheet.cell(row, NOTE_COLUMN)
        if cell.value is not None:
            candidates.append(str(cell.value))
        if cell.comment is not None and cell.comment.text:
            candidates.append(str(cell.comment.text))
    for text in candidates:
        match = SOURCE_NOTE_RE.search(text or "")
        if match:
            return match.group(1).strip()
    return ""


def _snapshot_separator_row(worksheet) -> _RowSnapshot | None:
    for row in range(FIRST_COST_ROW, _last_cost_row(worksheet) + 1):
        if not _is_separator(worksheet, row):
            continue
        cells = tuple(
            _CellSnapshot(
                worksheet.cell(row, column).value,
                copy(worksheet.cell(row, column).font),
                copy(worksheet.cell(row, column).fill),
                copy(worksheet.cell(row, column).border),
                copy(worksheet.cell(row, column).alignment),
                copy(worksheet.cell(row, column).protection),
                worksheet.cell(row, column).number_format,
                copy(worksheet.cell(row, column).comment),
                copy(worksheet.cell(row, column).hyperlink),
            )
            for column in range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1)
        )
        dimension = worksheet.row_dimensions[row]
        return _RowSnapshot(
            "separator", "separator", "separator", row,
            cells, dimension.height, bool(dimension.hidden),
        )
    return None


def _snapshot_row(
    worksheet,
    record: dict[str, object],
    source_order_notes: dict[int, str] | None = None,
) -> _RowSnapshot:
    row = int(record["current_row"])
    if not _row_has_content(worksheet, row):
        raise OutputCostRowOrderError(f"Dòng {row} trong metadata CC {record['cc_code']} không còn dữ liệu.")
    cells = tuple(
        _CellSnapshot(
            worksheet.cell(row, column).value,
            copy(worksheet.cell(row, column).font),
            copy(worksheet.cell(row, column).fill),
            copy(worksheet.cell(row, column).border),
            copy(worksheet.cell(row, column).alignment),
            copy(worksheet.cell(row, column).protection),
            worksheet.cell(row, column).number_format,
            copy(worksheet.cell(row, column).comment),
            copy(worksheet.cell(row, column).hyperlink),
        )
        for column in range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1)
    )
    dimension = worksheet.row_dimensions[row]
    note = (source_order_notes or {}).get(row, "")
    source_file = (
        _source_file_from_note(note, worksheet, row)
        if str(record["row_kind"]) == "common"
        else ""
    )
    return _RowSnapshot(
        str(record["row_id"]), str(record["row_kind"]), str(record["signature"]), row,
        cells, dimension.height, bool(dimension.hidden),
        source_file=source_file,
        source_order_note=note,
    )


def _translate_formula(value: object, source_row: int, target_row: int, column: int) -> object:
    if not isinstance(value, str) or not value.startswith("=") or source_row == target_row:
        return value
    origin = f"{openpyxl.utils.get_column_letter(column)}{source_row}"
    target = f"{openpyxl.utils.get_column_letter(column)}{target_row}"
    try:
        return Translator(value, origin=origin).translate_formula(target)
    except Exception:
        return value


def _clear_row(worksheet, row: int, template: _RowStyleTemplate | None = None) -> None:
    """Clear cell payloads while preserving or restoring FORM blank-row styling."""
    for offset, column in enumerate(range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1)):
        cell = worksheet.cell(row, column)
        cell.value = None
        cell.comment = None
        cell.hyperlink = None
        if template is not None:
            font, fill, border, alignment, protection, number_format = template.cells[offset]
            cell.font = copy(font)
            cell.fill = copy(fill)
            cell.border = copy(border)
            cell.alignment = copy(alignment)
            cell.protection = copy(protection)
            cell.number_format = number_format
    if template is not None:
        dimension = worksheet.row_dimensions[row]
        dimension.height = template.height
        dimension.hidden = False


def _heal_trailing_stripped_blank_rows(
    worksheet,
    after_row: int,
    template: _RowStyleTemplate | None,
    template_row: int | None,
) -> None:
    """Restore formatting on blank rows stripped by older `cell._style = None` saves."""
    if template is None:
        return
    if template_row is not None and template_row == after_row + 1:
        return
    if template_row is not None and template_row > after_row + 1:
        heal_end = min(template_row - 1, after_row + MAX_HEAL_BLANK_ROWS)
    else:
        max_dim_row = max(
            (int(row_idx) for row_idx in worksheet.row_dimensions if isinstance(row_idx, int)),
            default=0,
        )
        sheet_end = max(int(worksheet.max_row or 0), max_dim_row)
        heal_end = min(sheet_end, after_row + MAX_HEAL_BLANK_ROWS)
    for row in range(after_row + 1, heal_end + 1):
        if _is_stripped_blank_row(worksheet, row):
            _clear_row(worksheet, row, template)
        else:
            break


def _write_manual_metadata(
    workbook,
    *,
    sheet_name: str,
    cc_code: str,
    common_end_row: int,
    manual_start_row: int,
    manual_end_row: int,
) -> None:
    _migrate_legacy_manual_metadata(workbook)
    if MANUAL_METADATA_SHEET in workbook.sheetnames:
        metadata = workbook[MANUAL_METADATA_SHEET]
    else:
        metadata = workbook.create_sheet(MANUAL_METADATA_SHEET)
        metadata.append(MANUAL_META_HEADERS)
    metadata.sheet_state = "veryHidden"
    target_row = None
    for row in range(2, int(metadata.max_row or 1) + 1):
        if _cc(metadata.cell(row, 3).value) == cc_code:
            target_row = row
            break
    if target_row is None:
        target_row = int(metadata.max_row or 1) + 1
        existing_fiscal_year = None
    else:
        existing_fiscal_year = metadata.cell(target_row, 2).value
    values = (
        sheet_name,
        existing_fiscal_year,
        cc_code,
        int(common_end_row),
        int(manual_start_row),
        int(manual_end_row),
        1,
    )
    for column, value in enumerate(values, start=1):
        metadata.cell(target_row, column).value = value


def _write_ordered_layout(
    workbook,
    worksheet,
    cc_code: str,
    items: list[tuple[_RowSnapshot, bool]],
    *,
    separator_snapshot: _RowSnapshot | None,
    blank_template: _RowStyleTemplate | None,
    template_row: int | None,
    previous_last_row: int,
    sync_manual_meta_if_contiguous: bool = True,
) -> tuple[list[dict[str, object]], int, int, int, int]:
    """Rewrite ordered cost rows preserving source-group blanks and separator."""
    for row in range(FIRST_COST_ROW, previous_last_row + 1):
        _clear_row(worksheet, row, blank_template)

    last_common_index = max(
        (idx for idx, (snap, _clear) in enumerate(items) if snap.row_kind == "common"),
        default=-1,
    )
    current_row = FIRST_COST_ROW
    separator_written_row: int | None = None
    if separator_snapshot is not None and last_common_index == -1:
        _write_snapshot(worksheet, separator_snapshot, current_row, clear_money=False)
        separator_written_row = current_row
        current_row += 1

    written: list[dict[str, object]] = []
    synced_source_notes: dict[int, str] = {}
    prev_snapshot: _RowSnapshot | None = None
    last_common_target_row = FIRST_COST_ROW - 1
    manual_indices: list[int] = []
    blank_rows_written = 0

    for idx, (snapshot, clear_money) in enumerate(items):
        if (
            prev_snapshot is not None
            and prev_snapshot.row_kind == "common"
            and snapshot.row_kind == "common"
            and (prev_snapshot.source_file or snapshot.source_file)
            and prev_snapshot.source_file != snapshot.source_file
        ):
            _clear_row(worksheet, current_row, blank_template)
            blank_rows_written += 1
            current_row += 1

        target_row = current_row
        _write_snapshot(worksheet, snapshot, target_row, clear_money=clear_money)
        if snapshot.row_kind == "common":
            last_common_target_row = target_row
            if snapshot.source_order_note:
                synced_source_notes[target_row] = snapshot.source_order_note
        else:
            manual_indices.append(idx)

        written.append({
            "cc_code": cc_code,
            "sheet_name": worksheet.title,
            "row_id": snapshot.row_id,
            "row_kind": snapshot.row_kind,
            "signature": snapshot.signature,
            "sort_order": idx + 1,
            "current_row": target_row,
            "schema_version": OUTPUT_COST_ROW_ORDER_SCHEMA_VERSION,
        })
        prev_snapshot = snapshot
        current_row += 1

        if separator_snapshot is not None and idx == last_common_index:
            _write_snapshot(worksheet, separator_snapshot, current_row, clear_money=False)
            separator_written_row = current_row
            current_row += 1

    final_written_row = current_row - 1
    _heal_trailing_stripped_blank_rows(
        worksheet,
        max(previous_last_row, final_written_row),
        blank_template,
        template_row,
    )
    _sync_source_order_notes(workbook, worksheet.title, synced_source_notes)

    all_manuals_trailing = all(idx > last_common_index for idx in manual_indices)
    manual_start_row = (
        (separator_written_row + 1)
        if separator_written_row is not None
        else (last_common_target_row + 1)
    )
    manual_end_row = manual_start_row + len(manual_indices) - 1
    manual_target_rows = [
        int(entry["current_row"])
        for entry in written
        if entry["row_kind"] == "manual"
    ]
    formula_start_row = (
        (separator_written_row + 1)
        if separator_written_row is not None
        else max(final_written_row + 1, manual_start_row)
    )
    restore_manual_section_template_formulas(
        workbook,
        worksheet,
        separator_row=separator_written_row,
        manual_start_row=formula_start_row,
        manual_end_row=max(manual_end_row, final_written_row),
        extra_rows=manual_target_rows,
    )
    if sync_manual_meta_if_contiguous and all_manuals_trailing and (
        MANUAL_METADATA_SHEET in workbook.sheetnames
        or INVALID_LEGACY_MANUAL_METADATA_SHEET in workbook.sheetnames
    ):
        _write_manual_metadata(
            workbook,
            sheet_name=worksheet.title,
            cc_code=cc_code,
            common_end_row=last_common_target_row,
            manual_start_row=manual_start_row,
            manual_end_row=manual_end_row,
        )

    return written, blank_rows_written, last_common_target_row, manual_start_row, manual_end_row


def _write_snapshot(worksheet, snapshot: _RowSnapshot, target_row: int, *, clear_money: bool) -> None:
    for offset, source in enumerate(snapshot.cells, start=FIRST_COST_COLUMN):
        target = worksheet.cell(target_row, offset)
        target.font = copy(source.font)
        target.fill = copy(source.fill)
        target.border = copy(source.border)
        target.alignment = copy(source.alignment)
        target.protection = copy(source.protection)
        target.number_format = source.number_format
        target.comment = copy(source.comment)
        target._hyperlink = copy(source.hyperlink)
        if clear_money and MONEY_FIRST_COLUMN <= offset <= MONEY_LAST_COLUMN:
            target.value = None
        else:
            target.value = _translate_formula(source.value, snapshot.source_row, target_row, offset)
    dimension = worksheet.row_dimensions[target_row]
    dimension.height = snapshot.height
    dimension.hidden = snapshot.hidden


def _write_records(workbook, cc_code: str, records: list[dict[str, object]]) -> None:
    _migrate_legacy_manual_metadata(workbook)
    metadata = _metadata_sheet(workbook, create=True)
    metadata.sheet_state = "veryHidden"
    retained = [
        tuple(metadata.cell(row, column).value for column in range(1, len(ROW_ORDER_HEADERS) + 1))
        for row in range(2, int(metadata.max_row or 1) + 1)
        if _cc(metadata.cell(row, 1).value) != cc_code
    ]
    metadata.delete_rows(1, int(metadata.max_row or 1))
    metadata.append(ROW_ORDER_HEADERS)
    for values in retained:
        metadata.append(values)
    for record in records:
        metadata.append(tuple(record[header] for header in ROW_ORDER_HEADERS))


def _read_or_legacy_records(workbook, worksheet, cc_code: str) -> list[dict[str, object]]:
    records = _read_records(workbook, cc_code)
    if records is None:
        return _records_from_legacy(workbook, worksheet, cc_code)
    if any(str(record["sheet_name"]) != worksheet.title for record in records):
        raise OutputCostRowOrderError(f"Metadata thứ tự dòng của CC {cc_code} trỏ tới sheet không đúng.")
    return records


def read_cost_rows(workbook_path: str | Path, cc_code: object) -> list[CostRow]:
    """Return movable cost rows in their saved/current display order."""
    normalized_cc = _cc(cc_code)
    workbook = openpyxl.load_workbook(workbook_path, data_only=False)
    try:
        worksheet = _hub_sheet(workbook)
        records = _read_or_legacy_records(workbook, worksheet, normalized_cc)
        return [
            CostRow(
                str(record["row_id"]), str(record["row_kind"]),
                _normalise(worksheet.cell(int(record["current_row"]), DESCRIPTION_COLUMN).value),
                worksheet.cell(int(record["current_row"]), ACCOUNT_COLUMN).value,
                int(record["current_row"]),
            )
            for record in records
        ]
    finally:
        workbook.close()


def has_saved_cost_row_order(workbook_path: str | Path, cc_code: object) -> bool:
    """Return whether this CC has row-level layout metadata already saved."""
    workbook = openpyxl.load_workbook(workbook_path, read_only=True, data_only=False)
    try:
        return _read_records(workbook, _cc(cc_code)) is not None
    finally:
        workbook.close()


def _remove_records(workbook, cc_code: str) -> bool:
    metadata = _metadata_sheet(workbook)
    if metadata is None:
        return False
    retained = [
        tuple(metadata.cell(row, column).value for column in range(1, len(ROW_ORDER_HEADERS) + 1))
        for row in range(2, int(metadata.max_row or 1) + 1)
        if _cc(metadata.cell(row, 1).value) != cc_code
    ]
    total_before = max(int(metadata.max_row or 1) - 1, 0)
    if len(retained) == total_before:
        return False
    if not retained:
        workbook.remove(metadata)
    else:
        metadata.delete_rows(1, int(metadata.max_row or 1))
        metadata.append(ROW_ORDER_HEADERS)
        for values in retained:
            metadata.append(values)
        metadata.sheet_state = "veryHidden"
    return True


def _make_default_separator_snapshot(
    worksheet,
    template: _RowStyleTemplate | None,
) -> _RowSnapshot:
    cells: list[_CellSnapshot] = []
    for offset, column in enumerate(range(FIRST_COST_COLUMN, LAST_COST_COLUMN + 1)):
        value = DEFAULT_MANUAL_SEPARATOR_TEXT if column == DESCRIPTION_COLUMN else None
        if template is not None:
            font, fill, border, alignment, protection, number_format = template.cells[offset]
            cells.append(
                _CellSnapshot(
                    value, copy(font), copy(fill), copy(border),
                    copy(alignment), copy(protection), number_format, None, None,
                )
            )
        else:
            ref = worksheet.cell(FIRST_COST_ROW, column)
            cells.append(
                _CellSnapshot(
                    value, copy(ref.font), copy(ref.fill), copy(ref.border),
                    copy(ref.alignment), copy(ref.protection), ref.number_format, None, None,
                )
            )
    return _RowSnapshot(
        "separator",
        "separator",
        "separator",
        FIRST_COST_ROW,
        tuple(cells),
        template.height if template is not None else None,
        False,
    )


def save_cost_row_order(workbook_path: str | Path, cc_code: object, row_ids: list[str]) -> dict[str, int]:
    """Apply user order to one output workbook and persist row ownership."""
    normalized_cc = _cc(cc_code)
    workbook = openpyxl.load_workbook(workbook_path, data_only=False)
    try:
        worksheet = _hub_sheet(workbook)
        records = _read_or_legacy_records(workbook, worksheet, normalized_cc)
        by_id = {str(record["row_id"]): record for record in records}
        if len(row_ids) != len(records) or set(row_ids) != set(by_id):
            raise OutputCostRowOrderError("Thứ tự dòng lưu không khớp với các dòng chi phí trong workbook.")
        source_order_notes = _read_source_order_notes(workbook, worksheet.title)
        snapshots = {
            row_id: _snapshot_row(worksheet, by_id[row_id], source_order_notes)
            for row_id in row_ids
        }
        separator_snapshot = _snapshot_separator_row(worksheet)
        last_row = _last_cost_row(worksheet)
        blank_template, template_row = _find_blank_row_template(worksheet, last_row)
        ordered_items = [(snapshots[row_id], False) for row_id in row_ids]
        written, blank_rows_written, _ce, _ms, _me = _write_ordered_layout(
            workbook,
            worksheet,
            normalized_cc,
            ordered_items,
            separator_snapshot=separator_snapshot,
            blank_template=blank_template,
            template_row=template_row,
            previous_last_row=last_row,
        )
        _write_records(workbook, normalized_cc, written)
        workbook.save(workbook_path)
    finally:
        workbook.close()
    return {
        "rows_saved": len(row_ids),
        "manual_rows": sum(row_id.startswith("manual:") for row_id in row_ids),
        "blank_rows_written": blank_rows_written,
    }


def reset_cost_row_order(workbook_path: str | Path, cc_code: object) -> dict[str, int | bool]:
    """Clear per-CC row-order override so future runs follow global source order.

    Any manual cost rows that were interleaved with common rows are safely
    grouped beneath the ``CHI PHÍ RIÊNG - NHẬP THỦ CÔNG`` separator and their
    updated ``_mp2027_manual_cost_meta`` bounds are persisted before removing
    ``_mp2027_output_cost_row_order``.
    """
    normalized_cc = _cc(cc_code)
    workbook = openpyxl.load_workbook(workbook_path, data_only=False)
    try:
        worksheet = _hub_sheet(workbook)
        records = _read_records(workbook, normalized_cc)
        if records is None:
            return {"reset": False, "common_rows": 0, "manual_rows": 0}
        if any(str(record["sheet_name"]) != worksheet.title for record in records):
            raise OutputCostRowOrderError(
                f"Metadata thứ tự dòng của CC {normalized_cc} trỏ tới sheet không đúng."
            )
        source_order_notes = _read_source_order_notes(workbook, worksheet.title)
        common_items: list[tuple[_RowSnapshot, bool]] = []
        manual_items: list[tuple[_RowSnapshot, bool]] = []
        for record in records:
            snapshot = _snapshot_row(worksheet, record, source_order_notes)
            if snapshot.row_kind == "manual":
                manual_items.append((snapshot, False))
            else:
                common_items.append((snapshot, False))

        last_row = _last_cost_row(worksheet)
        blank_template, template_row = _find_blank_row_template(worksheet, last_row)
        separator_snapshot = _snapshot_separator_row(worksheet) or _make_default_separator_snapshot(
            worksheet, blank_template
        )
        _written, _blanks, common_end_row, manual_start_row, manual_end_row = _write_ordered_layout(
            workbook,
            worksheet,
            normalized_cc,
            common_items + manual_items,
            separator_snapshot=separator_snapshot,
            blank_template=blank_template,
            template_row=template_row,
            previous_last_row=last_row,
            sync_manual_meta_if_contiguous=False,
        )
        _write_manual_metadata(
            workbook,
            sheet_name=worksheet.title,
            cc_code=normalized_cc,
            common_end_row=common_end_row,
            manual_start_row=manual_start_row,
            manual_end_row=manual_end_row,
        )
        _remove_records(workbook, normalized_cc)
        workbook.save(workbook_path)
    finally:
        workbook.close()
    return {
        "reset": True,
        "common_rows": len(common_items),
        "manual_rows": len(manual_items),
    }


def restore_cost_layout(
    generated_workbook_path: str | Path,
    cc_code: object,
    source_workbook_path: str | Path,
    *,
    source_kind: str,
) -> dict[str, int | str]:
    """Merge fresh common rows with a saved mixed source layout."""
    if source_kind not in {"current_fiscal_year", "previous_fiscal_year"}:
        raise OutputCostRowOrderError(f"Loại nguồn kế thừa không hợp lệ: {source_kind}")
    normalized_cc = _cc(cc_code)
    source = openpyxl.load_workbook(source_workbook_path, data_only=False)
    generated = openpyxl.load_workbook(generated_workbook_path, data_only=False)
    try:
        source_sheet = _hub_sheet(source)
        generated_sheet = _hub_sheet(generated)
        source_records = _read_records(source, normalized_cc)
        if source_records is None:
            raise OutputCostRowOrderError(
                f"Workbook nguồn CC {normalized_cc} chưa có thứ tự dòng đã lưu. Hãy dùng nút Sắp xếp dòng chi phí để lưu thứ tự trước."
            )
        if any(str(record["sheet_name"]) != source_sheet.title for record in source_records):
            raise OutputCostRowOrderError(f"Metadata thứ tự dòng của CC {normalized_cc} trỏ tới sheet không đúng.")
        source_notes = _read_source_order_notes(source, source_sheet.title)
        generated_notes = _read_source_order_notes(generated, generated_sheet.title)
        source_snapshots = {
            str(record["row_id"]): _snapshot_row(source_sheet, record, source_notes)
            for record in source_records
        }
        common_records = _records_for_generated_common(generated_sheet, normalized_cc)
        common_snapshots = {
            str(record["row_id"]): _snapshot_row(generated_sheet, record, generated_notes)
            for record in common_records
        }
        separator_snapshot = _snapshot_separator_row(source_sheet) or _snapshot_separator_row(
            generated_sheet
        )

        ordered: list[tuple[_RowSnapshot, bool]] = []
        used_common: set[str] = set()
        for record in source_records:
            row_id = str(record["row_id"])
            if record["row_kind"] == "manual":
                ordered.append((source_snapshots[row_id], source_kind == "previous_fiscal_year"))
            elif row_id in common_snapshots:
                ordered.append((common_snapshots[row_id], False))
                used_common.add(row_id)
        for record in common_records:
            row_id = str(record["row_id"])
            if row_id not in used_common:
                ordered.append((common_snapshots[row_id], False))

        last_row = _last_cost_row(generated_sheet)
        blank_template, template_row = _find_blank_row_template(generated_sheet, last_row)
        written, blank_rows_written, _ce, _ms, _me = _write_ordered_layout(
            generated,
            generated_sheet,
            normalized_cc,
            ordered,
            separator_snapshot=separator_snapshot,
            blank_template=blank_template,
            template_row=template_row,
            previous_last_row=last_row,
        )
        _write_records(generated, normalized_cc, written)
        generated.save(generated_workbook_path)
    finally:
        source.close()
        generated.close()

    manual_rows = sum(snapshot.row_kind == "manual" for snapshot, _ in ordered)
    return {
        "cc_code": normalized_cc,
        "manual_rows_preserved": manual_rows,
        "new_common_rows": len(common_records) - len(used_common),
        "rows_written": len(ordered),
        "blank_rows_written": blank_rows_written,
    }
