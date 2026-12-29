"""Chuẩn bị, kiểm tra, kích hoạt và hoàn tác bản phát hành onedir theo mã băm.

Bản cập nhật dùng thư mục cập nhật nội bộ được kiểm soát của công ty làm ranh
giới tin cậy. Gói không có chữ ký khóa riêng; danh mục và mọi tệp giải nén đều
được kiểm tra SHA-256, sau đó bản đã chuẩn bị phải vượt qua kiểm tra sức khỏe
trước khi kích hoạt.
"""

from __future__ import annotations

import logging
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src.services.update_security import (
    ArtifactVerificationError,
    MAX_MANIFEST_BYTES,
    _safe_relative_path,
    canonical_json_bytes,
    release_metadata_path,
    safe_extract_zip,
    sha256_file,
    validate_manifest,
    verify_manifest_files,
)

LOGGER = logging.getLogger(__name__)

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
DELTA_META_FILENAME = "delta_meta.json"
DELTA_META_SCHEMA = 1
# The first start of a new version is slow while antivirus scans thousands of files.
HEALTH_CHECK_TIMEOUT_SECONDS = 180
_REPLACE_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0)
_IN_PROCESS_UPDATE_LOCK = threading.Lock()
_IN_PROCESS_ACTIVE_KEYS: set[str] = set()


