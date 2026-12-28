"""Tests for packaged-runtime raw/headcount_manual.csv resolution parity.

Gate 2C guard: verify that resolve_manual_headcount_source_dir correctly
finds raw/ both in IDE (project root) and packaged (_MEIPASS) layouts.
"""
import ast
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

from src.parsers.manual_headcount import (
    TEMPLATE_FILENAME,
    BUS_DRIVER_FILENAME,
    resolve_manual_headcount_source_dir,
)


class TestIDERawResolution:
    """IDE mode: base_dir is the repo root with raw/ as a sibling."""

    def test_docs_mp2027_is_active_source_folder(self, tmp_path):
        base = tmp_path / "project"
        raw = base / "raw"
        raw.mkdir(parents=True)
        docs = base / "docs" / "MP2027"
        docs.mkdir(parents=True)

        result = resolve_manual_headcount_source_dir(
            source_dir=str(docs), base_dir=str(base)
        )
        assert Path(result) == docs

    def test_project_root_returns_raw(self, tmp_path):
        base = tmp_path / "project"
        raw = base / "raw"
        raw.mkdir(parents=True)

        result = resolve_manual_headcount_source_dir(
            source_dir=str(base), base_dir=str(base)
        )
        assert Path(result) == raw


class TestPackagedRawResolution:
    """Packaged mode: base_dir (exe dir) does NOT have raw/, but _MEIPASS does."""

    def test_meipass_raw_fallback_when_exe_dir_has_no_raw(self, tmp_path):
        exe_dir = tmp_path / "dist" / "MyApp"
        exe_dir.mkdir(parents=True)
        meipass = tmp_path / "dist" / "MyApp" / "_internal"
        meipass_raw = meipass / "raw"
        meipass_raw.mkdir(parents=True)
        (meipass_raw / TEMPLATE_FILENAME).write_text("cc_code,period,headcount_staff,headcount_worker\n")
        meipass_docs = meipass / "docs" / "MP2027"
        meipass_docs.mkdir(parents=True)

        with mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
            result = resolve_manual_headcount_source_dir(
                source_dir=str(meipass_docs), base_dir=str(exe_dir)
            )

        assert Path(result) == meipass_raw

    def test_external_raw_next_to_exe_takes_priority_over_bundled(self, tmp_path):
        exe_dir = tmp_path / "dist" / "MyApp"
        external_raw = exe_dir / "raw"
        external_raw.mkdir(parents=True)
        (external_raw / TEMPLATE_FILENAME).write_text("cc_code,period,headcount_staff,headcount_worker\n")

        meipass = tmp_path / "dist" / "MyApp" / "_internal"
        meipass_raw = meipass / "raw"
        meipass_raw.mkdir(parents=True)
        (meipass_raw / TEMPLATE_FILENAME).write_text("cc_code,period,headcount_staff,headcount_worker\n")

        with mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
            result = resolve_manual_headcount_source_dir(
                source_dir=str(exe_dir), base_dir=str(exe_dir)
            )

        # External raw/ next to exe must win over bundled raw/.
        assert Path(result) == external_raw

    def test_no_meipass_no_raw_still_returns_raw_path(self, tmp_path):
        base = tmp_path / "project"
        base.mkdir()

        result = resolve_manual_headcount_source_dir(
            source_dir=str(base), base_dir=str(base)
        )
        # Should return raw/ path even if directory doesn't exist yet
        # (parse_manual_headcount will mkdir it)
        assert result.endswith("raw")


