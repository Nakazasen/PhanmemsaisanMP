"""Bộ đọc nhân sự nhập tay.

Người dùng có thể cung cấp nhân sự nhân viên và công nhân theo tháng, theo
trung tâm chi phí, trong tệp ``raw/headcount_manual.csv`` với các cột mã trung
tâm, kỳ, nhân sự nhân viên, nhân sự công nhân và mô tả.
"""

from collections.abc import Callable
import csv
import math
import os
import sys
import sqlite3
import tempfile
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.services.i18n import t
from src.utils.excel_helpers import get_fy_months, normalize_cc_code
from src.utils.fiscal_periods import fiscal_baseline_period

TEMPLATE_FILENAME = "headcount_manual.csv"
BUS_DRIVER_FILENAME = "bus_headcount_manual.csv"
LEGACY_HEADCOUNT_SOURCE_WARNING = "LEGACY_HEADCOUNT_SOURCE_IGNORED"
REQUIRED_COLUMNS = ("cc_code", "period", "headcount_staff", "headcount_worker")
OPTIONAL_COLUMNS = ("headcount_male", "headcount_female")
MANUAL_HEADCOUNT_COLUMNS = (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS, "description")
BUS_DRIVER_COLUMNS = ("cc_code", "bus_expat_count", "bus_vietnamese_count", "description")


def _warn_legacy_headcount_source(requested: Path, raw_dir: Path) -> None:
    warnings.warn(
        f"{LEGACY_HEADCOUNT_SOURCE_WARNING}: {requested} is not active; using {raw_dir}",
        RuntimeWarning,
        stacklevel=3,
    )


def resolve_manual_headcount_source_dir(source_dir: str | None = None, base_dir: str | None = None) -> str:
    """Resolve the active manual headcount folder.

    New source-folder UX: when the user explicitly selects a source folder,
    manual CSVs live in that same folder and are created there if missing.
    Legacy/project-root mode still uses raw/ so older CLI/package flows remain
    compatible.
    """
    requested = Path(source_dir or os.getcwd()).expanduser()
    try:
        requested = requested.resolve()
    except OSError:
        requested = Path(os.path.abspath(str(requested)))

    project_root = Path(base_dir).expanduser() if base_dir else Path(__file__).resolve().parents[2]
    try:
        project_root = project_root.resolve()
    except OSError:
        project_root = Path(os.path.abspath(str(project_root)))

    raw_dir = project_root / "raw"

    # In packaged mode base_dir is the exe directory, but PyInstaller COLLECT
    # puts bundled data under sys._MEIPASS (_internal/). External raw/ next to
    # the exe takes priority so users can edit CSVs without unpacking.
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        meipass_path = Path(meipass).expanduser()
        try:
            meipass_path = meipass_path.resolve()
        except OSError:
            meipass_path = Path(os.path.abspath(str(meipass_path)))
        meipass_raw = meipass_path / "raw"
        meipass_docs = meipass_path / "docs" / "MP2027"
        if not raw_dir.exists() and meipass_raw.exists():
            raw_dir = meipass_raw
        if requested == meipass_docs:
            return str(raw_dir)

    if requested == project_root:
        return str(raw_dir)
    if requested.name == TEMPLATE_FILENAME:
        if requested.parent == raw_dir:
            return str(raw_dir)
        return str(requested.parent)
    return str(requested)


def get_required_headcount_periods(fiscal_year: int) -> list[str]:
    """Return baseline previous March plus the fiscal Apr-Mar months."""
    return [fiscal_baseline_period(fiscal_year), *get_fy_months(fiscal_year)]


