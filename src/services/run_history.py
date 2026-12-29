"""Không gian làm việc và danh mục bất biến cho các lần chạy lập kế hoạch tài chính."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
import filecmp
import json
import os
import shutil
import sqlite3
import time
from typing import Any, Callable

from src.services.fiscal_run import FiscalRunContext, sha256_file


RUN_STATUS_PRECHECK_FAILED = "PRECHECK_FAILED"
RUN_STATUS_RUNNING = "RUNNING"
RUN_STATUS_SUCCEEDED = "SUCCEEDED"
RUN_STATUS_SUCCEEDED_INCOMPLETE = "SUCCEEDED_INCOMPLETE"
RUN_STATUS_FAILED = "FAILED"
RUN_STATUS_LEGACY_FY2027 = "LEGACY_FY2027"


class OutputPublicationLockedError(PermissionError):
    """Raised when Windows keeps an output path locked during publication."""

    def __init__(
        self,
        source: Path,
        destination: Path,
        locked_files: tuple[str, ...] = (),
    ) -> None:
        self.source_path = str(source)
        self.destination_path = str(destination)
        self.locked_files = tuple(locked_files)
        # Giao diện đặt cờ này khi đã hỏi người dùng, để không báo lỗi hai lần.
        self.user_notified = False
        super().__init__(
            13,
            (
                "Không thể lưu kết quả vì Windows đang khóa tệp: "
                f"{', '.join(self.locked_files)}. Hãy đóng tệp này trong Excel rồi chạy lại. "
                f"Kết quả cũ vẫn được giữ nguyên. Thư mục kết quả: {source}"
            )
            if self.locked_files
            else (
                "Không thể cập nhật thư mục kết quả vì Windows đang khóa tệp hoặc "
                "thư mục bên trong. Hãy đóng các tệp Excel, cửa sổ File Explorer "
                "và terminal đang mở tại thư mục kết quả, sau đó chạy lại. "
                f"Nguồn: {source}; đích: {destination}"
            ),
            str(source),
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _remove_tree_with_retry(path: Path, *, attempts: int = 6, initial_delay: float = 0.05) -> None:
    """Remove a tree, tolerating only short-lived Windows directory locks."""
    delay = initial_delay
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.4)


def _rename_with_retry(
    source: Path,
    destination: Path,
    *,
    attempts: int = 8,
    initial_delay: float = 0.1,
) -> None:
    """Rename a path while tolerating short-lived Windows/antivirus locks."""
    delay = initial_delay
    for attempt in range(attempts):
        try:
            source.rename(destination)
            return
        except PermissionError as exc:
            if attempt == attempts - 1:
                raise OutputPublicationLockedError(source, destination) from exc
            time.sleep(delay)
            delay = min(delay * 2, 1.0)


def _is_excel_owner_file(name: str) -> bool:
    """``~$tên.xlsx`` là tệp đánh dấu Excel đang mở, không phải kết quả."""
    return name.startswith("~$")


def _snapshot_files(root: Path) -> set[Path]:
    return {
        item.relative_to(root)
        for item in root.rglob("*")
        if item.is_file() and not _is_excel_owner_file(item.name)
    }


def _locked_files(paths: list[Path], *, attempts: int = 5, initial_delay: float = 0.1) -> list[Path]:
    """Return files that Windows still refuses to replace after short retries.

    Renaming a file to itself changes nothing but needs the same access as
    replacing it, so every blocking file is known before any file is touched.
    """
    pending = list(paths)
    delay = initial_delay
    for attempt in range(attempts):
        still_locked = []
        for path in pending:
            try:
                os.rename(path, path)
            except PermissionError:
                still_locked.append(path)
        pending = still_locked
        if not pending or attempt == attempts - 1:
            break
        time.sleep(delay)
        delay = min(delay * 2, 1.0)
    return pending


def _install_files_in_place(
    prepared: Path,
    destination: Path,
    backup: Path,
    after_backup: Callable[[], None],
) -> Callable[[], None]:
    """Replace only the files that differ, keeping the directory itself in place."""
    new_files = _snapshot_files(prepared)
    current_files = _snapshot_files(destination)
    changed = sorted(
        item
        for item in new_files
        if item not in current_files
        or not filecmp.cmp(prepared / item, destination / item, shallow=False)
    )
    replaced = [item for item in changed if item in current_files]
    removed = sorted(current_files - new_files)
    touched = replaced + removed

    locked = _locked_files([destination / item for item in touched])
    if locked:
        raise OutputPublicationLockedError(
            destination,
            backup,
            tuple(str(path.relative_to(destination)) for path in locked),
        )

    installed: list[Path] = []
    deleted: list[Path] = []

    def undo() -> None:
        for item in installed + deleted:
            if (backup / item).is_file():
                # Chép rồi thay, để bản sao lưu còn nguyên nếu bước này hỏng.
                restoring = backup / item.parent / f"{item.name}.restoring"
                shutil.copy2(backup / item, restoring)
                os.replace(restoring, destination / item)
            else:
                (destination / item).unlink(missing_ok=True)
        if backup.exists():
            _remove_tree_with_retry(backup)

    current = destination
    try:
        backup.mkdir()
        for item in touched:
            (backup / item).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination / item, backup / item)
        after_backup()
        for item in changed:
            current = destination / item
            current.parent.mkdir(parents=True, exist_ok=True)
            os.replace(prepared / item, current)
            installed.append(item)
        for item in removed:
            current = destination / item
            current.unlink()
            deleted.append(item)
    except PermissionError as exc:
        undo()
        raise OutputPublicationLockedError(destination, backup, (current.name,)) from exc
    except Exception:
        undo()
        raise

    for folder in sorted(
        (item for item in destination.rglob("*") if item.is_dir()), reverse=True
    ):
        if not (prepared / folder.relative_to(destination)).is_dir():
            try:
                folder.rmdir()
            except OSError:
                pass  # Thư mục còn tệp hoặc đang được mở; để lại không ảnh hưởng kết quả.
    return undo


def install_snapshot(
    prepared: Path,
    destination: Path,
    backup: Path,
    *,
    after_backup: Callable[[], None] = lambda: None,
) -> Callable[[], None]:
    """Make *prepared* the public output and return a function that undoes it.

    The whole directory is swapped when possible. Windows refuses that swap as
    soon as any program holds anything inside it, even an unrelated workbook,
    so publication then falls back to replacing just the files that differ.
    A failure in here always leaves the previous output in place.
    """
    if destination.exists():
        try:
            _rename_with_retry(destination, backup)
        except OutputPublicationLockedError:
            return _install_files_in_place(prepared, destination, backup, after_backup)
    had_previous = backup.exists()

    def undo() -> None:
        if destination.exists():
            _remove_tree_with_retry(destination)
        if had_previous:
            _rename_with_retry(backup, destination)

    try:
        after_backup()
        _rename_with_retry(prepared, destination)
    except Exception:
        undo()
        raise
    return undo


class PipelineStageEvidence:
    """Atomically persist stage timing and terminal evidence inside one run workspace."""

    def __init__(
        self,
        workspace_dir: str | Path,
        run_id: str,
        *,
        started_perf: float | None = None,
    ) -> None:
        self.path = Path(workspace_dir) / "reports" / "pipeline_stage_evidence.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._started_perf = started_perf if started_perf is not None else time.perf_counter()
        self._stage_started_perf: float | None = None
        self._terminal = False
        self.payload: dict[str, Any] = {
            "schema_version": 1,
            "run_id": str(run_id),
            "status": RUN_STATUS_RUNNING,
            "started_at": _now(),
            "current_stage": None,
            "stages": [],
        }
        self._write()

    def _write(self) -> None:
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(self.payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(self.path)

    def start(self, name: str, *, started_perf: float | None = None) -> None:
        if self._terminal:
            raise ValueError("Bằng chứng các bước pipeline đã ở trạng thái kết thúc")
        if self.payload["current_stage"] is not None:
            raise ValueError(f"Một bước pipeline đang chạy: {self.payload['current_stage']}")
        self._stage_started_perf = (
            started_perf if started_perf is not None else time.perf_counter()
        )
        self.payload["current_stage"] = str(name)
        self._write()

    def complete(self, *, details: dict[str, Any] | None = None) -> None:
        name = self.payload.get("current_stage")
        if not name or self._stage_started_perf is None:
            raise ValueError("Không có bước pipeline nào đang chạy")
        elapsed = time.perf_counter() - self._stage_started_perf
        entry: dict[str, Any] = {
            "name": name,
            "status": "PASS",
            "elapsed_seconds": round(elapsed, 3),
            "finished_at": _now(),
        }
        if details:
            entry["details"] = details
        self.payload["stages"].append(entry)
        self.payload["current_stage"] = None
        self._stage_started_perf = None
        self._write()

    def finalize(self, status: str, *, error_summary: str | None = None) -> None:
        if self._terminal:
            return
        current = self.payload.get("current_stage")
        if current and self._stage_started_perf is not None:
            failed_stage: dict[str, Any] = {
                "name": current,
                "status": "FAIL",
                "elapsed_seconds": round(time.perf_counter() - self._stage_started_perf, 3),
                "finished_at": _now(),
            }
            if error_summary:
                failed_stage["error_summary"] = error_summary
            self.payload["stages"].append(failed_stage)
        self.payload["current_stage"] = None
        self.payload["status"] = str(status)
        self.payload["finished_at"] = _now()
        self.payload["total_elapsed_seconds"] = round(
            time.perf_counter() - self._started_perf, 3
        )
        if error_summary:
            self.payload["error_summary"] = error_summary
        self._terminal = True
        self._write()


def _catalog_path(history_root: str) -> Path:
    return Path(history_root) / "run_history.db"


def _catalog_connection(history_root: str) -> sqlite3.Connection:
    root = Path(history_root)
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_catalog_path(history_root))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS planning_runs (
            run_id TEXT PRIMARY KEY,
            fiscal_year INTEGER NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            selected_cost_center TEXT,
            source_paths_json TEXT NOT NULL DEFAULT '{}',
            source_checksums_json TEXT NOT NULL DEFAULT '{}',
            template_checksum TEXT,
            exchange_rate REAL NOT NULL,
            exchange_rate_source TEXT,
            output_path TEXT,
            database_path TEXT,
            error_summary TEXT,
            application_version TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(planning_runs)").fetchall()}
    if "exchange_rate_source" not in columns:
        conn.execute("ALTER TABLE planning_runs ADD COLUMN exchange_rate_source TEXT")
    conn.commit()
    return conn


def create_run_workspace(
    context: FiscalRunContext,
    *,
    target_cc: object | None = None,
    initial_status: str = RUN_STATUS_RUNNING,
    initial_error_summary: str | None = None,
) -> FiscalRunContext:
    root = Path(context.history_root or Path(context.output_dir).parent / "RUN_HISTORY")
    workspace = root / f"FY{context.fiscal_year}" / context.run_id
    workspace.mkdir(parents=True, exist_ok=False)
    (workspace / "outputs").mkdir()
    (workspace / "reports").mkdir()
    sqlite3.connect(workspace / "run.db").close()
    updated = replace(
        context,
        history_root=str(root),
        workspace_dir=str(workspace),
        database_path=str(workspace / "run.db"),
    )
    register_run(
        updated,
        initial_status,
        target_cc=target_cc,
        error_summary=initial_error_summary,
    )
    return updated


def _source_checksums(context: FiscalRunContext) -> dict[str, list[dict[str, str]]]:
    result: dict[str, list[dict[str, str]]] = {}
    for category, paths in context.resolved_sources.items():
        result[category] = []
        for path in paths:
            candidate = Path(path)
            if candidate.is_file():
                result[category].append({"path": str(candidate), "sha256": sha256_file(candidate)})
    manual_store = Path(context.manual_input_store or "")
    if manual_store.is_file():
        result["manual_inputs"] = [{"path": str(manual_store), "sha256": sha256_file(manual_store)}]
    return result


def write_run_manifest(context: FiscalRunContext) -> str:
    if not context.workspace_dir:
        raise ValueError("Không có thư mục lịch sử cho lần chạy.")
    target = Path(context.workspace_dir) / "run_manifest.json"
    payload = asdict(context)
    payload["source_checksums"] = _source_checksums(context)
    if Path(context.template_path).is_file():
        payload["template_checksum"] = sha256_file(context.template_path)
    manual_store = Path(context.manual_input_store or "")
    if manual_store.is_file():
        payload["manual_input_checksum"] = sha256_file(manual_store)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(target)


def register_run(
    context: FiscalRunContext,
    status: str,
    *,
    target_cc: object | None = None,
    error_summary: str | None = None,
    output_path: str | None = None,
) -> None:
    if not context.history_root:
        return
    conn = _catalog_connection(context.history_root)
    try:
        started = _now() if status == RUN_STATUS_RUNNING else None
        finished = _now() if status in {
            RUN_STATUS_SUCCEEDED,
            RUN_STATUS_SUCCEEDED_INCOMPLETE,
            RUN_STATUS_FAILED,
            RUN_STATUS_PRECHECK_FAILED,
            RUN_STATUS_LEGACY_FY2027,
        } else None
        checksums = _source_checksums(context) if context.resolved_sources else {}
        template_checksum = sha256_file(context.template_path) if Path(context.template_path).is_file() else None
        existing = conn.execute(
            "SELECT status FROM planning_runs WHERE run_id=?", (context.run_id,)
        ).fetchone()
        if existing is None:
            if status not in {RUN_STATUS_RUNNING, RUN_STATUS_PRECHECK_FAILED, RUN_STATUS_LEGACY_FY2027}:
                raise ValueError(f"Lần chạy mới chỉ có thể bắt đầu ở RUNNING hoặc PRECHECK_FAILED, không phải {status}.")
            conn.execute(
                """INSERT INTO planning_runs
                (run_id, fiscal_year, status, started_at, finished_at, selected_cost_center,
                 source_paths_json, source_checksums_json, template_checksum, exchange_rate,
                 exchange_rate_source, output_path, database_path, error_summary, application_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    context.run_id, context.fiscal_year, status, started, finished,
                    str(target_cc) if target_cc is not None else None,
                    json.dumps(context.resolved_sources, ensure_ascii=False),
                    json.dumps(checksums, ensure_ascii=False), template_checksum,
                    context.exchange_rate, context.exchange_rate_source, output_path, context.database_path, error_summary,
                    context.application_version, _now(),
                ),
            )
        else:
            current_status = existing[0]
            if current_status != RUN_STATUS_RUNNING:
                raise ValueError(f"Lịch sử {context.run_id} đã kết thúc ({current_status}) và không thể sửa.")
            if status not in {RUN_STATUS_SUCCEEDED, RUN_STATUS_SUCCEEDED_INCOMPLETE, RUN_STATUS_FAILED}:
                raise ValueError(f"Chuyển trạng thái không hợp lệ: {current_status} -> {status}")
            conn.execute(
                """UPDATE planning_runs SET status=?, finished_at=?, output_path=?, error_summary=?
                   WHERE run_id=? AND status=?""",
                (status, finished, output_path, error_summary, context.run_id, RUN_STATUS_RUNNING),
            )
        conn.commit()
    finally:
        conn.close()