def _link_or_copy(src: Path, dst: Path) -> None:
    """Hardlink an immutable file on the same NTFS volume, falling back to shutil.copy2."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _replace_directory(source: Path, destination: Path) -> None:
    """Rename a directory, waiting out short locks held by antivirus scanners."""
    for delay in (*_REPLACE_RETRY_DELAYS, None):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _discard_version_dir(root: Path, version_dir: Path) -> None:
    """Remove a version that never became active, without leaving a partial folder.

    Renaming first is all-or-nothing. Deleting in place could stop halfway on a
    locked file, and that remainder used to block every later update.
    """
    if not version_dir.exists():
        return
    staging = root / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    trash = Path(tempfile.mkdtemp(prefix="stale-", dir=staging)) / version_dir.name
    try:
        _replace_directory(version_dir, trash)
    except OSError as exc:
        shutil.rmtree(trash.parent, ignore_errors=True)
        raise ApplicationUpdateError(
            f"Thư mục {version_dir} của lần cập nhật trước đang bị chương trình khác giữ. "
            "Hãy đóng hết cửa sổ MP2027 rồi cập nhật lại."
        ) from exc
    shutil.rmtree(trash.parent, ignore_errors=True)


def _clear_staging(root: Path) -> None:
    """Drop unfinished work of earlier runs; the caller must hold the update mutex."""
    for pattern in ("app-*", "stale-*"):
        for leftover in (root / ".staging").glob(pattern):
            shutil.rmtree(leftover, ignore_errors=True)


@contextmanager
def _acquire_install_root_mutex(
    install_root: str | os.PathLike[str],
    timeout_ms: int = 15_000,
) -> Iterator[None]:
    """Serialize update installation per install root across threads and processes."""
    norm_root = os.path.normcase(str(Path(install_root).resolve()))
    digest = hashlib.sha256(norm_root.encode("utf-8")).hexdigest()[:16]
    lock_key = f"Local\\MP2027_Manager_Update_{digest}"

    with _IN_PROCESS_UPDATE_LOCK:
        if lock_key in _IN_PROCESS_ACTIVE_KEYS:
            raise ApplicationUpdateError("Một tiến trình cập nhật khác đang chạy trên cùng thư mục cài đặt.")
        _IN_PROCESS_ACTIVE_KEYS.add(lock_key)

    handle = None
    kernel32 = None
    lock_file: Path | None = None
    try:
        if sys.platform == "win32":
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.ReleaseMutex.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateMutexW(None, False, lock_key)
            if handle:
                wait_res = kernel32.WaitForSingleObject(handle, int(timeout_ms))
                if wait_res not in (0x00000000, 0x00000080):
                    kernel32.CloseHandle(handle)
                    handle = None
                    raise ApplicationUpdateError("Hết thời gian chờ khóa cập nhật đồng thời.")
        else:
            lock_dir = Path(install_root).resolve() / ".staging"
            lock_dir.mkdir(parents=True, exist_ok=True)
            candidate = lock_dir / f"update_{digest}.lock"
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            lock_file = candidate
        yield
    except FileExistsError as exc:
        raise ApplicationUpdateError("Một tiến trình cập nhật khác đang chạy trên cùng thư mục cài đặt.") from exc
    finally:
        if handle and kernel32 is not None:
            try:
                kernel32.ReleaseMutex(handle)
            except Exception:
                LOGGER.debug("Ignored error in _acquire_install_root_mutex", exc_info=True)
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                LOGGER.debug("Ignored error in _acquire_install_root_mutex", exc_info=True)
        if lock_file is not None:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass
        with _IN_PROCESS_UPDATE_LOCK:
            _IN_PROCESS_ACTIVE_KEYS.discard(lock_key)


class ApplicationUpdateError(ArtifactVerificationError):
    """Raised when a full application update cannot be safely processed."""


def _version(value: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(str(value))
    if not match:
        raise ApplicationUpdateError(f"Phiên bản không đúng định dạng ba phần: {value}")
    return tuple(int(part) for part in match.groups())


def application_install_root(application_dir: str | os.PathLike[str]) -> Path:
    """Resolve ``<install>/apps/<version>`` to the stable launcher root."""
    version_dir = Path(application_dir).resolve()
    if version_dir.parent.name.lower() != "apps" or not _SEMVER.fullmatch(version_dir.name):
        raise ApplicationUpdateError(
            "Tự cập nhật chỉ dùng được với bản MP2027 đã cài đặt."
        )
    return version_dir.parent.parent


def _safe_entrypoint(value: Any) -> str:
    text = str(value or "").replace("\\", "/")
    if not text or text.startswith("/") or ".." in text.split("/") or ":" in text:
        raise ApplicationUpdateError(f"Tệp khởi động trong bản cập nhật không an toàn: {value}")
    if not text.casefold().endswith(".exe"):
        raise ApplicationUpdateError("Tệp khởi động trong bản cập nhật phải có phần mở rộng .exe")
    return text


def _read_member(archive: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise ApplicationUpdateError(f"Bản cập nhật thiếu tệp {name}") from exc
    if info.file_size > max_bytes:
        raise ApplicationUpdateError(f"Tệp trong bản cập nhật vượt quá dung lượng cho phép: {name}")
    data = archive.read(info)
    if len(data) != info.file_size:
        raise ApplicationUpdateError(f"Kích thước tệp trong bản cập nhật không khớp: {name}")
    return data


def validate_application_manifest(
    manifest: dict[str, Any],
    *,
    current_app_version: str,
    current_database_schema: int,
) -> None:
    validate_manifest(manifest, artifact_kind="application")
    required = {"database_schema", "health_check", "entrypoint"}
    missing = sorted(required - set(manifest))
    if missing:
        raise ApplicationUpdateError("Tệp kê khai ứng dụng thiếu các trường: " + ", ".join(missing))
    target = _version(manifest["version"])
    current = _version(current_app_version)
    minimum = _version(manifest["min_app_version"])
    if target <= current:
        raise ApplicationUpdateError("Phiên bản cập nhật ứng dụng phải mới hơn phiên bản hiện tại")
    if current < minimum:
        raise ApplicationUpdateError("Bản cập nhật yêu cầu phiên bản khởi đầu mới hơn")
    schema = manifest["database_schema"]
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < current_database_schema:
        raise ApplicationUpdateError("Bản cập nhật không được hạ phiên bản lược đồ cơ sở dữ liệu")
    if manifest["health_check"] != "--health-check":
        raise ApplicationUpdateError("Không hỗ trợ lệnh kiểm tra tình trạng ứng dụng này")
    entrypoint = _safe_entrypoint(manifest["entrypoint"])
    if entrypoint not in {item["path"].replace("\\", "/") for item in manifest["files"]}:
        raise ApplicationUpdateError("Tệp khởi động ứng dụng không có trong danh sách tệp kê khai")


def _validate_delta_meta(
    delta_meta: Any,
    *,
    manifest: dict[str, Any],
    manifest_paths: set[str],
) -> tuple[str, set[str]]:
    if not isinstance(delta_meta, dict):
        raise ApplicationUpdateError("Siêu dữ liệu delta_meta.json không hợp lệ")
    if delta_meta.get("schema") != DELTA_META_SCHEMA or delta_meta.get("package_type") != "delta":
        raise ApplicationUpdateError("Siêu dữ liệu gói delta không hợp lệ hoặc không được hỗ trợ")
    base_version = str(delta_meta.get("base_version") or "").strip()
    target_version = str(delta_meta.get("target_version") or "").strip()
    if _version(base_version) >= _version(manifest["version"]):
        raise ApplicationUpdateError("Phiên bản nền của gói delta phải cũ hơn phiên bản đích")
    if target_version and target_version != manifest["version"]:
        raise ApplicationUpdateError("Phiên bản đích trong delta_meta.json không khớp manifest.json")
    raw_delta_files = delta_meta.get("delta_files")
    if not isinstance(raw_delta_files, list):
        raise ApplicationUpdateError("Danh sách delta_files trong gói delta không hợp lệ")
    delta_files: set[str] = set()
    for item in raw_delta_files:
        if not isinstance(item, str):
            raise ApplicationUpdateError("Đường dẫn trong delta_files phải là chuỗi")
        normalized = _safe_relative_path(item, allow_executable=True)
        if normalized in delta_files:
            raise ApplicationUpdateError(f"Đường dẫn bị trùng trong delta_files: {normalized}")
        if normalized not in manifest_paths:
            raise ApplicationUpdateError(f"Tệp delta không có trong manifest.json: {normalized}")
        delta_files.add(normalized)
    return base_version, delta_files


def _inspect_update_archive(
    update_path: str | os.PathLike[str],
    *,
    current_app_version: str,
    current_database_schema: int,
    app_root: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], tuple[str, set[str]] | None]:
    try:
        with zipfile.ZipFile(update_path) as archive:
            manifest = json.loads(_read_member(archive, "manifest.json", MAX_MANIFEST_BYTES).decode("utf-8-sig"))
            validate_application_manifest(
                manifest,
                current_app_version=current_app_version,
                current_database_schema=current_database_schema,
            )
            names = {info.filename.replace("\\", "/") for info in archive.infolist() if not info.is_dir()}
            manifest_paths = {item["path"].replace("\\", "/") for item in manifest["files"]}
            if DELTA_META_FILENAME in names:
                delta_meta = json.loads(
                    _read_member(archive, DELTA_META_FILENAME, MAX_MANIFEST_BYTES).decode("utf-8-sig")
                )
                base_version, delta_files = _validate_delta_meta(
                    delta_meta,
                    manifest=manifest,
                    manifest_paths=manifest_paths,
                )
                expected = {"manifest.json", DELTA_META_FILENAME, *delta_files}
                if names != expected:
                    raise ApplicationUpdateError("Gói cập nhật delta có tệp bị thiếu hoặc không có trong kê khai")
                if app_root is not None:
                    base_manifest = Path(app_root).resolve() / "apps" / base_version / "manifest.json"
                    if not base_manifest.is_file():
                        raise ApplicationUpdateError(
                            f"Không tìm thấy phiên bản nền {base_version} để áp dụng gói delta"
                        )
                return manifest, (base_version, delta_files)
            expected = {"manifest.json", *manifest_paths}
            if names != expected:
                raise ApplicationUpdateError("Bản cập nhật có tệp bị thiếu hoặc không có trong kê khai")
    except ApplicationUpdateError:
        raise
    except ArtifactVerificationError as exc:
        raise ApplicationUpdateError(str(exc)) from exc
    except (zipfile.BadZipFile, UnicodeError, json.JSONDecodeError) as exc:
        raise ApplicationUpdateError("Bản cập nhật ứng dụng không hợp lệ hoặc đã bị hỏng") from exc
    return manifest, None


def inspect_update_package(
    update_path: str | os.PathLike[str],
    *,
    current_app_version: str,
    current_database_schema: int,
    app_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    manifest, _delta = _inspect_update_archive(
        update_path,
        current_app_version=current_app_version,
        current_database_schema=current_database_schema,
        app_root=app_root,
    )
    return manifest


def stage_application_update(
    update_path: str | os.PathLike[str],
    app_root: str | os.PathLike[str],
    *,
    current_app_version: str,
    current_database_schema: int,
) -> Path:
    root = Path(app_root).resolve()
    manifest, delta_info = _inspect_update_archive(
        update_path,
        current_app_version=current_app_version,
        current_database_schema=current_database_schema,
        app_root=root,
    )
    destination = root / "apps" / manifest["version"]
    if destination.exists():
        # An active version is handled by the caller, so this one was interrupted.
        LOGGER.warning("Replacing leftover of an unfinished update: %s", destination)
        _discard_version_dir(root, destination)
    staging_parent = root / ".staging"
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="app-", dir=staging_parent))
    try:
        if delta_info is not None:
            base_version, delta_files = delta_info
            base_dir = (root / "apps" / base_version).resolve()
            if not (base_dir / "manifest.json").is_file():
                raise ApplicationUpdateError(
                    f"Không tìm thấy phiên bản nền {base_version} để áp dụng gói delta"
                )
            staging_resolved = staging.resolve()
            for entry in manifest["files"]:
                relative = _safe_relative_path(entry["path"], allow_executable=True)
                if relative in delta_files:
                    continue
                src_raw = base_dir / Path(relative)
                if src_raw.is_symlink():
                    raise ApplicationUpdateError(f"Tệp nền không hợp lệ (symlink): {relative}")
                src_file = src_raw.resolve()
                if base_dir not in src_file.parents or not src_file.is_file():
                    raise ApplicationUpdateError(
                        f"Thiếu tệp không đổi '{relative}' trong phiên bản nền {base_version}"
                    )
                dst_file = (staging / Path(relative)).resolve()
                if staging_resolved not in dst_file.parents:
                    raise ApplicationUpdateError(f"Đường dẫn đích không an toàn: {relative}")
                _link_or_copy(src_file, dst_file)
            safe_extract_zip(update_path, staging, artifact_kind="application", overwrite=True)
            (staging / DELTA_META_FILENAME).unlink(missing_ok=True)
        else:
            safe_extract_zip(update_path, staging, artifact_kind="application")
        verify_manifest_files(manifest, staging, reject_extra_files=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _replace_directory(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return destination


def run_staged_health(
    version_dir: str | os.PathLike[str],
    manifest: dict[str, Any],
    *,
    health_data_root: str | os.PathLike[str],
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    version = Path(version_dir).resolve()
    executable = (version / _safe_entrypoint(manifest["entrypoint"])).resolve()
    if version not in executable.parents or not executable.is_file():
        raise ApplicationUpdateError(f"Không tìm thấy tệp khởi động của phiên bản đang chuẩn bị: {executable}")
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(Path(health_data_root).resolve())
    env.pop("MP_MANAGER_PORTABLE_MODE", None)
    try:
        runner(
            [str(executable), manifest["health_check"]],
            check=True,
            cwd=str(version),
            env=env,
            timeout=HEALTH_CHECK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ApplicationUpdateError(
            f"Phiên bản đang chuẩn bị không vượt qua kiểm tra tình trạng: quá {HEALTH_CHECK_TIMEOUT_SECONDS} giây chưa xong"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ApplicationUpdateError(
            f"Phiên bản đang chuẩn bị không vượt qua kiểm tra tình trạng: {exc}"
        ) from exc


def backup_runtime_databases(
    runtime_root: str | os.PathLike[str],
    backup_root: str | os.PathLike[str],
    *,
    target_version: str,
) -> Path:
    source = Path(runtime_root).resolve()
    # Never overwrite an earlier backup, and never let one block the update.
    base = Path(backup_root).resolve() / f"before-{target_version}"
    destination, attempt = base, 2
    while destination.exists():
        destination = base.with_name(f"{base.name}-{attempt}")
        attempt += 1
    candidates = sorted(
        path for path in source.rglob("*")
        if path.is_file() and path.suffix.casefold() in {".db", ".sqlite", ".sqlite3"}
        and "backup" not in {part.casefold() for part in path.relative_to(source).parts}
    )
    destination.mkdir(parents=True, exist_ok=False)
    inventory: list[dict[str, Any]] = []
    try:
        for path in candidates:
            relative = path.relative_to(source)
            copied = destination / relative
            copied.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copied)
            inventory.append({"path": relative.as_posix(), "sha256": sha256_file(copied), "size": copied.stat().st_size})
        (destination / "backup.json").write_bytes(canonical_json_bytes({
            "schema": 1,
            "target_version": target_version,
            "files": inventory,
        }))
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return destination


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApplicationUpdateError(f"Không đọc được trạng thái cập nhật tại {path}") from exc
    if not isinstance(value, dict):
        raise ApplicationUpdateError(f"Trạng thái cập nhật không hợp lệ: {path}")
    return value


def _write_pointer(root: Path, name: str, state: dict[str, Any]) -> None:
    temporary = root / f"{name}.tmp"
    temporary.write_bytes(canonical_json_bytes(state))
    os.replace(temporary, root / name)


def activate_staged_update(
    app_root: str | os.PathLike[str],
    version: str,
    *,
    health_data_root: str | os.PathLike[str],
    runtime_root: str | os.PathLike[str] | None = None,
    health_runner: Callable[..., Any] = subprocess.run,
    verify_files: bool = True,
) -> dict[str, Any]:
    root = Path(app_root).resolve()
    version_dir = root / "apps" / version
    manifest_path = version_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ApplicationUpdateError(f"Phiên bản đang chuẩn bị chưa đầy đủ: {version}")
    manifest = _read_json(manifest_path)
    if manifest.get("version") != version or manifest.get("kind") != "application":
        raise ApplicationUpdateError("Thông tin nhận dạng trong tệp kê khai không khớp với thư mục phiên bản")
    if verify_files:
        try:
            verify_manifest_files(manifest, version_dir, reject_extra_files=True)
        except ArtifactVerificationError as exc:
            raise ApplicationUpdateError(str(exc)) from exc
    run_staged_health(version_dir, manifest, health_data_root=health_data_root, runner=health_runner)
    if runtime_root is not None:
        backup_runtime_databases(runtime_root, root / "backups", target_version=version)
    current_path = root / "current.json"
    if current_path.exists():
        current = _read_json(current_path)
        _write_pointer(root, "previous.json", current)
    state = {
        "schema": 1,
        "version": version,
        "entrypoint": manifest["entrypoint"],
        "manifest_sha256": sha256_file(manifest_path),
    }
    root.mkdir(parents=True, exist_ok=True)
    _write_pointer(root, "current.json", state)
    return state


def rollback_activation(app_root: str | os.PathLike[str]) -> dict[str, Any]:
    root = Path(app_root).resolve()
    current_path = root / "current.json"
    previous_path = root / "previous.json"
    if not current_path.is_file() or not previous_path.is_file():
        raise ApplicationUpdateError("Không có phiên bản ứng dụng trước đó để hoàn tác")
    current = _read_json(current_path)
    previous = _read_json(previous_path)
    previous_dir = root / "apps" / str(previous.get("version", ""))
    entrypoint = (previous_dir / _safe_entrypoint(previous.get("entrypoint"))).resolve()
    if previous_dir.resolve() not in entrypoint.parents or not entrypoint.is_file():
        raise ApplicationUpdateError("Thiếu các tệp của phiên bản ứng dụng trước đó")
    _write_pointer(root, "current.json", previous)
    _write_pointer(root, "previous.json", current)
    return previous


def _already_activated_state(root: Path, version: str) -> dict[str, Any] | None:
    """Return the pointer when another window has already activated ``version``."""
    try:
        state = _read_json(root / "current.json")
        if state.get("version") == version:
            resolve_current_entrypoint(root)
            return state
    except ApplicationUpdateError:
        LOGGER.info("Active version is not usable; installing again", exc_info=True)
    return None


def install_runtime_application_update(
    update_path: str | os.PathLike[str],
    app_root: str | os.PathLike[str],
    runtime_root: str | os.PathLike[str],
    *,
    current_database_schema: int,
    release_metadata_path_override: str | os.PathLike[str] | None = None,
    health_data_root: str | os.PathLike[str] | None = None,
    health_runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Verify hashes, stage, health-check, back up, and activate an offline update."""
    try:
        metadata_path = (
            Path(release_metadata_path_override).resolve()
            if release_metadata_path_override
            else release_metadata_path()
        )
        metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
        if not isinstance(metadata, dict):
            raise ApplicationUpdateError("Thông tin phát hành của ứng dụng không hợp lệ")
        current_version = str(metadata.get("version", ""))
        _version(current_version)
    except ApplicationUpdateError:
        raise
    except (ArtifactVerificationError, OSError, json.JSONDecodeError) as exc:
        raise ApplicationUpdateError(str(exc)) from exc

    root = Path(app_root).resolve()
    with _acquire_install_root_mutex(root):
        staged: Path | None = None
        try:
            manifest = inspect_update_package(
                update_path,
                current_app_version=current_version,
                current_database_schema=current_database_schema,
                app_root=root,
            )
            active = _already_activated_state(root, manifest["version"])
            if active is not None:
                return active
            _clear_staging(root)
            staged = stage_application_update(
                update_path,
                root,
                current_app_version=current_version,
                current_database_schema=current_database_schema,
            )
            return activate_staged_update(
                root,
                staged.name,
                health_data_root=health_data_root or (root / ".health"),
                runtime_root=runtime_root,
                health_runner=health_runner,
                verify_files=False,
            )
        except Exception as exc:
            if staged is not None:
                try:
                    _discard_version_dir(root, staged)
                except ApplicationUpdateError:
                    # The next attempt replaces it; report the original failure.
                    LOGGER.warning("Could not remove %s", staged, exc_info=True)
            if isinstance(exc, ApplicationUpdateError):
                raise
            raise ApplicationUpdateError(f"Cập nhật ứng dụng không thành công: {exc}") from exc


