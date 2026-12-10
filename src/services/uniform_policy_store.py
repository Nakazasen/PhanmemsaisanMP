"""Read, synchronize, inherit, and atomically save per-FY uniform policy workbooks."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import sys
import tempfile
from typing import Iterable

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS, normalize_uniform_text
from src.utils.excel_helpers import normalize_cc_code
from src.utils.template_resolver import resolve_master_template_file

UNIFORM_POLICY_SHEET = "原価センタ"
SHARED_POLICY_DIRNAME = "shared_policy"
SHARED_POLICY_ENV_VAR = "MP_MANAGER_SHARED_POLICY_DIR"
LEGACY_UNIFORM_POLICY_FILENAME = "Cải tiến nhập dữ liệu chung vào file MPnew 10.07.2026.xlsx"
_EDIT_PASSWORD_ITERATIONS = 200_000
_DEFAULT_EDIT_PASSWORD_SALT = "a92f491db969eef90220270f4c1bfe08"
_DEFAULT_EDIT_PASSWORD_DIGEST = "fd42e83f9a450c16e11500525caa8bec9beaef41f0dfb3f1adb73cb3b5fd753f"
METADATA_HEADERS = ("原価センタ", "テキスト", "No.", "採算区分", "原価区分")
_METADATA_HEADER_SET = frozenset(normalize_uniform_text(header) for header in METADATA_HEADERS)
_STANDARD_ITEM_BY_HEADER = {
    normalize_uniform_text(spec.header): spec for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS
}


@dataclass
class UniformPolicyRow:
    """One cost center entry inside a fiscal year's uniform entitlement matrix."""

    cc_code: str
    name_jp: str = ""
    seq_no: str = ""
    saisan_type: str = ""
    cost_type: str = ""
    marks: dict[str, bool] = field(default_factory=dict)
    extra_values: dict[str, str] = field(default_factory=dict)

    def has_any_mark(self) -> bool:
        return any(bool(self.marks.get(spec.key, False)) for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS)


@dataclass
class UniformPolicyTable:
    """In-memory representation of sheet ``原価センタ`` for editing and persistence."""

    rows: list[UniformPolicyRow] = field(default_factory=list)
    extra_columns: list[str] = field(default_factory=list)
    source_path: str | None = None


def default_uniform_policy_path(project_root: str | os.PathLike[str], fiscal_year: int) -> str:
    """Return the canonical annual editable uniform policy path inside ``raw/FY<year>``."""
    year = int(fiscal_year)
    return str((Path(project_root).resolve() / "raw" / f"FY{year}" / f"uniform_policy_FY{year}.xlsx"))


def default_shared_policy_root(runtime_root: str | os.PathLike[str] | None = None) -> str | None:
    """Resolve the shared LAN ``shared_policy`` root sibling to the configured update folder."""
    if SHARED_POLICY_ENV_VAR in os.environ:
        override = os.environ.get(SHARED_POLICY_ENV_VAR, "").strip()
        return override or None
    try:
        from src.services.update_delivery import load_update_config, user_update_config_path

        candidates: list[Path] = []
        if runtime_root is not None:
            candidates.append(Path(runtime_root).resolve())
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            if exe_dir not in candidates:
                candidates.append(exe_dir)
        for fallback_root in _default_runtime_roots():
            resolved = fallback_root.resolve()
            if resolved not in candidates:
                candidates.append(resolved)
        repo_root = Path(__file__).resolve().parents[2]
        if repo_root not in candidates:
            candidates.append(repo_root)
        selected_root = next(
            (candidate for candidate in candidates if user_update_config_path(candidate).is_file()),
            candidates[0],
        )
        config = load_update_config(selected_root)
        for source in config.get("sources", ()):
            if source.get("type") == "folder" and source.get("enabled") is True:
                location = str(source.get("location", "") or "").strip()
                if location:
                    return str(Path(location).parent / SHARED_POLICY_DIRNAME)
    except Exception:
        return None
    return None


def shared_uniform_policy_path(
    fiscal_year: int,
    *,
    runtime_root: str | os.PathLike[str] | None = None,
    shared_root: str | os.PathLike[str] | None = None,
) -> str | None:
    """Return ``<shared_policy>/FY<year>/uniform_policy_FY<year>.xlsx`` when configured."""
    base = str(shared_root).strip() if shared_root is not None else (default_shared_policy_root(runtime_root) or "")
    if not base:
        return None
    year = int(fiscal_year)
    return str(Path(base) / f"FY{year}" / f"uniform_policy_FY{year}.xlsx")