def publish_run_output(
    context: FiscalRunContext,
    staging_output_dir: str,
    *,
    mode: str = "replace",
    target_cc: object | None = None,
    failure_injector=None,
) -> str:
    """Atomically publish a complete snapshot or one targeted CC workbook.

    ``replace`` publishes the staging directory as the complete public FY
    snapshot. ``merge`` starts from the accepted public snapshot and overlays
    only ``MP_CC_<target_cc>.xlsx`` plus the reports from the targeted run.
    """
    source = Path(staging_output_dir)
    destination = Path(context.output_dir)
    if not source.is_dir():
        raise FileNotFoundError(f"Không có thư mục kết quả tạm để công bố: {source}")
    if mode not in {"replace", "merge"}:
        raise ValueError(f"Chế độ công bố không hợp lệ: {mode}")

    target_name: str | None = None
    normalized_cc = ""
    if mode == "merge":
        from src.utils.excel_helpers import normalize_cc_code
        from src.utils.template_resolver import map_output_workbooks_by_cc

        normalized_cc = normalize_cc_code(target_cc) or str(target_cc or "").strip()
        if not normalized_cc:
            raise ValueError("Công bố merge yêu cầu cost center đích.")
        staged_by_cc = map_output_workbooks_by_cc(source, strict=True)
        staged_target = staged_by_cc.get(normalized_cc)
        if staged_target is None or not staged_target.is_file():
            raise FileNotFoundError(
                f"Không có workbook CC đích ({normalized_cc}) để công bố trong: {source}"
            )
        target_name = staged_target.name
        unexpected = [
            path.name
            for cc_key, path in staged_by_cc.items()
            if cc_key != normalized_cc
        ]
        if unexpected:
            raise ValueError(
                "Kết quả single-CC chứa workbook CC khác: " + ", ".join(sorted(unexpected))
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    prepared = destination.parent / f".{destination.name}.{context.run_id}.publishing"
    backup = destination.parent / f".{destination.name}.{context.run_id}.backup"
    if prepared.exists() or backup.exists():
        raise FileExistsError("Còn thư mục công bố dở dang; cần kiểm tra lịch sử trước khi chạy lại.")

    undo: Callable[[], None] | None = None
    publication_complete = False
    try:
        if mode == "replace" or not destination.exists():
            shutil.copytree(source, prepared)
        else:
            staged_reports = source / "BAO_CAO_KIEM_TRA"
            if staged_reports.is_dir():
                shutil.copytree(
                    destination,
                    prepared,
                    ignore=shutil.ignore_patterns("BAO_CAO_KIEM_TRA", "~$*"),
                )
            else:
                shutil.copytree(destination, prepared, ignore=shutil.ignore_patterns("~$*"))
            from src.utils.template_resolver import find_output_workbook_for_cc

            prior_target = None
            try:
                prior_target = find_output_workbook_for_cc(prepared, normalized_cc, preferred_name=target_name)
            except ValueError:
                prior_target = None
            if prior_target is not None and prior_target.name != str(target_name) and prior_target.is_file():
                prior_target.unlink()
            shutil.copy2(source / str(target_name), prepared / str(target_name))
            if staged_reports.is_dir():
                prepared_reports = prepared / "BAO_CAO_KIEM_TRA"
                shutil.copytree(staged_reports, prepared_reports)

        if failure_injector:
            failure_injector("prepared")
        undo = install_snapshot(
            prepared,
            destination,
            backup,
            after_backup=lambda: failure_injector("backed_up") if failure_injector else None,
        )
        if failure_injector:
            failure_injector("published")
        publication_complete = True
    except Exception:
        if undo is not None:
            undo()
        raise
    finally:
        if prepared.exists():
            _remove_tree_with_retry(prepared)
        if backup.exists():
            if publication_complete and destination.exists():
                try:
                    _remove_tree_with_retry(backup)
                except PermissionError:
                    # The new snapshot is already public. Windows indexing or
                    # antivirus may retain a handle on the retired snapshot;
                    # keeping that hidden backup is safer than misreporting a
                    # successful publication as a failed business run.
                    pass
            elif not destination.exists():
                _rename_with_retry(backup, destination)
            # If a failed rollback leaves both paths present, retain the old
            # backup for recovery instead of deleting the last known-good data.
    return str(destination)


def register_legacy_fy2027_database(history_root: str, legacy_database_path: str | Path) -> str | None:
    """Register the old shared FY2027 database as read-only history metadata.

    The legacy file is never opened for writing.  A checksum-derived id makes
    this operation idempotent even when the application starts repeatedly.
    """
    path = Path(legacy_database_path)
    if not path.is_file():
        return None
    digest = sha256_file(path)
    context = FiscalRunContext(
        run_id=f"legacy-fy2027-{digest[:16]}",
        fiscal_year=2027,
        fiscal_periods=(),
        baseline_period="",
        template_path="",
        source_dir="",
        headcount_source_dir="",
        uniform_policy_path=None,
        output_dir="",
        exchange_rate=0.0,
        history_root=str(history_root),
        database_path=str(path.resolve()),
        application_version="legacy-import",
    )
    conn = _catalog_connection(str(history_root))
    try:
        existing = conn.execute("SELECT 1 FROM planning_runs WHERE run_id=?", (context.run_id,)).fetchone()
    finally:
        conn.close()
    if existing is None:
        register_run(
            context,
            RUN_STATUS_LEGACY_FY2027,
            error_summary="Bản ghi chỉ đọc đăng ký từ mp2027.db cũ.",
        )
    return context.run_id


def list_runs(history_root: str, fiscal_year: int | None = None) -> list[dict[str, object]]:
    conn = _catalog_connection(history_root)
    try:
        if fiscal_year is None:
            rows = conn.execute("SELECT * FROM planning_runs ORDER BY created_at DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM planning_runs WHERE fiscal_year=? ORDER BY created_at DESC", (int(fiscal_year),)
            ).fetchall()
        columns = [item[1] for item in conn.execute("PRAGMA table_info(planning_runs)").fetchall()]
        return [dict(zip(columns, row)) for row in rows]
    finally:
        conn.close()


def filter_runs(
    history_root: str,
    fiscal_year: int | None = None,
    *,
    status: str = "",
    cost_center: str = "",
    item: str = "",
    run_date: str = "",
) -> list[dict[str, object]]:
    """Filter catalogue rows; item searches may inspect each immutable run database."""
    status = str(status or "").strip()
    cost_center = str(cost_center or "").strip()
    item = str(item or "").strip()
    run_date = str(run_date or "").strip()
    filtered: list[dict[str, object]] = []

    for row in list_runs(history_root, fiscal_year):
        if status and str(row.get("status") or "") != status:
            continue
        if cost_center and cost_center not in str(row.get("selected_cost_center") or ""):
            continue
        if run_date and run_date not in str(row.get("started_at") or ""):
            continue
        if item:
            database_path = str(row.get("database_path") or "")
            if not Path(database_path).is_file():
                continue
            try:
                conn = sqlite3.connect(database_path)
                try:
                    found = conn.execute(
                        "SELECT 1 FROM fact_input_data "
                        "WHERE source LIKE ? OR description LIKE ? LIMIT 1",
                        (f"%{item}%", f"%{item}%"),
                    ).fetchone()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            if found is None:
                continue
        filtered.append(row)
    return filtered