class TestSpecBundlesRawCSVs:
    """Guard: MP2027_Portable.spec must include raw CSV input files."""

    def test_spec_includes_raw_headcount_manual(self):
        spec_path = Path("MP2027_Portable.spec")
        if not spec_path.exists():
            pytest.skip("MP2027_Portable.spec not found (not at project root)")
        content = spec_path.read_text(encoding="utf-8")
        assert "headcount_manual.csv" in content, (
            "MP2027_Portable.spec must bundle raw/headcount_manual.csv"
        )

    def test_spec_includes_raw_bus_headcount(self):
        spec_path = Path("MP2027_Portable.spec")
        if not spec_path.exists():
            pytest.skip("MP2027_Portable.spec not found (not at project root)")
        content = spec_path.read_text(encoding="utf-8")
        assert "bus_headcount_manual.csv" in content, (
            "MP2027_Portable.spec must bundle raw/bus_headcount_manual.csv"
        )

    def test_portable_spec_filters_runtime_databases(self):
        spec = Path("MP2027_Portable.spec").read_text(encoding="utf-8")
        assert "'.db'" in spec
        assert "data_tree_without_runtime_state('raw', 'raw')" in spec

    def test_portable_spec_does_not_exclude_what_it_requires(self):
        """An excluded library silently broke the variance chart and report in the exe."""
        tree = ast.parse(Path("MP2027_Portable.spec").read_text(encoding="utf-8"))
        options = {
            keyword.arg: ast.literal_eval(keyword.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Analysis"
            for keyword in node.keywords
            if keyword.arg in ("hiddenimports", "excludes")
        }
        assert "matplotlib.backends.backend_tkagg" in options["hiddenimports"]
        assert not {name.split(".")[0] for name in options["hiddenimports"]} & set(options["excludes"])


class TestPackagedRuntimeBootstrap:
    @staticmethod
    def _import_app():
        import importlib

        return importlib.import_module("src.universal_app")

    def test_bootstrap_uses_stable_local_app_data_without_overwriting_user_files(self, tmp_path, monkeypatch):
        app = self._import_app()
        exe_dir = tmp_path / "apps" / "1.0.0"
        bundle = exe_dir / "_internal"
        local_data = tmp_path / "local-app-data"
        stable_root = local_data / "MPManager" / "Projects" / "MP2027"
        (bundle / "docs" / "MP2027").mkdir(parents=True)
        (bundle / "raw").mkdir(parents=True)
        (bundle / "docs" / "MP2027" / "FORM.xlsx").write_text("bundled-form", encoding="utf-8")
        (bundle / "raw" / "headcount_manual.csv").write_text("bundled-csv", encoding="utf-8")
        (stable_root / "raw").mkdir(parents=True)
        user_csv = stable_root / "raw" / "headcount_manual.csv"
        user_csv.write_text("user-data", encoding="utf-8")

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
        monkeypatch.setattr(app, "APP_DIR", str(exe_dir))
        monkeypatch.setattr(app, "BASE_DIR", str(exe_dir))
        monkeypatch.delenv("MP_MANAGER_PORTABLE_MODE", raising=False)

        selected = app._ensure_external_runtime_data(local_app_data=str(local_data))

        assert Path(selected) == stable_root
        assert os.environ["MP_MANAGER_RUNTIME_ROOT"] == str(stable_root)
        assert (stable_root / "docs" / "MP2027" / "FORM.xlsx").read_text(encoding="utf-8") == "bundled-form"
        assert user_csv.read_text(encoding="utf-8") == "user-data"
        monkeypatch.delenv("MP_MANAGER_RUNTIME_ROOT", raising=False)

    def test_explicit_portable_mode_uses_executable_directory(self, tmp_path, monkeypatch):
        app = self._import_app()
        exe_dir = tmp_path / "usb" / "MP2027"
        exe_dir.mkdir(parents=True)
        monkeypatch.setenv("MP_MANAGER_PORTABLE_MODE", "1")

        selected = app._packaged_project_root(
            str(exe_dir),
            local_app_data=str(tmp_path / "local-app-data"),
        )

        assert Path(selected) == exe_dir

    def test_explicit_portable_mode_rejects_unwritable_executable_directory(self, tmp_path, monkeypatch):
        app = self._import_app()
        exe_dir = tmp_path / "read-only-app"
        monkeypatch.setenv("MP_MANAGER_PORTABLE_MODE", "true")
        monkeypatch.setattr(app, "_directory_is_writable", lambda _path: False)

        with pytest.raises(PermissionError, match="portable"):
            app._packaged_project_root(str(exe_dir))


class TestRunE2EPassesBaseDir:
    """Guard: run_e2e.py must pass base_dir to parse_manual_headcount."""

    def test_run_e2e_passes_base_dir(self):
        run_e2e_path = Path("scripts/run_e2e.py")
        if not run_e2e_path.exists():
            pytest.skip("scripts/run_e2e.py not found")
        content = run_e2e_path.read_text(encoding="utf-8")
        assert "base_dir=BASE_DIR" in content, (
            "run_e2e.py must pass base_dir=BASE_DIR to parse_manual_headcount "
            "so packaged mode resolves raw/ correctly"
        )


class TestHeadlessCLIEntry:
    """Gate 2D: universal_app.py must support headless export via CLI args."""

    def test_universal_app_has_cli_detection(self):
        app_path = Path("src/universal_app.py")
        if not app_path.exists():
            pytest.skip("src/universal_app.py not found")
        content = app_path.read_text(encoding="utf-8")
        assert "--target-cc" in content, (
            "universal_app.py must detect --target-cc for headless CLI export"
        )

    def test_universal_app_delegates_to_run_e2e(self):
        app_path = Path("src/universal_app.py")
        if not app_path.exists():
            pytest.skip("src/universal_app.py not found")
        content = app_path.read_text(encoding="utf-8")
        assert "run_e2e" in content, (
            "universal_app.py must delegate CLI export to run_e2e"
        )

    def test_no_args_preserves_gui(self):
        """Without CLI args, the GUI entry path must remain intact."""
        app_path = Path("src/universal_app.py")
        if not app_path.exists():
            pytest.skip("src/universal_app.py not found")
        content = app_path.read_text(encoding="utf-8")
        assert "tk.Tk()" in content, "GUI entry must remain when no CLI args"
        assert "mainloop()" in content, "mainloop must remain for GUI"


class TestRunE2EMEIPASSDefaults:
    """Gate 2D: run_e2e.py defaults must handle _MEIPASS for packaged mode."""

    def test_default_source_dir_has_meipass_fallback(self):
        run_e2e = Path("scripts/run_e2e.py")
        if not run_e2e.exists():
            pytest.skip("scripts/run_e2e.py not found")
        content = run_e2e.read_text(encoding="utf-8")
        assert "_MEIPASS" in content, (
            "run_e2e.py must check sys._MEIPASS for packaged mode defaults"
        )

    def test_default_template_path_has_meipass_fallback(self):
        run_e2e = Path("scripts/run_e2e.py")
        if not run_e2e.exists():
            pytest.skip("scripts/run_e2e.py not found")
        content = run_e2e.read_text(encoding="utf-8")
        # The _default_template_path function must have _MEIPASS fallback
        # so packaged exe can find FORM.xlsx in _internal/docs/MP2027/
        lines = content.split("\n")
        in_template_func = False
        has_meipass = False
        for line in lines:
            if "def _default_template_path" in line:
                in_template_func = True
            elif in_template_func and line.startswith("def "):
                break
            elif in_template_func and "_MEIPASS" in line:
                has_meipass = True
                break
        assert has_meipass, (
            "_default_template_path must have _MEIPASS fallback"
        )
