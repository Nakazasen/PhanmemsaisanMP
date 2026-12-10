"""Bộ nhớ đệm bền vững chỉ chứa siêu dữ liệu của báo cáo kiểm tra nguồn trước chạy."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Callable, Iterable

from src.parsers.manual_headcount import BUS_DRIVER_FILENAME
from src.services.fiscal_run import (
    FiscalRunContext,
    RunPreflightReport,
    SourceCheck,
    SourceIssue,
    _is_valid_exchange_rate,
    _validate_bus_headcount_csv,
    _validate_manual_input_store,
    preflight_fiscal_run,
    sha256_file,
)
from src.services.project_config import launcher_config_path

CACHE_SCHEMA_VERSION = 2
FINGERPRINT_RULE_VERSION = 2
CACHE_FILENAME = "preflight_cache.json"
MAX_CACHE_ENTRIES = 32
_SQLITE_SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")


def default_preflight_cache_path(local_app_data: str | None = None) -> str:
    return str(Path(launcher_config_path(local_app_data)).with_name(CACHE_FILENAME))


def _normalized_path(path: str | os.PathLike[str] | None) -> str:
    if not path:
        return ""
    raw = os.fspath(path)
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return ""
    try:
        return os.path.normcase(os.path.abspath(raw))
    except (OSError, ValueError):
        return os.path.normcase(str(raw))


def _file_stat(path: Path) -> dict[str, object]:
    try:
        stat = path.stat()
    except (OSError, ValueError):
        return {"path": _normalized_path(path), "kind": "missing"}
    return {
        "path": _normalized_path(path),
        "kind": "file" if path.is_file() else "directory",
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _excluded_manual_paths(context: FiscalRunContext) -> frozenset[str]:
    """Collect normalized manual SQLite store and sidecar paths excluded from workbook hashing."""
    raw = str(context.manual_input_store or "").strip()
    if not raw or "\x00" in raw:
        return frozenset()
    excluded: set[str] = set()
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        variant = f"{raw}{suffix}"
        normalized = _normalized_path(variant)
        if normalized:
            excluded.add(normalized)
        try:
            excluded.add(os.path.normcase(os.path.realpath(variant)))
        except (OSError, ValueError):
            pass
    return frozenset(excluded)


def _is_excluded_candidate(
    candidate: Path,
    excluded_paths: frozenset[str],
    excluded_filenames: frozenset[str],
) -> bool:
    if excluded_filenames and candidate.name.casefold() in excluded_filenames:
        return True
    if not excluded_paths:
        return False
    if _normalized_path(candidate) in excluded_paths:
        return True
    try:
        return os.path.normcase(os.path.realpath(candidate)) in excluded_paths
    except (OSError, ValueError):
        return False


def _directory_snapshot(
    path: str | os.PathLike[str] | None,
    *,
    excluded_paths: frozenset[str] = frozenset(),
    excluded_filenames: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Return a cheap recursive stat snapshot without opening source workbooks."""
    if not path:
        return []
    root = Path(path)
    if not root.is_dir():
        return [_file_stat(root)]
    # Omit volatile directory mtime_ns (matching _annual_source_snapshot) so
    # creating SQLite sidecars or atomically replacing bus_headcount_manual.csv
    # inside headcount_source_dir does not invalidate the workbook scan cache.
    rows: list[dict[str, object]] = [{
        "path": _normalized_path(root),
        "kind": "directory",
    }]
    try:
        candidates = sorted(
            (
                candidate for candidate in root.rglob("*")
                if candidate.is_file()
                and not _is_excluded_candidate(candidate, excluded_paths, excluded_filenames)
            ),
            key=lambda candidate: os.path.normcase(str(candidate.relative_to(root))),
        )
    except OSError:
        return rows + [{"path": _normalized_path(root), "kind": "unreadable"}]
    for candidate in candidates:
        row = _file_stat(candidate)
        try:
            row["relative_path"] = candidate.relative_to(root).as_posix().lower()
        except ValueError:
            pass
        rows.append(row)
    return rows


