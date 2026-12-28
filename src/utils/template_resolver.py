"""Shared resolution helpers for single/folder FORM templates and CC output files."""

from __future__ import annotations

import logging
from functools import lru_cache
import os
from pathlib import Path
import re

import openpyxl

from src.utils.excel_helpers import find_hub_sheet_name, normalize_cc_code

LOGGER = logging.getLogger(__name__)

LEGACY_OUTPUT_PREFIX = "MP_CC_"
_LEGACY_OUTPUT_RE = re.compile(r"^MP_CC_([^\\/]+)\.xlsx$", re.IGNORECASE)
_EXCEL_TEMPLATE_EXTENSIONS = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})


def default_output_filename(cc_code: object) -> str:
    """Return the fallback filename used when one shared FORM serves many CCs."""
    normalized = normalize_cc_code(cc_code) or str(cc_code or "").strip()
    return f"{LEGACY_OUTPUT_PREFIX}{normalized}.xlsx"


def is_excel_template_source(template_source: str | os.PathLike[str]) -> bool:
    """Return True when *template_source* is a template folder or Excel workbook path."""
    text = str(template_source or "").strip()
    if not text:
        return False
    if os.path.isdir(text):
        return True
    return os.path.splitext(text)[1].lower() in _EXCEL_TEMPLATE_EXTENSIONS


def filename_legacy_cc_code(path: str | os.PathLike[str]) -> str | None:
    """Extract the normalized CC code from a legacy ``MP_CC_<cc>.xlsx`` filename."""
    match = _LEGACY_OUTPUT_RE.match(os.path.basename(os.fspath(path)))
    if not match:
        return None
    raw = match.group(1).strip()
    return normalize_cc_code(raw) or raw or None


@lru_cache(maxsize=512)
def _read_workbook_b5_cc_cached(abs_path: str, _mtime_ns: int, _size: int) -> str | None:
    if _size <= 0:
        return None
    workbook = openpyxl.load_workbook(abs_path, read_only=True, data_only=True)
    try:
        hub_sheet = find_hub_sheet_name(workbook)
        worksheet = workbook[hub_sheet]
        raw_value = worksheet.cell(row=5, column=2).value
        return normalize_cc_code(raw_value)
    finally:
        workbook.close()


def read_workbook_cc_code(
    path: str | os.PathLike[str],
    *,
    fallback_filename: bool = False,
) -> str | None:
    """Read normalized CC code from hub sheet cell B5, optionally falling back to MP_CC_."""
    candidate = Path(path)
    try:
        stat = candidate.stat()
        if candidate.is_file() and candidate.suffix.lower() in _EXCEL_TEMPLATE_EXTENSIONS:
            code = _read_workbook_b5_cc_cached(str(candidate.resolve()), stat.st_mtime_ns, stat.st_size)
            if code:
                return code
    except Exception:
        LOGGER.warning("Ignored error in read_workbook_cc_code", exc_info=True)
    if fallback_filename:
        return filename_legacy_cc_code(candidate)
    return None


def iter_template_workbooks(folder: str | os.PathLike[str]) -> list[Path]:
    """Return direct candidate ``.xlsx`` FORM workbooks inside *folder*."""
    root = Path(folder)
    if not root.is_dir():
        return []
    candidates = [
        entry
        for entry in root.iterdir()
        if entry.is_file()
        and entry.suffix.lower() == ".xlsx"
        and not entry.name.startswith("~$")
        and not entry.name.startswith(".")
        and entry.name.lower() != "form_old.xlsx"
    ]
    return sorted(candidates, key=lambda item: item.name.casefold())


@lru_cache(maxsize=16)
def _scan_template_directory_cached(
    norm_root: str,
    entries: tuple[tuple[str, int, int], ...],
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, tuple[str, ...]], ...], tuple[str, ...]]:
    root = Path(norm_root)
    grouped: dict[str, list[Path]] = {}
    missing_cc: list[str] = []
    for name, _mtime_ns, _size in entries:
        file_path = root / name
        code = read_workbook_cc_code(file_path, fallback_filename=False)
        if not code:
            missing_cc.append(name)
            continue
        grouped.setdefault(code, []).append(file_path.resolve())

    cc_map: list[tuple[str, str]] = []
    duplicates: list[tuple[str, tuple[str, ...]]] = []
    for code, paths in sorted(grouped.items()):
        if len(paths) == 1:
            cc_map.append((code, str(paths[0])))
        else:
            duplicates.append((code, tuple(path.name for path in paths)))
    return tuple(cc_map), tuple(duplicates), tuple(missing_cc)


def scan_template_directory(
    folder: str | os.PathLike[str],
) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """Index per-CC template workbooks in *folder* using hub sheet cell B5."""
    root = Path(folder)
    if not root.is_dir():
        raise FileNotFoundError(f"Thư mục mẫu FORM không tồn tại: {folder}")
    signature: list[tuple[str, int, int]] = []
    for entry in iter_template_workbooks(root):
        try:
            stat = entry.stat()
        except OSError:
            continue
        signature.append((entry.name, stat.st_mtime_ns, stat.st_size))
    cc_pairs, dup_pairs, missing_cc = _scan_template_directory_cached(
        os.path.normcase(os.path.abspath(root)),
        tuple(signature),
    )
    return (
        dict(cc_pairs),
        {code: list(names) for code, names in dup_pairs},
        list(missing_cc),
    )