def verify_uniform_policy_edit_password(candidate: str) -> bool:
    """Verify the admin unlock password for editing uniform policies (PBKDF2-SHA256)."""
    if not isinstance(candidate, str):
        return False
    normalized = candidate.strip()
    if not normalized:
        return False
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        normalized.encode("utf-8"),
        bytes.fromhex(_DEFAULT_EDIT_PASSWORD_SALT),
        _EDIT_PASSWORD_ITERATIONS,
    ).hex()
    return hmac.compare_digest(derived, _DEFAULT_EDIT_PASSWORD_DIGEST)


def _format_seq_no(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _find_cost_center_sheet_name(sheet_names: Iterable[str]) -> str | None:
    names = list(sheet_names)
    for name in names:
        if "原価" in name or "センタ" in name or "cost" in name.lower():
            return name
    return names[5] if len(names) > 5 else None


def read_form_cost_centers(template_source: str | os.PathLike[str]) -> list[UniformPolicyRow]:
    """Read official cost-center metadata from a FORM file or per-CC template directory."""
    master_file = resolve_master_template_file(template_source)
    if not os.path.isfile(master_file):
        raise FileNotFoundError(f"Không tìm thấy tệp mẫu FORM: {template_source}")
    workbook = openpyxl.load_workbook(master_file, read_only=True, data_only=True)
    try:
        sheet_name = _find_cost_center_sheet_name(workbook.sheetnames)
        if not sheet_name:
            raise ValueError(f"FORM không có sheet danh mục phòng ban ({UNIFORM_POLICY_SHEET}).")
        worksheet = workbook[sheet_name]
        rows: list[UniformPolicyRow] = []
        seen: set[str] = set()
        for raw_row in worksheet.iter_rows(min_row=2, max_col=5, values_only=True):
            if not raw_row:
                continue
            code = normalize_cc_code(raw_row[0])
            if not code or code in seen:
                continue
            name_jp = str(raw_row[1] or "").strip() if len(raw_row) > 1 else ""
            if not name_jp:
                continue
            seen.add(code)
            rows.append(
                UniformPolicyRow(
                    cc_code=code,
                    name_jp=name_jp,
                    seq_no=_format_seq_no(raw_row[2]) if len(raw_row) > 2 else "",
                    saisan_type=str(raw_row[3] or "").strip() if len(raw_row) > 3 else "",
                    cost_type=str(raw_row[4] or "").strip() if len(raw_row) > 4 else "",
                    marks={spec.key: False for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS},
                )
            )
        return rows
    finally:
        workbook.close()


def _validate_policy_headers(raw_headers: list[tuple[int, str]]) -> tuple[dict[str, int], list[tuple[int, str]]]:
    headers: dict[str, int] = {}
    duplicates: set[str] = set()
    extra_columns: list[tuple[int, str]] = []
    for col_index, display in raw_headers:
        normalized = normalize_uniform_text(display)
        if not normalized:
            continue
        if normalized in headers:
            duplicates.add(normalized)
            continue
        headers[normalized] = col_index
        if normalized not in _METADATA_HEADER_SET and normalized not in _STANDARD_ITEM_BY_HEADER:
            extra_columns.append((col_index, display.strip()))
    if duplicates:
        raise ValueError(f"Cột bị trùng trong sheet {UNIFORM_POLICY_SHEET}: {sorted(duplicates)}")
    if normalize_uniform_text("原価センタ") not in headers:
        raise ValueError(f"Thiếu cột mã phòng trong sheet {UNIFORM_POLICY_SHEET}")
    missing = [
        spec.header
        for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS
        if normalize_uniform_text(spec.header) not in headers
    ]
    if missing:
        raise ValueError("Thiếu cột policy trong sheet 原価センタ: " + ", ".join(missing))
    return headers, extra_columns


def load_uniform_policy_table(path: str | os.PathLike[str]) -> UniformPolicyTable:
    """Load sheet ``原価センタ`` from a uniform policy workbook while preserving extra columns."""
    abs_path = os.path.abspath(path)
    # Open the file explicitly so corrupt XML inside a ZIP never leaks a Windows lock handle.
    with open(abs_path, "rb") as stream:
        workbook = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        try:
            if UNIFORM_POLICY_SHEET not in workbook.sheetnames:
                raise ValueError(f"Thiếu sheet {UNIFORM_POLICY_SHEET} trong {abs_path}")
            worksheet = workbook[UNIFORM_POLICY_SHEET]
            iterator = worksheet.iter_rows(min_row=1, values_only=True)
            header_values = next(iterator, ())
            raw_headers = [
                (index, str(value or "").strip())
                for index, value in enumerate(header_values)
                if str(value or "").strip()
            ]
            headers, extra_columns = _validate_policy_headers(raw_headers)
            cc_idx = headers[normalize_uniform_text("原価センタ")]
            name_idx = headers.get(normalize_uniform_text("テキスト"))
            seq_idx = headers.get(normalize_uniform_text("No."))
            saisan_idx = headers.get(normalize_uniform_text("採算区分"))
            cost_type_idx = headers.get(normalize_uniform_text("原価区分"))

            def cell_at(values: tuple[object, ...], index: int | None) -> object:
                if index is None or index >= len(values):
                    return None
                return values[index]

            rows: list[UniformPolicyRow] = []
            seen: set[str] = set()
            for row_number, values in enumerate(iterator, start=2):
                code = normalize_cc_code(cell_at(values, cc_idx))
                if not code:
                    continue
                if code in seen:
                    raise ValueError(f"Mã phòng bị trùng trong sheet {UNIFORM_POLICY_SHEET}: {code}")
                seen.add(code)
                marks: dict[str, bool] = {}
                for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS:
                    col_idx = headers[normalize_uniform_text(spec.header)]
                    raw_mark = str(cell_at(values, col_idx) or "").strip()
                    if raw_mark not in ("", "〇"):
                        coord = f"{get_column_letter(col_idx + 1)}{row_number}"
                        raise ValueError(
                            f"Dấu chọn không hợp lệ tại {UNIFORM_POLICY_SHEET}!{coord}: {raw_mark!r}"
                        )
                    marks[spec.key] = raw_mark == "〇"
                # Support legacy sheets where columns B/C lacked explicit header labels.
                raw_name = cell_at(values, name_idx if name_idx is not None else (1 if cc_idx == 0 else None))
                raw_seq = cell_at(values, seq_idx if seq_idx is not None else (2 if cc_idx == 0 else None))
                extra_values = {
                    header_name: str(cell_at(values, col_idx) or "").strip()
                    for col_idx, header_name in extra_columns
                }
                rows.append(
                    UniformPolicyRow(
                        cc_code=code,
                        name_jp=str(raw_name or "").strip(),
                        seq_no=_format_seq_no(raw_seq),
                        saisan_type=str(cell_at(values, saisan_idx) or "").strip(),
                        cost_type=str(cell_at(values, cost_type_idx) or "").strip(),
                        marks=marks,
                        extra_values=extra_values,
                    )
                )
            return UniformPolicyTable(
                rows=rows,
                extra_columns=[header_name for _, header_name in extra_columns],
                source_path=abs_path,
            )
        finally:
            workbook.close()


def _is_valid_policy_file(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() != ".xlsx" or path.name.startswith("~$"):
        return False
    workbook = None
    try:
        with open(path, "rb") as stream:
            workbook = openpyxl.load_workbook(stream, read_only=True, data_only=True)
            if UNIFORM_POLICY_SHEET not in workbook.sheetnames:
                return False
            worksheet = workbook[UNIFORM_POLICY_SHEET]
            header_values = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            raw_headers = [
                (index, str(value or "").strip())
                for index, value in enumerate(header_values)
                if str(value or "").strip()
            ]
            _validate_policy_headers(raw_headers)
            return True
    except Exception:
        return False
    finally:
        if workbook is not None:
            workbook.close()


def _default_runtime_roots() -> list[Path]:
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass))
        exe_dir = Path(sys.executable).resolve().parent
        roots.extend((exe_dir / "_internal", exe_dir))
    env_root = os.environ.get("MP_MANAGER_RUNTIME_ROOT")
    if env_root:
        roots.append(Path(env_root))
    return roots


