"""Ứng dụng giao diện chính của MP2027 Manager."""

import logging
import csv
import hashlib
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unicodedata
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import openpyxl

LOGGER = logging.getLogger(__name__)


def _default_fiscal_year(today: datetime | None = None) -> int:
    """Company FY ends in March: Apr-Dec belongs to the following FY."""
    current = today or datetime.now()
    return current.year + 1 if current.month >= 4 else current.year


def _truncate_middle_path(path: object, max_len: int = 58) -> str:
    """Shorten a long file path using a middle ellipsis while preserving root and filename."""
    text = str(path or "").strip()
    if len(text) <= max_len or max_len < 12:
        return text
    head_len = max(6, int((max_len - 1) * 0.38))
    tail_len = max(5, max_len - 1 - head_len)
    return f"{text[:head_len]}…{text[-tail_len:]}"


def _filter_cost_center_choices(choices, query: str) -> list[str]:
    """Filter visible CC choices without mutating the source selection list."""
    normalized_query = "".join(
        character
        for character in unicodedata.normalize("NFKD", str(query or "").casefold())
        if not unicodedata.combining(character)
    ).strip()
    if not normalized_query:
        return list(choices)

    def searchable(choice: object) -> str:
        return "".join(
            character
            for character in unicodedata.normalize("NFKD", str(choice).casefold())
            if not unicodedata.combining(character)
        )

    return [str(choice) for choice in choices if normalized_query in searchable(choice)]

def resource_path(relative_path):
    """Get absolute path to resource, works for dev and for PyInstaller"""
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runtime business paths are rooted here. In source mode this is the repository;
# packaged startup may switch it to a writable per-user project directory.
BASE_DIR = APP_DIR

if APP_DIR not in sys.path:
    sys.path.append(APP_DIR)


def _copy_missing_tree(source_dir: str, target_dir: str) -> None:
    from src.services.runtime_health import copy_missing_tree

    copy_missing_tree(source_dir, target_dir)


def _directory_is_writable(path: str) -> bool:
    """Return whether *path* can host mutable portable project data."""
    from src.services.runtime_health import directory_is_writable

    return directory_is_writable(path)


def _packaged_project_root(app_dir: str, *, local_app_data: str | None = None) -> str:
    """Choose stable data storage independently from versioned application files."""
    from src.services.runtime_health import packaged_project_root

    return packaged_project_root(
        app_dir,
        local_app_data=local_app_data,
        writable_check=_directory_is_writable,
    )


def _ensure_external_runtime_data(*, local_app_data: str | None = None) -> str:
    """Seed editable bundled data into a stable writable project directory."""
    global BASE_DIR
    from src.services.runtime_health import ensure_external_runtime_data

    BASE_DIR = ensure_external_runtime_data(
        APP_DIR,
        resource_path("."),
        frozen=bool(getattr(sys, "frozen", False)),
        local_app_data=local_app_data,
        writable_check=_directory_is_writable,
    )
    return BASE_DIR


# Bundled data remains immutable seed material. Business data is resolved through
# project.json in BASE_DIR and is never written inside PyInstaller's _internal.

from src.db.loader import load_all, load_cost_centers
from src.db.migrations import CURRENT_SCHEMA_VERSION
from src.db.schema import create_schema, get_connection
from src.services.app_logging import configure_file_logging, log_tk_callback_error
from src.services.app_updates import (
    application_install_root,
    install_runtime_application_update,
    launch_activated_update,
)
from src.services.update_delivery import (
    UpdateDeliveryError,
    check_update_source,
    current_release_version,
    discover_available_update,
    fetch_update_candidate,
    load_update_config,
    validate_update_source,
)
from src.services.content_packs import (
    ContentPackError,
    install_runtime_content_pack,
    load_runtime_content_rules,
)
from src.services.headcount_source_importer import (
    assess_headcount_time_source_coverage,
    cleanup_headcount_truth,
    count_headcount_truth_rows,
    import_headcount_time_sources,
    review_headcount_time_sources,
)
from src.services.manual_staffing_overrides import (
    copy_missing_baselines_from_april,
    find_missing_baseline_ccs,
)
from src.services.fiscal_run import (
    annual_default_paths,
    create_fiscal_run_context,
    preflight_fiscal_run,
    resolve_uniform_policy_path,
)
from src.services.preflight_cache import cached_preflight_fiscal_run, get_cached_preflight
from src.services.project_config import (
    ProjectConfig,
    discover_or_create_project,
    parse_fiscal_year as _parse_valid_fiscal_year,
    remember_last_project,
    remember_ui_language,
    read_ui_language,
)
from src.services.i18n import (
    t,
    get_current_language,
    set_current_language,
    get_language_name,
    get_language_code,
    translation_key_for_text,
)
from src.services.user_guide_content import (
    USER_GUIDE_VI,
)
from src.services.operations_ai_provider import CagentProviderPolicy, load_cagent_provider_policy_from_env
from src.ui.operations_assistant import OperationsBusinessChatDialog
from src.services.template_confirmation import inspect_form
from src.services.batch_publication import publish_selected_cc_batch
from src.services.run_history import OutputPublicationLockedError
from src.parsers.manual_event_drivers import ensure_manual_event_drivers_template
from src.parsers.manual_headcount import (
    BUS_DRIVER_COLUMNS,
)
from src.ui.event_driver_editor import EventDriverEditorMixin
from src.ui.headcount_editor import HeadcountEditorMixin
from src.ui.main_layout import MainLayoutMixin
from src.ui.row_order_editors import RowOrderEditorsMixin
from src.ui.run_history_window import RunHistoryWindowMixin
from src.ui.user_guide_window import UserGuideWindowMixin
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    bind_mousewheel_to_canvas,
    enable_window_minmax_buttons,
    place_window_in_work_area,
    transfer_modal_grab,
)
from src.utils.excel_helpers import (
    find_form_template_structure_issues,
    find_hub_sheet_name,
    read_exchange_rate_from_form,
    validate_exchange_rate,
)
from src.utils.source_manifest import (
    CATEGORY_DISPLAY_NAMES,
)


def _annual_template_path(fiscal_year: int) -> str:
    return os.path.join(BASE_DIR, "docs", f"MP{int(fiscal_year)}", "FORM.xlsx")


def _annual_source_dir(fiscal_year: int) -> str:
    return os.path.join(BASE_DIR, "docs", f"MP{int(fiscal_year)}")


def _annual_headcount_source_dir(fiscal_year: int) -> str:
    annual_dir = os.path.join(BASE_DIR, "raw", f"FY{int(fiscal_year)}")
    if int(fiscal_year) == 2027:
        has_workbook = os.path.isdir(annual_dir) and any(
            name.lower().endswith((".xls", ".xlsx", ".xlsm"))
            for name in os.listdir(annual_dir)
        )
        if not has_workbook:
            return os.path.join(BASE_DIR, "raw")
    return annual_dir