def resolve_current_entrypoint(app_root: str | os.PathLike[str]) -> Path:
    root = Path(app_root).resolve()
    state = _read_json(root / "current.json")
    version_dir = root / "apps" / str(state.get("version", ""))
    manifest_path = version_dir / "manifest.json"
    if not manifest_path.is_file() or sha256_file(manifest_path) != state.get("manifest_sha256"):
        raise ApplicationUpdateError("Tệp kê khai của phiên bản đang dùng bị thiếu hoặc đã thay đổi")
    entrypoint = (version_dir / _safe_entrypoint(state.get("entrypoint"))).resolve()
    if version_dir.resolve() not in entrypoint.parents or not entrypoint.is_file():
        raise ApplicationUpdateError("Không tìm thấy tệp khởi động của phiên bản đang dùng")
    return entrypoint


def launch_activated_update(
    app_root: str | os.PathLike[str],
    *,
    current_pid: int | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> Path:
    """Start the activated version and make it wait for this process to exit."""
    entrypoint = resolve_current_entrypoint(app_root)
    pid = int(current_pid if current_pid is not None else os.getpid())
    if pid <= 0:
        raise ApplicationUpdateError("Không xác định được tiến trình phiên bản cũ để khởi động lại.")
    command = [str(entrypoint), "--wait-for-pid", str(pid)]
    kwargs: dict[str, Any] = {
        "cwd": str(entrypoint.parent),
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        popen(command, **kwargs)
    except OSError as exc:
        raise ApplicationUpdateError("Không thể tự khởi động phiên bản MP2027 mới.") from exc
    return entrypoint
