"""Đóng gói, kiểm tra nhanh và công bố các tệp MP2027 Manager cho Windows.

Luồng thường dựng ứng dụng onedir và trình khởi chạy, ghép bộ cài theo phiên
bản rồi kiểm tra sức khỏe. Tùy chọn ``--build-update`` tạo gói ``.mpupdate``
được kiểm tra mã băm và công bố danh mục nguyên tử vào thư mục mạng đã cấu
hình; không yêu cầu thông tin xác thực ký.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from hashlib import sha256
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.cli import VietnameseArgumentParser

APP_SPEC_PATH = PROJECT_ROOT / "MP2027_Portable.spec"
LAUNCHER_SPEC_PATH = PROJECT_ROOT / "MP2027_Manager.spec"
DIST_ROOT = PROJECT_ROOT / "dist" / "MP2027_Portable"
LAUNCHER_DIST_ROOT = PROJECT_ROOT / "dist" / "MP2027_Launcher"
INSTALL_BUNDLE_ROOT = PROJECT_ROOT / "release_artifacts" / "install_bundle"


def _validate_dist(dist_root: str | os.PathLike[str]) -> None:
    root = Path(dist_root)
    required = [
        root / "MP2027_Portable.exe",
        root / "_internal" / "assets" / "app_icon.ico",
        root / "_internal" / "docs" / "MP2027" / "FORM.xlsx",
        root / "_internal" / "raw" / "Cải tiến nhập dữ liệu chung vào file MPnew 10.07.2026.xlsx",
        root / "_internal" / "release.json",
        root / "_internal" / "update_sources.default.json",
        # The variance chart and its Excel report need the drawing library.
        root / "_internal" / "matplotlib" / "backends" / "backend_tkagg.pyc",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        formatted = "\n  - ".join(missing)
        raise RuntimeError(f"Bản đóng gói thiếu tài nguyên bắt buộc:\n  - {formatted}")


def smoke_packaged_health(dist_root: str | os.PathLike[str] = DIST_ROOT) -> None:
    """Run a non-destructive executable check in isolated per-user data."""
    root = Path(dist_root)
    executable = root / "MP2027_Portable.exe"
    if not executable.is_file():
        raise FileNotFoundError(f"Không tìm thấy tệp chạy để kiểm tra: {executable}")
    smoke_root = PROJECT_ROOT / "build" / "packaged-health-smoke"
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(smoke_root)
    env.pop("MP_MANAGER_PORTABLE_MODE", None)
    subprocess.run(
        [str(executable), "--health-check"],
        check=True,
        cwd=str(root),
        env=env,
        timeout=180,
    )


def smoke_launcher_health(bundle_root: str | os.PathLike[str] = INSTALL_BUNDLE_ROOT) -> None:
    """Verify the stable launcher resolves and health-checks the active version."""
    root = Path(bundle_root)
    executable = root / "MP2027_Launcher.exe"
    if not executable.is_file():
        raise FileNotFoundError(f"Không tìm thấy launcher để kiểm tra: {executable}")
    smoke_root = PROJECT_ROOT / "build" / "launcher-health-smoke"
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(smoke_root)
    env.pop("MP_MANAGER_PORTABLE_MODE", None)
    subprocess.run(
        [str(executable), "--health-check"],
        check=True,
        cwd=str(root),
        env=env,
        timeout=180,
    )


def _sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_UPDATE_RESERVED_NAMES = {"manifest.json", "delta_meta.json"}
_UPDATE_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_MPUPDATE_VERSION_RE = re.compile(
    r"^MP2027_Manager-((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\.mpupdate$",
    re.IGNORECASE,
)


def _version_tuple(value: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(str(value))
    if not match:
        raise ValueError(f"Phiên bản không đúng dạng x.y.z: {value}")
    return tuple(int(part) for part in match.groups())


def _base_inventory_from_source(base_source: str | os.PathLike[str]) -> tuple[str, dict[str, tuple[str, int]]]:
    """Read (base_version, {relative_path: (sha256, size)}) from a prior .mpupdate or apps/<ver> dir."""
    source = Path(base_source).resolve()
    if source.is_file() and source.suffix.casefold() == ".mpupdate":
        with zipfile.ZipFile(source, "r") as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
        base_version = str(manifest.get("version", "")).strip()
        _version_tuple(base_version)
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"Gói nền thiếu danh sách files hợp lệ: {source}")
        return base_version, {
            str(item["path"]).replace("\\", "/"): (str(item["sha256"]).lower(), int(item["size"]))
            for item in files
        }
    if source.is_dir():
        manifest_path = source / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Thư mục nền thiếu manifest.json: {source}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        base_version = str(manifest.get("version", "")).strip()
        _version_tuple(base_version)
        files = manifest.get("files")
        if isinstance(files, list) and files:
            return base_version, {
                str(item["path"]).replace("\\", "/"): (str(item["sha256"]).lower(), int(item["size"]))
                for item in files
            }
        # Initial-install bundles omit `files` in manifest.json; compute directly from disk.
        computed: dict[str, tuple[str, int]] = {}
        for path in sorted(source.rglob("*"), key=lambda item: item.relative_to(source).as_posix()):
            if not path.is_file():
                continue
            rel = path.relative_to(source).as_posix()
            if rel in _UPDATE_RESERVED_NAMES:
                continue
            computed[rel] = (_sha256(path), path.stat().st_size)
        return base_version, computed
    raise FileNotFoundError(f"Không tìm thấy nguồn nền .mpupdate hoặc thư mục phiên bản: {source}")


def discover_prior_update_packages(
    search_dirs: list[str | os.PathLike[str]],
    *,
    target_version: str,
    max_bases: int = 3,
) -> list[Path]:
    """Return up to ``max_bases`` newest prior full .mpupdate archives strictly older than target_version."""
    if max_bases <= 0:
        return []
    target_tuple = _version_tuple(target_version)
    by_version: dict[tuple[int, int, int], Path] = {}
    for raw_dir in search_dirs:
        directory = Path(raw_dir).expanduser()
        if not directory.is_dir():
            continue
        for candidate in sorted(directory.glob("MP2027_Manager-*.mpupdate")):
            if not candidate.is_file():
                continue
            match = _MPUPDATE_VERSION_RE.fullmatch(candidate.name)
            if not match:
                continue
            ver_tuple = _version_tuple(match.group(1))
            if ver_tuple >= target_tuple:
                continue
            by_version.setdefault(ver_tuple, candidate.resolve())
    selected = sorted(by_version.items(), key=lambda pair: pair[0], reverse=True)[:max_bases]
    return [path for _, path in selected]


def _copy_artifact_checked(source: Path, destination: Path) -> tuple[str, int]:
    """Copy artifact atomically via .part with anti-overwrite hash guard."""
    source_sha = _sha256(source)
    source_size = source.stat().st_size
    if destination.exists():
        if not destination.is_file():
            raise RuntimeError(f"Đường dẫn đích không phải tệp hợp lệ: {destination}")
        existing_sha = _sha256(destination)
        if existing_sha == source_sha and destination.stat().st_size == source_size:
            return existing_sha, source_size
        raise RuntimeError(
            f"Từ chối ghi đè artifact cùng tên nhưng khác SHA-256 tại {destination} "
            f"(đích={existing_sha}, mới={source_sha})."
        )
    part_path = destination.with_name(f"{destination.name}.part")
    part_path.unlink(missing_ok=True)
    try:
        shutil.copyfile(source, part_path)
        if _sha256(part_path) != source_sha or part_path.stat().st_size != source_size:
            raise RuntimeError(f"SHA-256 hoặc dung lượng sau khi copy không khớp: {destination.name}")
        os.replace(part_path, destination)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
    return _sha256(destination), destination.stat().st_size


def _update_zip_info(relative_path: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(relative_path, date_time=_UPDATE_ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def _read_external_private_key(private_key_path: str | os.PathLike[str]) -> str:
    path = Path(private_key_path).expanduser().resolve()
    project = PROJECT_ROOT.resolve()
    if path == project or project in path.parents:
        raise ValueError("Khóa ký riêng phải nằm ngoài thư mục dự án/Git.")
    try:
        value = path.read_text(encoding="ascii").strip()
    except OSError as exc:
        raise ValueError(f"Không đọc được tệp khóa ký riêng: {path}") from exc
    if not value:
        raise ValueError("Tệp khóa ký riêng đang trống.")
    return value


def _application_inventory(app_dist: str | os.PathLike[str]) -> list[dict[str, object]]:
    root = Path(app_dist).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Không tìm thấy thư mục ứng dụng đã đóng gói: {root}")
    files = sorted(
        (path for path in root.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    if not files:
        raise ValueError(f"Thư mục ứng dụng đóng gói đang trống: {root}")
    inventory: list[dict[str, object]] = []
    total_size = 0
    for path in files:
        if path.is_symlink():
            raise ValueError(f"Không cho phép symbolic link trong bản cập nhật: {path}")
        resolved = path.resolve()
        if root not in resolved.parents:
            raise ValueError(f"Tệp cập nhật thoát khỏi thư mục ứng dụng: {path}")
        relative = path.relative_to(root).as_posix()
        if relative in _UPDATE_RESERVED_NAMES:
            raise ValueError(f"Tên tệp dành riêng không được có trong app dist: {relative}")
        size = path.stat().st_size
        total_size += size
        inventory.append({"path": relative, "sha256": _sha256(path), "size": size})
    # Keep the extracted package within the verifier's global artifact budget.
    from src.services.update_security import MAX_ARTIFACT_BYTES

    if total_size > MAX_ARTIFACT_BYTES:
        raise ValueError(
            f"Bản cập nhật có tổng kích thước {total_size:,} byte, vượt giới hạn "
            f"{MAX_ARTIFACT_BYTES:,} byte."
        )
    return inventory


def build_hash_checked_update(
    app_dist: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    *,
    min_app_version: str,
    release_path: str | os.PathLike[str] = PROJECT_ROOT / "release.json",
    database_schema: int | None = None,
) -> Path:
    """Build a reproducible hash-checked update from an already validated onedir app.

    Application packages are intentionally unsigned. The controlled company
    update folder is the trust boundary; catalog and manifest SHA-256 values
    detect incomplete or corrupted files before activation.
    """
    from src.db.migrations import CURRENT_SCHEMA_VERSION
    from src.services.update_security import (
        MAX_ARTIFACT_BYTES,
        MAX_MANIFEST_BYTES,
        canonical_json_bytes,
    )

    release = json.loads(Path(release_path).read_text(encoding="utf-8-sig"))
    version = str(release.get("version", ""))
    if not _SEMVER.fullmatch(version) or not _SEMVER.fullmatch(str(min_app_version)):
        raise ValueError("Phiên bản release và min_app_version phải có dạng x.y.z.")
    schema = CURRENT_SCHEMA_VERSION if database_schema is None else database_schema
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise ValueError("database_schema phải là số nguyên dương.")

    root = Path(app_dist).resolve()
    output = Path(output_path).resolve()
    if output.suffix.casefold() != ".mpupdate":
        raise ValueError("Tệp đầu ra cập nhật phải có đuôi .mpupdate.")
    if output == root or root in output.parents:
        raise ValueError("Tệp .mpupdate phải nằm ngoài thư mục app dist.")
    inventory = _application_inventory(root)
    entrypoint = "MP2027_Portable.exe"
    if entrypoint not in {str(item["path"]) for item in inventory}:
        raise FileNotFoundError(f"App dist thiếu entrypoint bắt buộc: {entrypoint}")
    manifest = {
        "schema": 1,
        "kind": "application",
        "id": "MP2027_Manager",
        "version": version,
        "min_app_version": str(min_app_version),
        "database_schema": schema,
        "health_check": "--health-check",
        "entrypoint": entrypoint,
        "files": inventory,
    }
    manifest_bytes = canonical_json_bytes(manifest)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"Tệp kê khai cập nhật có kích thước {len(manifest_bytes):,} byte, vượt giới hạn "
            f"{MAX_MANIFEST_BYTES:,} byte. Hãy giảm số lượng tệp hoặc tăng giới hạn dùng chung trước khi phát hành."
        )
    extracted_size = sum(int(entry["size"]) for entry in inventory) + len(manifest_bytes)
    if extracted_size > MAX_ARTIFACT_BYTES:
        raise ValueError(
            f"Bản cập nhật có tổng kích thước giải nén {extracted_size:,} byte, vượt giới hạn "
            f"{MAX_ARTIFACT_BYTES:,} byte."
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        with zipfile.ZipFile(temporary, "w", allowZip64=True) as archive:
            archive.writestr(_update_zip_info("manifest.json"), manifest_bytes)
            for entry in inventory:
                relative = str(entry["path"])
                source = root / Path(relative)
                with source.open("rb") as input_file, archive.open(
                    _update_zip_info(relative), "w", force_zip64=True
                ) as output_file:
                    shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return output


def build_delta_update(
    app_dist: str | os.PathLike[str],
    base_source: str | os.PathLike[str],
    output_path: str | os.PathLike[str] | None = None,
    *,
    min_app_version: str,
    release_path: str | os.PathLike[str] = PROJECT_ROOT / "release.json",
    database_schema: int | None = None,
) -> dict[str, object]:
    """Build a deterministic .mpdelta package containing only files added or changed from base_source."""
    from src.db.migrations import CURRENT_SCHEMA_VERSION
    from src.services.update_security import (
        MAX_ARTIFACT_BYTES,
        MAX_MANIFEST_BYTES,
        canonical_json_bytes,
    )

    release = json.loads(Path(release_path).read_text(encoding="utf-8-sig"))
    version = str(release.get("version", ""))
    if not _SEMVER.fullmatch(version) or not _SEMVER.fullmatch(str(min_app_version)):
        raise ValueError("Phiên bản release và min_app_version phải có dạng x.y.z.")
    schema = CURRENT_SCHEMA_VERSION if database_schema is None else database_schema
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise ValueError("database_schema phải là số nguyên dương.")

    base_version, base_files = _base_inventory_from_source(base_source)
    if _version_tuple(base_version) >= _version_tuple(version):
        raise ValueError(f"Phiên bản nền delta ({base_version}) phải cũ hơn phiên bản đích ({version}).")

    root = Path(app_dist).resolve()
    output = (
        Path(output_path).resolve()
        if output_path is not None
        else (PROJECT_ROOT / "release_artifacts" / f"MP2027_Manager-{base_version}_to_{version}.mpdelta").resolve()
    )
    if output.suffix.casefold() != ".mpdelta":
        raise ValueError("Tệp đầu ra delta phải có đuôi .mpdelta.")
    if output == root or root in output.parents:
        raise ValueError("Tệp .mpdelta phải nằm ngoài thư mục app dist.")

    inventory = _application_inventory(root)
    entrypoint = "MP2027_Portable.exe"
    if entrypoint not in {str(item["path"]) for item in inventory}:
        raise FileNotFoundError(f"App dist thiếu entrypoint bắt buộc: {entrypoint}")
    manifest = {
        "schema": 1,
        "kind": "application",
        "id": "MP2027_Manager",
        "version": version,
        "min_app_version": str(min_app_version),
        "database_schema": schema,
        "health_check": "--health-check",
        "entrypoint": entrypoint,
        "files": inventory,
    }
    manifest_bytes = canonical_json_bytes(manifest)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"Tệp kê khai cập nhật có kích thước {len(manifest_bytes):,} byte, vượt giới hạn "
            f"{MAX_MANIFEST_BYTES:,} byte."
        )

    delta_files: list[str] = []
    unchanged_count = 0
    delta_raw_bytes = 0
    for entry in inventory:
        relative = str(entry["path"])
        target_sig = (str(entry["sha256"]).lower(), int(entry["size"]))
        if base_files.get(relative) == target_sig:
            unchanged_count += 1
        else:
            delta_files.append(relative)
            delta_raw_bytes += int(entry["size"])

    delta_meta = {
        "schema": 1,
        "package_type": "delta",
        "base_version": base_version,
        "target_version": version,
        "delta_files": delta_files,
        "unchanged_file_count": unchanged_count,
    }
    delta_meta_bytes = canonical_json_bytes(delta_meta)
    if len(delta_meta_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("Siêu dữ liệu delta_meta.json vượt quá giới hạn dung lượng cho phép.")
    if delta_raw_bytes + len(manifest_bytes) + len(delta_meta_bytes) > MAX_ARTIFACT_BYTES:
        raise ValueError("Gói cập nhật delta vượt quá giới hạn dung lượng giải nén cho phép.")

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        with zipfile.ZipFile(temporary, "w", allowZip64=True) as archive:
            archive.writestr(_update_zip_info("manifest.json"), manifest_bytes)
            archive.writestr(_update_zip_info("delta_meta.json"), delta_meta_bytes)
            for relative in delta_files:
                source = root / Path(relative)
                with source.open("rb") as input_file, archive.open(
                    _update_zip_info(relative), "w", force_zip64=True
                ) as output_file:
                    shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    return {
        "base_version": base_version,
        "package": output.name,
        "path": str(output),
        "sha256": _sha256(output),
        "size": output.stat().st_size,
        "changed_files": len(delta_files),
        "unchanged_files": unchanged_count,
    }


def publish_update(
    package_path: str | os.PathLike[str],
    publish_dir: str | os.PathLike[str],
    *,
    channel: str,
    version: str,
    notes: str = "",
    delta_packages: list[dict[str, object]] | None = None,
) -> tuple[Path, Path]:
    """Publish deltas + full package + deltas.json first, and latest.json last (7-key strict schema)."""
    package = Path(package_path).resolve()
    target_dir = Path(publish_dir).expanduser().resolve()
    if not package.is_file() or package.suffix.casefold() != ".mpupdate":
        raise ValueError("Không tìm thấy gói .mpupdate hợp lệ để phát hành.")
    if not _SEMVER.fullmatch(str(version)):
        raise ValueError("Phiên bản phát hành phải có dạng x.y.z.")
    if not isinstance(channel, str) or not channel.strip() or len(channel) > 64:
        raise ValueError("Kênh phát hành không hợp lệ.")
    if not isinstance(notes, str) or len(notes) > 2000:
        raise ValueError("Ghi chú phát hành không hợp lệ hoặc quá dài.")
    target_dir.mkdir(parents=True, exist_ok=True)
    published_package = target_dir / package.name
    catalog = target_dir / "latest.json"
    catalog_part = target_dir / "latest.json.part"
    deltas_catalog = target_dir / "deltas.json"
    deltas_catalog_part = target_dir / "deltas.json.part"
    catalog_part.unlink(missing_ok=True)
    deltas_catalog_part.unlink(missing_ok=True)
    try:
        published_deltas: dict[str, dict[str, object]] = {}
        for item in delta_packages or ():
            base_version = str(item.get("base_version", "")).strip()
            _version_tuple(base_version)
            delta_src = Path(str(item["path"])).resolve()
            if not delta_src.is_file() or delta_src.suffix.casefold() != ".mpdelta":
                raise ValueError(f"Không tìm thấy gói .mpdelta hợp lệ để phát hành: {delta_src}")
            delta_dst = target_dir / delta_src.name
            delta_sha, delta_size = _copy_artifact_checked(delta_src, delta_dst)
            entry: dict[str, object] = {
                "package": delta_dst.name,
                "sha256": delta_sha,
                "size": delta_size,
            }
            if "changed_files" in item:
                entry["changed_files"] = int(item["changed_files"])
            if "unchanged_files" in item:
                entry["unchanged_files"] = int(item["unchanged_files"])
            published_deltas[base_version] = entry

        full_sha, full_size = _copy_artifact_checked(package, published_package)
        if published_deltas:
            deltas_payload = {
                "schema": 1,
                "version": str(version),
                "full_package": published_package.name,
                "full_sha256": full_sha,
                "deltas": dict(sorted(published_deltas.items(), key=lambda pair: _version_tuple(pair[0]))),
            }
            deltas_catalog_part.write_text(
                json.dumps(deltas_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(deltas_catalog_part, deltas_catalog)

        # Keep latest.json strictly on the 7 legacy keys so existing <=0.1.10 clients stay compatible.
        payload = {
            "schema": 1,
            "channel": channel.strip(),
            "version": str(version),
            "package": published_package.name,
            "sha256": full_sha,
            "size": full_size,
            "notes": notes,
        }
        catalog_part.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(catalog_part, catalog)
    except Exception:
        catalog_part.unlink(missing_ok=True)
        deltas_catalog_part.unlink(missing_ok=True)
        raise
    return published_package, catalog


def assemble_install_bundle(
    app_dist: Path = DIST_ROOT,
    launcher_dist: Path = LAUNCHER_DIST_ROOT,
    bundle_root: Path = INSTALL_BUNDLE_ROOT,
) -> Path:
    release = json.loads((PROJECT_ROOT / "release.json").read_text(encoding="utf-8-sig"))
    version = str(release["version"])
    if bundle_root.exists():
        shutil.rmtree(bundle_root)
    version_dir = bundle_root / "apps" / version
    shutil.copytree(app_dist, version_dir)
    for item in launcher_dist.iterdir():
        destination = bundle_root / item.name
        if item.is_dir():
            shutil.copytree(item, destination)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
    manifest = {
        "schema": 1,
        "kind": "initial-install",
        "version": version,
        "entrypoint": "MP2027_Portable.exe",
        "release_channel": release["channel"],
    }
    manifest_path = version_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    current = {
        "schema": 1,
        "version": version,
        "entrypoint": manifest["entrypoint"],
        "manifest_sha256": _sha256(manifest_path),
    }
    (bundle_root / "current.json").write_text(
        json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    return bundle_root


def _build(spec_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", str(spec_path)],
        check=True,
        cwd=str(PROJECT_ROOT),
    )


def package() -> None:
    print("Bắt đầu đóng gói MP2027 Manager dạng thư mục...")
    for spec_path in (APP_SPEC_PATH, LAUNCHER_SPEC_PATH):
        if not spec_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy spec chuẩn: {spec_path}")
    try:
        _build(APP_SPEC_PATH)
        _validate_dist(DIST_ROOT)
        smoke_packaged_health(DIST_ROOT)
        _build(LAUNCHER_SPEC_PATH)
        bundle = assemble_install_bundle()
        smoke_launcher_health(bundle)
        print("\nTHÀNH CÔNG! Đã đóng gói app, launcher và kiểm tra sức khỏe xuyên suốt.")
        print(f"Bộ cài nguồn nằm tại: {bundle}")
        print("Dữ liệu người dùng sẽ được giữ ngoài Program Files trong LocalAppData.")
    except subprocess.CalledProcessError as exc:
        print(f"\nLỗi khi đóng gói: {exc}")
        raise SystemExit(1) from exc


def _parse_args(argv=None):
    parser = VietnameseArgumentParser(description="Đóng gói MP2027 Manager hoặc tạo bản cập nhật kiểm tra hash.")
    parser.add_argument("--build-update", action="store_true", help="Tạo .mpupdate từ dist onedir hiện có.")
    parser.add_argument("--min-app-version", help="Phiên bản cũ nhất được phép cập nhật.")
    parser.add_argument("--update-output", help="Đường dẫn .mpupdate đầu ra.")
    parser.add_argument(
        "--delta-from",
        action="append",
        default=[],
        help="Đường dẫn gói .mpupdate hoặc thư mục apps/<ver> nền để tạo .mpdelta (lặp lại được).",
    )
    parser.add_argument(
        "--delta-history-dir",
        action="append",
        default=[],
        help="Thư mục chứa các gói .mpupdate cũ để tự động tạo .mpdelta.",
    )
    parser.add_argument(
        "--delta-max-bases",
        type=int,
        default=3,
        help="Số phiên bản nền gần nhất khi dùng --delta-history-dir (mặc định: 3).",
    )
    parser.add_argument("--publish-dir", help="Thư mục LAN/web-root nhận package và latest.json.")
    parser.add_argument("--release-notes", default="", help="Ghi chú ngắn đưa vào latest.json.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    if not args.build_update:
        package()
        return 0
    if not args.min_app_version:
        raise SystemExit("Thiếu tham số tạo update: --min-app-version")
    release = json.loads((PROJECT_ROOT / "release.json").read_text(encoding="utf-8-sig"))
    version = str(release["version"])
    output = Path(args.update_output) if args.update_output else (
        PROJECT_ROOT / "release_artifacts" / f"MP2027_Manager-{version}.mpupdate"
    )
    artifact = build_hash_checked_update(
        DIST_ROOT,
        output,
        min_app_version=args.min_app_version,
    )
    print(f"Đã tạo bản cập nhật đầy đủ kiểm tra hash: {artifact}")

    base_sources: list[Path] = [Path(item).expanduser().resolve() for item in args.delta_from]
    if args.delta_history_dir:
        discovered = discover_prior_update_packages(
            args.delta_history_dir,
            target_version=version,
            max_bases=args.delta_max_bases,
        )
        seen_paths = {os.path.normcase(str(path)) for path in base_sources}
        for path in discovered:
            norm = os.path.normcase(str(path))
            if norm not in seen_paths:
                seen_paths.add(norm)
                base_sources.append(path)

    delta_packages: list[dict[str, object]] = []
    seen_base_versions: set[str] = set()
    for base_source in base_sources:
        base_version, _ = _base_inventory_from_source(base_source)
        if base_version in seen_base_versions:
            continue
        seen_base_versions.add(base_version)
        delta_output = output.parent / f"MP2027_Manager-{base_version}_to_{version}.mpdelta"
        delta_info = build_delta_update(
            DIST_ROOT,
            base_source,
            delta_output,
            min_app_version=args.min_app_version,
        )
        delta_packages.append(delta_info)
        print(
            f"Đã tạo gói delta: {delta_info['path']} "
            f"({int(delta_info['size']) / (1024 * 1024):.2f} MB, "
            f"đổi/mới={delta_info['changed_files']}, giữ nguyên={delta_info['unchanged_files']})"
        )

    if args.publish_dir:
        published, catalog = publish_update(
            artifact,
            args.publish_dir,
            channel=str(release["channel"]),
            version=version,
            notes=args.release_notes,
            delta_packages=delta_packages or None,
        )
        print(f"Đã phát hành gói nguyên tử: {published}")
        if delta_packages:
            print(f"Đã phát hành {len(delta_packages)} gói .mpdelta và deltas.json.")
        print(f"Đã cập nhật catalog sau cùng: {catalog}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