def _annual_manual_input_store(fiscal_year: int) -> str:
    """Editable staffing overrides are isolated by FY, never shared mp2027.db."""
    path = annual_default_paths(int(fiscal_year), BASE_DIR)["manual_input_store"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _format_manual_special_legacy_starts(starts: dict[str, int]) -> str:
    return ", ".join(f"{cc}:{row}" for cc, row in sorted(starts.items()))


def _parse_manual_special_legacy_starts(text: str) -> dict[str, int]:
    starts: dict[str, int] = {}
    for fragment in str(text or "").split(","):
        item = fragment.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(t("manual_special_legacy_start_invalid", value=item))
        cc_code, raw_row = (part.strip() for part in item.split(":", 1))
        try:
            row = int(raw_row)
        except ValueError as exc:
            raise ValueError(t("manual_special_legacy_start_invalid", value=item)) from exc
        if not cc_code or row < 1:
            raise ValueError(t("manual_special_legacy_start_invalid", value=item))
        starts[cc_code] = row
    return starts


def _default_template_path(fiscal_year: int = 2027) -> str:
    external_template = _annual_template_path(fiscal_year)
    if os.path.exists(external_template):
        return external_template
    if int(fiscal_year) == 2027:
        packaged_template = resource_path(os.path.join("docs", "MP2027", "FORM.xlsx"))
        if os.path.exists(packaged_template):
            return packaged_template
    return external_template


FORM_SYSTEM_ACCOUNT_CODES = {5005246282, 6005146628, 6005146542}


def _external_template_path(fiscal_year: int = 2027) -> str:
    return _annual_template_path(fiscal_year)


def _external_source_dir(fiscal_year: int = 2027) -> str:
    return _annual_source_dir(fiscal_year)


def _is_under_internal(path: str) -> bool:
    if not path:
        return False
    try:
        absolute_path = os.path.abspath(path)
        internal_dir = os.path.abspath(os.path.join(BASE_DIR, "_internal"))
        return os.path.commonpath([absolute_path, internal_dir]) == internal_dir
    except (OSError, ValueError):
        return False


def _validate_selected_template(path: str, fiscal_year: int = 2027) -> str | None:
    from src.utils.template_resolver import (
        iter_template_workbooks,
        resolve_master_template_file,
        scan_template_directory,
    )

    external_template = _external_template_path(fiscal_year)
    if os.path.isdir(path):
        if _is_under_internal(path) and os.path.exists(external_template):
            return t("err_template_in_internal", template=external_template)
        if not iter_template_workbooks(path):
            return "Thư mục mẫu FORM không có tệp .xlsx nào."
        cc_map, duplicates, _missing_cc = scan_template_directory(path)
        if duplicates:
            details = "; ".join(f"{cc}: {', '.join(names)}" for cc, names in list(duplicates.items())[:5])
            return f"Thư mục mẫu FORM có nhiều tệp trùng mã phòng tại ô B5: {details}."
        if not cc_map:
            return "Thư mục mẫu FORM không có tệp 各予定 nào ghi mã phòng hợp lệ tại ô B5."
        target_file = resolve_master_template_file(path)
    else:
        if not os.path.isfile(path):
            return t("err_template_not_found", template=external_template)
        if _is_legacy_root_template(path):
            return t("err_template_legacy_root", template=external_template)
        if _is_under_internal(path) and os.path.exists(external_template):
            return t("err_template_in_internal", template=external_template)
        target_file = path
    try:
        workbook = openpyxl.load_workbook(target_file, read_only=True, data_only=False)
    except Exception:
        return t("err_template_open_failed", template=external_template)
    try:
        try:
            find_hub_sheet_name(workbook)
        except Exception:
            return t("err_template_no_hub_sheet", template=external_template)
        structure_issues = find_form_template_structure_issues(workbook)
        if structure_issues:
            return (
                f"{t('invalid_form_structure_msg')}\n\n"
                + "\n".join(f"- {item}" for item in structure_issues)
            )
    finally:
        workbook.close()
    return None

def _validate_selected_source_dir(path: str, fiscal_year: int = 2027) -> str | None:
    external_source = _external_source_dir(fiscal_year)
    if not os.path.isdir(path):
        return t("err_source_dir_not_found", source=external_source)
    if _is_under_internal(path) and os.path.isdir(external_source):
        return t("err_source_dir_in_internal", source=external_source)
    return None


def _is_missing_baseline_error(error) -> bool:
    """Return True for both current preflight and legacy baseline error formats."""
    text = str(error or "").lower()
    return (
        "chưa có tổng số người tháng" in text
        or ("thiếu dữ liệu nhân sự/thời gian bắt buộc" in text and "baseline t3" in text)
    )


def _pipeline_failure_summary(output_lines: list[str], return_code: int) -> str:
    """Keep full subprocess output in the log while returning its final error block."""
    error_start = None
    for index in range(len(output_lines) - 1, -1, -1):
        if output_lines[index].strip().startswith("LỖI:"):
            error_start = index
            break
    if error_start is not None:
        error_lines = [
            line.strip()
            for line in output_lines[error_start:]
            if line.strip() and "chi tiết kỹ thuật đã được ẩn" not in line.lower()
        ]
        if error_lines:
            error_lines[0] = error_lines[0].removeprefix("LỖI:").strip()
            return "\n".join(error_lines)
    for line in reversed(output_lines):
        text = line.strip()
        if text and "chi tiết kỹ thuật đã được ẩn" not in text.lower():
            return text
    return t("pipeline_terminated_log", code=return_code)


def _headcount_coverage_error_message(fiscal_year: int, coverage: dict) -> str:
    """Make a selected-CC staffing coverage gap clear to a non-technical user."""
    missing = ", ".join(coverage.get("missing_cc_codes", ())) or t("hc_val_unknown")
    available_codes = tuple(coverage.get("available_cc_codes", ()))
    available = ", ".join(available_codes) if available_codes else t("hc_val_none")
    return t(
        "err_headcount_coverage",
        fiscal_year=fiscal_year,
        missing=missing,
        available=available,
    )


def _failed_run_database_from_output(
    output_lines: list[str], history_root: str, fiscal_year: int
) -> str | None:
    """Resolve the exact immutable run DB named by the subprocess traceback."""
    marker = "Chi tiết lỗi đã lưu:"
    expected_root = os.path.realpath(os.path.join(history_root, f"FY{int(fiscal_year)}"))
    for line in reversed(output_lines):
        if marker not in line:
            continue
        trace_path = line.split(marker, 1)[1].strip()
        candidate = os.path.realpath(
            os.path.join(os.path.dirname(os.path.dirname(trace_path)), "run.db")
        )
        try:
            inside_expected_root = os.path.commonpath([expected_root, candidate]) == expected_root
        except ValueError:
            inside_expected_root = False
        if inside_expected_root and os.path.isfile(candidate):
            return candidate
    return None


def _friendly_error_message(error) -> str:
    text = str(error or "").strip()
    lower_text = text.lower()
    external_template = _external_template_path()

    if isinstance(error, OutputPublicationLockedError):
        if error.locked_files:
            return t(
                "err_output_files_locked",
                files="\n".join(f"• {name}" for name in error.locked_files),
            )
        return t("err_output_folder_locked", folder=error.source_path)
    if "windows đang khóa" in lower_text:
        return text

    if "chưa có tổng số người tháng" in lower_text or "missing total headcount for month" in lower_text:
        issue_lines = [
            line[2:].strip()
            for line in text.splitlines()
            if line.strip().startswith("- ") and ("chưa có tổng số người tháng" in line.lower() or "missing total headcount" in line.lower())
        ]
        details = "\n".join(f"• {line}" for line in issue_lines)
        if not details:
            details = text
        return t("err_missing_headcount_for_report", details=details)

    if "unable to locate system cost row" in lower_text or "không tìm thấy dòng system cost" in lower_text or "chi phí hệ thống" in lower_text:
        return t("err_system_cost_row_not_found", template=external_template)

    if "unable to resolve kdc system cost account" in lower_text or "không xác định được tài khoản system cost" in lower_text:
        return t("err_system_cost_account_unresolved")

    if "form template not found" in lower_text or "không tìm thấy tệp mẫu form" in lower_text:
        return t("err_form_template_not_found", template=external_template)

    if "missing the mp detail sheet" in lower_text or "không có sheet chi tiết mp" in lower_text or "không có trang tính chi tiết mp" in lower_text:
        return t("err_missing_mp_detail_sheet", template=external_template)

    if "malformed or empty" in lower_text or "sai định dạng hoặc rỗng" in lower_text:
        return t("err_form_malformed_or_empty", template=external_template)

    if "append rows prepared" in lower_text or "dòng trống để ghi thêm" in lower_text or "không còn đủ dòng trống" in lower_text:
        return t("err_form_no_append_rows")

    if "permission denied" in lower_text or "access is denied" in lower_text or "đang được mở" in lower_text or "bị hạn chế quyền truy cập" in lower_text:
        return t("err_permission_denied")

    if "database is locked" in lower_text or "database locked" in lower_text or ("sqlite" in lower_text and "locked" in lower_text) or "đang bị khóa" in lower_text:
        return t("err_database_locked")

    if "fixed-assets" in lower_text or "tài sản cố định" in lower_text:
        if "missing authoritative exchange_rate" in lower_text or "tỷ giá" in lower_text or "thiếu tỷ giá" in lower_text:
            return t("err_fa_missing_rate")
        if "no recognizable current source sheet" in lower_text or "không chứa trang tính nguồn" in lower_text:
            return t("err_fa_no_sheet")

    if "must not overwrite" in lower_text or "không được ghi đè" in lower_text or "trùng với tệp dữ liệu nguồn" in lower_text:
        return t("err_must_not_overwrite")

    if "not found" in lower_text or "no such file" in lower_text or "không tìm thấy tệp hoặc thư mục" in lower_text:
        return t("err_file_or_dir_not_found")

    action_keywords = ("cách xử lý:", "hướng dẫn:", "対処方法:", "action:")
    if any(k in lower_text for k in action_keywords):
        return text

    if text:
        custom_action = t("err_custom_action")
        return f"{text}\n\n{custom_action}"

    return t("err_general_prefix", text=text) + "\n\n" + t("err_general_action")


def _uniform_policy_warning(issue) -> str | None:
    """Render the hidden uniform-policy dependency as a user action, not raw diagnostics."""
    category = str(getattr(issue, "category", ""))
    if category not in {"uniform_policy", "form_uniform_master"}:
        return None

    filename = os.path.basename(str(getattr(issue, "path", "") or "")) or t("preflight_no_file")
    reason = str(getattr(issue, "reason", "") or "")
    code = str(getattr(issue, "code", "") or "")
    normalized_reason = reason.casefold()

    if category == "form_uniform_master" and "cột bị trùng" in normalized_reason:
        duplicate_headers = reason.partition(":")[2].strip() or reason
        return t(
            "preflight_uniform_duplicate_warning",
            filename=filename,
            headers=duplicate_headers,
        )

    if code == "UNIFORM_CC_PARTIAL_COVERAGE":
        return (
            f"{reason}\n"
            "Cách xử lý: Bấm Không để mở “Quy định đồng phục” và tick 〇 bổ sung cho phòng mới, "
            "hoặc bấm Có để bỏ qua riêng các phòng chưa cấu hình."
        )
    if code == "MISSING_SOURCE" or not str(getattr(issue, "path", "") or "").strip():
        return t("preflight_uniform_not_selected_warning")
    if "không tồn tại" in normalized_reason or "not found" in normalized_reason:
        return t("preflight_uniform_file_missing_warning", filename=filename)
    if "thiếu cột policy" in normalized_reason or "missing policy column" in normalized_reason:
        missing_columns = reason.partition(":")[2].strip() or reason
        return t(
            "preflight_uniform_missing_columns_warning",
            filename=filename,
            columns=missing_columns,
        )
    if "thiếu sheet" in normalized_reason or "missing sheet" in normalized_reason:
        return t("preflight_uniform_layout_warning", filename=filename)
    return t("preflight_uniform_incompatible_warning", filename=filename, details=reason)


_PREFLIGHT_CATEGORY_LABELS = {
    "manual_inputs": "Kho dữ liệu nhập tay",
    "template": "Tệp mẫu FORM",
    "headcount": "Nguồn nhân sự & thời gian",
    "exchange_rate": "Tỷ giá",
    "uniform_policy": "Bảng đồng phục & cốc xếp",
    "source_dir": "Thư mục nguồn chi phí",
    "source_inventory": "Kiểm kê tệp nguồn",
    "form_uniform_master": "Bảng quyền lợi đồng phục & cốc xếp",
}


def _preflight_category_label(category: str) -> str:
    return CATEGORY_DISPLAY_NAMES.get(
        category,
        _PREFLIGHT_CATEGORY_LABELS.get(category, category),
    )


def _clean_preflight_reason(reason: object) -> str:
    return str(reason or "").strip().rstrip(".。").rstrip()


def _preflight_issue_filename(path: object) -> str:
    raw = str(path or "").strip()
    if not raw:
        return t("preflight_no_file")
    return os.path.basename(raw.rstrip("\\/")) or raw


def _strip_wrapping_quotes(value: object) -> str:
    text = str(value or "").strip()
    while (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        text = text[1:-1].strip()
    return text.strip('"').strip("'").strip()


def _nearest_existing_directory(path: str) -> str:
    candidate = str(path or "").strip()
    while candidate:
        if os.path.isdir(candidate):
            return candidate
        parent = os.path.dirname(candidate)
        if not parent or parent == candidate:
            return ""
        candidate = parent
    return ""


def _normalized_store_signature(path: str | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(os.path.realpath(raw))
    except (OSError, ValueError):
        return os.path.normcase(raw)


def _preflight_approval_signature(
    fiscal_year: int,
    template: str,
    source: str,
    headcount: str,
    exchange_rate: float,
    uniform_policy_path: str | None,
    manual_input_store: str | None,
    operational_database: str | None,
) -> tuple:
    return (
        fiscal_year,
        os.path.abspath(template),
        os.path.abspath(source),
        os.path.abspath(headcount),
        float(exchange_rate),
        _uniform_policy_signature(uniform_policy_path),
        _normalized_store_signature(manual_input_store),
        _normalized_store_signature(operational_database),
    )


def _localized_preflight_issue_warning(issue) -> str:
    """Return a fully localized, actionable warning for the incomplete-run dialog."""
    uniform_warning = _uniform_policy_warning(issue)
    if uniform_warning:
        return uniform_warning

    label = _preflight_category_label(issue.category)
    filename = _preflight_issue_filename(issue.path)
    return t(
        "preflight_issue_impact_format",
        label=label,
        filename=filename,
        reason=_clean_preflight_reason(issue.reason),
        impact=issue.impact,
    )


def _uniform_policy_signature(path: str | None) -> tuple[str, int | None, int | None]:
    """Detect a policy replacement even though that path is configured outside the main form."""
    if not path:
        return ("", None, None)
    normalized = os.path.abspath(path)
    try:
        stat = os.stat(normalized)
    except OSError:
        return (normalized, None, None)
    return (normalized, int(stat.st_mtime_ns), int(stat.st_size))


def _is_legacy_root_template(path: str) -> bool:
    selected_path = os.path.abspath(path)
    root_form = os.path.abspath(os.path.join(BASE_DIR, "FORM.xlsx"))
    if selected_path != root_form:
        return False

    canonical_candidates = [
        os.path.abspath(os.path.join(BASE_DIR, "docs", "MP2027", "FORM.xlsx")),
        os.path.abspath(resource_path(os.path.join("docs", "MP2027", "FORM.xlsx"))),
    ]
    canonical_form = next((candidate for candidate in canonical_candidates if os.path.exists(candidate)), None)
    if not os.path.exists(root_form):
        return True
    if canonical_form is None:
        return False

    def _sha256(file_path: str) -> str:
        digest = hashlib.sha256()
        with open(file_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    return _sha256(root_form) != _sha256(canonical_form)


def _default_source_dir(fiscal_year: int = 2027) -> str:
    external_source = _annual_source_dir(fiscal_year)
    if os.path.isdir(external_source) or int(fiscal_year) != 2027:
        return external_source
    packaged_source = resource_path(os.path.join("docs", "MP2027"))
    return packaged_source if os.path.isdir(packaged_source) else external_source

USER_GUIDE_TEXT = USER_GUIDE_VI
USER_GUIDE_TEXT_LATEST = USER_GUIDE_VI


# Reading each old result takes about a second, so the prompt covers small runs only.
MAX_CCS_FOR_MANUAL_ROW_PROMPT = 10


class MPManagerApp(
    MainLayoutMixin,
    HeadcountEditorMixin,
    EventDriverEditorMixin,
    RowOrderEditorsMixin,
    RunHistoryWindowMixin,
    UserGuideWindowMixin,
):
    TITLE_OWNER = "Bùi Đức Vinh - Phòng Phát triển hệ thống Chế tạo"

    @staticmethod
    def _base_dir() -> str:
        """Current project folder; packaged startup may switch it after import."""
        return BASE_DIR

    @staticmethod
    def _friendly_error(*args, **kwargs) -> str:
        return _friendly_error_message(*args, **kwargs)

    @staticmethod
    def _application_version() -> str:
        """Return the release version for a user-visible GUI label."""
        try:
            return current_release_version()
        except Exception:
            return t("app_version_unknown")

    @classmethod
    def _window_title(cls, fiscal_year: str, version: str) -> str:
        owner = t("owner_title")
        return t("window_title", fiscal_year=fiscal_year, version=version, owner=owner)

    @staticmethod
    def _initial_window_size(screen_width: int, screen_height: int) -> tuple[int, int]:
        """Choose a usable initial size without extending beyond smaller screens."""
        return (
            max(480, min(1180, int(screen_width) - 48)),
            max(360, min(800, int(screen_height) - 96)),
        )

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.protocol("WM_DELETE_WINDOW", self._on_main_window_close)
        try:
            from src.ui.operations_assistant import apply_modern_window_style
            apply_modern_window_style(self.root)
        except Exception:
            LOGGER.debug("Ignored error in __init__", exc_info=True)
        initial_lang = read_ui_language()
        set_current_language(initial_lang)
        self.language_var = tk.StringVar(value=get_language_name(initial_lang))
        width, height = self._initial_window_size(root.winfo_screenwidth(), root.winfo_screenheight())
        place_window_in_work_area(self.root, width, height, min_width=480, min_height=360)
        self.application_version = self._application_version()
        fallback_fiscal_year = _default_fiscal_year()
        self.project, project_created = discover_or_create_project(BASE_DIR, fallback_fiscal_year)
        initial_fiscal_year = self.project.get_last_fiscal_year(default=fallback_fiscal_year)
        if initial_fiscal_year is None:
            initial_fiscal_year = fallback_fiscal_year
        if self.project.ensure_fiscal_year(initial_fiscal_year):
            self.project.save()
        initial_paths = self.project.fiscal_paths(initial_fiscal_year)
        self.project_file = tk.StringVar(value=self.project.config_path)
        self.project_file_display = tk.StringVar(value=_truncate_middle_path(self.project.config_path))
        template_path = initial_paths.template_path
        self.fiscal_year = tk.StringVar(value=str(initial_fiscal_year))
        self.exchange_rate = tk.StringVar(value=self._initial_exchange_rate(template_path))
        self.cc_code_filter = tk.StringVar(value=t("all_cc_filter_label"))
        self._available_cc_choices: list[str] = []
        self._selected_cc_values: list[str] = []
        self.template_path = tk.StringVar(value=template_path)
        self.source_dir = tk.StringVar(value=initial_paths.source_dir)
        self.headcount_source_dir = tk.StringVar(value=initial_paths.headcount_source_dir)
        self._auto_path_fiscal_year = initial_fiscal_year
        self._suspend_source_traces = False
        self._uniform_badge_token = 0
        self._uniform_badge_state: tuple[str, dict[str, str], str, str] = ("uniform_badge_none", {}, "muted", "")
        self._ai_dot_tooltip_text = ""
        self._headcount_source_is_warning = False
        # Keep semantic state for dynamic labels so a language change renders
        # the current state instead of retaining text from the old language.
        self._headcount_source_status_state = {"kind": "database"}
        self._preflight_status_state = {"kind": "key", "key": "preflight_untested_label", "params": {}}
        initial_hc_text, self._headcount_source_is_warning = self._read_headcount_source_status()
        self.headcount_source_status = tk.StringVar(value=initial_hc_text)
        self.preflight_status = tk.StringVar(value=t("preflight_untested_label"))
        self._preflight_token = 0
        self._approved_preflight_signature = None
        self._approved_preflight_report = None
        self._approved_uniform_policy_path = None
        self._preflight_after_id = None
        self._preflight_pending_force_refresh = False
        self._preflight_in_progress_token = None
        self._preflight_checked_token = None
        self._preflight_checked_rate = None
        self.last_excel_mtime = 0.0
        self.syncing_master = False
        self._pipeline_busy = False
        self._output_cost_row_order_editor = None
        self._legacy_headcount_editor = None
        self._event_driver_editor = None
        self._variance_editor = None
        self._user_guide_window = None
        self._run_history_window = None
        self._uniform_policy_target_var = None
        self.ui_thread_id = threading.get_ident()
        self.ui_queue = queue.Queue()
        # C-AGENT deployment policy: loaded from env vars at startup (fail-closed).
        # If env vars are absent or invalid, cagent_policy.enabled == False.
        # No network calls are made during loading.
        self.cagent_policy: CagentProviderPolicy = load_cagent_provider_policy_from_env()

        self.fiscal_year.trace_add("write", self._on_staffing_selection_changed)
        self.template_path.trace_add("write", self._on_source_selection_changed)
        self.source_dir.trace_add("write", self._on_source_selection_changed)
        self.headcount_source_dir.trace_add("write", self._on_source_selection_changed)
        self.exchange_rate.trace_add("write", self._on_exchange_rate_changed)
        self.setup_styles()
        self.setup_ui()
        self.preflight_status.trace_add("write", self._on_workflow_state_changed)
        self._refresh_fiscal_year_labels()
        self.set_icon()
        self.root.after(0, lambda: self.log(
             (t("project_profile_created", path=self.project.config_path) if project_created
              else t("project_profile_using", path=self.project.config_path))
        ))
        self.root.after(0, self._update_workflow_guide)
        self._startup_update_prompted = False
        self.root.after(50, self._drain_ui_queue)
        self.root.after(300, self.load_cc_list)
        self.root.after(500, self._mark_preflight_stale)
        self.root.after(1200, self._start_update_discovery)

    def _fiscal_year_dropdown_values(self) -> list[str]:
        default_fy = _default_fiscal_year()
        years = set(self.project.valid_fiscal_years()) if hasattr(self, "project") else set()
        years.update((default_fy - 1, default_fy, default_fy + 1))
        current = _parse_valid_fiscal_year(self.fiscal_year.get()) if hasattr(self, "fiscal_year") else None
        if current is not None:
            years.add(current)
        return [str(year) for year in sorted(years)]

    def _refresh_fiscal_year_choices(self) -> None:
        combo = getattr(self, "fiscal_year_entry", None)
        if combo is None or not isinstance(combo, ttk.Combobox):
            return
        try:
            combo.configure(values=self._fiscal_year_dropdown_values())
        except tk.TclError:
            pass

    def _refresh_project_file_display(self) -> None:
        display_var = getattr(self, "project_file_display", None)
        if display_var is not None:
            display_var.set(_truncate_middle_path(self.project_file.get()))

    def _compute_uniform_policy_badge_state(
        self,
        fiscal_year: int,
        *,
        configured: str | None = None,
        shared: str | None = None,
        project_root: str | None = None,
    ) -> tuple[str, dict[str, str], str, str]:
        from src.services.uniform_policy_store import shared_uniform_policy_path

        def _same(left: str, right: str) -> bool:
            return bool(left and right) and os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))

        root_dir = self.project.root_dir if project_root is None else project_root
        configured_path = (self.project.configured_uniform_policy_path(fiscal_year) or "") if configured is None else configured
        shared_path = (shared_uniform_policy_path(fiscal_year, runtime_root=root_dir) or "") if shared is None else shared
        if configured_path and not _same(configured_path, shared_path):
            try:
                if os.path.isfile(configured_path):
                    return ("uniform_badge_pinned_local", {}, "amber", configured_path)
            except OSError:
                pass
            return ("uniform_badge_pinned_missing", {}, "red", configured_path)

        if shared_path:
            try:
                if os.path.isfile(shared_path):
                    mtime_text = datetime.fromtimestamp(os.stat(shared_path).st_mtime).strftime("%Y-%m-%d %H:%M")
                    return ("uniform_badge_auto_lan_time", {"time": mtime_text}, "green", shared_path)
            except OSError:
                pass

        try:
            local_resolved = resolve_uniform_policy_path(
                fiscal_year,
                None,
                base_dir=root_dir,
                shared_policy_root="",
            )
        except Exception:
            local_resolved = None
        if local_resolved:
            return ("uniform_badge_auto_local", {}, "neutral", local_resolved)
        return ("uniform_badge_none", {}, "muted", "")

    def _apply_uniform_policy_badge_state(self, state: tuple[str, dict[str, str], str, str]) -> None:
        self._uniform_badge_state = state
        badge = getattr(self, "uniform_policy_badge", None)
        if badge is None:
            return
        key, params, tone, _tooltip_path = state
        palette = {
            "green": ("#ecfdf5", "#047857", "#a7f3d0"),
            "amber": ("#fffbeb", "#b45309", "#fcd34d"),
            "red": ("#fef2f2", "#b91c1c", "#fecaca"),
            "neutral": ("#f1f5f9", "#334155", "#cbd5e1"),
            "muted": ("#f1f5f9", "#64748b", "#cbd5e1"),
        }
        bg, fg, border = palette.get(tone, palette["muted"])
        try:
            if badge.winfo_exists():
                badge.configure(text=t(key, **params), bg=bg, fg=fg, highlightbackground=border)
        except tk.TclError:
            pass

    def _uniform_policy_badge_tooltip(self) -> str:
        _key, _params, _tone, tooltip_path = getattr(
            self, "_uniform_badge_state", ("uniform_badge_none", {}, "muted", "")
        )
        if tooltip_path:
            return t("uniform_badge_tooltip_path", path=tooltip_path)
        return t("uniform_badge_tooltip_none")

    def _refresh_uniform_policy_badge(self) -> None:
        if not hasattr(self, "uniform_policy_badge") or not hasattr(self, "project"):
            return
        token = getattr(self, "_uniform_badge_token", 0) + 1
        self._uniform_badge_token = token
        fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
        if fiscal_year is None:
            self._apply_uniform_policy_badge_state(("uniform_badge_none", {}, "muted", ""))
            return
        from src.services.uniform_policy_store import shared_uniform_policy_path

        project_root = self.project.root_dir
        configured = self.project.configured_uniform_policy_path(fiscal_year) or ""
        shared = shared_uniform_policy_path(fiscal_year, runtime_root=project_root) or ""
        uses_unc = configured.startswith("\\\\") or (not configured and shared.startswith("\\\\"))
        if not uses_unc:
            self._apply_uniform_policy_badge_state(
                self._compute_uniform_policy_badge_state(
                    fiscal_year,
                    configured=configured,
                    shared=shared,
                    project_root=project_root,
                )
            )
            return

        self._apply_uniform_policy_badge_state(("uniform_badge_checking", {}, "muted", shared or configured))

        def worker(
            req_token: int = token,
            req_fy: int = fiscal_year,
            req_configured: str = configured,
            req_shared: str = shared,
            req_root: str = project_root,
        ) -> None:
            state = self._compute_uniform_policy_badge_state(
                req_fy,
                configured=req_configured,
                shared=req_shared,
                project_root=req_root,
            )
            self._run_on_ui_thread(
                lambda: req_token == getattr(self, "_uniform_badge_token", 0)
                and self._apply_uniform_policy_badge_state(state)
            )

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_ai_chat_status_dot(self) -> None:
        dot = getattr(self, "ai_status_dot_lbl", None)
        if dot is None:
            return
        try:
            from src.services.cagent_session import get_auth_status

            status = get_auth_status()
            state = str(status.get("state") or "logged_out")
            username = str(status.get("username") or "").strip()
        except Exception:
            state, username = "logged_out", ""
        if state == "connected":
            color = "#16a34a"
            self._ai_dot_tooltip_text = t("cagent_dot_tooltip_connected", username=username or "C-Agent")
        elif state == "expired":
            color = "#d97706"
            self._ai_dot_tooltip_text = t("cagent_dot_tooltip_expired")
        else:
            color = "#94a3b8"
            self._ai_dot_tooltip_text = t("cagent_dot_tooltip_logged_out")
        try:
            if dot.winfo_exists():
                dot.configure(fg=color)
        except tk.TclError:
            pass

    def _on_staffing_selection_changed(self, *_args):
        if getattr(self, "_suspend_source_traces", False):
            return
        self._refresh_fiscal_year_labels()
        fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
        if fiscal_year is None:
            self._preflight_token = getattr(self, "_preflight_token", 0) + 1
            self._approved_preflight_signature = None
            self._approved_preflight_report = None
            self._approved_uniform_policy_path = None
            self._accepted_missing_categories = ()
            if hasattr(self, "start_btn"):
                self.start_btn.configure(state=tk.DISABLED)
            if hasattr(self, "preflight_status"):
                self._set_preflight_status("preflight_untested_label")
            self._refresh_uniform_policy_badge()
            self._update_workflow_guide()
            return
        previous_fy = getattr(self, "_auto_path_fiscal_year", None)
        created = self.project.ensure_fiscal_year(fiscal_year)
        remembered = self.project.set_last_fiscal_year(fiscal_year)
        paths = self.project.fiscal_paths(fiscal_year)
        if created or remembered:
            try:
                self.project.save()
            except OSError as exc:
                self.log(f"Không lưu được năm tài chính FY{fiscal_year}: {exc}")
        self._suspend_source_traces = True
        try:
            self.template_path.set(paths.template_path)
            self.source_dir.set(paths.source_dir)
            self.headcount_source_dir.set(paths.headcount_source_dir)
            self.exchange_rate.set(self._initial_exchange_rate(paths.template_path))
        finally:
            self._suspend_source_traces = False
        self._auto_path_fiscal_year = fiscal_year
        if previous_fy is not None and previous_fy != fiscal_year:
            self._selected_cc_values = []
            self._update_cc_selection_summary()
        self._refresh_fiscal_year_choices()
        self._refresh_uniform_policy_badge()
        if hasattr(self, "headcount_source_status"):
            self._set_headcount_source_status_from_database()
        self._update_workflow_guide()
        self._mark_preflight_stale()

    def _on_source_selection_changed(self, *_args):
        if getattr(self, "_suspend_source_traces", False):
            return
        self._mark_preflight_stale()

    def _invalidate_preflight_approval(self) -> int:
        prev_after = getattr(self, "_preflight_after_id", None)
        if prev_after is not None and hasattr(self, "root") and hasattr(self.root, "after_cancel"):
            try:
                self.root.after_cancel(prev_after)
            except tk.TclError:
                pass
        self._preflight_after_id = None
        self._preflight_pending_force_refresh = False
        self._preflight_token = getattr(self, "_preflight_token", 0) + 1
        self._preflight_in_progress_token = None
        self._preflight_checked_token = None
        self._preflight_checked_rate = None
        self._approved_preflight_signature = None
        self._approved_preflight_report = None
        self._approved_uniform_policy_path = None
        self._accepted_missing_categories = ()
        return self._preflight_token

    def _on_exchange_rate_changed(self, *_args, immediate: bool = False, allow_retry: bool = True):
        if getattr(self, "_suspend_source_traces", False) or getattr(self, "_pipeline_busy", False):
            return
        if not hasattr(self, "start_btn"):
            return
        if hasattr(self.start_btn, "winfo_exists"):
            try:
                if not self.start_btn.winfo_exists():
                    return
            except tk.TclError:
                return
        try:
            rate = validate_exchange_rate(self.exchange_rate.get())
        except ValueError as exc:
            self._invalidate_preflight_approval()
            self.start_btn.configure(state=tk.DISABLED)
            if hasattr(self, "preflight_status"):
                self._set_preflight_error_status(exc)
            self._update_workflow_guide()
            return
        if immediate:
            approved_sig = getattr(self, "_approved_preflight_signature", None)
            approved_report = getattr(self, "_approved_preflight_report", None)
            if (
                isinstance(approved_sig, tuple)
                and len(approved_sig) > 4
                and approved_sig[4] == rate
                and getattr(approved_report, "can_run", False)
            ):
                return
            current_token = getattr(self, "_preflight_token", 0)
            if (
                getattr(self, "_preflight_in_progress_token", None) == current_token
                and getattr(self, "_preflight_checked_rate", None) == rate
            ):
                return
            if (
                not allow_retry
                and getattr(self, "_preflight_after_id", None) is None
                and getattr(self, "_preflight_checked_token", None) == current_token
                and getattr(self, "_preflight_checked_rate", None) == rate
            ):
                return
            pending_force_refresh = bool(
                getattr(self, "_preflight_after_id", None) is not None
                and getattr(self, "_preflight_pending_force_refresh", False)
            )
            token = self._invalidate_preflight_approval()
            self.start_btn.configure(state=tk.DISABLED)
            if hasattr(self, "preflight_status"):
                self._set_preflight_status(
                    "preflight_refreshing_all" if pending_force_refresh else "preflight_checking_selected"
                )
            self._start_preflight_check(token, force_refresh=pending_force_refresh)
            return
        self._mark_preflight_stale()

    def _mark_preflight_stale(self, force_refresh: bool = False):
        """Disable calculation immediately when the selected source changes."""
        if not hasattr(self, "start_btn"):
            return
        token = self._invalidate_preflight_approval()
        self._preflight_pending_force_refresh = bool(force_refresh)
        self.start_btn.configure(state=tk.DISABLED)
        self._set_preflight_status(
            "preflight_refreshing_all" if force_refresh else "preflight_checking_selected"
        )
        self._preflight_after_id = self.root.after(
            350, lambda: self._start_preflight_check(token, force_refresh=force_refresh)
        )

    def _start_preflight_check(self, token: int, *, force_refresh: bool = False):
        if token != self._preflight_token:
            return
        self._preflight_after_id = None
        self._preflight_pending_force_refresh = False
        try:
            fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
            if fiscal_year is None:
                raise ValueError(t("invalid_fiscal_year_msg"))
            template = self.template_path.get().strip()
            source = self.source_dir.get().strip()
            headcount = self.headcount_source_dir.get().strip()
            exchange_rate = validate_exchange_rate(self.exchange_rate.get())
            self._preflight_checked_token = token
            self._preflight_checked_rate = float(exchange_rate)
            selected_ccs = self._parse_selected_cc_codes()
            # Resolve and create per-FY project entries strictly on the UI thread.
            paths = self._project_paths(fiscal_year)
            operational_db = self._operational_database()
        except Exception as exc:
            if hasattr(self, "start_btn"):
                self.start_btn.configure(state=tk.DISABLED)
            self._set_preflight_error_status(exc)
            return

        def worker():
            started_at = time.perf_counter()
            try:
                self._run_on_ui_thread(
                    lambda: token == self._preflight_token
                    and self._set_preflight_status(
                        "preflight_scanning_form" if force_refresh else "preflight_checking_metadata"
                    )
                )
                context = create_fiscal_run_context(
                    fiscal_year,
                    template_path=template,
                    source_dir=source,
                    headcount_source_dir=headcount,
                    uniform_policy_path=paths.uniform_policy_path,
                    output_dir=paths.output_dir,
                    exchange_rate=exchange_rate,
                    exchange_rate_source="FORM!B2 / người dùng xác nhận trên giao diện",
                    history_root=paths.history_root,
                    manual_input_store=paths.manual_input_store,
                    manual_special_inheritance_dir=paths.manual_special_inheritance_dir,
                    manual_special_legacy_starts=paths.manual_special_legacy_starts,
                    operational_database_path=operational_db,
                    base_dir=self.project.root_dir,
                )
                checker = lambda active_context: preflight_fiscal_run(
                    active_context,
                    progress=lambda message: self._run_on_ui_thread(
                        self._update_preflight_progress,
                        token,
                        message,
                    ),
                )
                if force_refresh:
                    report, cache_hit = cached_preflight_fiscal_run(
                        context,
                        force_refresh=True,
                        extra_paths=(self.project.config_path,),
                        checker=checker,
                    )
                else:
                    report = get_cached_preflight(
                        context,
                        extra_paths=(self.project.config_path,),
                    )
                    cache_hit = report is not None
                    if report is None:
                        # A cache miss is not a source failure. Compute a fresh
                        # report instead of leaving the user with a disabled Start button.
                        report, cache_hit = cached_preflight_fiscal_run(
                            context,
                            force_refresh=True,
                            extra_paths=(self.project.config_path,),
                            checker=checker,
                        )
                coverage = self._selected_headcount_source_coverage(
                    fiscal_year,
                    headcount,
                    selected_ccs,
                )
                if coverage["missing_cc_codes"]:
                    summary = _headcount_coverage_error_message(fiscal_year, coverage)
                    self._run_on_ui_thread(
                        self._finish_preflight_check,
                        token,
                        False,
                        summary,
                        None,
                        None,
                        None,
                        False,
                        time.perf_counter() - started_at,
                    )
                    return
                summary = self._localized_preflight_summary(report)

                signature = _preflight_approval_signature(
                    fiscal_year,
                    template,
                    source,
                    headcount,
                    exchange_rate,
                    context.uniform_policy_path,
                    paths.manual_input_store,
                    operational_db,
                )
                self._run_on_ui_thread(
                    self._finish_preflight_check,
                    token,
                    report.ok,
                    summary,
                    signature,
                    report,
                    context,
                    cache_hit,
                    time.perf_counter() - started_at,
                )
            except Exception as exc:
                self._run_on_ui_thread(
                    self._finish_preflight_check,
                    token,
                    False,
                    _friendly_error_message(exc),
                    None,
                    None,
                    None,
                    False,
                    time.perf_counter() - started_at,
                )

        self._preflight_in_progress_token = token
        self._preflight_checked_rate = float(exchange_rate)
        threading.Thread(target=worker, daemon=True).start()

    def _selected_headcount_source_coverage(
        self,
        fiscal_year: int,
        source_dir: str,
        selected_ccs: tuple[str, ...],
    ) -> dict:
        """Check the actual CC inside staffing files, not merely file count."""
        conn = None
        try:
            conn = get_connection(self._operational_database())
            create_schema(conn)
            return assess_headcount_time_source_coverage(
                conn,
                source_dir,
                fiscal_year,
                selected_ccs,
            )
        finally:
            if conn is not None:
                conn.close()

    def _update_preflight_progress(self, token: int, message: str) -> None:
        if token == self._preflight_token:
            # Progress from the worker is legacy free text. Keep the visible
            # status in the active language instead of retaining that text.
            self._set_preflight_status("preflight_checking_metadata")

    def _localized_preflight_summary(self, report) -> str:
        if report.ok:
            return t("preflight_summary_ready")
        if report.can_run:
            issue_lines = []
            for issue in report.skipped_issues:
                issue_lines.append(_localized_preflight_issue_warning(issue))
            return t("preflight_summary_incomplete") + " | ".join(issue_lines)
        issue_lines = []
        for issue in report.blocking_issues:
            label = _preflight_category_label(issue.category)
            filename = _preflight_issue_filename(issue.path)
            issue_lines.append(
                t(
                    "preflight_issue_action_format",
                    label=label,
                    filename=filename,
                    reason=_clean_preflight_reason(issue.reason),
                    action=issue.action,
                )
            )
        return " | ".join(issue_lines) or t("preflight_summary_unmet")

    def _set_preflight_status(self, key: str, **params) -> None:
        self._preflight_status_state = {"kind": "key", "key": key, "params": dict(params)}
        self.preflight_status.set(t(key, **params))

    def _set_preflight_error_status(self, error) -> None:
        error_key = translation_key_for_text(
            str(error),
            keys=("err_select_at_least_one_cc",),
        )
        if error_key:
            self._preflight_status_state = {
                "kind": "error_key",
                "key": "preflight_cannot_check",
                "error_key": error_key,
            }
            self.preflight_status.set(t("preflight_cannot_check", error=t(error_key)))
            return
        self._set_preflight_status("preflight_cannot_check", error=_friendly_error_message(error))

    def _set_preflight_completed_status(self, ok: bool, summary: str, report, cache_hit: bool, elapsed_seconds: float) -> None:
        self._preflight_status_state = {
            "kind": "completed",
            "ok": ok,
            "summary": summary,
            "report": report,
            "cache_hit": cache_hit,
            "elapsed_seconds": elapsed_seconds,
        }
        self._refresh_preflight_status()

    def _manual_editor_selected_cc(self) -> str | None:
        """Return the single selected CC code for the manual editor, or None if multiple/invalid."""
        try:
            selected_ccs = tuple(self._parse_selected_cc_codes())
            if len(selected_ccs) == 1:
                return str(selected_ccs[0]).strip()
        except Exception:
            LOGGER.debug("Ignored error in _manual_editor_selected_cc", exc_info=True)
        return None

    def _refresh_preflight_status(self) -> None:
        state = getattr(self, "_preflight_status_state", {"kind": "key", "key": "preflight_untested_label", "params": {}})
        if state["kind"] == "error_key":
            self.preflight_status.set(t(state["key"], error=t(state["error_key"])))
            return
        if state["kind"] == "completed":
            report = state.get("report")
            summary = self._localized_preflight_summary(report) if report is not None else state["summary"]
            if bool(getattr(report, "can_run", False)):
                pending_baselines = getattr(self, "_pending_baseline_ccs", ())
                if pending_baselines:
                    prefix = t("preflight_baseline_required", cc=", ".join(pending_baselines))
                elif getattr(report, "skipped_issues", ()):
                    prefix = t("preflight_warning_partial")
                else:
                    prefix = t("preflight_ready")
                mode = t("preflight_mode_cache") if state["cache_hit"] else t("preflight_mode_scan")
                self.preflight_status.set(t("preflight_done", prefix=prefix, mode=mode, elapsed=state["elapsed_seconds"]))
            else:
                self.preflight_status.set(t("preflight_blocked", summary=summary, elapsed=state["elapsed_seconds"]))
            return
        self.preflight_status.set(t(state["key"], **state.get("params", {})))

    def _finish_preflight_check(
        self,
        token: int,
        ok: bool,
        summary: str,
        signature=None,
        report=None,
        context=None,
        cache_hit: bool = False,
        elapsed_seconds: float = 0.0,
    ):
        if token != self._preflight_token:
            return
        self._preflight_in_progress_token = None
        reusable = bool(getattr(report, "can_run", False))
        if reusable:
            self._approved_preflight_signature = signature
            self._approved_preflight_report = report
            self._approved_uniform_policy_path = getattr(context, "uniform_policy_path", None)
            self._set_preflight_completed_status(ok, summary, report, cache_hit, elapsed_seconds)
            self.start_btn.configure(state=tk.DISABLED if getattr(self, "_pipeline_busy", False) else tk.NORMAL)
        else:
            self._set_preflight_completed_status(ok, summary, report, cache_hit, elapsed_seconds)
            self.start_btn.configure(state=tk.DISABLED)

    def _project_paths(self, fiscal_year: int | None = None):
        raw_year = fiscal_year if fiscal_year is not None else self.fiscal_year.get()
        year = _parse_valid_fiscal_year(raw_year)
        if year is None:
            raise ValueError(t("invalid_fiscal_year_msg"))
        created = self.project.ensure_fiscal_year(year)
        paths = self.project.fiscal_paths(year)
        if created:
            self.project.save()
        return paths

    def _operational_database(self) -> str:
        return self.project.operational_database

    def _manual_input_store(self, fiscal_year: int | None = None) -> str:
        return self._project_paths(fiscal_year).manual_input_store

    def _apply_headcount_source_status_style(self, is_warning: bool) -> None:
        self._headcount_source_is_warning = bool(is_warning)
        label = getattr(self, "headcount_source_status_lbl", None)
        if label is None:
            return
        try:
            label.configure(foreground="#b45309" if is_warning else "#475569")
        except tk.TclError:
            pass

    def _read_headcount_source_status(self) -> tuple[str, bool]:
        conn = None
        try:
            conn = get_connection(self._operational_database())
            create_schema(conn)
            values = {
                str(row[0]): str(row[1] or "")
                for row in conn.execute(
                    "SELECT key,value FROM sys_params WHERE key LIKE 'headcount_source_%'"
                )
            }
            updated = values.get("headcount_source_updated_at", "")
            if not updated:
                return t("db_status_unimported"), False
            imported = values.get("headcount_source_imported_files", "?")
            total = values.get("headcount_source_files", "?")
            skipped = values.get("headcount_source_skipped_files", "?")
            errors = values.get("headcount_source_error_files", "?")
            fy = values.get("headcount_source_fiscal_year", "?")
            formatted_time = updated[:16].replace("T", " ")
            try:
                has_errors = int(errors) > 0
            except (TypeError, ValueError):
                has_errors = False
            imported_fy = _parse_valid_fiscal_year(fy)
            selected_fy = _parse_valid_fiscal_year(self.fiscal_year.get()) if hasattr(self, "fiscal_year") else None
            fy_mismatch = imported_fy is not None and selected_fy is not None and imported_fy != selected_fy
            return (
                t(
                    "db_status_imported_summary",
                    fy=fy,
                    imported=imported,
                    total=total,
                    skipped=skipped,
                    errors=errors,
                    time=formatted_time,
                ),
                has_errors or fy_mismatch,
            )
        except Exception:
            return t("db_status_read_error"), True
        finally:
            if conn is not None:
                conn.close()

    def _initial_headcount_source_status(self) -> str:
        text, _warning = self._read_headcount_source_status()
        return text

    def _set_headcount_source_status(self, key: str, **params) -> None:
        self._headcount_source_status_state = {"kind": "key", "key": key, "params": dict(params)}
        self.headcount_source_status.set(t(key, **params))
        self._apply_headcount_source_status_style(key in ("hc_source_needs_sync", "db_status_read_error"))

    def _set_headcount_source_status_from_database(self) -> None:
        self._headcount_source_status_state = {"kind": "database"}
        text, is_warning = self._read_headcount_source_status()
        self.headcount_source_status.set(text)
        self._apply_headcount_source_status_style(is_warning)

    def _refresh_headcount_source_status(self) -> None:
        state = getattr(self, "_headcount_source_status_state", {"kind": "database"})
        if state["kind"] == "database":
            text, is_warning = self._read_headcount_source_status()
            self.headcount_source_status.set(text)
            self._apply_headcount_source_status_style(is_warning)
            return
        self.headcount_source_status.set(t(state["key"], **state.get("params", {})))
        self._apply_headcount_source_status_style(state["key"] in ("hc_source_needs_sync", "db_status_read_error"))

    def _refresh_fiscal_year_labels(self, *_args):
        raw = self.fiscal_year.get().strip()
        label = raw if raw.isdigit() and len(raw) == 4 else "—"
        self.root.title(self._window_title(label, self.application_version))
        if hasattr(self, "main_heading"):
            self.main_heading.configure(text=t("main_heading", fiscal_year=label))

    @staticmethod
    def _initial_exchange_rate(template_path: str) -> str:
        from src.utils.template_resolver import resolve_master_template_file

        try:
            source = resolve_master_template_file(template_path) if os.path.isdir(str(template_path or "")) else template_path
            return f"{read_exchange_rate_from_form(source):.0f}"
        except Exception:
            return ""

    def _activate_project(self, project: ProjectConfig) -> None:
        self._preflight_token += 1
        self.project = project
        remember_last_project(project.config_path)
        self.project_file.set(project.config_path)
        self._refresh_project_file_display()
        target_fy = project.get_last_fiscal_year(default=_default_fiscal_year())
        if target_fy is None:
            target_fy = _default_fiscal_year()
        created = self.project.ensure_fiscal_year(target_fy)
        paths = self.project.fiscal_paths(target_fy)
        if created:
            self.project.save()
        self._suspend_source_traces = True
        try:
            self.fiscal_year.set(str(target_fy))
            self.template_path.set(paths.template_path)
            self.source_dir.set(paths.source_dir)
            self.headcount_source_dir.set(paths.headcount_source_dir)
            self.exchange_rate.set(self._initial_exchange_rate(paths.template_path))
        finally:
            self._suspend_source_traces = False
        self._auto_path_fiscal_year = target_fy
        self._refresh_fiscal_year_labels()
        self._refresh_fiscal_year_choices()
        self._refresh_uniform_policy_badge()
        self._selected_cc_values = []
        self._available_cc_choices = []
        self._update_cc_selection_summary()
        self._set_headcount_source_status_from_database()
        self.load_cc_list()
        self._update_workflow_guide()
        self._mark_preflight_stale()
        self.log(t("project_profile_using", path=project.config_path))

    def open_project(self) -> None:
        path = filedialog.askopenfilename(
            title=t("open_project_dialog_title"),
            initialdir=self.project.root_dir,
            filetypes=[(t("project_file_type"), "project.json"), (t("json_file_type"), "*.json")],
        )
        if not path:
            return
        try:
            self._activate_project(ProjectConfig.load(path))
        except Exception as exc:
            messagebox.showerror(t("cannot_open_project_title"), _friendly_error_message(exc))

    def create_project(self) -> None:
        root_dir = filedialog.askdirectory(title=t("choose_project_dir_title"))
        if not root_dir:
            return
        config_path = os.path.join(root_dir, "project.json")
        try:
            if os.path.isfile(config_path):
                project = ProjectConfig.load(config_path)
            else:
                current_fy = self._current_fiscal_year()
                project = ProjectConfig.create_legacy_compatible(
                    root_dir, current_fy, config_path=config_path
                )
                project.set_last_fiscal_year(current_fy)
                project.save()
            self._activate_project(project)
        except Exception as exc:
            messagebox.showerror(t("cannot_create_project_title"), _friendly_error_message(exc))

    def configure_project_storage(self) -> None:
        """Edit shared and selected-FY storage paths without touching their data."""
        fiscal_year = self._current_fiscal_year()
        paths = self._project_paths(fiscal_year)
        dialog = tk.Toplevel(self.root)
        dialog.title(t("config_project_storage_title", fiscal_year=fiscal_year))
        dialog.transient(self.root)
        enable_window_minmax_buttons(dialog)
        dialog.columnconfigure(1, weight=1)

        fields = [
            (t("storage_op_db"), "operational_database", self.project.operational_database, "file"),
            (t("storage_uniform_policy"), "uniform_policy", paths.uniform_policy_path or "", "file"),
            (t("storage_manual_input"), "manual_input", paths.manual_input_store, "save_db"),
            (t("storage_manual_special_inheritance"), "manual_special_inheritance", paths.manual_special_inheritance_dir or "", "dir"),
            (t("storage_manual_special_legacy_starts"), "manual_special_legacy_starts", _format_manual_special_legacy_starts(paths.manual_special_legacy_starts), "text"),
            (t("storage_output_dir"), "output_dir", paths.output_dir, "dir"),
            (t("storage_history_dir"), "history_dir", paths.history_root, "dir"),
        ]
        variables = {}
        for row, (label, key_name, value, kind) in enumerate(fields):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=12, pady=5)
            variable = tk.StringVar(master=dialog, value=value)
            variables[key_name] = variable
            ttk.Entry(dialog, textvariable=variable, width=52).grid(row=row, column=1, sticky="ew", padx=8, pady=5)
            if kind == "dir":
                command = lambda var=variable, title=label: self._choose_project_directory(
                    var, title, parent=dialog
                )
            elif kind == "save_db":
                command = lambda var=variable, title=label: self._choose_project_save_db(
                    var, title, parent=dialog
                )
            elif kind == "file":
                command = lambda var=variable, title=label: self._choose_project_file(
                    var, title, parent=dialog
                )
            else:
                command = None
            if command is not None:
                if key_name == "uniform_policy":
                    row_btns = ttk.Frame(dialog)
                    row_btns.grid(row=row, column=2, padx=(0, 12), pady=5, sticky="e")
                    ttk.Button(row_btns, text=t("btn_choose"), command=command).pack(side="left")
                    ttk.Button(
                        row_btns,
                        text=t("btn_edit"),
                        command=lambda var=variable: self.open_uniform_policy_editor(
                            target_var=var, parent=dialog
                        ),
                    ).pack(side="left", padx=(6, 0))
                else:
                    ttk.Button(dialog, text=t("btn_choose"), command=command).grid(row=row, column=2, padx=(0, 12), pady=5)

        hint_lbl = ttk.Label(
            dialog,
            text=t("storage_paths_hint"),
            wraplength=760,
            justify="left",
        )
        hint_lbl.grid(row=len(fields), column=0, columnspan=3, sticky="nw", padx=12, pady=(6, 8))
        dialog.rowconfigure(len(fields), weight=1)
        bind_dynamic_wraplength(dialog, (hint_lbl,), padding=24, min_wrap=360)

        button_bar = ttk.Frame(dialog)
        button_bar.grid(row=len(fields) + 1, column=0, columnspan=3, sticky="e", padx=12, pady=(4, 12))
        ttk.Button(button_bar, text=t("btn_cancel"), command=dialog.destroy).pack(side="right")

        def _clean_input_path(val: str) -> str:
            text = str(val or "").strip()
            while (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
                text = text[1:-1].strip()
            return text.strip('"').strip("'").strip()

        def save_configuration():
            try:
                cleaned_uniform = _clean_input_path(variables["uniform_policy"].get())
                self.project.update_storage_paths(
                    fiscal_year,
                    operational_database=_clean_input_path(variables["operational_database"].get()),
                    uniform_policy_path=cleaned_uniform,
                    uniform_policy_prefer_shared=(cleaned_uniform == ""),
                    manual_input_store=_clean_input_path(variables["manual_input"].get()),
                    manual_special_inheritance_dir=_clean_input_path(variables["manual_special_inheritance"].get()),
                    manual_special_legacy_starts=_parse_manual_special_legacy_starts(
                        variables["manual_special_legacy_starts"].get()
                    ),
                    output_dir=_clean_input_path(variables["output_dir"].get()),
                    history_root=_clean_input_path(variables["history_dir"].get()),
                )
                self.project.save()
                refreshed = self._project_paths(fiscal_year)
                self._suspend_source_traces = True
                try:
                    self.template_path.set(refreshed.template_path)
                    self.source_dir.set(refreshed.source_dir)
                    self.headcount_source_dir.set(refreshed.headcount_source_dir)
                finally:
                    self._suspend_source_traces = False
                self._refresh_uniform_policy_badge()
                self._mark_preflight_stale()
                self.log(t("project_profile_saved_storage", fy=fiscal_year))
                dialog.destroy()
            except Exception as exc:
                messagebox.showerror(
                    t("invalid_config_title"), _friendly_error_message(exc), parent=dialog
                )

        ttk.Button(button_bar, text=t("btn_save_config"), style="Primary.TButton", command=save_configuration).pack(
            side="right", padx=(0, 8)
        )
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        place_window_in_work_area(
            dialog,
            840,
            430,
            parent=self.root,
            min_width=640,
            min_height=410,
            fit_content=True,
        )
        transfer_modal_grab(dialog, force=True)

    @staticmethod
    def _choose_project_file(
        variable: tk.StringVar,
        title: str,
        *,
        parent: tk.Misc | None = None,
    ) -> None:
        options: dict[str, object] = {"title": t("choose_path_title", name=title)}
        if parent is not None:
            options["parent"] = parent
        path = filedialog.askopenfilename(**options)
        if path:
            variable.set(path)

    @staticmethod
    def _choose_project_save_db(
        variable: tk.StringVar,
        title: str,
        *,
        parent: tk.Misc | None = None,
    ) -> None:
        current = _strip_wrapping_quotes(variable.get())
        if not current:
            candidate_dir = ""
            initial_file = "manual_inputs.db"
        elif current.endswith(("/", "\\")) or os.path.isdir(current):
            candidate_dir = current.rstrip("\\/") or current
            initial_file = "manual_inputs.db"
        else:
            candidate_dir = os.path.dirname(current)
            initial_file = os.path.basename(current) or "manual_inputs.db"
        options: dict[str, object] = {
            "title": t("choose_path_title", name=title),
            "confirmoverwrite": False,
            "defaultextension": ".db",
            "filetypes": [("SQLite database", "*.db"), (t("all_files_type"), "*.*")],
            "initialfile": initial_file,
        }
        initial_dir = _nearest_existing_directory(candidate_dir)
        if initial_dir:
            options["initialdir"] = initial_dir
        if parent is not None:
            options["parent"] = parent
        path = filedialog.asksaveasfilename(**options)
        if path:
            variable.set(path)

    @staticmethod
    def _choose_project_directory(
        variable: tk.StringVar,
        title: str,
        *,
        parent: tk.Misc | None = None,
    ) -> None:
        options: dict[str, object] = {"title": t("choose_path_title", name=title)}
        if parent is not None:
            options["parent"] = parent
        path = filedialog.askdirectory(**options)
        if path:
            variable.set(path)

    def _save_path_preference(self, key: str, path: str, description: str) -> None:
        aliases = {
            "template_path": "template_path",
            "cost_source_dir": "source_dir",
            "headcount_source_dir": "headcount_source_dir",
        }
        argument = aliases.get(key)
        if argument is None:
            raise KeyError(t("project_profile_unsupported_path", key=key))
        clean_path = self.project.resolve_path(path)
        self.project.update_fiscal_paths(self._current_fiscal_year(), **{argument: clean_path})
        self.project.save()

    def _reload_exchange_rate_from_template(self) -> bool:
        """Refresh the editable rate and never retain a stale value."""
        rate_text = self._initial_exchange_rate(self.template_path.get())
        if rate_text:
            self.exchange_rate.set(rate_text)
            self.log(t("fx_read_form_b2", rate=rate_text))
            return True

        self.exchange_rate.set("")
        self.log(t("fx_form_missing_b2"))
        return False

    def set_icon(self):
        icon_path = resource_path(os.path.join("assets", "app_icon.ico"))
        if os.path.exists(icon_path):
            try:
                # Windows specific icon loading
                self.root.iconbitmap(icon_path)
            except Exception as e:
                print(f"Lỗi khi nạp icon: {e}")


    def _on_workflow_state_changed(self, *_args):
        if hasattr(self, "workflow_cards"):
            self._update_workflow_guide()

    def _update_workflow_guide(self):
        if not hasattr(self, "workflow_cards"):
            return

        fiscal_year_ready = _parse_valid_fiscal_year(self.fiscal_year.get()) is not None
        template_value = self.template_path.get().strip()
        source_value = self.source_dir.get().strip()
        headcount_value = self.headcount_source_dir.get().strip()
        paths_ready = all(
            (
                os.path.isfile(template_value) or os.path.isdir(template_value),
                os.path.isdir(source_value),
                os.path.isdir(headcount_value),
            )
        )
        cc_ready = bool(getattr(self, "_selected_cc_values", []))
        source_ready = paths_ready and cc_ready
        report = self._approved_preflight_report
        preflight_ready = bool(report and getattr(report, "ok", False))
        preflight_warning = bool(report and getattr(report, "can_continue_incomplete", False))

        states = [
            "done" if fiscal_year_ready else "active",
            "done" if source_ready else ("active" if fiscal_year_ready else "pending"),
            "done" if preflight_ready else ("warning" if preflight_warning else ("active" if source_ready else "pending")),
            "optional" if (preflight_ready or preflight_warning) else "pending",
            "active" if (preflight_ready or preflight_warning) else "pending",
        ]
        palette = {
            "done": ("#dff4ea", "#176b4d", "✓"),
            "active": ("#e6efff", "#2457a6", "→"),
            "warning": ("#fff1cf", "#855b00", "!"),
            "optional": ("#eee9fb", "#5c3b8c", "○"),
            "pending": ("#f0f2f5", "#66707a", "·"),
        }
        for state, widgets in zip(states, self.workflow_cards):
            background, foreground, marker = palette[state]
            card, badge, title, detail = widgets
            card.configure(bg=background, highlightbackground=foreground)
            badge_parent = getattr(badge, "master", card)
            if badge_parent is not card:
                badge_parent.configure(bg=background)
            for widget in (badge, title, detail):
                widget.configure(bg=background, fg=foreground)
            badge.configure(text=marker)

        if not fiscal_year_ready:
            next_action = t("workflow_next_fiscal_year")
        elif not paths_ready:
            next_action = t("workflow_next_sources")
        elif not cc_ready:
            next_action = t("workflow_next_select_cc")
        elif preflight_warning:
            next_action = t("workflow_next_warning")
        elif not preflight_ready:
            next_action = t("workflow_next_wait_check")
        else:
            next_action = t("workflow_next_run")
        self.workflow_next_action.configure(text=next_action)

    def setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            LOGGER.debug("Ignored error in setup_styles", exc_info=True)
        surface_bg = "#f8fafc"
        card_bg = "#ffffff"
        root_widget = getattr(self, "root", None)
        if root_widget is not None:
            try:
                root_widget.configure(bg=surface_bg)
            except tk.TclError:
                pass
        style.configure("TFrame", background=surface_bg)
        style.configure("TLabel", background=surface_bg, foreground="#0f172a", font=("Segoe UI", 9))
        style.configure("Card.TFrame", background=card_bg)
        style.configure("Card.TLabel", background=card_bg, foreground="#1e293b", font=("Segoe UI", 9))
        style.configure("MutedCard.TLabel", background=card_bg, foreground="#64748b", font=("Segoe UI", 8))
        style.configure("GroupLabel.TLabel", background=surface_bg, foreground="#475569", font=("Segoe UI", 8, "bold"))
        style.configure("Header.TLabel", background=surface_bg, font=("Segoe UI", 14, "bold"), foreground="#0f172a")
        style.configure("WorkflowTitle.TLabel", background=surface_bg, font=("Segoe UI", 10, "bold"), foreground="#1e293b")
        style.configure(
            "TButton",
            background=card_bg,
            foreground="#0f172a",
            bordercolor="#cbd5e1",
            lightcolor=card_bg,
            darkcolor="#e2e8f0",
            padding=(9, 3),
            font=("Segoe UI", 9),
        )
        style.map(
            "TButton",
            background=[("disabled", "#f1f5f9"), ("pressed", "#e2e8f0"), ("active", "#f1f5f9")],
            foreground=[("disabled", "#94a3b8")],
        )
        style.configure(
            "Primary.TButton",
            background="#0284c7",
            foreground="#ffffff",
            bordercolor="#0369a1",
            lightcolor="#0ea5e9",
            darkcolor="#0369a1",
            focuscolor="#bae6fd",
            font=("Segoe UI", 10, "bold"),
            padding=(16, 5),
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", "#94a3b8"), ("pressed", "#0369a1"), ("active", "#0369a1")],
            foreground=[("disabled", "#f1f5f9"), ("active", "#ffffff"), ("pressed", "#ffffff")],
            bordercolor=[("disabled", "#64748b"), ("pressed", "#075985"), ("active", "#0369a1")],
            lightcolor=[("disabled", "#cbd5e1"), ("pressed", "#0369a1"), ("active", "#0ea5e9")],
            darkcolor=[("disabled", "#64748b"), ("pressed", "#075985"), ("active", "#0369a1")],
        )

    def open_business_chat_assistant(self):
        """Mở cửa sổ Hỏi AI nội bộ (Business Chat Assistant)."""
        current_lang = get_current_language()
        fiscal_year = None
        try:
            fiscal_year = self._current_fiscal_year()
        except Exception:
            fiscal_year = None
        history_root = None
        try:
            history_root = self._project_paths(fiscal_year).history_root
        except Exception:
            history_root = None
        return OperationsBusinessChatDialog.open(
            self.root,
            current_lang,
            open_history=self.open_run_history,
            history_root=history_root,
            fiscal_year=fiscal_year,
            on_cagent_auth_changed=self._refresh_ai_chat_status_dot,
        )

    def _on_language_selected(self, _event=None):
        selected_name = self.language_var.get()
        code = get_language_code(selected_name)
        set_current_language(code)
        remember_ui_language(code)
        self._refresh_localized_ui()
        self.log(t("lang_changed_log", lang_name=selected_name))

    def _refresh_localized_ui(self):
        self._refresh_fiscal_year_labels()
        if hasattr(self, "version_lbl"):
            self.version_lbl.configure(text=t("app_version", version=self.application_version))
        if hasattr(self, "lang_lbl"):
            self.lang_lbl.configure(text=t("language_label"))
        if hasattr(self, "open_proj_btn"):
            self.open_proj_btn.configure(text=t("open_project_btn"))
        if hasattr(self, "create_proj_btn"):
            self.create_proj_btn.configure(text=t("create_project_btn"))
        if hasattr(self, "config_proj_btn"):
            self.config_proj_btn.configure(text=t("config_project_btn"))
        if hasattr(self, "fiscal_year_lbl"):
            self.fiscal_year_lbl.configure(text=t("fiscal_year_label"))
        if hasattr(self, "exchange_rate_lbl"):
            self.exchange_rate_lbl.configure(text=t("exchange_rate_label"))
        if hasattr(self, "exchange_rate_hint_lbl"):
            self.exchange_rate_hint_lbl.configure(text=t("exchange_rate_hint"))
        if hasattr(self, "template_lbl"):
            self.template_lbl.configure(text=t("template_label"))
        if hasattr(self, "browse_template_file_btn"):
            self.browse_template_file_btn.configure(text=t("btn_browse_file"))
        if hasattr(self, "browse_template_dir_btn"):
            self.browse_template_dir_btn.configure(text=t("btn_browse_dir"))
        if hasattr(self, "browse_source_dir_btn"):
            self.browse_source_dir_btn.configure(text=t("btn_browse_dir"))
        if hasattr(self, "browse_headcount_source_dir_btn"):
            self.browse_headcount_source_dir_btn.configure(text=t("btn_browse_dir"))
        if hasattr(self, "user_guide_btn"):
            self.user_guide_btn.configure(text=t("user_guide_btn"))
        if hasattr(self, "action_inputs_lbl"):
            self.action_inputs_lbl.configure(text=t("action_group_inputs_label"))
        if hasattr(self, "action_config_lbl"):
            self.action_config_lbl.configure(text=t("action_group_config_label"))
        if hasattr(self, "cost_source_lbl"):
            self.cost_source_lbl.configure(text=t("cost_source_dir_label"))
        if hasattr(self, "headcount_source_lbl"):
            self.headcount_source_lbl.configure(text=t("headcount_source_dir_label"))
        if hasattr(self, "update_db_btn"):
            self.update_db_btn.configure(text=t("update_db_btn"))
        if hasattr(self, "cc_lbl"):
            self.cc_lbl.configure(text=t("cost_center_label"))
        if hasattr(self, "cc_select_btn"):
            self.cc_select_btn.configure(text=t("select_room_btn"))
        if hasattr(self, "refresh_btn"):
            self.refresh_btn.configure(text=t("reload_cc_btn"))
        if hasattr(self, "cc_hint_lbl"):
            self.cc_hint_lbl.configure(text=t("cc_hint"))
        if hasattr(self, "workflow_guide_lbl"):
            self.workflow_guide_lbl.configure(text=t("workflow_guide_title"))
        if hasattr(self, "workflow_cards") and self.workflow_cards:
            step_keys = [
                ("1", "step1_title", "step1_desc"),
                ("2", "step2_title", "step2_desc"),
                ("3", "step3_title", "step3_desc"),
                ("4", "step4_title", "step4_desc"),
                ("5", "step5_title", "step5_desc"),
            ]
            for idx, (_card, _badge, title, detail) in enumerate(self.workflow_cards):
                if idx < len(step_keys):
                    num, t_key, d_key = step_keys[idx]
                    title.configure(text=f"{num}. {t(t_key)}")
                    detail.configure(text=t(d_key))
        if hasattr(self, "action_buttons"):
            for btn, key in self.action_buttons:
                btn.configure(text=t(key))
        if hasattr(self, "quick_check_btn"):
            self.quick_check_btn.configure(text=t("quick_check_btn"))
        if hasattr(self, "deep_scan_btn"):
            self.deep_scan_btn.configure(text=t("deep_scan_btn"))
        if hasattr(self, "start_btn"):
            self.start_btn.configure(text=t("start_pipeline_btn"))
        if hasattr(self, "log_title_lbl"):
            self.log_title_lbl.configure(text=t("process_log_title"))
        if hasattr(self, "headcount_source_status"):
            self._refresh_headcount_source_status()
        if hasattr(self, "preflight_status"):
            self._refresh_preflight_status()
        if hasattr(self, "uniform_policy_badge"):
            self._apply_uniform_policy_badge_state(self._uniform_badge_state)
        self._refresh_ai_chat_status_dot()
        if hasattr(self, "_mascot_text_lbl") and self._mascot_text_lbl is not None:
            self._mascot_text_lbl.configure(text=f"✦ {t('operations_business_chat_title')}")
        self._update_workflow_guide()
        self._update_cc_selection_summary()


    def _run_on_ui_thread(self, callback, *args, **kwargs):
        if threading.get_ident() == self.ui_thread_id:
            callback(*args, **kwargs)
            return
        self.ui_queue.put((callback, args, kwargs))

    def _drain_ui_queue(self):
        while True:
            try:
                callback, args, kwargs = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            callback(*args, **kwargs)
        self.root.after(50, self._drain_ui_queue)

    def log(self, message: str):
        if threading.get_ident() != self.ui_thread_id:
            self._run_on_ui_thread(self.log, message)
            return
        self.log_widget.configure(state=tk.NORMAL)
        self.log_widget.insert(tk.END, f"{datetime.now().strftime('[%H:%M:%S]')} {message}\n")
        self.log_widget.see(tk.END)
        self.log_widget.configure(state=tk.DISABLED)

    def install_content_package(self):
        fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
        if fiscal_year is None:
            messagebox.showerror(t("invalid_fiscal_year_title"), t("invalid_fiscal_year_msg"))
            return
        package_path = filedialog.askopenfilename(
            initialdir=BASE_DIR,
            title=t("choose_rule_pack_title"),
            filetypes=[(t("rule_pack_file_type"), "*.mpcontent")],
        )
        if not package_path:
            return
        try:
            installed_path = install_runtime_content_pack(
                package_path,
                BASE_DIR,
                fiscal_year=fiscal_year,
            )
        except ContentPackError as exc:
            message = _friendly_error_message(exc)
            self.log(t("update_pkg_install_failed", message=message))
            messagebox.showerror(t("invalid_rule_pack_title"), message)
            return
        except Exception as exc:
            message = _friendly_error_message(exc)
            self.log(t("update_pkg_install_failed", message=message))
            messagebox.showerror(t("cannot_install_rule_pack_title"), message)
            return
        self._mark_preflight_stale(force_refresh=True)
        self.log(t("update_pkg_activated", fy=fiscal_year, path=installed_path))
        messagebox.showinfo(
            t("installed_rule_pack_title"),
            t("installed_rule_pack_msg", fiscal_year=fiscal_year),
        )

    def _start_update_discovery(self):
        """Check configured sources after UI startup without blocking Tkinter."""
        if self._startup_update_prompted or getattr(self, "_application_update_running", False):
            return
        try:
            config = load_update_config(BASE_DIR)
            if not config["startup_check"] or not config["sources"]:
                return
            app_root = application_install_root(APP_DIR)
            current_version = current_release_version()
        except Exception as exc:
            self.log(t("update_startup_check_skipped", error=_friendly_error_message(exc)))
            return

        def worker():
            try:
                candidate = discover_available_update(
                    config["sources"],
                    current_version=current_version,
                    current_database_schema=CURRENT_SCHEMA_VERSION,
                    app_root=app_root,
                )
                self._run_on_ui_thread(
                    self._offer_discovered_update, candidate, app_root, current_version
                )
            except Exception as exc:
                self._run_on_ui_thread(
                    self.log,
                    t("update_check_failed", error=_friendly_error_message(exc)),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _offer_discovered_update(self, candidate, app_root, current_version):
        if candidate is None or self._startup_update_prompted or getattr(self, "_application_update_running", False):
            return
        self._startup_update_prompted = True
        notes = candidate.notes.strip() if candidate.notes else ""
        if notes:
            prompt = t("update_new_version_with_notes_prompt", version=candidate.version, current=current_version, notes=notes)
        else:
            prompt = t("update_new_version_prompt", version=candidate.version, current=current_version)
        if messagebox.askyesno(t("update_found_title"), prompt):
            self._install_discovered_update(candidate, app_root)
        else:
            self.log(t("update_deferred_log", version=candidate.version))

    def _install_discovered_update(self, candidate, app_root):
        if getattr(self, "_application_update_running", False):
            return
        self._application_update_running = True
        self.log(t("update_downloading_log", version=candidate.version))

        def worker():
            try:
                active_candidate = candidate
                if getattr(active_candidate, "is_delta", False) and active_candidate.size:
                    size_mb = active_candidate.size / (1024 * 1024)
                    self._run_on_ui_thread(
                        self.log,
                        f"Dùng gói cập nhật vi phân (Delta Update) {active_candidate.package_name} ({size_mb:.2f} MB).",
                    )
                try:
                    package_path = fetch_update_candidate(active_candidate, BASE_DIR)
                    state = install_runtime_application_update(
                        package_path,
                        app_root,
                        BASE_DIR,
                        current_database_schema=CURRENT_SCHEMA_VERSION,
                    )
                except Exception as delta_exc:
                    fallback_fn = getattr(active_candidate, "fallback_candidate", None)
                    fallback = fallback_fn() if callable(fallback_fn) else None
                    if not getattr(active_candidate, "is_delta", False) or fallback is None:
                        raise
                    LOGGER.warning("Delta update failed; trying the full package", exc_info=True)
                    self._run_on_ui_thread(
                        self.log,
                        f"Gói delta không áp dụng được ({_friendly_error_message(delta_exc)}); "
                        f"tự động chuyển sang gói đầy đủ {fallback.package_name}.",
                    )
                    package_path = fetch_update_candidate(fallback, BASE_DIR)
                    state = install_runtime_application_update(
                        package_path,
                        app_root,
                        BASE_DIR,
                        current_database_schema=CURRENT_SCHEMA_VERSION,
                    )
                self._run_on_ui_thread(self._finish_application_update, state, None)
            except Exception as exc:
                self._run_on_ui_thread(self._finish_application_update, None, exc)

        threading.Thread(target=worker, daemon=True).start()

    def install_application_update(self):
        if getattr(self, "_application_update_running", False):
            return
        try:
            app_root = application_install_root(APP_DIR)
            config = load_update_config(BASE_DIR)
            current_version = current_release_version()
        except Exception as exc:
            messagebox.showerror(t("cannot_auto_update_title"), _friendly_error_message(exc))
            return
        if not config["sources"]:
            messagebox.showerror(
                t("no_update_source_title"),
                t("no_update_source_msg"),
            )
            return
        self._application_update_running = True
        self.log(t("update_scanning_log"))

        def worker():
            try:
                reachable_sources = []
                source_errors = []
                for source in config["sources"]:
                    if not source.get("enabled", True):
                        continue
                    try:
                        validated = validate_update_source(
                            str(source.get("type", "")),
                            str(source.get("location", "")),
                            enabled=True,
                        )
                        check_update_source(validated)
                        reachable_sources.append(source)
                    except Exception as exc:
                        source_errors.append(_friendly_error_message(exc))
                if not reachable_sources:
                    detail = source_errors[0] if source_errors else t("update_no_source_enabled")
                    raise UpdateDeliveryError(detail)
                candidate = discover_available_update(
                    reachable_sources,
                    current_version=current_version,
                    current_database_schema=CURRENT_SCHEMA_VERSION,
                    app_root=app_root,
                )
            except Exception as exc:
                self._run_on_ui_thread(
                    self._finish_manual_update_discovery,
                    None,
                    app_root,
                    current_version,
                    exc,
                )
                return
            self._run_on_ui_thread(
                self._finish_manual_update_discovery,
                candidate,
                app_root,
                current_version,
                None,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _finish_manual_update_discovery(self, candidate, app_root, current_version, error):
        self._application_update_running = False
        if error is not None:
            message = _friendly_error_message(error)
            self.log(t("update_scan_failed", message=message))
            messagebox.showerror(t("cannot_auto_update_title"), message)
            return
        if candidate is None:
            self.log(t("update_already_latest", current=current_version))
            messagebox.showinfo(
                t("latest_version_title"),
                t("latest_version_msg", version=current_version),
            )
            return
        notes = candidate.notes.strip() if candidate.notes else ""
        if notes:
            prompt = t("update_new_version_with_notes_prompt", version=candidate.version, current=current_version, notes=notes)
        else:
            prompt = t("update_new_version_prompt", version=candidate.version, current=current_version)
        if messagebox.askyesno(t("update_found_title"), prompt):
            self._install_discovered_update(candidate, app_root)
        else:
            self.log(t("update_deferred_log", version=candidate.version))

    def _on_main_window_close(self):
        """Closing mid-update kills the worker thread and leaves a partial version."""
        if getattr(self, "_application_update_running", False) and not messagebox.askyesno(
            t("update_found_title"), t("update_running_close_prompt"), default="no", icon="warning"
        ):
            return
        self.root.destroy()

    def _finish_application_update(self, state, error):
        self._application_update_running = False
        if error is not None:
            self.log(t("update_app_failed", error=error))
            LOGGER.error("Application update failed", exc_info=error)
            messagebox.showerror(
                t("update_failed_title"),
                t("update_failed_msg", reason=str(error)),
            )
            return
        version = state.get("version", t("update_version_latest_word")) if isinstance(state, dict) else t("update_version_latest_word")
        self.log(t("update_app_activated", version=version))
        messagebox.showinfo(
            t("update_ready_title"),
            t("update_ready_msg", version=version),
        )
        try:
            app_root = application_install_root(APP_DIR)
            entrypoint = launch_activated_update(app_root, current_pid=os.getpid())
        except Exception as exc:
            self.log(t("update_restart_failed", error=exc))
            messagebox.showerror(
                t("cannot_auto_restart_title"),
                t("cannot_auto_restart_msg"),
            )
            return
        self.log(f"Đã lên lịch khởi động phiên bản mới: {entrypoint}")
        self.root.quit()
        self.root.destroy()
        if "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                if sys.stdout is not None:
                    sys.stdout.flush()
                if sys.stderr is not None:
                    sys.stderr.flush()
            except Exception:
                LOGGER.debug("Ignored error in _finish_application_update", exc_info=True)
            os._exit(0)

    def browse_template(self):
        current = self.template_path.get().strip()
        if os.path.isdir(current):
            initial_dir = current
        elif os.path.isfile(current):
            initial_dir = os.path.dirname(current)
        else:
            initial_dir = BASE_DIR
        path = filedialog.askopenfilename(initialdir=initial_dir, filetypes=[(t("excel_file_type"), "*.xlsx")])
        if path:
            validation_error = _validate_selected_template(path, self._current_fiscal_year())
            if validation_error:
                messagebox.showerror(t("invalid_template_title"), validation_error)
                return
            self._suspend_source_traces = True
            try:
                self.template_path.set(path)
                self._save_path_preference("template_path", path, "Selected FORM template")
                self._reload_exchange_rate_from_template()
            finally:
                self._suspend_source_traces = False
            self._mark_preflight_stale()

    def browse_template_dir(self):
        current = self.template_path.get().strip()
        if os.path.isdir(current):
            initial_dir = current
        elif os.path.isfile(current):
            initial_dir = os.path.dirname(current)
        else:
            initial_dir = BASE_DIR
        path = filedialog.askdirectory(initialdir=initial_dir)
        if path:
            validation_error = _validate_selected_template(path, self._current_fiscal_year())
            if validation_error:
                messagebox.showerror(t("invalid_template_title"), validation_error)
                return
            self._suspend_source_traces = True
            try:
                self.template_path.set(path)
                self._save_path_preference("template_path", path, "Selected FORM template directory")
                self._reload_exchange_rate_from_template()
            finally:
                self._suspend_source_traces = False
            self._mark_preflight_stale()

    def open_uniform_policy_editor(
        self,
        *,
        target_var: tk.StringVar | None = None,
        parent: tk.Misc | None = None,
    ):
        fiscal_year = self._current_fiscal_year()
        current_editor = getattr(self, "_uniform_policy_editor", None)
        if current_editor is not None:
            try:
                is_open = bool(current_editor.winfo_exists())
            except tk.TclError:
                is_open = False
                self._uniform_policy_editor = None
            if is_open and getattr(current_editor, "_fiscal_year", fiscal_year) != fiscal_year:
                closer = getattr(current_editor, "_request_close", current_editor.destroy)
                closer()
                try:
                    still_open = bool(current_editor.winfo_exists())
                except tk.TclError:
                    still_open = False
                if still_open:
                    self._focus_existing_editor("_uniform_policy_editor", parent=parent)
                    return
                self._uniform_policy_editor = None

        self._uniform_policy_target_var = target_var
        if self._focus_existing_editor("_uniform_policy_editor", parent=parent):
            existing = getattr(self, "_uniform_policy_editor", None)
            if existing is not None and parent is not None:
                transfer_modal_grab(existing, force=False)
                if parent is not self.root and isinstance(parent, tk.Misc):
                    def _on_modal_parent_destroy(
                        event: tk.Event,
                        win: tk.Misc = existing,
                        owner_win: tk.Misc = parent,
                        bound_var: tk.StringVar | None = target_var,
                    ) -> None:
                        if getattr(event, "widget", None) is not owner_win:
                            return
                        if getattr(self, "_uniform_policy_target_var", None) is bound_var:
                            self._uniform_policy_target_var = None
                        try:
                            if not win.winfo_exists():
                                return
                            if getattr(win, "_mp_prev_grab", None) is owner_win:
                                win._mp_prev_grab = None  # type: ignore[attr-defined]
                                if win.grab_current() is win:
                                    win.grab_release()
                            if self.root.winfo_exists():
                                win.transient(self.root)
                                enable_window_minmax_buttons(win)
                        except tk.TclError:
                            pass

                    parent.bind("<Destroy>", _on_modal_parent_destroy, add="+")
            return
        from src.services.uniform_policy_store import shared_uniform_policy_path
        from src.ui.uniform_policy_dialog import build_uniform_policy_editor

        paths = self._project_paths(fiscal_year)
        shared_path = shared_uniform_policy_path(fiscal_year, runtime_root=self.project.root_dir)
        current_policy = target_var.get().strip() if target_var is not None else (paths.uniform_policy_path or "")

        def _set_active_target_var(value: str) -> None:
            active_target = getattr(self, "_uniform_policy_target_var", None)
            if active_target is None:
                return
            try:
                active_target.set(value)
            except tk.TclError:
                self._uniform_policy_target_var = None

        def _get_pinned_policy_path() -> str | None:
            return self.project.configured_uniform_policy_path(fiscal_year)

        def _handle_saved(saved_path: str) -> None:
            self.project.update_fiscal_paths(
                fiscal_year,
                uniform_policy_path=saved_path,
                uniform_policy_prefer_shared=False,
            )
            self.project.save()
            _set_active_target_var(saved_path)
            self._refresh_uniform_policy_badge()
            self._mark_preflight_stale(force_refresh=True)
            self.log(f"Đã lưu bảng quy định đồng phục FY{fiscal_year}: {saved_path}")

        def _handle_published_lan(published_path: str) -> None:
            try:
                auto_resolved = resolve_uniform_policy_path(fiscal_year, base_dir=self.project.root_dir)
            except ValueError:
                auto_resolved = None
            matches_auto = bool(
                auto_resolved
                and os.path.normcase(os.path.abspath(auto_resolved))
                == os.path.normcase(os.path.abspath(published_path))
            )
            stored_value = "" if matches_auto else published_path
            self.project.update_fiscal_paths(
                fiscal_year,
                uniform_policy_path=stored_value,
                uniform_policy_prefer_shared=matches_auto,
            )
            self.project.save()
            _set_active_target_var(stored_value)
            self._refresh_uniform_policy_badge()
            self._mark_preflight_stale(force_refresh=True)
            self.log(f"Đã xuất bảng quy định đồng phục FY{fiscal_year} lên LAN dùng chung: {published_path}")

        def _handle_use_lan_default(lan_path: str) -> None:
            try:
                auto_resolved = resolve_uniform_policy_path(fiscal_year, base_dir=self.project.root_dir)
            except ValueError:
                auto_resolved = None
            matches_auto = bool(
                auto_resolved
                and os.path.normcase(os.path.abspath(auto_resolved))
                == os.path.normcase(os.path.abspath(lan_path))
            )
            stored_value = "" if matches_auto else lan_path
            self.project.update_fiscal_paths(
                fiscal_year,
                uniform_policy_path=stored_value,
                uniform_policy_prefer_shared=True,
            )
            self.project.save()
            _set_active_target_var(stored_value)
            self._refresh_uniform_policy_badge()
            self._mark_preflight_stale(force_refresh=True)
            self.log(f"Đã chuyển bảng quy định đồng phục FY{fiscal_year} sang dùng tự động theo LAN: {lan_path}")

        def _handle_lan_reloaded(lan_path: str) -> None:
            self._refresh_uniform_policy_badge()
            self._mark_preflight_stale(force_refresh=True)
            self.log(f"Đã tải lại bảng quy định đồng phục FY{fiscal_year} từ LAN: {lan_path}")

        def _handle_deleted(removed_path: str) -> None:
            active = self.project.configured_uniform_policy_path(fiscal_year) or ""
            if not active or os.path.normcase(os.path.realpath(active)) == os.path.normcase(os.path.realpath(removed_path)):
                self.project.update_fiscal_paths(
                    fiscal_year,
                    uniform_policy_path="",
                    uniform_policy_prefer_shared=True,
                )
                self.project.save()
            _set_active_target_var("")
            self._refresh_uniform_policy_badge()
            self._mark_preflight_stale(force_refresh=True)
            self.log(f"Đã xóa bảng quy định đồng phục FY{fiscal_year}: {removed_path}")

        owner = parent if parent is not None else self.root
        editor = build_uniform_policy_editor(
            owner,
            fiscal_year=fiscal_year,
            project_root=self.project.root_dir,
            template_path=self.template_path.get().strip(),
            current_policy_path=current_policy or None,
            on_saved=_handle_saved,
            on_deleted=_handle_deleted,
            shared_policy_path=shared_path,
            on_published_lan=_handle_published_lan,
            get_pinned_policy_path=_get_pinned_policy_path,
            on_use_lan_default=_handle_use_lan_default,
            on_lan_reloaded=_handle_lan_reloaded,
        )
        editor._fiscal_year = fiscal_year  # type: ignore[attr-defined]
        editor.bind(
            "<Destroy>",
            lambda event, win=editor: setattr(self, "_uniform_policy_target_var", None)
            if getattr(event, "widget", None) is win
            else None,
            add="+",
        )
        self._register_singleton_editor("_uniform_policy_editor", editor, preserve_protocol=True)

    def browse_source_dir(self):
        initial_dir = self.source_dir.get().strip()
        if not os.path.isdir(initial_dir):
            initial_dir = BASE_DIR
        path = filedialog.askdirectory(initialdir=initial_dir)
        if path:
            validation_error = _validate_selected_source_dir(path, self._current_fiscal_year())
            if validation_error:
                messagebox.showerror(t("invalid_cost_source_title"), validation_error)
                return
            self.source_dir.set(path)
            self._save_path_preference("cost_source_dir", path, "Selected cost source folder")

    def browse_headcount_source_dir(self):
        initial_dir = self.headcount_source_dir.get().strip()
        if not os.path.isdir(initial_dir):
            initial_dir = BASE_DIR
        path = filedialog.askdirectory(initialdir=initial_dir)
        if path:
            self.headcount_source_dir.set(path)
            try:
                self._save_path_preference(
                    "headcount_source_dir", path, "Department plan source folder"
                )
                self._set_headcount_source_status("hc_source_needs_sync")
            except Exception as exc:
                self.log(f"Không lưu được thư mục nguồn nhân sự đã chọn: {exc}")

    def cleanup_headcount_database(self):
        fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
        if fiscal_year is None:
            messagebox.showerror(t("invalid_fiscal_year_title"), t("invalid_fiscal_year_msg"))
            return

        conn = None
        try:
            conn = get_connection(self._operational_database())
            create_schema(conn)
            counts = count_headcount_truth_rows(conn, fiscal_year)
            if counts["total_rows"] == 0:
                messagebox.showinfo(
                    t("no_data_cleanup_title"),
                    t("no_data_cleanup_msg", fiscal_year=fiscal_year, start=counts['periods'][0] if counts['periods'] else "", end=counts['periods'][-1] if counts['periods'] else ""),
                )
                return

            confirmed = messagebox.askyesno(
                t("cleanup_confirm_title"),
                t(
                    "cleanup_confirm_msg",
                    fiscal_year=fiscal_year,
                    start=counts['periods'][0],
                    end=counts['periods'][-1],
                    hc_rows=counts['monthly_headcount_rows'],
                    time_rows=counts['headcount_time_rows'],
                    total_rows=counts['total_rows'],
                ),
                icon="warning",
            )
            if not confirmed:
                self.log(t("cleanup_cancelled_log", fiscal_year=fiscal_year))
                return

            result = cleanup_headcount_truth(conn, fiscal_year)
        except Exception as exc:
            self.log(t("cleanup_failed_log", fiscal_year=fiscal_year, error=str(exc)))
            messagebox.showerror(
                t("cleanup_failed_title"),
                f"{exc}",
            )
            return
        finally:
            if conn is not None:
                conn.close()

        self._set_headcount_source_status("sync_cleaned_data", fy=fiscal_year)
        self.log(
            t(
                "sync_cleaned_truth",
                fy=fiscal_year,
                hc=result['monthly_headcount_rows'],
                time=result['headcount_time_rows'],
            )
        )
        messagebox.showinfo(
            t("cleanup_success_title"),
            t("cleanup_success_msg", total_rows=result['total_rows'], fiscal_year=fiscal_year),
        )

    def _confirm_headcount_source_exceptions(self, review):
        """Return approved/rejected file sets, or None when the user cancels."""
        unknown = list(review.get("unknown_cost_centers", []))
        mismatches = list(review.get("name_mismatches", []))
        if not unknown and not mismatches:
            return set(), set(), set()

        dialog = tk.Toplevel(self.root)
        dialog.title(t("headcount_source_exceptions_title"))
        dialog.transient(self.root)
        enable_window_minmax_buttons(dialog)
        outcome = {"value": None}

        buttons = ttk.Frame(dialog, padding=(14, 8, 14, 14))
        buttons.pack(side=tk.BOTTOM, fill=tk.X)

        outer = ttk.Frame(dialog, padding=14)
        outer.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        guide_lbl = ttk.Label(
            outer,
            text=t("headcount_source_exceptions_guide"),
            wraplength=880,
            justify=tk.LEFT,
        )
        guide_lbl.pack(fill=tk.X, pady=(0, 10))
        wrap_labels = [guide_lbl]

        canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=canvas.yview)
        content = ttk.Frame(canvas)
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window_id, width=event.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        bind_mousewheel_to_canvas(dialog, canvas)

        variables = []

        def add_group(title, items, explanation, kind):
            if not items:
                return
            ttk.Label(content, text=title, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(8, 2))
            exp_lbl = ttk.Label(content, text=explanation, wraplength=850, justify=tk.LEFT)
            exp_lbl.pack(anchor="w", pady=(0, 6))
            wrap_labels.append(exp_lbl)
            for parsed in items:
                variable = tk.BooleanVar(master=dialog, value=False)
                expected = " / ".join(
                    value for value in (
                        getattr(parsed, "department_name_jp", ""),
                        getattr(parsed, "department_name_vn", ""),
                    ) if value
                )
                label = (
                    f"CC {parsed.cc_code} — B5: {parsed.department_name}\n"
                    f"Tệp: {os.path.basename(parsed.path)}"
                )
                if expected:
                    label += f"\nLookup dự kiến: {expected}"
                ttk.Checkbutton(content, text=label, variable=variable).pack(
                    anchor="w", fill=tk.X, padx=(12, 0), pady=5
                )
                variables.append((kind, os.path.abspath(parsed.path), variable))

        add_group(
            t("headcount_source_unknown_cc_group"),
            unknown,
            t("headcount_source_unknown_cc_desc"),
            "unknown",
        )
        add_group(
            t("headcount_source_name_mismatch_group"),
            mismatches,
            t("headcount_source_name_mismatch_desc"),
            "name",
        )
        bind_dynamic_wraplength(outer, wrap_labels, padding=40, min_wrap=280)

        def submit():
            approved_unknown = {path for kind, path, var in variables if kind == "unknown" and var.get()}
            rejected_unknown = {path for kind, path, var in variables if kind == "unknown" and not var.get()}
            approved_names = {path for kind, path, var in variables if kind == "name" and var.get()}
            outcome["value"] = (approved_unknown, rejected_unknown, approved_names)
            dialog.destroy()

        ttk.Button(buttons, text=t("btn_cancel"), command=dialog.destroy).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(buttons, text=t("btn_continue_selection"), command=submit).pack(side=tk.RIGHT)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        place_window_in_work_area(dialog, 940, 620, parent=self.root, min_width=680, min_height=420)
        restore_grab = transfer_modal_grab(dialog, force=True)
        try:
            self.root.wait_window(dialog)
        finally:
            restore_grab()
        return outcome["value"]

    def update_headcount_database(self):
        source_dir = self.headcount_source_dir.get().strip()
        if not os.path.isdir(source_dir):
            messagebox.showerror(t("invalid_source_title"), t("invalid_headcount_source_msg"))
            return
        conn = None
        try:
            fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
            if fiscal_year is None:
                raise ValueError(t("invalid_fiscal_year_msg"))
            conn = get_connection(self._operational_database())
            create_schema(conn)
            review = review_headcount_time_sources(conn, source_dir, fiscal_year)
            approvals = self._confirm_headcount_source_exceptions(review)
            if approvals is None:
                self.log(t("sync_cancelled"))
                return
            approved_unknown, rejected_unknown, approved_names = approvals
            result = import_headcount_time_sources(
                conn,
                source_dir,
                fiscal_year,
                approved_unknown_files=approved_unknown,
                rejected_unknown_files=rejected_unknown,
                approved_name_files=approved_names,
                scan_results=review["results"],
            )
        except Exception as exc:
            message = _friendly_error_message(exc)
            self.log(t("sync_failed", message=message))
            messagebox.showerror(t("update_db_failed_title"), message)
            return
        finally:
            if conn is not None:
                conn.close()
        for parsed, reason in result["skipped"]:
            self.log(t("sync_not_loaded_file", filename=os.path.basename(parsed.path), reason=reason))
        for parsed in result["errors"]:
            self.log(t("sync_error_file", filename=os.path.basename(parsed.path), error='; '.join(parsed.errors)))
        self._set_headcount_source_status(
            "sync_imported_summary",
            imported=result['imported_files'],
            total=result['files'],
            rows=result['imported_rows'],
            split=result.get('split_required_files', 0),
            skipped=len(result['skipped']),
            errors=len(result['errors']),
            time=f"{datetime.now():%H:%M}",
        )
        text = self.headcount_source_status.get()
        self.log(text)
        detail_lines = []
        for parsed, reason in result["skipped"]:
            detail_lines.append(
                t(
                    "sync_skip_detail",
                    filename=os.path.basename(parsed.path),
                    cc=parsed.cc_code or '?',
                    dept=parsed.department_name or '?',
                    reason=reason,
                )
            )
        for parsed in result["errors"]:
            detail_lines.append(
                t(
                    "sync_error_detail",
                    filename=os.path.basename(parsed.path),
                    errors='; '.join(parsed.errors) or '?',
                )
            )
        confirmed_unknown = result.get("confirmed_unknown_cost_centers", [])
        if confirmed_unknown:
            detail_lines.append(
                t("sync_master_recommendation")
                + "\n  ".join(
                    f"CC {parsed.cc_code} — {parsed.department_name}" for parsed in confirmed_unknown
                )
            )
        message = text
        if detail_lines:
            message += "\n\n" + t("sync_files_to_check") + "\n\n".join(detail_lines)
        messagebox.showinfo(t("update_db_success_title"), message)

    def open_output_cost_row_ordering(self):
        if self._focus_existing_editor("_output_cost_row_order_editor"):
            return
        try:
            fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
            output_dir = self._project_paths(fiscal_year).output_dir if fiscal_year is not None else BASE_DIR
        except (TypeError, ValueError, AttributeError):
            output_dir = BASE_DIR
        selected_path = filedialog.askopenfilename(
            initialdir=output_dir if os.path.isdir(output_dir) else BASE_DIR,
            title=t("output_cost_row_order_choose"),
            filetypes=[(t("excel_file_type"), "*.xlsx")],
        )
        if selected_path:
            self._open_cost_row_ordering_dialog(selected_path)

    @property
    def ALL_COST_CENTERS_LABEL(self) -> str:
        return t("all_cost_centers_label")

    def _update_cc_selection_summary(self) -> None:
        selected = list(getattr(self, "_selected_cc_values", []))
        available = list(getattr(self, "_available_cc_choices", []))
        if not selected:
            summary = t("no_cc_selected")
        elif available and len(selected) == len(available):
            summary = t("all_cc_selected", count=len(available))
        elif len(selected) == 1:
            summary = selected[0]
        else:
            summary = t("selected_cc_count", count=len(selected))
        self.cc_code_filter.set(summary)
        self._update_workflow_guide()

    def _set_cc_choices(self, choices) -> None:
        """Refresh available CCs while retaining every still-valid selection."""
        values = list(dict.fromkeys(str(choice).strip() for choice in choices if str(choice).strip()))
        current = list(getattr(self, "_selected_cc_values", []))
        self._available_cc_choices = values
        self._selected_cc_values = [choice for choice in current if choice in values]
        self._update_cc_selection_summary()

    def _open_cc_selection_dialog(self) -> None:
        choices = list(getattr(self, "_available_cc_choices", []))
        if not choices:
            messagebox.showwarning(
                t("no_cc_warning_title"),
                t("no_cc_warning_msg"),
            )
            return

        dialog = tk.Toplevel(self.root)
        dialog.title(t("cc_dialog_title"))
        dialog.transient(self.root)
        enable_window_minmax_buttons(dialog)

        heading_lbl = ttk.Label(
            dialog,
            text=t("cc_dialog_heading"),
            font=("Segoe UI", 14, "bold"),
            justify="left",
            wraplength=600,
        )
        heading_lbl.pack(side="top", anchor="w", fill="x", padx=18, pady=(14, 4))
        desc_lbl = ttk.Label(
            dialog,
            text=t("cc_dialog_desc"),
            justify="left",
            wraplength=600,
        )
        desc_lbl.pack(side="top", anchor="w", fill="x", padx=18, pady=(0, 10))
        bind_dynamic_wraplength(dialog, (heading_lbl, desc_lbl), padding=36, min_wrap=280)

        search_shell = ttk.Frame(dialog)
        search_shell.pack(side="top", fill="x", padx=18, pady=(0, 8))
        ttk.Label(search_shell, text=t("cc_search_label")).pack(side="left")
        search_var = tk.StringVar(master=dialog)
        search_entry = ttk.Entry(search_shell, textvariable=search_var, width=30)
        search_entry.pack(side="left", padx=(6, 6), fill="x", expand=True)
        search_result = ttk.Label(search_shell, text=t("cc_search_matches", count=len(choices)))
        search_result.pack(side="left", padx=(0, 6))

        actions = ttk.Frame(dialog)
        actions.pack(side="bottom", fill="x", padx=18, pady=12)

        list_shell = ttk.Frame(dialog)
        list_shell.pack(side="top", fill="both", expand=True, padx=18)
        canvas = tk.Canvas(list_shell, highlightthickness=1, highlightbackground="#cbd5e1")
        scrollbar = ttk.Scrollbar(list_shell, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bind_mousewheel_to_canvas(dialog, canvas)
        checklist = ttk.Frame(canvas, padding=8)
        checklist_window = canvas.create_window((0, 0), window=checklist, anchor="nw")
        checklist.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(checklist_window, width=event.width),
        )

        selected = set(getattr(self, "_selected_cc_values", []))
        variables = {}
        for choice in choices:
            variable = tk.BooleanVar(master=dialog, value=choice in selected)
            variables[choice] = variable
        checkbuttons = {}

        def render_filtered_choices(*_args) -> None:
            for checkbutton in checkbuttons.values():
                checkbutton.destroy()
            checkbuttons.clear()
            visible_choices = _filter_cost_center_choices(choices, search_var.get())
            for row, choice in enumerate(visible_choices):
                checkbutton = ttk.Checkbutton(checklist, text=choice, variable=variables[choice])
                checkbutton.grid(row=row, column=0, sticky="w", pady=2)
                checkbuttons[choice] = checkbutton
            search_result.configure(text=t("cc_search_matches", count=len(visible_choices)))
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.yview_moveto(0)

        def clear_search() -> None:
            search_var.set("")
            search_entry.focus_set()

        ttk.Button(search_shell, text=t("cc_search_clear"), command=clear_search).pack(side="right")
        search_var.trace_add("write", render_filtered_choices)
        render_filtered_choices()
        search_entry.focus_set()

        def set_all(value: bool) -> None:
            for variable in variables.values():
                variable.set(value)

        def apply_selection() -> None:
            self._selected_cc_values = [
                choice for choice in choices if variables[choice].get()
            ]
            self._update_cc_selection_summary()
            self._mark_preflight_stale()
            dialog.destroy()

        ttk.Button(actions, text=t("btn_select_all"), command=lambda: set_all(True)).pack(side="left")
        ttk.Button(actions, text=t("btn_deselect_all"), command=lambda: set_all(False)).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(actions, text=t("btn_cancel"), command=dialog.destroy).pack(side="right")
        ttk.Button(actions, text=t("btn_apply"), style="Primary.TButton", command=apply_selection).pack(
            side="right", padx=(0, 6)
        )
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        place_window_in_work_area(dialog, 660, 580, parent=self.root, min_width=520, min_height=380)
        transfer_modal_grab(dialog, force=True)

    def load_cc_list(self):
        db_path = self._operational_database()

        if not os.path.exists(db_path):
            self._set_cc_choices([])
            self.log(t("cc_no_base_data"))
            return

        conn = None
        try:
            conn = get_connection(db_path)
            rows = conn.execute("SELECT code, name_jp FROM dim_cost_centers ORDER BY code").fetchall()
            self._set_cc_choices([f"{row['code']} - {row['name_jp']}" for row in rows])
            if not rows:
                self.log(t("cc_empty_in_db"))
        except Exception as exc:
            self._set_cc_choices([])
            self.log(t("cc_load_error", error=exc))
        finally:
            if conn is not None:
                conn.close()

    def refresh_cost_centers_from_form(self):
        """Refresh existing CCs, or seed an empty master from the selected FORM."""
        db_path = self._operational_database()
        conn = None
        self.refresh_btn.configure(state=tk.DISABLED)
        try:
            conn = get_connection(db_path)
            create_schema(conn)
            current_count = int(conn.execute("SELECT COUNT(*) FROM dim_cost_centers").fetchone()[0])
            if current_count:
                rows = conn.execute(
                    "SELECT code, name_jp FROM dim_cost_centers ORDER BY code"
                ).fetchall()
                self._set_cc_choices([f"{row['code']} - {row['name_jp']}" for row in rows])
                self.log(t("cc_refreshed_from_db", count=current_count))
                return

            template = self.template_path.get().strip()
            template_error = _validate_selected_template(template, self._current_fiscal_year())
            if template_error:
                raise ValueError(template_error)

            loaded_count = load_cost_centers(conn, template)
            if loaded_count <= 0:
                raise RuntimeError(t("cc_form_no_valid_cc"))

            rows = conn.execute(
                "SELECT code, name_jp FROM dim_cost_centers ORDER BY code"
            ).fetchall()
            self._set_cc_choices([f"{row['code']} - {row['name_jp']}" for row in rows])
            self.log(t("cc_loaded_from_form", count=loaded_count))
            messagebox.showinfo(
                t("reload_cc_success_title"),
                t("reload_cc_success_msg", count=loaded_count),
            )
        except Exception as exc:
            message = _friendly_error_message(exc)
            self.log(t("cc_cannot_load_from_form", message=message))
            messagebox.showerror(t("reload_cc_failed_title"), message)
        finally:
            if conn is not None:
                conn.close()
            self.refresh_btn.configure(state=tk.NORMAL)

    def auto_init_master_data(self):
        """Automatically load master data if FORM.xlsx is available in current dir."""
        if self.syncing_master: return

        template = self.template_path.get()
        if not os.path.exists(template):
            template = _default_template_path()
            if not os.path.exists(template):
                return

        self.syncing_master = True
        self.log(t("auto_init_heading"))
        self.log(t("auto_init_template", path=template))
        self.log(t("auto_init_source", path=self.source_dir.get() or BASE_DIR))

        sync_db_path = self._operational_database()
        sync_fiscal_year = self._current_fiscal_year()

        def run_sync():
            try:
                db_path = sync_db_path
                fiscal_year = sync_fiscal_year
                content_rules = load_runtime_content_rules(BASE_DIR, fiscal_year=fiscal_year)
                load_all(
                    db_path=db_path,
                    template_path=template,
                    fiscal_year=fiscal_year,
                    content_rules=content_rules,
                )
                self.log(t("auto_init_success"))
                self._run_on_ui_thread(lambda: self.root.after(100, self.load_cc_list))
            except Exception as e:
                self.log(t("auto_init_failed", error=e))
            finally:
                self._run_on_ui_thread(setattr, self, "syncing_master", False)

        threading.Thread(target=run_sync, daemon=True).start()

    def _get_cc_choices(self):
        db_path = self._operational_database()
        if not os.path.exists(db_path):
            return []
        conn = get_connection(db_path)
        try:
            rows = conn.execute("SELECT code, name_jp FROM dim_cost_centers ORDER BY code").fetchall()
            return [f"{row['code']} - {row['name_jp']}" for row in rows]
        finally:
            conn.close()

    def _read_manual_headcount_rows(self, csv_path: str):
        if not os.path.exists(csv_path):
            return []
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            return list(reader)

    def _write_manual_headcount_rows(self, csv_path: str, rows):
        fieldnames = [
            "cc_code",
            "period",
            "headcount_staff",
            "headcount_worker",
            "headcount_male",
            "headcount_female",
            "description",
        ]
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def _read_csv_rows(self, csv_path: str):
        if not os.path.exists(csv_path):
            return []
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            return list(reader)

    def _write_csv_rows(self, csv_path: str, fieldnames, rows):
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def _read_manual_bus_headcount_rows(self, csv_path: str):
        rows = self._read_csv_rows(csv_path)
        return [
            {column: str(row.get(column, "") or "").strip() for column in BUS_DRIVER_COLUMNS}
            for row in rows
        ]

    def _write_manual_bus_headcount_rows(self, csv_path: str, rows):
        self._write_csv_rows(csv_path, BUS_DRIVER_COLUMNS, rows)

    def open_variance_tab(self):
        if self._focus_existing_editor("_variance_editor"):
            return
        try:
            from src.ui.tabs.variance_tab import VarianceTab
        except ImportError as e:
            from tkinter import messagebox
            messagebox.showerror(t("missing_lib_title"), t("missing_lib_msg"))
            return

        editor = tk.Toplevel(self.root)
        editor.title(t("variance_analysis_btn"))
        width, height = MPManagerApp._initial_window_size(self.root.winfo_screenwidth(), self.root.winfo_screenheight())
        # Keep the YoY work window associated with its parent.  Without this,
        # Windows can put it behind the main MP window after a file dialog or
        # a message box takes focus.
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)
        place_window_in_work_area(editor, width, height, parent=self.root, min_width=800, min_height=540)
        editor.lift()
        editor.focus_force()
        self._register_singleton_editor("_variance_editor", editor)
        VarianceTab(editor)

    def _focus_existing_editor(self, attribute_name: str, *, parent: tk.Misc | None = None) -> bool:
        """Raise a still-open editor instead of creating a conflicting copy."""
        editor = getattr(self, attribute_name, None)
        if editor is None:
            return False
        try:
            if not editor.winfo_exists():
                setattr(self, attribute_name, None)
                return False
            editor.deiconify()
            editor.transient(parent if parent is not None else self.root)
            enable_window_minmax_buttons(editor)
            editor.lift()
            editor.focus_force()
            return True
        except tk.TclError:
            setattr(self, attribute_name, None)
            return False

    def _register_singleton_editor(
        self,
        attribute_name: str,
        editor: tk.Toplevel,
        *,
        preserve_protocol: bool = False,
    ):
        """Remember an editor and release its slot whether it closes normally or externally."""
        setattr(self, attribute_name, editor)

        def close_editor():
            if getattr(self, attribute_name, None) is editor:
                setattr(self, attribute_name, None)
            if editor.winfo_exists():
                editor.destroy()

        def clear_reference(event):
            if event.widget is editor and getattr(self, attribute_name, None) is editor:
                setattr(self, attribute_name, None)

        if not preserve_protocol:
            editor.protocol("WM_DELETE_WINDOW", close_editor)
        editor.bind("<Destroy>", clear_reference, add="+")
        return close_editor

    def _parse_selected_cc_codes(self) -> tuple[str, ...]:
        selected = list(getattr(self, "_selected_cc_values", []))
        available = set(getattr(self, "_available_cc_choices", []))
        selected = [choice for choice in selected if choice in available]
        if not selected:
            raise ValueError(t("err_select_at_least_one_cc"))
        return tuple(
            choice.split(" - ")[0].strip() if " - " in choice else choice.strip()
            for choice in selected
        )

    def _all_cost_centers_selected(self) -> bool:
        available = list(getattr(self, "_available_cc_choices", []))
        selected = list(getattr(self, "_selected_cc_values", []))
        return bool(available) and len(selected) == len(available) and set(selected) == set(available)

    def _audit_output_dir(self) -> str:
        return self._project_paths().output_dir

    def _current_fiscal_year(self) -> int:
        parsed = _parse_valid_fiscal_year(self.fiscal_year.get())
        if parsed is not None:
            return parsed
        fallback = _parse_valid_fiscal_year(getattr(self, "_auto_path_fiscal_year", None))
        return fallback if fallback is not None else _default_fiscal_year()

    def _manual_event_ccs(self) -> set[str]:
        source_dir = self.source_dir.get() or BASE_DIR
        path = ensure_manual_event_drivers_template(source_dir, self._current_fiscal_year())
        return {
            str(row.get("cc_code", "")).strip()
            for row in self._read_csv_rows(path)
            if str(row.get("cc_code", "")).strip()
        }


    def _confirm_selected_form(self, template: str, fiscal_year: int) -> bool:
        """Allow a usable FORM silently and report only a FORM that cannot run."""
        inspection = inspect_form(template)
        if not inspection.is_valid:
            details: list[str] = []
            if inspection.structure_issues:
                details.extend(f"- {issue}" for issue in inspection.structure_issues)
            if inspection.issue_cells:
                details.append(f"- Ô còn dữ liệu cũ: {', '.join(inspection.issue_cells)}")
            message = t("invalid_form_structure_msg")
            if details:
                message = f"{message}\n\n" + "\n".join(details)
            messagebox.showerror(
                t("invalid_form_structure_title"),
                message,
            )
            return False
        return True

    def _set_pipeline_ui_busy(self, busy: bool) -> None:
        """Prevent edits or project changes from racing a running calculation."""
        self._pipeline_busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for attribute_name in (
            "cc_select_btn",
            "refresh_btn",
            "update_db_btn",
            "deep_scan_btn",
            "open_proj_btn",
            "create_proj_btn",
            "config_proj_btn",
            "browse_template_file_btn",
            "browse_template_dir_btn",
            "browse_source_dir_btn",
            "browse_headcount_source_dir_btn",
            "fiscal_year_entry",
            "exchange_rate_entry",
            "template_path_entry",
            "source_dir_entry",
            "headcount_source_dir_entry",
        ):
            widget = getattr(self, attribute_name, None)
            if widget is not None:
                widget.configure(state=state)
        lang_combo = getattr(self, "lang_combo", None)
        if lang_combo is not None:
            lang_combo.configure(state=tk.DISABLED if busy else "readonly")
        for button, _key in getattr(self, "action_buttons", ()):
            button.configure(state=state)
        if hasattr(self, "start_btn"):
            self.start_btn.configure(state=tk.DISABLED if busy else tk.NORMAL)

    def start_pipeline(self):
        try:
            fiscal_year = _parse_valid_fiscal_year(self.fiscal_year.get())
            if fiscal_year is None:
                raise ValueError(t("invalid_fiscal_year_msg"))
            exchange_rate = validate_exchange_rate(self.exchange_rate.get())

            selected_ccs = self._parse_selected_cc_codes()
            all_cost_centers = self._all_cost_centers_selected()
            run_targets: tuple[str | None, ...] = (None,) if all_cost_centers else selected_ccs

            template = self.template_path.get().strip()
            source = self.source_dir.get().strip()
            template_error = _validate_selected_template(template, fiscal_year)
            if template_error:
                messagebox.showerror(t("invalid_template_title"), template_error)
                return
            if not self._confirm_selected_form(template, fiscal_year):
                return

            source_error = _validate_selected_source_dir(source, fiscal_year)
            if source_error:
                messagebox.showerror(t("invalid_cost_source_title"), source_error)
                return

            if self.syncing_master:
                messagebox.showinfo(
                    t("syncing_data_title"),
                    t("syncing_data_msg"),
                )
                return

            headcount_source = self.headcount_source_dir.get().strip()
            if not os.path.isdir(headcount_source):
                messagebox.showerror(t("error_title"), t("invalid_headcount_dir_msg"))
                return
            coverage = self._selected_headcount_source_coverage(
                fiscal_year,
                headcount_source,
                selected_ccs,
            )
            if coverage["missing_cc_codes"]:
                message = _headcount_coverage_error_message(fiscal_year, coverage)
                self.log(message)
                messagebox.showerror(t("missing_headcount_title"), message)
                self._mark_preflight_stale(force_refresh=True)
                return
            missing_baselines = self._missing_baseline_ccs_for_selection(
                fiscal_year,
                selected_ccs,
            )
            if missing_baselines:
                self.log(t("hc_baseline_missing_before_calc", cc=", ".join(missing_baselines)))
                target_cc = selected_ccs[0] if len(selected_ccs) == 1 else None
                self._open_baseline_recovery_dialog(
                    fiscal_year,
                    target_cc,
                    missing_baselines,
                )
                return
            paths = self._project_paths(fiscal_year)
            try:
                resolved_uniform_policy = resolve_uniform_policy_path(
                    fiscal_year,
                    paths.uniform_policy_path,
                    base_dir=self.project.root_dir,
                )
            except ValueError as exc:
                messagebox.showerror(
                    t("source_not_verified_title"),
                    _friendly_error_message(exc),
                )
                self._mark_preflight_stale()
                return
            signature = _preflight_approval_signature(
                fiscal_year,
                template,
                source,
                headcount_source,
                exchange_rate,
                resolved_uniform_policy,
                paths.manual_input_store,
                self._operational_database(),
            )
            approved_report = self._approved_preflight_report
            if (
                signature != self._approved_preflight_signature
                or not getattr(approved_report, "can_run", False)
            ):
                messagebox.showerror(
                    t("source_not_verified_title"),
                    t("source_not_verified_msg"),
                )
                self._mark_preflight_stale()
                return

            if len(selected_ccs) > 1 and os.path.isfile(template) and os.path.basename(template).lower() != "form.xlsx":
                from src.utils.template_resolver import read_workbook_cc_code

                template_cc = read_workbook_cc_code(template, fallback_filename=False)
                if template_cc:
                    messagebox.showerror(
                        t("invalid_template_title"),
                        f"Tệp mẫu {os.path.basename(template)} thuộc riêng mã phòng {template_cc}, "
                        f"không thể giữ nguyên tên khi chạy {len(selected_ccs)} phòng. "
                        "Hãy bấm “Chọn thư mục...” để trỏ tới thư mục chứa các tệp 各予定 từng phòng, "
                        "hoặc chọn tệp FORM.xlsx chung.",
                    )
                    return

            prompt_issues = (
                *getattr(approved_report, "skipped_issues", ()),
                *getattr(approved_report, "warning_issues", ()),
            )
            if prompt_issues:
                warning_lines = "\n".join(
                    f"• {_localized_preflight_issue_warning(issue)}"
                    for issue in prompt_issues
                )
                proceed_incomplete = messagebox.askyesno(
                    t("confirm_incomplete_run_title"),
                    t("confirm_incomplete_run_msg", warnings=warning_lines),
                )
                if not proceed_incomplete:
                    return
            self._accepted_missing_categories = ()

            if all_cost_centers:
                proceed = messagebox.askokcancel(
                    t("export_all_cc_title"),
                    t("export_all_cc_msg", count=len(selected_ccs)),
                )
                if not proceed:
                    return

            keep_manual_rows = self._confirm_saved_manual_rows(paths, selected_ccs)
            if keep_manual_rows is None:
                return
            self._skip_saved_manual_rows = not keep_manual_rows

            self._set_pipeline_ui_busy(True)
            self.log(t("pipeline_start_heading"))
            self.log(t("pipeline_template_log", path=template))
            self.log(t("pipeline_source_log", path=source))
            self.log(t("pipeline_headcount_log", path=headcount_source))
            self.log(t("pipeline_fx_log", rate=exchange_rate))
            if all_cost_centers:
                self.log(t("pipeline_scope_all_log", count=len(selected_ccs)))
            else:
                self.log(t("pipeline_scope_count_log", count=len(selected_ccs)))
            threading.Thread(
                target=self.run_process,
                args=(
                    fiscal_year,
                    template,
                    source,
                    headcount_source,
                    exchange_rate,
                    run_targets,
                ),
                daemon=True,
            ).start()
        except Exception as exc:
            if getattr(self, "_pipeline_busy", False):
                self._set_pipeline_ui_busy(False)
                self._mark_preflight_stale()
            messagebox.showerror(t("input_error_title"), _friendly_error_message(exc))

    def _confirm_saved_manual_rows(self, paths, selected_ccs) -> bool | None:
        """Ask before hand-typed rows of an old result are copied into the new one.

        Returns True to keep them, False to run without them, None to cancel.
        """
        from src.engine.manual_special_cost_sections import find_saved_manual_rows
        from src.utils.template_resolver import find_output_workbook_for_cc

        if len(selected_ccs) > MAX_CCS_FOR_MANUAL_ROW_PROMPT:
            self.log(t("saved_manual_rows_not_checked_log", count=len(selected_ccs)))
            return True
        template = self.template_path.get().strip()
        found = []
        for cc in selected_ccs:
            workbook = find_output_workbook_for_cc(
                paths.output_dir, cc, preferred_name=os.path.basename(template)
            )
            saved = find_saved_manual_rows(workbook, cc) if workbook is not None else None
            if saved is not None:
                found.append(saved)
        if not found:
            return True
        details = "\n".join(
            t("saved_manual_rows_item", cc=item.cc_code, count=len(item.rows), first=item.rows[0],
              last=item.rows[-1], file=item.path.name, saved=item.saved_at)
            for item in found
        )
        answer = messagebox.askyesnocancel(
            t("saved_manual_rows_title"),
            t("saved_manual_rows_msg", details=details, folder=paths.output_dir),
        )
        if answer is False:
            backup_dir = os.path.join(
                paths.history_root, "CHI_PHI_RIENG_DA_BO", f"{datetime.now():%Y%m%d_%H%M%S}"
            )
            os.makedirs(backup_dir, exist_ok=True)
            for item in found:
                shutil.copy2(item.path, os.path.join(backup_dir, item.path.name))
            self.log(t("saved_manual_rows_backup_log", path=backup_dir))
        return answer

    def _run_pipeline_process(
        self,
        fiscal_year: int,
        template: str,
        source: str,
        headcount_source: str,
        rate: float,
        target_cc: str | None,
    ) -> tuple[bool, object, str | None]:
        try:
            cmd = self._pipeline_subprocess_command(
                fiscal_year, template, source, headcount_source, rate, target_cc,
                defer_publication=bool(getattr(self, "_defer_batch_publication", False)),
            )
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            process = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            assert process.stdout is not None
            output_lines = []
            for line in process.stdout:
                text = line.rstrip()
                if text:
                    output_lines.append(text)
                    self.log(text)
            return_code = process.wait()
            success = return_code == 0
            failed_database = (
                None
                if success
                else _failed_run_database_from_output(
                    output_lines,
                    self._project_paths(fiscal_year).history_root,
                    fiscal_year,
                )
            )
            deferred_output = next(
                (
                    line.partition("=")[2]
                    for line in reversed(output_lines)
                    if line.startswith("PIPELINE_OUTPUT=")
                ),
                None,
            )
            result = (
                deferred_output or self._project_paths(fiscal_year).output_dir
                if success
                else _pipeline_failure_summary(output_lines, return_code)
            )
            return success, result, failed_database
        except Exception as exc:
            return False, exc, None

    def run_process(
        self,
        fiscal_year: int,
        template: str,
        source: str,
        headcount_source: str,
        rate: float,
        target_ccs: tuple[str | None, ...],
    ):
        total = len(target_ccs)
        final_result = self._project_paths(fiscal_year).output_dir
        selected_batch = total > 0 and all(target_cc is not None for target_cc in target_ccs)
        staged_output_root = None
        if selected_batch:
            staged_output_root = tempfile.mkdtemp(prefix=f"mp{fiscal_year}_cc_batch_")
        try:
            for index, target_cc in enumerate(target_ccs, start=1):
                label = target_cc or self.ALL_COST_CENTERS_LABEL
                self.log(t("pipeline_scope_log", index=index, total=total, label=label))
                self._last_pipeline_args = (
                    fiscal_year,
                    template,
                    source,
                    headcount_source,
                    rate,
                    target_cc,
                )
                self._defer_batch_publication = selected_batch
                success, result, failed_database = self._run_pipeline_process(
                    fiscal_year, template, source, headcount_source, rate, target_cc,
                )
                self._last_failed_run_database = failed_database
                if not success:
                    failure = RuntimeError(t("pipeline_cc_failed", label=label, error=_friendly_error_message(result)))
                    self._run_on_ui_thread(self._finish_pipeline, False, failure)
                    return
                if selected_batch:
                    assert staged_output_root is not None
                    self._stage_completed_cost_center_output(result, staged_output_root, str(target_cc))
                final_result = result
                self.log(t("pipeline_scope_done", index=index, total=total, label=label))
            if selected_batch:
                assert staged_output_root is not None
                while True:
                    try:
                        final_result = publish_selected_cc_batch(
                            self._project_paths(fiscal_year).output_dir,
                            staged_output_root,
                            tuple(str(target_cc) for target_cc in target_ccs),
                        )
                        break
                    except OutputPublicationLockedError as exc:
                        # Phần tính đã xong; chỉ cần đóng tệp rồi lưu lại.
                        self.log(_friendly_error_message(exc))
                        if not self._ask_retry_publication(exc):
                            exc.user_notified = True
                            raise
                self.log(t("pipeline_batch_published"))
            self._run_on_ui_thread(self._finish_pipeline, True, final_result)
        except Exception as exc:
            self._run_on_ui_thread(self._finish_pipeline, False, exc)
        finally:
            self._defer_batch_publication = False
            if staged_output_root:
                shutil.rmtree(staged_output_root, ignore_errors=True)

    def _ask_retry_publication(self, error: OutputPublicationLockedError) -> bool:
        """Hỏi trên luồng giao diện xem có lưu lại không; luồng tính toán chờ câu trả lời."""
        answer: queue.Queue[bool] = queue.Queue(maxsize=1)

        def ask() -> None:
            retry = False
            try:
                retry = bool(
                    messagebox.askretrycancel(
                        t("output_locked_title"),
                        f"{_friendly_error_message(error)}\n\n{t('output_locked_retry_prompt')}",
                    )
                )
            finally:
                answer.put(retry)

        self._run_on_ui_thread(ask)
        return answer.get()

    def _pipeline_subprocess_command(
        self,
        fiscal_year: int,
        template: str,
        source: str,
        headcount_source: str,
        rate: float,
        target_cc: int | str | None,
        *,
        defer_publication: bool = False,
    ) -> list[str]:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            cmd = [sys.executable, os.path.join(BASE_DIR, "scripts", "run_e2e.py")]
        cmd.extend(
            [
                "--fy",
                str(fiscal_year),
                "--template",
                template,
                "--source",
                source,
                "--headcount-source",
                headcount_source,
                "--exchange-rate",
                str(rate),
                "--exchange-rate-source",
                "FORM!B2 / người dùng xác nhận trên giao diện",
            ]
        )
        approved_uniform = getattr(self, "_approved_uniform_policy_path", None)
        paths = self._project_paths(fiscal_year)
        manual_special_inheritance_dir = getattr(paths, "manual_special_inheritance_dir", None)
        manual_special_legacy_starts = getattr(paths, "manual_special_legacy_starts", {}) or {}
        cmd.extend([
            "--operational-db", self._operational_database(),
            "--manual-input-store", paths.manual_input_store,
            "--manual-special-inheritance-dir", manual_special_inheritance_dir or "",
            "--output-dir", paths.output_dir,
            "--run-history-root", paths.history_root,
            "--project-config", self.project.config_path,
        ])
        if not manual_special_inheritance_dir:
            inheritance_index = cmd.index("--manual-special-inheritance-dir")
            del cmd[inheritance_index:inheritance_index + 2]
        for cc_code, start_row in manual_special_legacy_starts.items():
            cmd.extend(["--manual-special-legacy-start", f"{cc_code}:{start_row}"])
        if getattr(self, "_skip_saved_manual_rows", False):
            cmd.append("--manual-special-skip")
        if approved_uniform:
            cmd.extend(["--uniform-policy", str(approved_uniform)])
        if target_cc:
            cmd.extend(["--target-cc", str(target_cc)])
        if defer_publication:
            cmd.append("--defer-publication")
        return cmd

    def _stage_completed_cost_center_output(
        self,
        source_output: str | os.PathLike[str],
        staged_output_root: str | os.PathLike[str],
        target_cc: str,
    ) -> None:
        """Copy one verified private run result into the not-yet-public batch stage."""
        from src.utils.template_resolver import find_output_workbook_for_cc

        source = os.fspath(source_output)
        workbook_path = find_output_workbook_for_cc(source, target_cc)
        if workbook_path is None or not workbook_path.is_file():
            raise FileNotFoundError(
                f"Không tìm thấy sổ làm việc đã hoàn tất cho CC {target_cc} trong: {source}"
            )
        destination = os.fspath(staged_output_root)
        shutil.copy2(workbook_path, os.path.join(destination, workbook_path.name))
        reports = os.path.join(source, "BAO_CAO_KIEM_TRA")
        if os.path.isdir(reports):
            staged_reports = os.path.join(destination, "BAO_CAO_KIEM_TRA")
            if os.path.isdir(staged_reports):
                shutil.rmtree(staged_reports)
            shutil.copytree(reports, staged_reports)

    def _missing_baseline_context(self, result):
        if not _is_missing_baseline_error(result):
            return None
        args=getattr(self,"_last_pipeline_args",None)
        run_database=getattr(self,"_last_failed_run_database",None)
        if not args or not run_database:return None
        fiscal_year,_,_,_,_,target_cc=args
        conn=get_connection(self._manual_input_store(fiscal_year)); create_schema(conn)
        try: missing=find_missing_baseline_ccs(conn,fiscal_year,target_cc=target_cc)
        finally: conn.close()
        return (fiscal_year,target_cc,missing,run_database) if missing else None

    def _missing_baseline_ccs_for_selection(self, fiscal_year, selected_ccs):
        conn=get_connection(self._manual_input_store(fiscal_year)); create_schema(conn)
        try:
            return find_missing_baseline_ccs(
                conn,
                fiscal_year,
                scope_ccs=selected_ccs,
            )
        finally:
            conn.close()

    def _copy_missing_baselines_from_selected_headcount_source(self, fiscal_year, missing_ccs):
        source_conn=sqlite3.connect(":memory:")
        source_conn.row_factory=sqlite3.Row
        create_schema(source_conn)
        try:
            template=self.template_path.get().strip()
            if os.path.isfile(template):
                load_cost_centers(source_conn, template)
            result=import_headcount_time_sources(
                source_conn,
                self.headcount_source_dir.get().strip(),
                fiscal_year,
                required_cc_codes=tuple(missing_ccs),
            )
            unresolved=tuple(result.get("missing_required_cc_codes") or ())
            if unresolved:
                raise ValueError(t("hc_baseline_missing_no_april", cc=", ".join(unresolved)))
            conn=get_connection(self._manual_input_store(fiscal_year)); create_schema(conn)
            try:
                copied=[]
                with conn:
                    for cc in missing_ccs:
                        copied.extend(copy_missing_baselines_from_april(
                            conn,
                            fiscal_year,
                            target_cc=cc,
                            source_conn=source_conn,
                        ))
                return list(dict.fromkeys(copied))
            finally:
                conn.close()
        finally:
            source_conn.close()

    def _copy_missing_baselines_from_failed_run(self, fiscal_year, missing_ccs, run_database):
        source_uri="file:"+os.path.realpath(run_database).replace("\\","/")+"?mode=ro"
        source_conn=sqlite3.connect(source_uri,uri=True)
        conn=get_connection(self._manual_input_store(fiscal_year)); create_schema(conn)
        try:
            copied=[]
            with conn:
                for cc in missing_ccs:
                    copied.extend(copy_missing_baselines_from_april(
                        conn,
                        fiscal_year,
                        target_cc=cc,
                        source_conn=source_conn,
                    ))
            return list(dict.fromkeys(copied))
        finally:
            source_conn.close()
            conn.close()

    def _open_baseline_recovery_dialog(self, fiscal_year, target_cc, missing_ccs, run_database=None):
        dialog = tk.Toplevel(self.root)
        dialog.title(t("baseline_missing_title"))
        dialog.transient(self.root)
        ttk.Label(dialog, text=t("baseline_missing_title"), font=("Segoe UI", 15, "bold")).pack(
            anchor="w", padx=18, pady=(18, 6)
        )
        preview = ", ".join(missing_ccs[:12]) + ("…" if len(missing_ccs) > 12 else "")
        desc_lbl = ttk.Label(
            dialog, text=t("baseline_missing_desc", ccs=preview), wraplength=640, justify="left"
        )
        desc_lbl.pack(anchor="w", fill="x", padx=18)
        bind_dynamic_wraplength(dialog, (desc_lbl,), padding=36, min_wrap=280)
        def use_april():
            try:
                if run_database:
                    copied=self._copy_missing_baselines_from_failed_run(
                        fiscal_year,
                        missing_ccs,
                        run_database,
                    )
                else:
                    copied=self._copy_missing_baselines_from_selected_headcount_source(
                        fiscal_year,
                        missing_ccs,
                    )
            except Exception as exc:
                messagebox.showerror(t("baseline_cannot_use_t4_title"),_friendly_error_message(exc),parent=dialog); return
            unresolved=[cc for cc in missing_ccs if cc not in copied]
            if unresolved:
                messagebox.showerror(t("baseline_cannot_use_t4_title"),t("baseline_cannot_use_t4_msg", ccs=", ".join(unresolved)),parent=dialog); return
            dialog.destroy()
            self.log(t("t4_copy_approved_log", cc=", ".join(copied)))
            self.start_pipeline()
        def manual():
            dialog.destroy()
            if target_cc:
                choices=list(self._get_cc_choices())
                selected=next((item for item in choices if item.split(" - ")[0]==str(target_cc)),None)
                if selected:self.root.after(100,lambda:self.open_headcount_editor_v2(selected))
                else:self.open_headcount_editor_v2()
            else:self.open_headcount_editor_v2()
        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=18, pady=(16, 18))
        ttk.Button(buttons, text=t("baseline_option_use_april"), command=use_april).pack(fill="x", pady=3)
        ttk.Button(buttons, text=t("baseline_option_manual"), command=manual).pack(fill="x", pady=3)
        ttk.Button(buttons, text=t("baseline_option_cancel"), command=dialog.destroy).pack(fill="x", pady=3)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        place_window_in_work_area(
            dialog, 680, 300, parent=self.root, min_width=460, min_height=240, fit_content=True
        )
        transfer_modal_grab(dialog, force=True)

    def _open_path(self, path: str) -> None:
        if not path or not os.path.exists(path):
            messagebox.showwarning(t("no_file_warning_title"), t("file_not_found_msg", path=path))
            return
        os.startfile(os.path.abspath(path))

    def _finish_pipeline(self, success: bool, result):
        if success:
            self.log(t("pipeline_success_log", result=result))
            self.root.after(100, self.load_cc_list)
            open_output = messagebox.askyesno(
                t("pipeline_complete_title"),
                t("pipeline_complete_msg", result=result),
            )
            if open_output:
                result_path = os.path.abspath(str(result))
                output_dir = result_path if os.path.isdir(result_path) else os.path.dirname(result_path)
                self._open_path(output_dir)
        else:
            recovery=self._missing_baseline_context(result)
            message = _friendly_error_message(result)
            self.log(t("pipeline_failed_log", message=message))
            if recovery:
                self._open_baseline_recovery_dialog(*recovery)
            elif not getattr(result, "user_notified", False):
                messagebox.showerror(t("pipeline_failed_title"), message)
        self._set_pipeline_ui_busy(False)
        # Source paths may have changed while the subprocess was running; do
        # not re-enable calculation until the current selection is checked.
        self._mark_preflight_stale()


def main() -> int:
    _ensure_external_runtime_data()
    if "--health-check" in sys.argv[1:]:
        from src.services.runtime_health import print_health_report as _print_health_report

        return _print_health_report(BASE_DIR)
    if "--reference-staffing-render-worker" in sys.argv[1:]:
        from src.services.reference_staffing_render_worker import main as _render_worker_main

        worker_args = [
            arg for arg in sys.argv[1:] if arg != "--reference-staffing-render-worker"
        ]
        return _render_worker_main(worker_args)
    # Support headless export from packaged exe: child CLI invocations delegate
    # to the pipeline instead of opening a second GUI window.
    if len(sys.argv) > 1 and any(arg.startswith("--") for arg in sys.argv[1:]):
        from scripts.run_e2e import main as _cli_main

        configure_file_logging("pipeline")
        return _cli_main()
    configure_file_logging()
    root = tk.Tk()
    root.report_callback_exception = log_tk_callback_error
    app = MPManagerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