def _annual_source_snapshot(
    path: str | os.PathLike[str] | None,
    *,
    excluded_paths: frozenset[str] = frozenset(),
    excluded_filenames: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Snapshot only top-level files consumed by the annual source inventory."""
    if not path:
        return []
    root = Path(path)
    if not root.is_dir():
        return [_file_stat(root)]
    rows: list[dict[str, object]] = [{
        "path": _normalized_path(root),
        "kind": "directory",
    }]
    relevant_suffixes = {".xls", ".xlsx", ".xlsm", ".csv"}
    try:
        candidates = sorted(
            (
                candidate for candidate in root.iterdir()
                if candidate.is_file()
                and candidate.suffix.lower() in relevant_suffixes
                and not _is_excluded_candidate(candidate, excluded_paths, excluded_filenames)
            ),
            key=lambda candidate: candidate.name.casefold(),
        )
    except OSError:
        return rows + [{"path": _normalized_path(root), "kind": "unreadable"}]
    for candidate in candidates:
        row = _file_stat(candidate)
        row["relative_path"] = candidate.name.lower()
        rows.append(row)
    return rows


def preflight_fingerprint_payload(
    context: FiscalRunContext,
    *,
    extra_paths: Iterable[str | os.PathLike[str]] = (),
) -> dict[str, object]:
    excluded_paths = _excluded_manual_paths(context)
    excluded_filenames = frozenset({BUS_DRIVER_FILENAME.casefold()})
    direct_paths = (
        context.template_path,
        context.uniform_policy_path,
        *tuple(extra_paths),
    )
    return {
        "fingerprint_rule_version": FINGERPRINT_RULE_VERSION,
        "application_version": context.application_version,
        "fiscal_year": context.fiscal_year,
        "exchange_rate_valid": _is_valid_exchange_rate(context.exchange_rate),
        "exchange_rate_source": context.exchange_rate_source,
        "reference_policy": context.reference_policy,
        "project_root": _normalized_path(context.project_root),
        "manual_input_store": _normalized_path(context.manual_input_store),
        "operational_database_path": _normalized_path(context.operational_database_path),
        "paths": [_file_stat(Path(path)) for path in direct_paths if path],
        "template_snapshot": (
            _directory_snapshot(context.template_path)
            if context.template_path and Path(context.template_path).is_dir()
            else []
        ),
        "source_snapshot": _annual_source_snapshot(
            context.source_dir,
            excluded_paths=excluded_paths,
            excluded_filenames=excluded_filenames,
        ),
        "headcount_snapshot": _directory_snapshot(
            context.headcount_source_dir,
            excluded_paths=excluded_paths,
            excluded_filenames=excluded_filenames,
        ),
    }


def preflight_fingerprint(
    context: FiscalRunContext,
    *,
    extra_paths: Iterable[str | os.PathLike[str]] = (),
) -> str:
    encoded = json.dumps(
        preflight_fingerprint_payload(context, extra_paths=extra_paths),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _read_cache(path: str) -> dict[str, object]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    if not isinstance(payload, dict) or payload.get("schema_version") != CACHE_SCHEMA_VERSION:
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        payload["entries"] = {}
    return payload


def _write_cache(path: str, payload: dict[str, object]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=".preflight_cache.", suffix=".json.tmp", dir=parent, text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _safe_file_checksum(path_text: str) -> str | None:
    if not path_text or "\x00" in path_text:
        return None
    try:
        candidate = Path(path_text)
        return sha256_file(candidate) if candidate.is_file() else None
    except (OSError, ValueError):
        return None


def _refresh_volatile_preflight_report(
    context: FiscalRunContext,
    report: RunPreflightReport,
) -> RunPreflightReport:
    """Re-run cheap fail-closed checks excluded from the workbook scan fingerprint."""
    issues = [
        issue for issue in report.issues
        if issue.category not in {"exchange_rate", "manual_inputs"}
    ]
    exchange_issue: SourceIssue | None = None
    if not _is_valid_exchange_rate(context.exchange_rate) or not str(context.exchange_rate_source or "").strip():
        exchange_issue = SourceIssue(
            "exchange_rate",
            "",
            None,
            "Tỷ giá không hợp lệ hoặc chưa có nguồn truy vết.",
            "Nhập tỷ giá dương và nêu rõ nguồn đã được duyệt (ví dụ FORM!B2).",
        )
        issues.append(exchange_issue)

    store_text = str(context.manual_input_store or "")
    manual_store_error = _validate_manual_input_store(context)
    manual_issue: SourceIssue | None = None
    if manual_store_error:
        manual_issue = SourceIssue(
            "manual_inputs",
            store_text,
            context.fiscal_year,
            manual_store_error,
            f"Dùng kho raw/FY{context.fiscal_year}/manual_inputs.db với từng dòng mang fiscal_year={context.fiscal_year}.",
        )
        issues.append(manual_issue)

    bus_csv_error, bus_csv_path = _validate_bus_headcount_csv(context)
    bus_issue: SourceIssue | None = None
    if bus_csv_error:
        bus_issue = SourceIssue(
            "manual_inputs",
            bus_csv_path,
            context.fiscal_year,
            bus_csv_error,
            "Kiểm tra tiêu đề, mã CC trùng hoặc giá trị số nguyên không âm trong bus_headcount_manual.csv (đóng Excel nếu tệp đang mở).",
            code="BUS_HEADCOUNT_CSV_INVALID",
        )
        issues.append(bus_issue)

    refreshed_checks: list[SourceCheck] = []
    bus_name_cf = BUS_DRIVER_FILENAME.casefold()
    for check in report.checks:
        if check.category == "exchange_rate":
            refreshed_checks.append(
                SourceCheck(
                    category="exchange_rate",
                    selected_path=context.exchange_rate_source,
                    detected_fiscal_year=None,
                    expected_fiscal_year=context.fiscal_year,
                    status="FAILED" if exchange_issue else "OK",
                    checksum=None,
                    reason=(
                        exchange_issue.reason
                        if exchange_issue
                        else f"Tỷ giá {context.exchange_rate:,.6g} từ {context.exchange_rate_source}."
                    ),
                    required_action=exchange_issue.action if exchange_issue else "",
                )
            )
            continue
        if check.category == "manual_inputs":
            selected_name = os.path.basename(check.selected_path).casefold() if check.selected_path else ""
            if selected_name == bus_name_cf:
                continue
            refreshed_checks.append(
                SourceCheck(
                    category="manual_inputs",
                    selected_path=store_text,
                    detected_fiscal_year=context.fiscal_year if manual_issue else check.detected_fiscal_year,
                    expected_fiscal_year=context.fiscal_year,
                    status="FAILED" if manual_issue else "OK",
                    checksum=_safe_file_checksum(store_text),
                    reason=manual_issue.reason if manual_issue else "Đã xác nhận nguồn phù hợp với lần chạy.",
                    required_action=manual_issue.action if manual_issue else "",
                )
            )
            continue
        refreshed_checks.append(check)

    if bus_issue is not None and refreshed_checks:
        refreshed_checks.append(
            SourceCheck(
                category="manual_inputs",
                selected_path=bus_csv_path,
                detected_fiscal_year=context.fiscal_year,
                expected_fiscal_year=context.fiscal_year,
                status="FAILED",
                checksum=_safe_file_checksum(bus_csv_path),
                reason=bus_issue.reason,
                required_action=bus_issue.action,
            )
        )

    return RunPreflightReport(
        report.fiscal_year,
        tuple(issues),
        dict(report.resolved_sources),
        tuple(refreshed_checks),
    )


def get_cached_preflight(
    context: FiscalRunContext,
    *,
    cache_path: str | None = None,
    extra_paths: Iterable[str | os.PathLike[str]] = (),
    fingerprint: str | None = None,
    revalidate_volatile: bool = True,
) -> RunPreflightReport | None:
    path = cache_path or default_preflight_cache_path()
    fingerprint = fingerprint or preflight_fingerprint(context, extra_paths=extra_paths)
    entry = dict(_read_cache(path).get("entries", {})).get(fingerprint)
    if not isinstance(entry, dict):
        return None
    try:
        report = RunPreflightReport.from_dict(dict(entry["report"]))
    except (KeyError, TypeError, ValueError):
        return None
    if report.fiscal_year != context.fiscal_year:
        return None
    if revalidate_volatile:
        return _refresh_volatile_preflight_report(context, report)
    return report


def save_cached_preflight(
    context: FiscalRunContext,
    report: RunPreflightReport,
    *,
    cache_path: str | None = None,
    extra_paths: Iterable[str | os.PathLike[str]] = (),
    fingerprint: str | None = None,
) -> str:
    path = cache_path or default_preflight_cache_path()
    payload = _read_cache(path)
    entries = dict(payload.get("entries", {}))
    fingerprint = fingerprint or preflight_fingerprint(context, extra_paths=extra_paths)
    entries[fingerprint] = {
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "report": report.as_dict(),
    }
    if len(entries) > MAX_CACHE_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda item: str(item[1].get("saved_at", "")) if isinstance(item[1], dict) else "",
            reverse=True,
        )
        entries = dict(ordered[:MAX_CACHE_ENTRIES])
    payload = {"schema_version": CACHE_SCHEMA_VERSION, "entries": entries}
    _write_cache(path, payload)
    return path


def cached_preflight_fiscal_run(
    context: FiscalRunContext,
    *,
    force_refresh: bool = False,
    cache_path: str | None = None,
    extra_paths: Iterable[str | os.PathLike[str]] = (),
    checker: Callable[[FiscalRunContext], RunPreflightReport] = preflight_fiscal_run,
) -> tuple[RunPreflightReport, bool]:
    """Return a valid cached report or run and persist a fresh deep check."""
    lookup_fingerprint = preflight_fingerprint(context, extra_paths=extra_paths)
    if not force_refresh:
        cached = get_cached_preflight(
            context,
            cache_path=cache_path,
            extra_paths=extra_paths,
            fingerprint=lookup_fingerprint,
            revalidate_volatile=False,
        )
        if cached is not None:
            if checker is preflight_fiscal_run or bool(cached.checks) or bool(cached.issues):
                cached = _refresh_volatile_preflight_report(context, cached)
            return cached, True
    report = checker(context)
    # The checker or concurrent startup initialization may legitimately update
    # tracked metadata. Cache the report against the state that now exists,
    # otherwise the freshly saved entry can be stale before this call returns.
    final_fingerprint = preflight_fingerprint(context, extra_paths=extra_paths)
    try:
        save_cached_preflight(
            context,
            report,
            cache_path=cache_path,
            extra_paths=extra_paths,
            fingerprint=final_fingerprint,
        )
    except OSError:
        # Cache persistence must never prevent a safe deep check from completing.
        pass
    return report, False
