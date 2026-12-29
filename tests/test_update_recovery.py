"""Một lần cập nhật bị ngắt không được chặn vĩnh viễn các lần cập nhật sau.

Sự cố 2026-12-29: hộp lỗi "Tệp cập nhật không hợp lệ..." hiện khi lên 0.1.18 dù
gói trên LAN hoàn toàn đúng, vì ``apps/<phiên bản mới>`` còn sót từ lần trước.
"""

from __future__ import annotations

import json
import os
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

import src.universal_app as universal_app
from src.services import app_updates
from src.services.app_updates import ApplicationUpdateError, install_runtime_application_update
from src.services.i18n import get_current_language, set_current_language
from src.services.update_security import canonical_json_bytes, sha256_bytes

NEW = "0.2.0"


@pytest.fixture
def site(tmp_path):
    files = {"MP2027_Portable.exe": b"new-exe", "_internal/lib.pyc": b"new-lib"}
    manifest = {
        "schema": 1, "kind": "application", "id": "mp2027-manager", "version": NEW,
        "min_app_version": "0.1.0", "database_schema": 1, "health_check": "--health-check",
        "entrypoint": "MP2027_Portable.exe",
        "files": [{"path": k, "sha256": sha256_bytes(v), "size": len(v)} for k, v in files.items()],
    }
    package = tmp_path / "new.mpupdate"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("manifest.json", canonical_json_bytes(manifest))
        for name, data in files.items():
            archive.writestr(name, data)
    release = tmp_path / "release.json"
    release.write_text(json.dumps({"version": "0.1.0"}), encoding="utf-8")
    root, runtime = tmp_path / "install", tmp_path / "runtime"
    old = root / "apps" / "0.1.0"
    old.mkdir(parents=True)
    (old / "MP2027_Portable.exe").write_bytes(b"old-exe")
    runtime.mkdir()
    (runtime / "mp2027.db").write_bytes(b"user-data")

    def install(health=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0)):
        return install_runtime_application_update(
            package, root, runtime, current_database_schema=1,
            release_metadata_path_override=release, health_runner=health,
        )

    return root, install


def _assert_installed(root, state):
    assert state["version"] == NEW
    assert (root / "apps" / NEW / "MP2027_Portable.exe").read_bytes() == b"new-exe"
    assert app_updates.resolve_current_entrypoint(root).is_file()
    assert not list((root / ".staging").iterdir())


def test_folder_left_by_an_interrupted_update_is_replaced(site):
    root, install = site
    leftover = root / "apps" / NEW
    leftover.mkdir()
    (leftover / "half-copied.pyc").write_bytes(b"partial")
    (root / ".staging" / "app-crashed").mkdir(parents=True)

    _assert_installed(root, install())
    assert not (leftover / "half-copied.pyc").exists()


def test_existing_backup_is_kept_and_does_not_block_the_update(site):
    root, install = site
    earlier = root / "backups" / f"before-{NEW}"
    earlier.mkdir(parents=True)
    (earlier / "mp2027.db").write_bytes(b"earlier-backup")

    _assert_installed(root, install())
    assert (earlier / "mp2027.db").read_bytes() == b"earlier-backup"
    others = [p for p in (root / "backups").iterdir() if p != earlier]
    assert len(others) == 1 and (others[0] / "mp2027.db").read_bytes() == b"user-data"


def test_second_window_reuses_the_version_already_activated(site):
    root, install = site
    first = install()

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("already installed")

    assert install(must_not_run) == first
    assert len(list((root / "backups").iterdir())) == 1


def test_failed_health_check_leaves_nothing_behind_and_retry_succeeds(site, monkeypatch):
    root, install = site
    # Antivirus or a dying child process can keep files open during cleanup.
    monkeypatch.setattr(app_updates.shutil, "rmtree", lambda *_a, **_k: None)

    def too_slow(cmd, **_kw):
        raise subprocess.TimeoutExpired(cmd, 60)

    with pytest.raises(ApplicationUpdateError, match="quá .* giây"):
        install(too_slow)
    assert not (root / "apps" / NEW).exists()
    monkeypatch.undo()
    _assert_installed(root, install())


def test_a_briefly_locked_folder_is_retried(site, monkeypatch):
    root, install = site
    real, failures = os.replace, [PermissionError(13, "locked"), PermissionError(13, "locked")]

    def flaky(src, dst):
        if failures and os.path.basename(str(dst)) == NEW:
            raise failures.pop()
        return real(src, dst)

    monkeypatch.setattr(app_updates.os, "replace", flaky)
    monkeypatch.setattr(app_updates.time, "sleep", lambda _s: None, raising=False)
    _assert_installed(root, install())
    assert not failures


def test_unexpected_failure_reports_the_real_reason(site, monkeypatch):
    _root, install = site

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(app_updates, "safe_extract_zip", disk_full)
    with pytest.raises(ApplicationUpdateError, match="No space left"):
        install()


@pytest.mark.parametrize("language", ["vi", "ja", "en"])
def test_error_dialog_and_log_file_show_the_real_reason(monkeypatch, caplog, language):
    shown = []
    monkeypatch.setattr(universal_app.messagebox, "showerror", lambda _title, message: shown.append(message))
    app = SimpleNamespace(_application_update_running=True, log=lambda _message: None)
    previous = get_current_language()
    set_current_language(language)
    try:
        universal_app.MPManagerApp._finish_application_update(app, None, ApplicationUpdateError("ổ đĩa đầy"))
    finally:
        set_current_language(previous)
    assert "ổ đĩa đầy" in shown[0]
    assert "Application update failed" in caplog.text


@pytest.mark.parametrize(("running", "answer", "closed"), [(True, False, False), (True, True, True), (False, False, True)])
def test_closing_the_window_during_an_update_needs_confirmation(monkeypatch, running, answer, closed):
    calls = []
    monkeypatch.setattr(universal_app.messagebox, "askyesno", lambda *_a, **_k: answer)
    app = SimpleNamespace(
        _application_update_running=running, root=SimpleNamespace(destroy=lambda: calls.append("destroy"))
    )
    universal_app.MPManagerApp._on_main_window_close(app)
    assert bool(calls) is closed