def resolve_master_template_file(template_source: str | os.PathLike[str]) -> str:
    """Resolve one readable workbook supplying shared master sheets (原価センタ, 勘定科目)."""
    candidate = Path(template_source)
    if candidate.is_file():
        return str(candidate.resolve())
    if not candidate.is_dir():
        return os.path.abspath(template_source)
    cc_map, duplicates, _missing = scan_template_directory(candidate)
    if cc_map:
        return min(cc_map.values(), key=lambda item: os.path.basename(item).casefold())
    if duplicates:
        first_name = sorted(duplicates.values())[0][0]
        return str((candidate / first_name).resolve())
    workbooks = iter_template_workbooks(candidate)
    if not workbooks:
        raise FileNotFoundError(f"Thư mục mẫu FORM không có tệp .xlsx nào: {template_source}")
    return str(workbooks[0].resolve())


def resolve_cc_template_and_output_name(
    template_source: str | os.PathLike[str],
    cc_code: object,
    *,
    multi_cc: bool,
) -> tuple[str, str]:
    """Return ``(workbook_template_path, output_filename)`` for one exported CC.

    Preserves the original ``各予定`` filename when *template_source* is a folder
    of per-CC workbooks (for single, multi-CC, and full-company runs) or a
    single department workbook whose ``B5`` cell matches *cc_code*.
    """
    target = normalize_cc_code(cc_code) or str(cc_code or "").strip()
    source = Path(template_source)
    if source.is_dir():
        cc_map, duplicates, _missing = scan_template_directory(source)
        if target in duplicates:
            names = ", ".join(duplicates[target])
            raise ValueError(f"Có nhiều tệp mẫu 各予定 cùng mã phòng {target}: {names}.")
        matched = cc_map.get(target)
        if not matched:
            raise FileNotFoundError(
                f"Không tìm thấy tệp mẫu 各予定 cho mã phòng {target} trong thư mục: {template_source}"
            )
        return matched, os.path.basename(matched)

    abs_path = os.path.abspath(template_source)
    basename = os.path.basename(abs_path)
    if multi_cc or basename.lower() == "form.xlsx":
        return abs_path, default_output_filename(target)

    file_cc = read_workbook_cc_code(abs_path, fallback_filename=False)
    if not file_cc:
        return abs_path, default_output_filename(target)
    if file_cc == target:
        return abs_path, basename
    raise ValueError(
        f"Tệp mẫu {basename} thuộc mã phòng {file_cc}, không khớp phòng đang chạy ({target}). "
        f"Hãy chọn đúng tệp của phòng {target}, tệp FORM.xlsx chung, hoặc chọn thư mục chứa các tệp 各予定."
    )


def list_output_workbooks(directory: str | os.PathLike[str]) -> list[Path]:
    """Return direct exported ``.xlsx`` workbooks inside an output directory."""
    root = Path(directory)
    if not root.is_dir():
        return []
    workbooks = [
        entry
        for entry in root.iterdir()
        if entry.is_file()
        and entry.suffix.lower() == ".xlsx"
        and not entry.name.startswith("~$")
        and not entry.name.startswith(".")
        and not entry.name.lower().endswith(".tmp_export.xlsx")
    ]
    return sorted(workbooks, key=lambda item: item.name.casefold())


def map_output_workbooks_by_cc(
    directory: str | os.PathLike[str],
    *,
    strict: bool = False,
) -> dict[str, Path]:
    """Map direct exported workbooks in *directory* by normalized CC code."""
    mapping: dict[str, Path] = {}
    unknown: list[str] = []
    for workbook in list_output_workbooks(directory):
        code = read_workbook_cc_code(workbook, fallback_filename=True)
        if not code:
            unknown.append(workbook.name)
            continue
        if code in mapping:
            raise ValueError(
                f"Có nhiều tệp kết quả cùng mã phòng {code} trong {directory}: "
                f"{mapping[code].name}, {workbook.name}"
            )
        mapping[code] = workbook
    if strict and unknown:
        raise ValueError(
            "Không xác định được mã phòng từ ô B5 hoặc tên tệp kết quả: " + ", ".join(unknown)
        )
    return mapping


def find_output_workbook_for_cc(
    directory: str | os.PathLike[str],
    cc_code: object,
    *,
    preferred_name: str | None = None,
) -> Path | None:
    """Locate the exported workbook belonging to *cc_code* inside *directory*."""
    root = Path(directory)
    if not root.is_dir():
        return None
    target = normalize_cc_code(cc_code) or str(cc_code or "").strip()
    if not target:
        return None
    if preferred_name:
        preferred = root / preferred_name
        if preferred.is_file():
            preferred_cc = read_workbook_cc_code(preferred, fallback_filename=True)
            if preferred_cc is None or preferred_cc == target:
                return preferred
    legacy = root / default_output_filename(target)
    if legacy.is_file():
        return legacy
    matches = [
        workbook
        for workbook in list_output_workbooks(root)
        if read_workbook_cc_code(workbook, fallback_filename=True) == target
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(item.name for item in matches)
        raise ValueError(f"Có nhiều tệp kết quả cùng mã phòng {target} trong {directory}: {names}")
    return None
