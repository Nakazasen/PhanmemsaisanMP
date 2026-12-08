"""Unit and integration tests for LAN delta auto-update (.mpdelta + deltas.json)."""

from __future__ import annotations

import json
import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.universal_app as universal_app
from scripts import package_app
from src.services import app_updates, update_delivery
from src.services.app_updates import (
    ApplicationUpdateError,
    _acquire_install_root_mutex,
    inspect_update_package,
    install_runtime_application_update,
    resolve_current_entrypoint,
    rollback_activation,
    stage_application_update,
)
from src.services.update_security import (
    ArtifactVerificationError,
    canonical_json_bytes,
    safe_extract_zip,
    sha256_bytes,
    sha256_file,
)


def _write_app_tree(root: Path, files: dict[str, bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def _write_release_json(path: Path, version: str, channel: str = "pilot") -> Path:
    path.write_text(json.dumps({"version": version, "channel": channel}), encoding="utf-8")
    return path


def _setup_installed_base(
    install_root: Path,
    version: str,
    files: dict[str, bytes],
    *,
    initial_install_manifest: bool = False,
) -> Path:
    version_dir = _write_app_tree(install_root / "apps" / version, files)
    if initial_install_manifest:
        manifest = {
            "schema": 1,
            "kind": "initial-install",
            "version": version,
            "entrypoint": "MP2027_Portable.exe",
            "release_channel": "pilot",
        }
    else:
        manifest = {
            "schema": 1,
            "kind": "application",
            "id": "MP2027_Manager",
            "version": version,
            "min_app_version": "0.1.0",
            "database_schema": 1,
            "health_check": "--health-check",
            "entrypoint": "MP2027_Portable.exe",
            "files": [
                {"path": rel, "sha256": sha256_bytes(data), "size": len(data)}
                for rel, data in sorted(files.items())
            ],
        }
    manifest_path = version_dir / "manifest.json"
    manifest_path.write_bytes(canonical_json_bytes(manifest))
    (install_root / "current.json").write_bytes(
        canonical_json_bytes(
            {
                "schema": 1,
                "version": version,
                "entrypoint": "MP2027_Portable.exe",
                "manifest_sha256": sha256_file(manifest_path),
            }
        )
    )
    return version_dir


def test_build_delta_update_is_deterministic_and_supports_mpupdate_and_initial_dir(tmp_path):
    v1_files = {
        "MP2027_Portable.exe": b"exe-v1",
        "_internal/unchanged.dll": b"heavy-binary-unchanged" * 200,
        "_internal/mod_a.pyc": b"pyc-v1",
        "_internal/removed.pyc": b"obsolete",
    }
    v2_files = {
        "MP2027_Portable.exe": b"exe-v1",
        "_internal/unchanged.dll": b"heavy-binary-unchanged" * 200,
        "_internal/mod_a.pyc": b"pyc-v2-fixed",
        "_internal/mod_b.pyc": b"pyc-new",
    }
    dist_v1 = _write_app_tree(tmp_path / "dist_v1", v1_files)
    dist_v2 = _write_app_tree(tmp_path / "dist_v2", v2_files)
    rel_v1 = _write_release_json(tmp_path / "rel_v1.json", "0.1.10")
    rel_v2 = _write_release_json(tmp_path / "rel_v2.json", "0.1.11")

    full_v1 = package_app.build_hash_checked_update(
        dist_v1, tmp_path / "MP2027_Manager-0.1.10.mpupdate", min_app_version="0.1.1", release_path=rel_v1
    )
    full_v2 = package_app.build_hash_checked_update(
        dist_v2, tmp_path / "MP2027_Manager-0.1.11.mpupdate", min_app_version="0.1.1", release_path=rel_v2
    )
    delta_a = tmp_path / "a.mpdelta"
    delta_b = tmp_path / "b.mpdelta"
    info_a = package_app.build_delta_update(
        dist_v2, full_v1, delta_a, min_app_version="0.1.1", release_path=rel_v2
    )
    info_b = package_app.build_delta_update(
        dist_v2, full_v1, delta_b, min_app_version="0.1.1", release_path=rel_v2
    )

    assert delta_a.read_bytes() == delta_b.read_bytes()
    assert info_a["base_version"] == "0.1.10"
    assert info_a["changed_files"] == 2
    assert info_a["unchanged_files"] == 2
    assert info_a["sha256"] == info_b["sha256"]

    with zipfile.ZipFile(delta_a) as zf, zipfile.ZipFile(full_v2) as zf_full:
        assert set(zf.namelist()) == {
            "manifest.json",
            "delta_meta.json",
            "_internal/mod_a.pyc",
            "_internal/mod_b.pyc",
        }
        assert zf.read("manifest.json") == zf_full.read("manifest.json")

    initial_dir = _setup_installed_base(
        tmp_path / "install", "0.1.10", v1_files, initial_install_manifest=True
    )
    delta_from_dir = tmp_path / "from_dir.mpdelta"
    package_app.build_delta_update(
        dist_v2, initial_dir, delta_from_dir, min_app_version="0.1.1", release_path=rel_v2
    )
    assert delta_from_dir.read_bytes() == delta_a.read_bytes()


def test_delta_stage_hardlinks_unchanged_unlinks_changed_verifies_once_and_rolls_back(tmp_path, monkeypatch):
    v1_files = {
        "MP2027_Portable.exe": b"exe-v1",
        "_internal/unchanged.dll": b"stable-dll-bytes",
        "_internal/mod_a.pyc": b"old-pyc",
        "_internal/removed.pyc": b"remove-me",
    }
    v2_files = {
        "MP2027_Portable.exe": b"exe-v2",
        "_internal/unchanged.dll": b"stable-dll-bytes",
        "_internal/mod_a.pyc": b"new-pyc",
    }
    install_root = tmp_path / "install"
    base_dir = _setup_installed_base(install_root, "0.1.10", v1_files, initial_install_manifest=True)
    dist_v2 = _write_app_tree(tmp_path / "dist_v2", v2_files)
    rel_v1 = _write_release_json(tmp_path / "rel_v1.json", "0.1.10")
    rel_v2 = _write_release_json(tmp_path / "rel_v2.json", "0.1.11")
    delta_path = tmp_path / "MP2027_Manager-0.1.10_to_0.1.11.mpdelta"
    package_app.build_delta_update(
        dist_v2, base_dir, delta_path, min_app_version="0.1.1", release_path=rel_v2
    )

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    (runtime_root / "mp2027.db").write_bytes(b"sqlite-bytes")

    verify_calls = 0
    real_verify = app_updates.verify_manifest_files

    def counting_verify(*args, **kwargs):
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(app_updates, "verify_manifest_files", counting_verify)

    state = install_runtime_application_update(
        delta_path,
        install_root,
        runtime_root,
        current_database_schema=1,
        release_metadata_path_override=rel_v1,
        health_runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0),
    )

    new_dir = install_root / "apps" / "0.1.11"
    assert state["version"] == "0.1.11"
    assert verify_calls == 1
    assert not (new_dir / "delta_meta.json").exists()
    assert not (new_dir / "_internal" / "removed.pyc").exists()
    assert (new_dir / "MP2027_Portable.exe").read_bytes() == b"exe-v2"
    assert (base_dir / "MP2027_Portable.exe").read_bytes() == b"exe-v1"
    assert (new_dir / "_internal" / "mod_a.pyc").read_bytes() == b"new-pyc"
    assert (base_dir / "_internal" / "mod_a.pyc").read_bytes() == b"old-pyc"
    # Same-volume NTFS hardlink shares inode for unchanged immutable binary.
    assert os.stat(base_dir / "_internal" / "unchanged.dll").st_ino == os.stat(
        new_dir / "_internal" / "unchanged.dll"
    ).st_ino
    assert os.stat(base_dir / "_internal" / "mod_a.pyc").st_ino != os.stat(
        new_dir / "_internal" / "mod_a.pyc"
    ).st_ino
    assert (install_root / "backups" / "before-0.1.11" / "mp2027.db").read_bytes() == b"sqlite-bytes"
    assert resolve_current_entrypoint(install_root) == new_dir / "MP2027_Portable.exe"
    assert rollback_activation(install_root)["version"] == "0.1.10"
    assert resolve_current_entrypoint(install_root) == base_dir / "MP2027_Portable.exe"


def test_delta_fails_closed_on_tampered_base_missing_base_and_bad_archive(tmp_path):
    v1_files = {"MP2027_Portable.exe": b"exe-v1", "_internal/shared.dll": b"good"}
    v2_files = {"MP2027_Portable.exe": b"exe-v2", "_internal/shared.dll": b"good"}
    install_root = tmp_path / "install"
    base_dir = _setup_installed_base(install_root, "0.1.10", v1_files)
    dist_v2 = _write_app_tree(tmp_path / "dist_v2", v2_files)
    rel_v2 = _write_release_json(tmp_path / "rel_v2.json", "0.1.11")
    delta_path = tmp_path / "MP2027_Manager-0.1.10_to_0.1.11.mpdelta"
    package_app.build_delta_update(
        dist_v2, base_dir, delta_path, min_app_version="0.1.1", release_path=rel_v2
    )

    # Tampered unchanged file in base version must abort staging and clean .staging.
    (base_dir / "_internal" / "shared.dll").write_bytes(b"corrupted")
    with pytest.raises(ArtifactVerificationError, match="không khớp"):
        stage_application_update(
            delta_path, install_root, current_app_version="0.1.10", current_database_schema=1
        )
    assert not (install_root / "apps" / "0.1.11").exists()
    assert not list((install_root / ".staging").iterdir())

    # Extra undeclared file inside delta zip must be rejected.
    bad_extra = tmp_path / "extra.mpdelta"
    bad_extra.write_bytes(delta_path.read_bytes())
    with zipfile.ZipFile(bad_extra, "a") as zf:
        zf.writestr("sneaky.txt", "nope")
    with pytest.raises(ApplicationUpdateError, match="không có trong kê khai"):
        inspect_update_package(
            bad_extra, current_app_version="0.1.10", current_database_schema=1, app_root=install_root
        )

    # Missing base version directory must be rejected.
    with pytest.raises(ApplicationUpdateError, match="phiên bản nền"):
        inspect_update_package(
            delta_path, current_app_version="0.1.10", current_database_schema=1, app_root=tmp_path / "empty"
        )

    # Symlink attribute inside zip archive must be rejected.
    sym_zip = tmp_path / "symlink.zip"
    info = zipfile.ZipInfo("link.txt")
    info.external_attr = (0o120777 << 16)
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zf.writestr(info, "target")
    with pytest.raises(ArtifactVerificationError, match="symbolic link"):
        safe_extract_zip(sym_zip, tmp_path / "out", artifact_kind="application")


def test_install_root_mutex_blocks_reentrant_same_root_and_releases(tmp_path):
    root = tmp_path / "install"
    with _acquire_install_root_mutex(root, timeout_ms=500):
        with pytest.raises(ApplicationUpdateError, match="đang chạy"):
            with _acquire_install_root_mutex(root, timeout_ms=500):
                pass
    # Released cleanly after exit.
    with _acquire_install_root_mutex(root, timeout_ms=500):
        pass


def test_publish_and_discovery_keep_strict_7_key_latest_json_and_prefer_delta(tmp_path, monkeypatch):
    v1_files = {"MP2027_Portable.exe": b"exe-v1", "_internal/big.dll": b"B" * 4096}
    v2_files = {"MP2027_Portable.exe": b"exe-v2", "_internal/big.dll": b"B" * 4096}
    install_root = tmp_path / "install"
    _setup_installed_base(install_root, "0.1.10", v1_files)
    dist_v1 = _write_app_tree(tmp_path / "dist_v1", v1_files)
    dist_v2 = _write_app_tree(tmp_path / "dist_v2", v2_files)
    rel_v1 = _write_release_json(tmp_path / "rel_v1.json", "0.1.10")
    rel_v2 = _write_release_json(tmp_path / "rel_v2.json", "0.1.11")

    full_v1 = package_app.build_hash_checked_update(
        dist_v1, tmp_path / "MP2027_Manager-0.1.10.mpupdate", min_app_version="0.1.1", release_path=rel_v1
    )
    full_v2 = package_app.build_hash_checked_update(
        dist_v2, tmp_path / "MP2027_Manager-0.1.11.mpupdate", min_app_version="0.1.1", release_path=rel_v2
    )
    delta_info = package_app.build_delta_update(
        dist_v2,
        full_v1,
        tmp_path / "MP2027_Manager-0.1.10_to_0.1.11.mpdelta",
        min_app_version="0.1.1",
        release_path=rel_v2,
    )
    share = tmp_path / "share"
    package_app.publish_update(
        full_v2,
        share,
        channel="pilot",
        version="0.1.11",
        notes="- Fix FY2028 preflight",
        delta_packages=[delta_info],
    )

    # Idempotent re-publish succeeds; conflicting hash fails closed.
    package_app.publish_update(
        full_v2,
        share,
        channel="pilot",
        version="0.1.11",
        notes="- Fix FY2028 preflight",
        delta_packages=[delta_info],
    )
    tampered_v2 = tmp_path / "conflict" / full_v2.name
    tampered_v2.parent.mkdir()
    tampered_v2.write_bytes(b"different-bytes")
    with pytest.raises(RuntimeError, match="Từ chối ghi đè"):
        package_app.publish_update(tampered_v2, share, channel="pilot", version="0.1.11")

    latest = json.loads((share / "latest.json").read_text(encoding="utf-8"))
    assert set(latest) == {"schema", "channel", "version", "package", "sha256", "size", "notes"}
    deltas = json.loads((share / "deltas.json").read_text(encoding="utf-8"))
    assert deltas["full_sha256"] == latest["sha256"]
    assert not list(share.glob("*.part"))

    # Discovery with app_root picks .mpdelta without hashing the full .mpupdate.
    hashed_names: list[str] = []
    real_sha = update_delivery.sha256_file

    def track_sha(path):
        hashed_names.append(Path(path).name)
        return real_sha(path)

    monkeypatch.setattr(update_delivery, "sha256_file", track_sha)
    candidate = update_delivery.discover_available_update(
        [{"type": "folder", "location": str(share), "enabled": True}],
        current_version="0.1.10",
        current_database_schema=1,
        release_metadata_path_override=rel_v1,
        app_root=install_root,
    )
    assert candidate is not None
    assert candidate.is_delta is True
    assert candidate.base_version == "0.1.10"
    assert candidate.package_name == "MP2027_Manager-0.1.10_to_0.1.11.mpdelta"
    assert full_v2.name not in hashed_names
    fb = candidate.fallback_candidate()
    assert fb is not None and fb.is_delta is False and fb.package_name == full_v2.name

    # Fetch caches .mpdelta and reuses cache on second call.
    runtime = tmp_path / "runtime"
    cached_1 = update_delivery.fetch_update_candidate(candidate, runtime)
    assert cached_1.name == candidate.package_name
    (share / candidate.package_name).unlink()
    cached_2 = update_delivery.fetch_update_candidate(candidate, runtime)
    assert cached_2 == cached_1

    # Missing .mpdelta on share falls back seamlessly to full .mpupdate during discovery.
    full_candidate = update_delivery.discover_available_update(
        [{"type": "folder", "location": str(share), "enabled": True}],
        current_version="0.1.10",
        current_database_schema=1,
        release_metadata_path_override=rel_v1,
        app_root=install_root,
    )
    assert full_candidate is not None
    assert full_candidate.is_delta is False
    assert full_candidate.package_name == full_v2.name

    # Legacy caller (no app_root) receives full .mpupdate.
    assert update_delivery.discover_folder_updates(
        share, current_database_schema=1, release_metadata_path_override=rel_v2, app_root=install_root
    ) == []


def test_gui_delta_install_falls_back_to_full_package_on_delta_error(monkeypatch, tmp_path):
    logs: list[str] = []
    finished: list[tuple[object, object]] = []
    fetched: list[str] = []

    class ImmediateThread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    delta_cand = update_delivery.UpdateCandidate(
        version="0.1.11",
        source_type="folder",
        location=str(tmp_path / "a.mpdelta"),
        package_name="MP2027_Manager-0.1.10_to_0.1.11.mpdelta",
        size=1024,
        sha256="a" * 64,
        is_delta=True,
        base_version="0.1.10",
        fallback_package_name="MP2027_Manager-0.1.11.mpupdate",
        fallback_location=str(tmp_path / "full.mpupdate"),
        fallback_size=8192,
        fallback_sha256="b" * 64,
    )

    def fake_fetch(cand, _runtime):
        fetched.append(cand.package_name)
        return Path(cand.location)

    def fake_install(pkg_path, _app_root, _runtime, *, current_database_schema):
        if Path(pkg_path).suffix == ".mpdelta":
            raise ApplicationUpdateError("base file corrupted")
        return {"version": "0.1.11"}

    monkeypatch.setattr(universal_app.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(universal_app, "fetch_update_candidate", fake_fetch)
    monkeypatch.setattr(universal_app, "install_runtime_application_update", fake_install)

    app = SimpleNamespace(
        _application_update_running=False,
        log=logs.append,
        _run_on_ui_thread=lambda cb, *args: cb(*args),
        _finish_application_update=lambda state, err: finished.append((state, err)),
    )
    universal_app.MPManagerApp._install_discovered_update(app, delta_cand, tmp_path / "install")

    assert fetched == [
        "MP2027_Manager-0.1.10_to_0.1.11.mpdelta",
        "MP2027_Manager-0.1.11.mpupdate",
    ]
    assert finished == [({"version": "0.1.11"}, None)]
    assert any("chuyển sang gói đầy đủ" in msg for msg in logs)


def test_discover_prior_update_packages_picks_newest_older_versions(tmp_path):
    for ver in ("0.1.7", "0.1.8", "0.1.9", "0.1.10", "0.1.11", "0.1.12"):
        (tmp_path / f"MP2027_Manager-{ver}.mpupdate").write_bytes(b"pkg")
    selected = package_app.discover_prior_update_packages(
        [tmp_path], target_version="0.1.11", max_bases=2
    )
    assert [path.name for path in selected] == [
        "MP2027_Manager-0.1.10.mpupdate",
        "MP2027_Manager-0.1.9.mpupdate",
    ]