def _scan_fy_subdirs(parent_dir: Path, target_year: int) -> list[int]:
    years: list[int] = []
    try:
        if not parent_dir.is_dir():
            return years
        for entry in parent_dir.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name.strip().upper()
            if name.startswith("FY") and name[2:].isdigit():
                year = int(name[2:])
                if year < target_year:
                    years.append(year)
    except OSError:
        return years
    return years


def find_previous_uniform_policy(
    project_root: str | os.PathLike[str],
    fiscal_year: int,
    *,
    runtime_roots: Iterable[str | os.PathLike[str]] = (),
    shared_root: str | os.PathLike[str] | None = None,
) -> tuple[int, str] | None:
    """Return ``(source_fy, path)`` for the latest valid policy earlier than *fiscal_year*."""
    target_year = int(fiscal_year)
    root = Path(project_root).resolve()
    raw_dir = root / "raw"
    resolved_shared = (
        Path(str(shared_root).strip())
        if shared_root is not None and str(shared_root).strip()
        else (Path(default_shared_policy_root(root)) if shared_root is None and default_shared_policy_root(root) else None)
    )
    discovered_years = _scan_fy_subdirs(raw_dir, target_year)
    if resolved_shared is not None:
        discovered_years.extend(_scan_fy_subdirs(resolved_shared, target_year))
    for year in sorted(set(discovered_years), reverse=True):
        if resolved_shared is not None:
            shared_candidate = resolved_shared / f"FY{year}" / f"uniform_policy_FY{year}.xlsx"
            try:
                if _is_valid_policy_file(shared_candidate):
                    return year, str(shared_candidate.resolve())
            except OSError:
                pass
        fy_dir = raw_dir / f"FY{year}"
        canonical = fy_dir / f"uniform_policy_FY{year}.xlsx"
        if _is_valid_policy_file(canonical):
            return year, str(canonical.resolve())
        if fy_dir.is_dir():
            for candidate in sorted(fy_dir.glob("*.xlsx"), key=lambda item: item.name.casefold()):
                if _is_valid_policy_file(candidate):
                    return year, str(candidate.resolve())

    if target_year >= 2027:
        search_roots = [root, *(Path(item).resolve() for item in runtime_roots), *_default_runtime_roots()]
        for base in search_roots:
            for candidate in (
                base / "raw" / "FY2027" / LEGACY_UNIFORM_POLICY_FILENAME,
                base / "raw" / LEGACY_UNIFORM_POLICY_FILENAME,
            ):
                if _is_valid_policy_file(candidate):
                    return 2027, str(candidate.resolve())
    return None