def _has_value(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _parse_non_negative_int(value: Any) -> int | None:
    text = str(value or "").strip()
    if text == "":
        return None
    if not text.isdecimal():
        return None
    parsed = int(text)
    return parsed if parsed >= 0 else None


def _make_validation_error(
    row_number: int | None,
    cc_code: Any,
    period: Any,
    field: str,
    raw_value: Any,
    validation_rule: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "csv_row": row_number,
        "cc_code": str(cc_code or "").strip(),
        "period": str(period or "").strip(),
        "field": field,
        "raw_value": "" if raw_value is None else str(raw_value),
        "validation_rule": validation_rule,
        "reason": reason,
        "csv_row_written": True,
        "db_row_inserted": False,
    }


def _parse_blank_zero_headcount_int(
    row_number: int | None,
    row: dict[str, Any],
    field: str,
    reason_label: str,
    *,
    blank_as_zero: bool = False,
) -> tuple[int | None, dict[str, Any] | None]:
    raw_value = row.get(field, "")
    if not _has_value(raw_value):
        if blank_as_zero:
            return 0, None
        return None, _make_validation_error(
            row_number,
            row.get("cc_code"),
            row.get("period"),
            field,
            raw_value,
            "REQUIRED_INTEGER_GTE_0",
            f"{reason_label.capitalize()} phải được nhập rõ ràng bằng số nguyên lớn hơn hoặc bằng 0",
        )
    parsed = _parse_non_negative_int(raw_value)
    if parsed is None:
        return None, _make_validation_error(
            row_number,
            row.get("cc_code"),
            row.get("period"),
            field,
            raw_value,
            "INTEGER_GTE_0",
            f"{reason_label.capitalize()} phải là số nguyên lớn hơn hoặc bằng 0",
        )
    return parsed, None


def _parse_optional_headcount_int(
    row_number: int | None,
    row: dict[str, Any],
    field: str,
    reason_label: str,
) -> tuple[int, dict[str, Any] | None]:
    raw_value = row.get(field, "")
    if not _has_value(raw_value):
        return 0, None
    parsed = _parse_non_negative_int(raw_value)
    if parsed is None:
        return 0, _make_validation_error(
            row_number,
            row.get("cc_code"),
            row.get("period"),
            field,
            raw_value,
            "INTEGER_GTE_0",
            f"{reason_label.capitalize()} phải là số nguyên lớn hơn hoặc bằng 0",
        )
    return parsed, None


def validate_manual_headcount_rows(
    rows: list[dict[str, Any]],
    valid_cc_codes: set[str],
    fiscal_year: int = 2027,
    *,
    blank_categories_as_zero: bool = False,
) -> dict[str, Any]:
    """Validate manual headcount rows without mutating CSV or DB."""
    fiscal_months = get_fy_months(fiscal_year)
    valid_periods = set(get_required_headcount_periods(fiscal_year))
    valid_rows: list[dict[str, Any]] = []
    skipped = 0
    error_details: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    for index, row in enumerate(rows, start=2):
        row_number = row.get("_csv_row", index)
        try:
            row_number = int(row_number)
        except (TypeError, ValueError):
            row_number = index

        raw_cc = str(row.get("cc_code", "")).strip()
        raw_period = row.get("period", "")
        raw_staff = row.get("headcount_staff", "")
        raw_worker = row.get("headcount_worker", "")
        raw_male = row.get("headcount_male", "")
        raw_female = row.get("headcount_female", "")
        description = str(row.get("description", "") or "").strip()

        # Allow blank rows in template.
        if (
            not raw_cc
            and not str(raw_period).strip()
            and not str(raw_staff).strip()
            and not str(raw_worker).strip()
            and not str(raw_male).strip()
            and not str(raw_female).strip()
        ):
            skipped += 1
            continue

        cc_code = normalize_cc_code(raw_cc)
        if not cc_code:
            error_details.append(
                _make_validation_error(
                    row_number,
                    raw_cc,
                    raw_period,
                    "cc_code",
                    raw_cc,
                    "VALID_CC",
                    "Mã trung tâm chi phí bị trống hoặc không hợp lệ",
                )
            )
            continue
        if cc_code not in valid_cc_codes:
            error_details.append(
                _make_validation_error(
                    row_number,
                    raw_cc,
                    raw_period,
                    "cc_code",
                    raw_cc,
                    "VALID_CC",
                    "Mã trung tâm chi phí không có trong danh mục trung tâm chi phí",
                )
            )
            continue

        period = _normalize_period(raw_period, valid_periods, fiscal_months)
        if period is None:
            error_details.append(
                _make_validation_error(
                    row_number,
                    raw_cc,
                    raw_period,
                    "period",
                    raw_period,
                    "VALID_PERIOD",
                    "Kỳ không thuộc danh sách kỳ bắt buộc của năm tài chính",
                )
            )
            continue
        key = (cc_code, period)
        if key in seen_keys:
            error_details.append(
                _make_validation_error(
                    row_number,
                    raw_cc,
                    raw_period,
                    "cc_code/period",
                    f"{raw_cc}/{raw_period}",
                    "UNIQUE_CC_PERIOD",
                    "Mã trung tâm chi phí và kỳ nhập nhân sự thủ công bị trùng",
                )
            )
            continue
        seen_keys.add(key)

        staff, staff_error = _parse_blank_zero_headcount_int(
            row_number,
            row,
            "headcount_staff",
            "số nhân viên",
            blank_as_zero=blank_categories_as_zero,
        )
        worker, worker_error = _parse_blank_zero_headcount_int(
            row_number,
            row,
            "headcount_worker",
            "số công nhân",
            blank_as_zero=blank_categories_as_zero,
        )
        male, male_error = _parse_optional_headcount_int(row_number, row, "headcount_male", "số nam")
        female, female_error = _parse_optional_headcount_int(row_number, row, "headcount_female", "số nữ")
        row_errors = [error for error in (staff_error, worker_error, male_error, female_error) if error]
        if row_errors:
            error_details.extend(row_errors)
            continue

        assert staff is not None
        assert worker is not None
        headcount_all = staff + worker
        if male + female > headcount_all:
            error_details.append(
                _make_validation_error(
                    row_number,
                    raw_cc,
                    raw_period,
                    "headcount_male/headcount_female",
                    f"{raw_male}/{raw_female}",
                    "SUM_LE_TOTAL",
                    "Tổng số nam và nữ vượt quá tổng số nhân viên và công nhân",
                )
            )
            continue

        valid_rows.append(
            {
                "period": period,
                "cc_code": cc_code,
                "headcount_all": float(headcount_all),
                "headcount_staff": float(staff),
                "headcount_worker": float(worker),
                "headcount_male": float(male),
                "headcount_female": float(female),
                "description": description,
            }
        )

    return {
        "valid_rows": valid_rows,
        "skipped": skipped,
        "errors": len(error_details),
        "error_details": error_details,
    }


def validate_manual_bus_headcount_rows(
    rows: list[dict[str, Any]],
    valid_cc_codes: set[str],
) -> dict[str, Any]:
    """Validate scalar bus passenger rows without mutating DB."""
    valid_rows: list[dict[str, Any]] = []
    skipped = 0
    errors = 0
    error_details: list[dict[str, Any]] = []
    seen_cc: set[str] = set()

    for index, row in enumerate(rows, start=2):
        row_number = row.get("_csv_row", index)
        try:
            row_number = int(row_number)
        except (TypeError, ValueError):
            row_number = index
        overflow = [str(item).strip() for item in (row.get(None) or []) if str(item or "").strip()]
        if overflow:
            error_details.append(
                _make_validation_error(
                    row_number,
                    row.get("cc_code"),
                    "",
                    "extra_columns",
                    ", ".join(overflow),
                    "NO_EXTRA_COLUMNS",
                    f"Dòng {row_number}: có cột dư không khớp tiêu đề trong {BUS_DRIVER_FILENAME}",
                )
            )
            errors += 1
            continue
        raw_values = [str(row.get(col, "") or "").strip() for col in BUS_DRIVER_COLUMNS]
        if not any(raw_values):
            skipped += 1
            continue

        cc_code = normalize_cc_code(row.get("cc_code"))
        if not cc_code or cc_code not in valid_cc_codes:
            error_details.append(
                _make_validation_error(
                    row_number,
                    row.get("cc_code"),
                    "",
                    "cc_code",
                    row.get("cc_code"),
                    "VALID_CC",
                    "Mã trung tâm chi phí của xe đưa đón không hợp lệ hoặc không có trong danh mục",
                )
            )
            errors += 1
            continue
        if cc_code in seen_cc:
            error_details.append(
                _make_validation_error(
                    row_number,
                    row.get("cc_code"),
                    "",
                    "cc_code",
                    row.get("cc_code"),
                    "UNIQUE_CC",
                    "Mã trung tâm chi phí của xe đưa đón bị trùng",
                )
            )
            errors += 1
            continue

        expat_count = _parse_non_negative_int(row.get("bus_expat_count"))
        vietnamese_count = _parse_non_negative_int(row.get("bus_vietnamese_count"))
        if expat_count is None:
            error_details.append(
                _make_validation_error(
                    row_number,
                    row.get("cc_code"),
                    "",
                    "bus_expat_count",
                    row.get("bus_expat_count"),
                    "INTEGER_GTE_0",
                    "Số người nước ngoài đi xe đưa đón phải là số nguyên lớn hơn hoặc bằng 0",
                )
            )
            errors += 1
            continue
        if vietnamese_count is None:
            error_details.append(
                _make_validation_error(
                    row_number,
                    row.get("cc_code"),
                    "",
                    "bus_vietnamese_count",
                    row.get("bus_vietnamese_count"),
                    "INTEGER_GTE_0",
                    "Số người Việt Nam đi xe đưa đón phải là số nguyên lớn hơn hoặc bằng 0",
                )
            )
            errors += 1
            continue

        description = str(row.get("description", "") or "").strip()
        valid_rows.append(
            {
                "cc_code": cc_code,
                "bus_expat_count": float(expat_count),
                "bus_vietnamese_count": float(vietnamese_count),
                "description": description,
            }
        )
        seen_cc.add(cc_code)

    return {
        "valid_rows": valid_rows,
        "skipped": skipped,
        "errors": errors,
        "error_details": error_details,
    }


def _normalize_period(raw_period: Any, valid_periods: set[str], fiscal_months: list[str]) -> str | None:
    if raw_period is None:
        return None
    text = str(raw_period).strip()
    if text in valid_periods:
        return text

    # Accept MM for fiscal month label, map only to FY months.
    # Baseline previous March must be entered explicitly as YYYYMM to avoid
    # ambiguity with FY March.
    if text.isdigit() and 1 <= int(text) <= 12:
        month = int(text)
        for period in fiscal_months:
            if int(period[-2:]) == month:
                return period
    return None


def ensure_manual_headcount_template(source_dir: str, fiscal_year: int) -> str:
    """Create template file if not found. Returns the template path."""
    path = os.path.join(source_dir, TEMPLATE_FILENAME)
    if os.path.exists(path):
        return path

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(MANUAL_HEADCOUNT_COLUMNS)
    return path


def ensure_manual_bus_headcount_template(source_dir: str) -> str:
    """Create the scalar bus headcount driver template if not found."""
    path = os.path.join(source_dir, BUS_DRIVER_FILENAME)
    if os.path.exists(path):
        return path

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(BUS_DRIVER_COLUMNS)
    return path


def bus_headcount_csv_path(source_dir: str | None = None, *, base_dir: str | None = None) -> str:
    """Return the resolved path to the shared scalar bus headcount CSV."""
    search_dir = resolve_manual_headcount_source_dir(source_dir, base_dir=base_dir)
    return os.path.join(search_dir, BUS_DRIVER_FILENAME)


def _parse_bus_count_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0")
    if isinstance(value, int):
        if value >= 0:
            return value
        raise ValueError(f"{label} ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0")
    if isinstance(value, float):
        if math.isfinite(value) and value >= 0 and value.is_integer():
            return int(value)
        raise ValueError(f"{label} ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0")
    parsed = _parse_non_negative_int(value)
    if parsed is None:
        raise ValueError(f"{label} ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0")
    return parsed


def _run_with_permission_retry(
    operation: Callable[[], Any],
    *,
    csv_path: Path,
    retries: int = 5,
    retry_delay: float = 0.1,
) -> Any:
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            return operation()
        except PermissionError as exc:
            if attempt + 1 >= attempts:
                raise PermissionError(t("bus_csv_locked_error", path=str(csv_path))) from exc
            if retry_delay > 0:
                time.sleep(retry_delay * (attempt + 1))
    raise PermissionError(t("bus_csv_locked_error", path=str(csv_path)))


def _read_raw_bus_csv(
    csv_path: Path,
    *,
    retries: int = 3,
    retry_delay: float = 0.1,
) -> tuple[list[str], list[tuple[int, dict[str, Any]]]]:
    def _load() -> tuple[list[str] | None, list[tuple[int, dict[str, Any]]]]:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                return None, []
            fieldnames = list(reader.fieldnames)
            indexed_rows = [(row_number, dict(row)) for row_number, row in enumerate(reader, start=2)]
            return fieldnames, indexed_rows

    try:
        fieldnames, indexed_rows = _run_with_permission_retry(
            _load,
            csv_path=csv_path,
            retries=retries,
            retry_delay=retry_delay,
        )
    except (UnicodeError, csv.Error) as exc:
        raise ValueError(f"Kh\u00f4ng \u0111\u1ecdc \u0111\u01b0\u1ee3c t\u1ec7p xe bu\u00fdt '{csv_path.name}': {exc}") from exc

    if fieldnames is None:
        raise ValueError("Thi\u1ebfu d\u00f2ng ti\u00eau \u0111\u1ec1 c\u1ee7a t\u1ec7p nh\u00e2n s\u1ef1 xe \u0111\u01b0a \u0111\u00f3n")
    duplicate_cols = _duplicate_non_empty_headers(fieldnames)
    if duplicate_cols:
        raise ValueError(f"Trùng cột tiêu đề trong {BUS_DRIVER_FILENAME}: {', '.join(duplicate_cols)}")
    missing_cols = [col for col in BUS_DRIVER_COLUMNS if col not in fieldnames]
    if missing_cols:
        raise ValueError(f"Thi\u1ebfu c\u00e1c c\u1ed9t b\u1eaft bu\u1ed9c: {', '.join(missing_cols)}")
    return fieldnames, indexed_rows


def _duplicate_non_empty_headers(fieldnames: list[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: list[str] = []
    for col in fieldnames:
        cleaned = str(col or "").strip()
        if not cleaned:
            continue
        if cleaned in seen and cleaned not in duplicates:
            duplicates.append(cleaned)
        seen.add(cleaned)
    return duplicates


def _is_blank_bus_csv_row(row: dict[str, Any]) -> bool:
    for key, value in row.items():
        if key is None:
            if any(str(item or "").strip() for item in (value or [])):
                return False
        elif str(value or "").strip():
            return False
    return True


def read_bus_headcount_csv(
    source_dir: str | None = None,
    *,
    base_dir: str | None = None,
    retries: int = 3,
    retry_delay: float = 0.1,
) -> dict[str, dict[str, Any]]:
    """Read validated scalar bus passenger records without creating the CSV on disk."""
    csv_path = Path(bus_headcount_csv_path(source_dir, base_dir=base_dir))
    if not csv_path.exists():
        return {}
    if csv_path.is_dir():
        raise ValueError(f"\u0110\u01b0\u1eddng d\u1eabn t\u1ec7p xe bu\u00fdt l\u00e0 th\u01b0 m\u1ee5c: {csv_path}")

    _fieldnames, indexed_rows = _read_raw_bus_csv(csv_path, retries=retries, retry_delay=retry_delay)
    records: dict[str, dict[str, Any]] = {}
    for row_number, row in indexed_rows:
        if _is_blank_bus_csv_row(row):
            continue
        overflow = [str(item).strip() for item in (row.get(None) or []) if str(item or "").strip()]
        if overflow:
            raise ValueError(
                f"D\u00f2ng {row_number}: c\u00f3 c\u1ed9t d\u01b0 kh\u00f4ng kh\u1edbp ti\u00eau \u0111\u1ec1 trong {BUS_DRIVER_FILENAME}"
            )
        cc_code = normalize_cc_code(row.get("cc_code"))
        if not cc_code:
            raise ValueError(
                f"D\u00f2ng {row_number}: m\u00e3 trung t\u00e2m chi ph\u00ed kh\u00f4ng h\u1ee3p l\u1ec7 trong {BUS_DRIVER_FILENAME}"
            )
        if cc_code in records:
            raise ValueError(
                f"D\u00f2ng {row_number}: m\u00e3 trung t\u00e2m chi ph\u00ed {cc_code} b\u1ecb tr\u00f9ng trong {BUS_DRIVER_FILENAME}"
            )
        expat_count = _parse_non_negative_int(row.get("bus_expat_count"))
        if expat_count is None:
            raise ValueError(
                f"D\u00f2ng {row_number} ({cc_code}): s\u1ed1 ng\u01b0\u1eddi n\u01b0\u1edbc ngo\u00e0i \u0111i xe \u0111\u01b0a \u0111\u00f3n ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0"
            )
        vietnamese_count = _parse_non_negative_int(row.get("bus_vietnamese_count"))
        if vietnamese_count is None:
            raise ValueError(
                f"D\u00f2ng {row_number} ({cc_code}): s\u1ed1 ng\u01b0\u1eddi Vi\u1ec7t Nam \u0111i xe \u0111\u01b0a \u0111\u00f3n ph\u1ea3i l\u00e0 s\u1ed1 nguy\u00ean l\u1edbn h\u01a1n ho\u1eb7c b\u1eb1ng 0"
            )
        records[cc_code] = {
            "cc_code": cc_code,
            "bus_expat_count": float(expat_count),
            "bus_vietnamese_count": float(vietnamese_count),
            "description": str(row.get("description", "") or "").strip(),
        }
    return records


def resolve_bus_headcount_record(
    csv_row: dict[str, Any] | None,
    db_row: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str]:
    """Select the effective bus driver record with shared CSV taking precedence over local DB."""
    if csv_row is not None:
        return dict(csv_row), "csv"
    if db_row is not None:
        return dict(db_row), "db"
    return None, "none"


def upsert_bus_headcount_csv(
    source_dir: str | None,
    cc_code: Any,
    bus_expat_count: Any,
    bus_vietnamese_count: Any,
    description: str = "",
    *,
    base_dir: str | None = None,
    retries: int = 5,
    retry_delay: float = 0.1,
) -> str:
    """Atomically upsert one CC row in bus_headcount_manual.csv preserving BOM, header, and peers."""
    cc_key = normalize_cc_code(cc_code)
    if not cc_key:
        raise ValueError("Ph\u1ea3i cung c\u1ea5p m\u00e3 trung t\u00e2m chi ph\u00ed h\u1ee3p l\u1ec7")
    expat_int = _parse_bus_count_int(bus_expat_count, "S\u1ed1 ng\u01b0\u1eddi n\u01b0\u1edbc ngo\u00e0i \u0111i xe \u0111\u01b0a \u0111\u00f3n")
    vietnamese_int = _parse_bus_count_int(bus_vietnamese_count, "S\u1ed1 ng\u01b0\u1eddi Vi\u1ec7t Nam \u0111i xe \u0111\u01b0a \u0111\u00f3n")
    desc_text = str(description or "").strip()

    search_dir = resolve_manual_headcount_source_dir(source_dir, base_dir=base_dir)
    os.makedirs(search_dir, exist_ok=True)
    csv_path = Path(search_dir) / BUS_DRIVER_FILENAME
    if csv_path.is_dir():
        raise ValueError(f"\u0110\u01b0\u1eddng d\u1eabn t\u1ec7p xe bu\u00fdt l\u00e0 th\u01b0 m\u1ee5c: {csv_path}")

    if csv_path.exists():
        fieldnames, indexed_rows = _read_raw_bus_csv(csv_path, retries=retries, retry_delay=retry_delay)
    else:
        fieldnames, indexed_rows = list(BUS_DRIVER_COLUMNS), []

    updated_rows: list[dict[str, str]] = []
    seen_ccs: set[str] = set()
    matched = False
    for row_number, row in indexed_rows:
        if _is_blank_bus_csv_row(row):
            continue
        overflow = [str(item).strip() for item in (row.get(None) or []) if str(item or "").strip()]
        if overflow:
            raise ValueError(
                f"D\u00f2ng {row_number}: c\u00f3 c\u1ed9t d\u01b0 kh\u00f4ng kh\u1edbp ti\u00eau \u0111\u1ec1 trong {BUS_DRIVER_FILENAME}"
            )
        clean_row = {col: "" if row.get(col) is None else str(row.get(col)) for col in fieldnames}
        row_cc = normalize_cc_code(clean_row.get("cc_code"))
        if not row_cc:
            raise ValueError(
                f"Dòng {row_number}: mã trung tâm chi phí không hợp lệ trong {BUS_DRIVER_FILENAME}"
            )
        if row_cc in seen_ccs:
            raise ValueError(
                f"Dòng {row_number}: mã trung tâm chi phí {row_cc} bị trùng trong {BUS_DRIVER_FILENAME}"
            )
        seen_ccs.add(row_cc)
        if row_cc == cc_key:
            clean_row["cc_code"] = cc_key
            clean_row["bus_expat_count"] = str(expat_int)
            clean_row["bus_vietnamese_count"] = str(vietnamese_int)
            clean_row["description"] = desc_text
            matched = True
        updated_rows.append(clean_row)

    if not matched:
        new_row = {col: "" for col in fieldnames}
        new_row.update(
            {
                "cc_code": cc_key,
                "bus_expat_count": str(expat_int),
                "bus_vietnamese_count": str(vietnamese_int),
                "description": desc_text,
            }
        )
        updated_rows.append(new_row)

    fd, temporary_path = _run_with_permission_retry(
        lambda: tempfile.mkstemp(
            prefix=f".{BUS_DRIVER_FILENAME}.",
            suffix=".tmp",
            dir=search_dir,
        ),
        csv_path=csv_path,
        retries=retries,
        retry_delay=retry_delay,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(updated_rows)
            handle.flush()
            os.fsync(handle.fileno())
        _run_with_permission_retry(
            lambda: os.replace(temporary_path, csv_path),
            csv_path=csv_path,
            retries=retries,
            retry_delay=retry_delay,
        )
    except Exception:
        try:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
        except OSError:
            pass
        raise
    return str(csv_path)


def quarantine_manual_headcount_rows(
    conn: sqlite3.Connection,
    source_dir: str,
    cc_code: str,
    periods: list[str],
    quarantine_path: str,
    reason: str,
    quarantined_at: str | None = None,
    base_dir: str | None = None,
) -> dict[str, int | str]:
    """Quarantine and remove explicit manual headcount rows by exact CC/period keys."""
    search_dir = resolve_manual_headcount_source_dir(source_dir, base_dir=base_dir)
    csv_path = Path(search_dir) / TEMPLATE_FILENAME
    period_keys = {str(period).strip() for period in periods if str(period).strip()}
    cc_key = normalize_cc_code(cc_code)
    if not cc_key:
        raise ValueError("Phải cung cấp mã trung tâm chi phí")
    if not period_keys:
        raise ValueError("Phải cung cấp ít nhất một kỳ")
    if not csv_path.exists():
        raise FileNotFoundError(csv_path)

    timestamp = quarantined_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or MANUAL_HEADCOUNT_COLUMNS)
        rows = list(reader)

    kept_rows: list[dict[str, Any]] = []
    quarantine_rows: list[dict[str, str]] = []
    csv_rows_removed = 0
    for row in rows:
        row_cc = normalize_cc_code(row.get("cc_code"))
        row_period = str(row.get("period", "") or "").strip()
        should_remove = row_cc == cc_key and row_period in period_keys
        if not should_remove:
            kept_rows.append(row)
            continue

        csv_rows_removed += 1
        description = str(row.get("description", "") or "").strip()
        for driver_type, column in (
            ("headcount_staff", "headcount_staff"),
            ("headcount_worker", "headcount_worker"),
        ):
            value = str(row.get(column, "") or "").strip()
            if not _has_value(value):
                continue
            quarantine_rows.append(
                {
                    "cost_center": cc_key,
                    "period": row_period,
                    "driver_type": driver_type,
                    "value": value,
                    "old_source": "manual",
                    "old_description": description,
                    "quarantine_reason": reason,
                    "quarantined_at": timestamp,
                }
            )

    if quarantine_rows:
        quarantine_file = Path(quarantine_path)
        quarantine_file.parent.mkdir(parents=True, exist_ok=True)
        quarantine_exists = quarantine_file.exists()
        with quarantine_file.open("a", encoding="utf-8-sig", newline="") as f:
            fieldnames_quarantine = [
                "cost_center",
                "period",
                "driver_type",
                "value",
                "old_source",
                "old_description",
                "quarantine_reason",
                "quarantined_at",
            ]
            writer = csv.DictWriter(f, fieldnames=fieldnames_quarantine)
            if not quarantine_exists:
                writer.writeheader()
            writer.writerows(quarantine_rows)

    if csv_rows_removed:
        tmp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(kept_rows)
        tmp_path.replace(csv_path)

    placeholders = ",".join("?" for _ in sorted(period_keys))
    params = [cc_key, *sorted(period_keys)]
    cursor = conn.cursor()
    cursor.execute(
        f"""
        DELETE FROM fact_monthly_headcount
        WHERE source = 'manual'
          AND CAST(cc_code AS TEXT) = ?
          AND period IN ({placeholders})
        """,
        params,
    )
    conn.commit()

    return {
        "csv_path": str(csv_path),
        "quarantine_path": quarantine_path,
        "csv_rows_removed": csv_rows_removed,
        "logical_values_quarantined": len(quarantine_rows),
        "db_rows_deleted": int(cursor.rowcount if cursor.rowcount is not None else 0),
    }


def parse_manual_headcount(
    conn: sqlite3.Connection,
    source_dir: str | None = None,
    base_dir: str | None = None,
) -> dict[str, int | str]:
    """Load manual headcount from CSV and write to fact_monthly_headcount source='manual'."""
    fy_row = conn.execute("SELECT value FROM sys_params WHERE key='fiscal_year'").fetchone()
    if not fy_row:
        raise ValueError("Thiếu năm tài chính trong dữ liệu lần chạy; không được tự mặc định FY2027.")
    fiscal_year = int(str(fy_row[0]).upper().replace("FY", "").strip())

    search_dir = resolve_manual_headcount_source_dir(source_dir, base_dir=base_dir)
    os.makedirs(search_dir, exist_ok=True)
    template_path = ensure_manual_headcount_template(search_dir, fiscal_year)
    if not os.path.exists(template_path):
        return {"inserted": 0, "skipped": 0, "errors": 0, "template_path": template_path}

    valid_cc_codes = {str(row[0]).strip() for row in conn.execute("SELECT code FROM dim_cost_centers").fetchall() if row[0] is not None}
    bus_template_path = ensure_manual_bus_headcount_template(search_dir)

    with open(template_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            return {
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "template_path": template_path,
                "error_details": [
                    _make_validation_error(
                        None, "", "", "header", "", "REQUIRED_COLUMNS",
                        "Thiếu dòng tiêu đề của tệp nhân sự thủ công",
                    )
                ],
            }

        missing_cols = [c for c in REQUIRED_COLUMNS if c not in reader.fieldnames]
        if missing_cols:
            message = f"Thiếu các cột bắt buộc: {', '.join(missing_cols)}"
            return {
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "template_path": template_path,
                "error_message": message,
                "error_details": [
                    _make_validation_error(
                        None,
                        "",
                        "",
                        "header",
                        ", ".join(missing_cols),
                        "REQUIRED_COLUMNS",
                        message,
                    )
                ],
            }

        csv_rows: list[dict[str, Any]] = []
        for row_number, row in enumerate(reader, start=2):
            row["_csv_row"] = row_number
            csv_rows.append(row)

    with open(bus_template_path, "r", encoding="utf-8-sig", newline="") as f:
        bus_reader = csv.DictReader(f)
        if bus_reader.fieldnames is None:
            return {
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "template_path": template_path,
                "error_details": [
                    _make_validation_error(
                        None, "", "", "header", "", "REQUIRED_COLUMNS",
                        "Thiếu dòng tiêu đề của tệp nhân sự xe đưa đón",
                    )
                ],
                "bus_inserted": 0,
                "bus_errors": 1,
                "bus_template_path": bus_template_path,
            }
        duplicate_bus_cols = _duplicate_non_empty_headers(list(bus_reader.fieldnames))
        if duplicate_bus_cols:
            message = f"Trùng cột tiêu đề trong {BUS_DRIVER_FILENAME}: {', '.join(duplicate_bus_cols)}"
            return {
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "template_path": template_path,
                "error_message": message,
                "error_details": [
                    _make_validation_error(
                        None,
                        "",
                        "",
                        "header",
                        ", ".join(duplicate_bus_cols),
                        "UNIQUE_COLUMNS",
                        message,
                    )
                ],
                "bus_inserted": 0,
                "bus_errors": 1,
                "bus_template_path": bus_template_path,
            }
        missing_bus_cols = [c for c in BUS_DRIVER_COLUMNS if c not in bus_reader.fieldnames]
        if missing_bus_cols:
            message = f"Thiếu các cột bắt buộc: {', '.join(missing_bus_cols)}"
            return {
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "template_path": template_path,
                "error_message": message,
                "error_details": [
                    _make_validation_error(
                        None,
                        "",
                        "",
                        "header",
                        ", ".join(missing_bus_cols),
                        "REQUIRED_COLUMNS",
                        message,
                    )
                ],
                "bus_inserted": 0,
                "bus_errors": 1,
                "bus_template_path": bus_template_path,
            }
        bus_rows: list[dict[str, Any]] = []
        for row_number, row in enumerate(bus_reader, start=2):
            row["_csv_row"] = row_number
            bus_rows.append(row)

    validation = validate_manual_headcount_rows(
        csv_rows,
        valid_cc_codes,
        fiscal_year,
        blank_categories_as_zero=True,
    )
    bus_result = validate_manual_bus_headcount_rows(bus_rows, valid_cc_codes)
    error_details = list(validation.get("error_details", []))
    error_details.extend(bus_result.get("error_details", []))
    total_errors = int(validation.get("errors", 0)) + int(bus_result.get("errors", 0))
    if total_errors:
        return {
            "inserted": 0,
            "skipped": int(validation.get("skipped", 0)),
            "errors": total_errors,
            "template_path": template_path,
            "error_details": error_details,
            "bus_inserted": 0,
            "bus_errors": int(bus_result.get("errors", 0)),
            "bus_template_path": str(bus_template_path),
        }

    cursor = conn.cursor()
    cursor.execute("DELETE FROM fact_monthly_headcount WHERE source = 'manual'")
    cursor.execute("DELETE FROM fact_bus_headcount_drivers WHERE source = 'manual'")

    inserted = 0
    supplemental_only = 0
    for row in validation["valid_rows"]:
        has_department_plan = conn.execute(
            """
            SELECT 1 FROM fact_monthly_headcount
            WHERE CAST(cc_code AS TEXT)=? AND period=? AND source='department_plan'
            LIMIT 1
            """,
            (str(row["cc_code"]), str(row["period"])),
        ).fetchone() is not None
        headcount_all = 0 if has_department_plan else row["headcount_all"]
        headcount_staff = 0 if has_department_plan else row["headcount_staff"]
        headcount_worker = 0 if has_department_plan else row["headcount_worker"]
        description = row["description"]
        if has_department_plan:
            supplemental_only += 1
        cursor.execute(
            """
            INSERT INTO fact_monthly_headcount
            (
                period, cc_code, headcount_all, headcount_staff, headcount_worker,
                headcount_male, headcount_female, source, description
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?)
            ON CONFLICT(period, cc_code, source) DO UPDATE SET
                headcount_all = excluded.headcount_all,
                headcount_staff = excluded.headcount_staff,
                headcount_worker = excluded.headcount_worker,
                headcount_male = excluded.headcount_male,
                headcount_female = excluded.headcount_female,
                description = excluded.description
            """,
            (
                row["period"],
                row["cc_code"],
                headcount_all,
                headcount_staff,
                headcount_worker,
                row["headcount_male"],
                row["headcount_female"],
                description,
            ),
        )
        inserted += 1

    bus_inserted = 0
    for row in bus_result["valid_rows"]:
        cursor.execute(
            """
            INSERT INTO fact_bus_headcount_drivers
            (cc_code, fiscal_year, bus_expat_count, bus_vietnamese_count, source, description)
            VALUES (?, ?, ?, ?, 'manual', ?)
            ON CONFLICT(cc_code) DO UPDATE SET
                fiscal_year = excluded.fiscal_year,
                bus_expat_count = excluded.bus_expat_count,
                bus_vietnamese_count = excluded.bus_vietnamese_count,
                source = excluded.source,
                description = excluded.description
            """,
            (row["cc_code"], fiscal_year, row["bus_expat_count"], row["bus_vietnamese_count"], row["description"]),
        )
        bus_inserted += 1

    conn.commit()
    return {
        "inserted": inserted,
        "skipped": int(validation.get("skipped", 0)),
        "errors": 0,
        "template_path": template_path,
        "error_details": error_details,
        "bus_inserted": bus_inserted,
        "bus_errors": 0,
        "bus_template_path": str(bus_template_path),
        "supplemental_only": supplemental_only,
    }