def sync_policy_with_form(
    existing: UniformPolicyTable | None,
    form_rows: Iterable[UniformPolicyRow],
) -> tuple[UniformPolicyTable, list[str], list[str]]:
    """Align existing entitlement marks against official FORM rows without losing marks."""
    existing_rows = existing.rows if existing else []
    extra_columns = list(existing.extra_columns) if existing else []
    existing_by_cc = {row.cc_code: row for row in existing_rows}
    merged_rows: list[UniformPolicyRow] = []
    seen_in_form: set[str] = set()
    added_ccs: list[str] = []

    for form_row in form_rows:
        seen_in_form.add(form_row.cc_code)
        prior = existing_by_cc.get(form_row.cc_code)
        if prior is None:
            added_ccs.append(form_row.cc_code)
            merged_rows.append(
                UniformPolicyRow(
                    cc_code=form_row.cc_code,
                    name_jp=form_row.name_jp,
                    seq_no=form_row.seq_no,
                    saisan_type=form_row.saisan_type,
                    cost_type=form_row.cost_type,
                    marks={spec.key: False for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS},
                    extra_values={col: "" for col in extra_columns},
                )
            )
        else:
            merged_rows.append(
                UniformPolicyRow(
                    cc_code=form_row.cc_code,
                    name_jp=form_row.name_jp or prior.name_jp,
                    seq_no=form_row.seq_no or prior.seq_no,
                    saisan_type=form_row.saisan_type or prior.saisan_type,
                    cost_type=form_row.cost_type or prior.cost_type,
                    marks={spec.key: bool(prior.marks.get(spec.key, False)) for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS},
                    extra_values={col: prior.extra_values.get(col, "") for col in extra_columns},
                )
            )

    removed_ccs: list[str] = []
    for prior in existing_rows:
        if prior.cc_code in seen_in_form:
            continue
        removed_ccs.append(prior.cc_code)
        merged_rows.append(
            UniformPolicyRow(
                cc_code=prior.cc_code,
                name_jp=prior.name_jp,
                seq_no=prior.seq_no,
                saisan_type=prior.saisan_type,
                cost_type=prior.cost_type,
                marks={spec.key: bool(prior.marks.get(spec.key, False)) for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS},
                extra_values={col: prior.extra_values.get(col, "") for col in extra_columns},
            )
        )

    return (
        UniformPolicyTable(
            rows=merged_rows,
            extra_columns=extra_columns,
            source_path=existing.source_path if existing else None,
        ),
        added_ccs,
        removed_ccs,
    )


def save_uniform_policy_table(path: str | os.PathLike[str], table: UniformPolicyTable) -> str:
    """Atomically write *table* into a standalone single-sheet ``原価センタ`` workbook."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    clean_rows: list[UniformPolicyRow] = []
    for row in table.rows:
        code = normalize_cc_code(row.cc_code)
        if not code:
            raise ValueError(f"Mã phòng không hợp lệ: {row.cc_code!r}")
        if code in seen:
            raise ValueError(f"Mã phòng bị trùng: {code}")
        seen.add(code)
        clean_rows.append(row)
    if not clean_rows:
        raise ValueError("Bảng quy định đồng phục phải có ít nhất một mã phòng.")

    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = UNIFORM_POLICY_SHEET

    headers = [
        *METADATA_HEADERS,
        *(spec.header for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS),
        *table.extra_columns,
    ]
    header_fill = PatternFill(fill_type="solid", fgColor="1F4E78")
    header_font = Font(name="Segoe UI", size=9, bold=True, color="FFFFFF")
    extra_fill = PatternFill(fill_type="solid", fgColor="4F6228")
    body_font = Font(name="Segoe UI", size=9)
    mark_font = Font(name="Segoe UI", size=10, bold=True, color="0F5132")
    thin = Side(border_style="thin", color="D0D7DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    extra_start = len(METADATA_HEADERS) + len(SOURCE_BACKED_UNIFORM_ITEM_SPECS) + 1
    for col_index, title in enumerate(headers, start=1):
        cell = worksheet.cell(row=1, column=col_index, value=title)
        cell.fill = extra_fill if col_index >= extra_start else header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    worksheet.row_dimensions[1].height = 36

    for row_offset, row in enumerate(clean_rows, start=2):
        values = [
            normalize_cc_code(row.cc_code),
            row.name_jp.strip(),
            row.seq_no.strip(),
            row.saisan_type.strip(),
            row.cost_type.strip(),
            *("〇" if row.marks.get(spec.key, False) else "" for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS),
            *(row.extra_values.get(col, "") for col in table.extra_columns),
        ]
        for col_index, value in enumerate(values, start=1):
            cell = worksheet.cell(row=row_offset, column=col_index, value=value)
            cell.border = border
            if col_index == 1:
                cell.number_format = "@"
                cell.font = body_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_index in (2, 4, 5):
                cell.font = body_font
                cell.alignment = Alignment(horizontal="left", vertical="center")
            elif col_index == 3:
                cell.font = body_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_index < extra_start:
                cell.font = mark_font if value == "〇" else body_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.font = body_font
                cell.alignment = Alignment(horizontal="left", vertical="center")

    widths = {1: 14, 2: 28, 3: 7, 4: 12, 5: 10}
    for col_index in range(1, len(headers) + 1):
        worksheet.column_dimensions[get_column_letter(col_index)].width = widths.get(col_index, 11)
    worksheet.freeze_panes = "C2"
    worksheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(clean_rows) + 1}"

    fd, temp_name = tempfile.mkstemp(prefix=".uniform_policy.", suffix=".tmp.xlsx", dir=str(target.parent))
    os.close(fd)
    try:
        workbook.save(temp_name)
        workbook.close()
        os.replace(temp_name, target)
    except Exception:
        workbook.close()
        if os.path.exists(temp_name):
            os.remove(temp_name)
        raise
    return str(target)
