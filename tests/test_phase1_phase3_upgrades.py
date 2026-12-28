"""Targeted regression tests for uniform LAN reload, last FY persistence, auth chat UX, and main UI upgrades."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS
from src.services.fiscal_run import resolve_uniform_policy_path
from src.services.i18n import TRANSLATIONS, get_current_language, set_current_language, t
from src.services.operations_ai_provider import CagentGuidanceResult
from src.services.project_config import ProjectConfig, parse_fiscal_year
from src.services import uniform_policy_store as store
from src.ui.operations_assistant import OperationsBusinessChatDialog
from src.ui.uniform_policy_dialog import build_uniform_policy_editor
from src.universal_app import MPManagerApp, _preflight_approval_signature, _truncate_middle_path


def _make_root(*, mapped: bool = True) -> tk.Tk:
    """Create an isolated invisible Tk root destroyed cleanly per test without leaking module state."""
    root = tk.Tk()
    if mapped:
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        root.deiconify()
        root.update_idletasks()
    else:
        root.withdraw()
    return root


def _sample_table(cc_code: str = "1412000006", *, pants: bool = True, coat: bool = False) -> store.UniformPolicyTable:
    marks = {spec.key: False for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS}
    marks["pants"] = pants
    marks["coat"] = coat
    return store.UniformPolicyTable(
        rows=[store.UniformPolicyRow(cc_code=cc_code, name_jp="Test Dept", marks=marks)]
    )


def _find_by_text(widget: tk.Misc, text: str) -> tk.Widget | None:
    for child in widget.winfo_children():
        try:
            if str(child.cget("text")) == text:
                return child
        except tk.TclError:
            pass
        found = _find_by_text(child, text)
        if found is not None:
            return found
    return None


def _find_tree(widget: tk.Misc) -> ttk.Treeview:
    for child in widget.winfo_children():
        if isinstance(child, ttk.Treeview):
            return child
        try:
            return _find_tree(child)
        except StopIteration:
            continue
    raise StopIteration


def _wait_reload(root: tk.Tk, editor: tk.Toplevel, timeout: float = 5.0) -> None:
    thread = getattr(editor, "_reload_lan_thread", None)
    if thread is not None:
        thread.join(timeout=timeout)
    deadline = time.monotonic() + timeout
    btn = _find_by_text(editor, "Đang tải LAN...")
    while btn is not None and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
        btn = _find_by_text(editor, "Đang tải LAN...")
    root.update()


def test_fy2027_unpin_prefer_shared_prevents_repinning_even_when_frozen(tmp_path: Path, monkeypatch):
    project_root = tmp_path / "project"
    raw_dir = project_root / "raw"
    raw_dir.mkdir(parents=True)
    legacy = raw_dir / store.LEGACY_UNIFORM_POLICY_FILENAME
    store.save_uniform_policy_table(legacy, _sample_table(pants=False))

    bundled_root = tmp_path / "bundled"
    (bundled_root / "raw").mkdir(parents=True)
    store.save_uniform_policy_table(bundled_root / "raw" / store.LEGACY_UNIFORM_POLICY_FILENAME, _sample_table(pants=False))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled_root), raising=False)

    project = ProjectConfig.create_legacy_compatible(str(project_root), 2027)
    assert project.fiscal_paths(2027).uniform_policy_path == str(legacy.resolve())

    # Unpin to follow shared LAN policy.
    project.update_fiscal_paths(2027, uniform_policy_path="")
    project.save()

    reloaded = ProjectConfig.load(project.config_path)
    assert reloaded.data["config_version"] == 1
    assert reloaded.data["fiscal_years"]["2027"]["uniform_policy"] == ""
    assert reloaded.data["fiscal_years"]["2027"]["uniform_policy_prefer_shared"] is True
    assert reloaded.ensure_fiscal_year(2027) is False
    assert reloaded.fiscal_paths(2027).uniform_policy_path is None
    assert reloaded.configured_uniform_policy_path(2027) is None

    # Saving an explicit path resets the flag back to False.
    custom = project_root / "raw" / "FY2027" / "uniform_policy_FY2027.xlsx"
    store.save_uniform_policy_table(custom, _sample_table(pants=True))
    reloaded.update_fiscal_paths(2027, uniform_policy_path=str(custom))
    assert reloaded.data["fiscal_years"]["2027"]["uniform_policy_prefer_shared"] is False

    # Whitespace-only path resolves cleanly to empty and keeps prefer_shared=True (never stores CWD).
    reloaded.update_storage_paths(2027, uniform_policy_path="   ")
    assert reloaded.data["fiscal_years"]["2027"]["uniform_policy"] == ""
    assert reloaded.data["fiscal_years"]["2027"]["uniform_policy_prefer_shared"] is True


def test_last_fiscal_year_validation_and_valid_fiscal_years_filter(tmp_path: Path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.data["fiscal_years"]["202"] = {
        "manual_input_store": "raw/FY202/manual_inputs.db",
    }
    assert parse_fiscal_year("2028") == 2028
    assert parse_fiscal_year("202") is None
    assert parse_fiscal_year("1999") is None
    assert parse_fiscal_year("2101") is None
    assert parse_fiscal_year("\u00b2\u2070\u00b2\u2078") is None
    assert parse_fiscal_year("\u0662\u0660\u0662\u0668") is None
    assert parse_fiscal_year(True) is None

    assert project.set_last_fiscal_year("202") is False
    assert project.get_last_fiscal_year(default=2027) == 2027
    assert project.set_last_fiscal_year("2028") is True
    assert project.set_last_fiscal_year(2028) is False
    project.save()

    reloaded = ProjectConfig.load(project.config_path)
    assert reloaded.get_last_fiscal_year(default=2027) == 2028
    assert reloaded.valid_fiscal_years() == [2027]


def test_default_shared_policy_root_uses_runtime_root_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(store.SHARED_POLICY_ENV_VAR, raising=False)
    project_dir = tmp_path / "project"
    runtime_dir = tmp_path / "runtime"
    project_dir.mkdir()
    runtime_dir.mkdir()
    lan_updates = tmp_path / "nas" / "updates"
    cfg = {"schema": 1, "startup_check": True, "sources": [{"type": "folder", "location": str(lan_updates), "enabled": True}]}
    (runtime_dir / "update_sources.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("MP_MANAGER_RUNTIME_ROOT", str(runtime_dir))

    resolved = store.default_shared_policy_root(project_dir)
    assert resolved == str(lan_updates.parent / "shared_policy")

    # In frozen mode, exe_dir/update_sources.json takes precedence over exe_dir/_internal/update_sources.json.
    exe_dir = tmp_path / "dist_app"
    internal_dir = exe_dir / "_internal"
    internal_dir.mkdir(parents=True)
    exe_updates = tmp_path / "nas_exe" / "updates"
    internal_updates = tmp_path / "nas_internal" / "updates"
    (exe_dir / "update_sources.json").write_text(
        json.dumps({"schema": 1, "startup_check": True, "sources": [{"type": "folder", "location": str(exe_updates), "enabled": True}]}),
        encoding="utf-8",
    )
    (internal_dir / "update_sources.json").write_text(
        json.dumps({"schema": 1, "startup_check": True, "sources": [{"type": "folder", "location": str(internal_updates), "enabled": True}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "MPManager.exe"), raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(internal_dir), raising=False)
    assert store.default_shared_policy_root(project_dir) == str(exe_updates.parent / "shared_policy")


def test_uniform_policy_reload_from_lan_clean_dirty_corrupt_and_repeat_unpin(tmp_path: Path):
    project_root = tmp_path / "project"
    lan_file = tmp_path / "lan" / "shared_policy" / "FY2028" / "uniform_policy_FY2028.xlsx"
    local_file = Path(store.default_uniform_policy_path(project_root, 2028))
    store.save_uniform_policy_table(local_file, _sample_table(pants=False, coat=False))
    store.save_uniform_policy_table(lan_file, _sample_table(pants=True, coat=True))

    pinned_holder = {"path": str(local_file)}
    unpinned_calls: list[str] = []
    reloaded_calls: list[str] = []

    root = _make_root(mapped=True)
    try:
        editor = build_uniform_policy_editor(
            root,
            fiscal_year=2028,
            project_root=project_root,
            template_path=None,
            current_policy_path=local_file,
            on_saved=lambda _p: None,
            shared_policy_path=lan_file,
            get_pinned_policy_path=lambda: pinned_holder["path"],
            on_use_lan_default=lambda p: (pinned_holder.__setitem__("path", ""), unpinned_calls.append(p)),
            on_lan_reloaded=reloaded_calls.append,
        )
        root.update()
        reload_btn = _find_by_text(editor, "Tải lại từ LAN")
        clear_col_btn = _find_by_text(editor, "Bỏ tick cả cột...")
        assert reload_btn is not None and clear_col_btn is not None
        assert "[Đang ghim bản cục bộ]" in editor._path_var.get()

        editor.geometry("860x460+20+20")
        editor.update_idletasks()
        editor.update()
        assert clear_col_btn.winfo_width() > 20 and reload_btn.winfo_width() > 20
        assert clear_col_btn.winfo_rootx() + clear_col_btn.winfo_width() <= reload_btn.winfo_rootx()
        assert reload_btn.winfo_rootx() + reload_btn.winfo_width() <= editor.winfo_rootx() + editor.winfo_width()

        # 1. Corrupt LAN file leaves current table intact.
        lan_file.write_bytes(b"not-a-zip")
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password") as mock_pwd,
            patch("src.ui.uniform_policy_dialog.messagebox.showerror") as mock_err,
        ):
            reload_btn.invoke()
            _wait_reload(root, editor)
            mock_pwd.assert_not_called()
            mock_err.assert_called_once()
        tree = _find_tree(editor)
        assert "1412000006" in tree.get_children()
        pants_idx = 4 + next(i for i, spec in enumerate(SOURCE_BACKED_UNIFORM_ITEM_SPECS) if spec.key == "pants")
        assert tree.item("1412000006", "values")[pants_idx] == ""

        # 1b. Corrupt XML inside a valid ZIP archive must not deadlock reload button.
        import zipfile
        with zipfile.ZipFile(lan_file, "w") as zf:
            zf.writestr("[Content_Types].xml", "<broken")
        with patch("src.ui.uniform_policy_dialog.messagebox.showerror") as mock_xml_err:
            reload_btn.invoke()
            _wait_reload(root, editor)
            mock_xml_err.assert_called_once()
        assert str(reload_btn.cget("text")) == "Tải lại từ LAN"
        assert str(reload_btn.cget("state")) == "normal"

        # 2. First clean reload with valid LAN file; refuse unpin -> stays pinned.
        store.save_uniform_policy_table(lan_file, _sample_table(pants=True, coat=False))
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password") as mock_pwd,
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=False) as mock_unpin,
        ):
            reload_btn.invoke()
            _wait_reload(root, editor)
            mock_pwd.assert_not_called()
            mock_unpin.assert_called_once()
        assert tree.item("1412000006", "values")[pants_idx] == "〇"
        assert unpinned_calls == []
        assert "[Đang ghim bản cục bộ]" in editor._path_var.get()

        # 3. Second reload still prompts to unpin (reads live pinned_policy_path); accept unpin.
        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True) as mock_unpin2:
            reload_btn.invoke()
            _wait_reload(root, editor)
            mock_unpin2.assert_called_once()
        assert unpinned_calls == [str(lan_file)]
        assert "[Tự động theo LAN" in editor._path_var.get()

        # 4. Reload while dirty asks discard confirmation (No preserves edits).
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog._prompt_pick_option", return_value=pants_idx - 4),
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
        ):
            clear_col_btn.invoke()
        assert tree.item("1412000006", "values")[pants_idx] == ""

        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=False) as mock_discard_no:
            reload_btn.invoke()
            mock_discard_no.assert_called_once()
        assert tree.item("1412000006", "values")[pants_idx] == ""

        # Accept discard while already following LAN -> reloads marks & notifies on_lan_reloaded.
        with (
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.showinfo"),
        ):
            reload_btn.invoke()
            _wait_reload(root, editor)
        assert tree.item("1412000006", "values")[pants_idx] == "〇"
        assert reloaded_calls == [str(lan_file)]

        # 5. Disabled when no LAN target is configured.
        no_lan = build_uniform_policy_editor(
            root,
            fiscal_year=2028,
            project_root=project_root,
            template_path=None,
            current_policy_path=None,
            on_saved=lambda _p: None,
            shared_policy_path="",
        )
        no_lan_btn = _find_by_text(no_lan, "Tải lại từ LAN")
        assert no_lan_btn is not None and str(no_lan_btn.cget("state")) == "disabled"
    finally:
        root.destroy()


def test_start_pipeline_signature_matches_resolved_lan_policy_and_strips_paths(tmp_path: Path, monkeypatch):
    project_root = tmp_path / "project"
    shared_root = tmp_path / "lan" / "shared_policy"
    monkeypatch.setenv(store.SHARED_POLICY_ENV_VAR, str(shared_root))
    lan_2028 = Path(store.shared_uniform_policy_path(2028, shared_root=shared_root))
    store.save_uniform_policy_table(lan_2028, _sample_table())

    docs_dir = project_root / "docs" / "MP2028"
    hc_dir = project_root / "raw" / "FY2028"
    docs_dir.mkdir(parents=True)
    hc_dir.mkdir(parents=True)
    form_file = docs_dir / "FORM.xlsx"
    form_file.write_bytes(b"placeholder")

    project = ProjectConfig.create_legacy_compatible(str(project_root), 2028)
    project.save()
    paths = project.fiscal_paths(2028)
    assert paths.uniform_policy_path is None

    resolved_lan = resolve_uniform_policy_path(2028, None, base_dir=project_root)
    assert resolved_lan == str(lan_2028.resolve())

    root = _make_root(mapped=True)
    try:
        app = MPManagerApp.__new__(MPManagerApp)
        app.root = root
        app.project = project
        app.fiscal_year = tk.StringVar(master=root, value="2028")
        app.exchange_rate = tk.StringVar(master=root, value="25450")
        app.template_path = tk.StringVar(master=root, value=f"  {form_file}  ")
        app.source_dir = tk.StringVar(master=root, value=f"  {docs_dir}  ")
        app.headcount_source_dir = tk.StringVar(master=root, value=f"  {hc_dir}  ")
        app._available_cc_choices = ["1412000006 - Test"]
        app._selected_cc_values = ["1412000006 - Test"]
        app.syncing_master = False
        app._pipeline_busy = False
        app._approved_preflight_report = SimpleNamespace(can_run=True, issues=())
        app._approved_preflight_signature = _preflight_approval_signature(
            2028,
            str(form_file),
            str(docs_dir),
            str(hc_dir),
            25450.0,
            resolved_lan,
            paths.manual_input_store,
            project.operational_database,
        )
        app._confirm_selected_form = lambda *_a: True
        app._selected_headcount_source_coverage = lambda *_a: {"missing_cc_codes": ()}
        app._missing_baseline_ccs_for_selection = lambda *_a: ()
        app._set_pipeline_ui_busy = lambda _b: None
        app._mark_preflight_stale = lambda **_kw: None
        app.log = lambda _m: None

        started_args: list[tuple] = []

        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=True):
                started_args.append(args)

            def start(self):
                pass

        with (
            patch("src.universal_app._validate_selected_template", return_value=None),
            patch("src.universal_app._validate_selected_source_dir", return_value=None),
            patch("src.universal_app.messagebox.askokcancel", return_value=True),
            patch("src.universal_app.messagebox.showerror") as mock_err,
            patch("src.universal_app.threading.Thread", _FakeThread),
        ):
            app.start_pipeline()
            mock_err.assert_not_called()
        assert len(started_args) == 1
        assert started_args[0][1] == str(form_file)
        assert started_args[0][2] == str(docs_dir)
    finally:
        root.destroy()


def test_partial_fy_never_creates_stray_key_and_valid_fy_change_debounces_and_clears_cc(tmp_path: Path, monkeypatch):
    monkeypatch.setenv(store.SHARED_POLICY_ENV_VAR, str(tmp_path / "lan"))
    project = ProjectConfig.create_legacy_compatible(str(tmp_path / "proj"), 2027)
    project.save()
    monkeypatch.setenv("MP_MANAGER_PROJECT", project.config_path)

    root = _make_root(mapped=True)
    try:
        with patch("src.universal_app.threading.Thread") as mock_thread:
            mock_thread.return_value.start = lambda: None
            app = MPManagerApp(root)
            stale_calls = {"count": 0}
            app._mark_preflight_stale = lambda **_kw: stale_calls.__setitem__("count", stale_calls["count"] + 1)
            app._selected_cc_values = ["1412000006 - Dept"]

            # Partial year "202" must not create a key in project.json and immediately drops preflight approval.
            app.start_btn.configure(state=tk.NORMAL)
            app._approved_preflight_signature = ("approved",)
            app._approved_preflight_report = SimpleNamespace(ok=True, can_run=True)
            prev_token = app._preflight_token
            app.fiscal_year.set("202")
            assert app.start_btn.instate(["disabled"])
            assert app._approved_preflight_signature is None
            assert app._approved_preflight_report is None
            assert app._preflight_token > prev_token
            app._start_preflight_check(app._preflight_token)
            assert "202" not in app.project.data["fiscal_years"]
            assert app._current_fiscal_year() == 2027
            with pytest.raises(ValueError):
                app._project_paths()

            # Valid switch to 2028 fires _mark_preflight_stale exactly once, saves last_fiscal_year, clears CC.
            app.fiscal_year.set("2028")
            assert stale_calls["count"] == 1
            assert app._selected_cc_values == []
            reloaded = ProjectConfig.load(project.config_path)
            assert reloaded.get_last_fiscal_year() == 2028
            assert "202" not in reloaded.data["fiscal_years"]

            # Uniform editor tracks _fiscal_year and replaces a clean window opened for the previous FY.
            app.fiscal_year.set("2027")
            app.open_uniform_policy_editor()
            ed_2027 = app._uniform_policy_editor
            assert ed_2027 is not None and getattr(ed_2027, "_fiscal_year", None) == 2027
            app.fiscal_year.set("2028")
            app.open_uniform_policy_editor()
            ed_2028 = app._uniform_policy_editor
            assert ed_2028 is not None and ed_2028 is not ed_2027
            assert getattr(ed_2028, "_fiscal_year", None) == 2028
            ed_2028.destroy()
    finally:
        root.destroy()


def _wait_until(root, condition, timeout: float = 5.0) -> None:
    """Pump Tk until Windows has delivered the resize events behind ``condition``."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        root.update_idletasks()
        root.update()
        time.sleep(0.02)


def test_main_window_phase3_layout_badge_workflow_and_busy_locks(tmp_path: Path, monkeypatch):
    prev_lang = get_current_language()
    shared_root = tmp_path / "lan" / "shared_policy"
    monkeypatch.setenv(store.SHARED_POLICY_ENV_VAR, str(shared_root))
    lan_2028 = Path(store.shared_uniform_policy_path(2028, shared_root=shared_root))
    store.save_uniform_policy_table(lan_2028, _sample_table())

    proj_dir = tmp_path / "proj"
    tpl_dir = proj_dir / "docs" / "MP2028"
    hc_dir = proj_dir / "raw" / "FY2028"
    tpl_dir.mkdir(parents=True)
    hc_dir.mkdir(parents=True)
    project = ProjectConfig.create_legacy_compatible(str(proj_dir), 2028)
    project.data["fiscal_years"]["2028"]["template"] = "docs/MP2028"
    project.data["fiscal_years"]["202"] = {"manual_input_store": "raw/FY202/manual_inputs.db"}
    project.set_last_fiscal_year(2028)
    project.save()
    monkeypatch.setenv("MP_MANAGER_PROJECT", project.config_path)

    root = _make_root(mapped=True)
    try:
        set_current_language("vi")
        with (
            patch("src.universal_app.read_ui_language", return_value="vi"),
            patch("src.universal_app.threading.Thread") as mock_thread,
        ):
            mock_thread.return_value.start = lambda: None
            app = MPManagerApp(root)

        # Initial start_btn starts disabled until preflight approves running, with muted clam mapping.
        assert app.start_btn.instate(["disabled"])
        primary_bg_map = dict(ttk.Style(root).map("Primary.TButton", "background"))
        assert primary_bg_map.get("disabled") == "#94a3b8"

        # All business action buttons fit inside content_canvas at 1200x680 across vi/ja/en without scrolling.
        root.geometry("1200x680+10+10")
        for locale in ("vi", "ja", "en"):
            set_current_language(locale)
            app._refresh_localized_ui()
            root.update_idletasks()
            root.update()
            _wait_until(
                root,
                lambda: root.winfo_width() == 1200
                and not app.horizontal_scrollbar.winfo_manager()
                and not app.vertical_scrollbar.winfo_manager(),
            )
            canvas_top = app.content_canvas.winfo_rooty()
            canvas_bottom = canvas_top + app.content_canvas.winfo_height()
            canvas_right = app.content_canvas.winfo_rootx() + app.content_canvas.winfo_width()
            for btn, key in app.action_buttons:
                btn_top = btn.winfo_rooty()
                btn_bottom = btn_top + btn.winfo_height()
                btn_right = btn.winfo_rootx() + btn.winfo_width()
                assert canvas_top <= btn_top < btn_bottom <= canvas_bottom, (
                    f"{locale}:{key} vertically clipped ({btn_top}..{btn_bottom} outside {canvas_top}..{canvas_bottom})"
                )
                assert btn_right <= canvas_right + 1, (
                    f"{locale}:{key} horizontally clipped ({btn_right} > {canvas_right})"
                )
            assert app.horizontal_scrollbar.winfo_manager() == "", f"{locale}: horizontal scrollbar shown at 1200x680"
            assert app.vertical_scrollbar.winfo_manager() == "", f"{locale}: vertical scrollbar shown at 1200x680"
        # Shrinking below required height re-enables scroll fallback cleanly, and restoring past threshold never latches scrollbars on.
        root.geometry("800x480+10+10")
        root.update_idletasks()
        root.update()
        _wait_until(root, lambda: app.vertical_scrollbar.winfo_manager() == "grid")
        assert app.vertical_scrollbar.winfo_manager() == "grid"
        cw_id = app.content_canvas.find_all()[0]
        container = app.content_canvas.nametowidget(app.content_canvas.itemcget(cw_id, "window"))
        content_shell = app.content_canvas.master
        set_current_language("vi")
        app._refresh_localized_ui()
        root.geometry("950x650+10+10")
        root.update_idletasks()
        root.update()
        _wait_until(root, lambda: root.winfo_width() == 950 and root.winfo_height() == 650)
        # Label wrapping makes the required height depend on the width, so measure again
        # after resizing. A latched scrollbar still fails: the size below always fits.
        for _attempt in range(4):
            cozy_w = container.winfo_reqwidth() + (root.winfo_width() - content_shell.winfo_width()) + 6
            cozy_h = container.winfo_reqheight() + (root.winfo_height() - content_shell.winfo_height()) + 6
            root.geometry(f"{cozy_w}x{cozy_h}+10+10")
            root.update_idletasks()
            root.update()
            _wait_until(
                root,
                lambda: not app.vertical_scrollbar.winfo_manager() and not app.horizontal_scrollbar.winfo_manager(),
                timeout=1.5,
            )
            if not app.vertical_scrollbar.winfo_manager() and not app.horizontal_scrollbar.winfo_manager():
                break
        assert app.vertical_scrollbar.winfo_manager() == ""
        assert app.horizontal_scrollbar.winfo_manager() == ""
        root.geometry(f"{cozy_w}x{cozy_h - 14}+10+10")
        root.update_idletasks()
        root.update()
        _wait_until(root, lambda: app.vertical_scrollbar.winfo_manager() == "grid")
        assert app.vertical_scrollbar.winfo_manager() == "grid"
        assert app.horizontal_scrollbar.winfo_manager() == "grid"
        root.geometry(f"{cozy_w}x{cozy_h}+10+10")
        root.update_idletasks()
        root.update()
        _wait_until(
            root,
            lambda: not app.vertical_scrollbar.winfo_manager() and not app.horizontal_scrollbar.winfo_manager(),
        )
        assert app.vertical_scrollbar.winfo_manager() == ""
        assert app.horizontal_scrollbar.winfo_manager() == ""
        # Completed preflight must keep start_btn disabled while a pipeline run is busy.
        app._pipeline_busy = True
        app.start_btn.configure(state=tk.DISABLED)
        app._finish_preflight_check(
            app._preflight_token,
            True,
            "OK",
            ("sig",),
            SimpleNamespace(ok=True, can_run=True, skipped_issues=()),
            SimpleNamespace(uniform_policy_path=None),
        )
        assert app.start_btn.instate(["disabled"])
        app._pipeline_busy = False
        app._approved_preflight_signature = None
        app._approved_preflight_report = None
        app._approved_uniform_policy_path = None
        root.geometry("1200x680+10+10")
        app._refresh_localized_ui()
        root.update_idletasks()

        # Restores last_fiscal_year=2028 and hides stray "202" from combobox choices.
        assert app.fiscal_year.get() == "2028"
        assert isinstance(app.fiscal_year_entry, ttk.Combobox)
        assert "202" not in app.fiscal_year_entry.cget("values")
        assert "2028" in app.fiscal_year_entry.cget("values")

        # Floating mascot canvas replaced by docked compact button + status dot.
        assert not hasattr(app, "_mascot_canvas")
        assert app.ai_chat_btn.winfo_exists()
        assert app.ai_status_dot_lbl.winfo_exists()
        assert app.browse_source_dir_btn.winfo_exists()
        assert app.browse_headcount_source_dir_btn.winfo_exists()
        assert app.user_guide_btn.winfo_exists()

        # Uniform badge reflects Auto LAN timestamp.
        assert "Tự động LAN" in str(app.uniform_policy_badge.cget("text"))

        # Workflow guide accepts template directory and asks for CC when none selected.
        app._selected_cc_values = []
        app._update_workflow_guide()
        assert app.workflow_next_action.cget("text") == t("workflow_next_select_cc")
        app._selected_cc_values = ["1412000006 - Dept"]
        app._update_workflow_guide()
        assert app.workflow_next_action.cget("text") == t("workflow_next_wait_check")
        assert "Quét kỹ lại nội dung" in app.workflow_next_action.cget("text")

        # Busy lock disables all browse buttons and restores lang_combo to readonly.
        app._set_pipeline_ui_busy(True)
        for attr in (
            "browse_template_file_btn",
            "browse_template_dir_btn",
            "browse_source_dir_btn",
            "browse_headcount_source_dir_btn",
            "lang_combo",
        ):
            assert str(getattr(app, attr).cget("state")) == "disabled"
        app._set_pipeline_ui_busy(False)
        assert str(app.lang_combo.cget("state")) == "readonly"
        assert str(app.browse_source_dir_btn.cget("state")) == "normal"

        # open_business_chat_assistant passes history_root and fiscal_year.
        with patch("src.universal_app.OperationsBusinessChatDialog.open") as mock_open:
            app.open_business_chat_assistant()
            mock_open.assert_called_once()
            kwargs = mock_open.call_args.kwargs
            assert kwargs["fiscal_year"] == 2028
            assert kwargs["history_root"] == project.fiscal_paths(2028).history_root

        # Middle path truncation helper preserves ellipsis.
        short = _truncate_middle_path(r"C:\Very\Long\Directory\Structure\For\MPManager\Projects\MP2027\project.json", max_len=40)
        assert len(short) == 40 and "…" in short and short.endswith("project.json")

        # i18n button labels aligned across all 3 locales and key parity preserved.
        assert set(TRANSLATIONS["vi"]) == set(TRANSLATIONS["ja"]) == set(TRANSLATIONS["en"])
        assert "ソース詳細再検証" in TRANSLATIONS["ja"]["workflow_next_wait_check"]
        assert "Deep Source Scan" in TRANSLATIONS["en"]["workflow_next_wait_check"]
        assert "ソース詳細再検証" in TRANSLATIONS["ja"]["source_not_verified_msg"]
        assert "Deep Source Scan" in TRANSLATIONS["en"]["source_not_verified_msg"]
        assert TRANSLATIONS["en"]["select_room_btn"] in TRANSLATIONS["en"]["workflow_next_select_cc"]
    finally:
        set_current_language(prev_lang)
        root.destroy()


def test_business_chat_login_pending_question_and_offline_fallback():
    class _FakeGateway:
        def __init__(self) -> None:
            self.session_file = None
            self.endpoint_url = ""
            self.logged_in = False
            self.login_calls: list[tuple[str, str]] = []

        def get_status(self) -> dict:
            return {
                "logged_in": self.logged_in,
                "state": "connected" if self.logged_in else "logged_out",
                "username": "alice" if self.logged_in else "",
                "expires_at": time.time() + 3600 if self.logged_in else 0.0,
                "expires_in_seconds": 3600.0 if self.logged_in else 0.0,
                "has_refresh_token": self.logged_in,
            }

        def probe_liveness(self, force: bool = False) -> dict:
            return {"code": "connected" if self.logged_in else "expired", "username": "alice" if self.logged_in else ""}

        def login(self, username: str, password: str) -> tuple[bool, str]:
            self.login_calls.append((username, password))
            self.logged_in = True
            return True, "OK"

        def logout(self) -> bool:
            self.logged_in = False
            return True

        def refresh_token(self, force: bool = True) -> tuple[bool, str]:
            return True, "OK"

        def get_last_auth_state(self) -> str:
            return "auth_required"

    root = _make_root(mapped=True)
    gw = _FakeGateway()
    dialog = OperationsBusinessChatDialog(root, "vi", open_history=lambda: None, ai_provider="cagent", cagent_gateway=gw)
    try:
        try:
            dialog.window.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        dialog.window.deiconify()
        dialog.window.geometry("640x460+20+20")
        dialog.window.update_idletasks()
        root.update()
        # Logged-out state keeps Login active and disables Refresh/Logout with muted styling.
        assert str(dialog.cagent_login_btn.cget("state")) == "normal"
        assert str(dialog.cagent_refresh_btn.cget("state")) == "disabled"
        assert str(dialog.cagent_logout_btn.cget("state")) == "disabled"
        assert dialog.cagent_refresh_btn.cget("bg") == "#f1f5f9"
        assert dialog.cagent_logout_btn.cget("bg") == "#f1f5f9"

        assert dialog.cagent_logout_btn.winfo_width() > 20
        assert dialog.cagent_logout_btn.winfo_rootx() + dialog.cagent_logout_btn.winfo_width() <= (
            dialog.window.winfo_rootx() + dialog.window.winfo_width()
        )
        # Session-present states re-enable Refresh (when refresh token exists) and Logout.
        for state_code in ("connected", "expired", "unreachable"):
            dialog._render_cagent_status(state_code, "alice", has_refresh=True)
            assert str(dialog.cagent_login_btn.cget("state")) == "normal"
            assert str(dialog.cagent_refresh_btn.cget("state")) == "normal"
            assert str(dialog.cagent_logout_btn.cget("state")) == "normal"
            assert dialog.cagent_refresh_btn.cget("bg") == "#ffffff"
            assert dialog.cagent_logout_btn.cget("bg") == "#ffffff"
        # Unreachable with no saved session keeps Refresh/Logout disabled.
        dialog._render_cagent_status("unreachable", "", has_refresh=False, has_session=False)
        assert str(dialog.cagent_refresh_btn.cget("state")) == "disabled"
        assert str(dialog.cagent_logout_btn.cget("state")) == "disabled"
        # Session without a refresh token keeps Logout enabled and Refresh disabled.
        dialog._render_cagent_status("connected", "alice", has_refresh=False, has_session=True)
        assert str(dialog.cagent_refresh_btn.cget("state")) == "disabled"
        assert str(dialog.cagent_logout_btn.cget("state")) == "normal"

        # Long username must not clip right-side auth buttons at minimum 640px width.
        dialog._render_cagent_status(
            "connected",
            "nguyen.van.very.very.very.long.corporate.account.name@internal.invalid",
            has_refresh=True,
        )
        dialog.window.update_idletasks()
        root.update()
        assert dialog.cagent_login_btn.winfo_width() >= 20
        assert dialog.cagent_refresh_btn.winfo_width() >= 20
        assert dialog.cagent_logout_btn.winfo_width() >= 20
        dialog._refresh_cagent_status_from_local()
        # Gemini disclosure hidden under C-Agent (while retaining localized text) and shown under Gemini Web.
        assert dialog.gemini_disclosure_label.winfo_manager() == ""
        assert dialog.cagent_auth_bar.winfo_manager() != ""
        dialog.provider_var.set(dialog._provider_gemini_label)
        dialog._on_provider_selected()
        assert dialog.gemini_disclosure_label.winfo_manager() != ""
        dialog.provider_var.set(dialog._provider_cagent_label)
        dialog._on_provider_selected()
        assert dialog.gemini_disclosure_label.winfo_manager() == ""

        # Dismissing login dialog falls back to offline mode and reveals banner.
        with (
            patch(
                "src.ui.operations_assistant.request_cagent_chat_guidance",
                return_value=CagentGuidanceResult(status="unavailable", limitation="need login", auth_state="auth_required"),
            ),
            patch("src.services.business_chat_knowledge.local_fallback", return_value="Offline help text"),
        ):
            dialog.question_var.set("Câu hỏi ngoại tuyến?")
            dialog.send(sync=True)
            assert dialog._login_dialog is not None
            assert dialog._in_progress is True
            assert str(dialog.send_button.cget("state")) == "disabled"
            assert dialog._login_dialog.transient() == ""
            assert root.grab_current() is None
            dialog._login_dialog._cancel()
        assert dialog._in_progress is False
        assert str(dialog.send_button.cget("state")) == "normal"
        assert dialog.offline_auth_banner.winfo_manager() != ""
        assert "Offline help text" in dialog.answer.cget("text")

        # Logging in auto-resends pending_question without duplicating user history turn.
        responses = iter([
            CagentGuidanceResult(status="unavailable", limitation="need login", auth_state="auth_required"),
            CagentGuidanceResult(status="ready", answer="Online C-Agent reply", limitation="Advisory"),
        ])
        with patch("src.ui.operations_assistant.request_cagent_chat_guidance", side_effect=lambda *a, **kw: next(responses)):
            dialog.question_var.set("Câu hỏi sau login?")
            dialog.send(sync=True)
            assert dialog._login_dialog is not None
            dialog._login_dialog._user_var.set("alice")
            dialog._login_dialog._pwd_var.set(" pass with space ")
            dialog._login_dialog._submit()
            deadline = time.monotonic() + 3.0
            while dialog._login_dialog is not None and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            root.update()
        assert gw.login_calls == [("alice", " pass with space ")]
        assert dialog.answer.cget("text") == "Online C-Agent reply"
        assert dialog.offline_auth_banner.winfo_manager() == ""
        user_turns = [m for m in dialog.conversation_history if m["role"] == "user" and m["content"] == "Câu hỏi sau login?"]
        assert len(user_turns) == 1
    finally:
        dialog.close()
        assert dialog._refresh_timer_id is None
        assert dialog._ui_poll_timer_id is None
        root.destroy()


def test_headcount_source_status_formats_timestamp_and_flags_warnings(tmp_path: Path):
    from src.db.schema import create_schema, get_connection

    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2028)
    project.save()
    conn = get_connection(project.operational_database)
    try:
        create_schema(conn)
        params = {
            "headcount_source_updated_at": "2026-07-20T15:09:42",
            "headcount_source_imported_files": "5",
            "headcount_source_files": "5",
            "headcount_source_skipped_files": "0",
            "headcount_source_error_files": "0",
            "headcount_source_fiscal_year": "2028",
        }
        conn.executemany("INSERT OR REPLACE INTO sys_params(key, value) VALUES (?, ?)", list(params.items()))
        conn.commit()
    finally:
        conn.close()

    root = _make_root(mapped=True)
    try:
        app = MPManagerApp.__new__(MPManagerApp)
        app.project = project
        app.fiscal_year = tk.StringVar(master=root, value="2028")
        text_ok, warn_ok = app._read_headcount_source_status()
        assert "2026-07-20 15:09" in text_ok
        assert "T15:09" not in text_ok
        assert warn_ok is False

        # Mismatched selected FY raises warning flag.
        app.fiscal_year.set("2027")
        _text_fy, warn_fy = app._read_headcount_source_status()
        assert warn_fy is True

        # Non-zero error count raises warning flag even when FY matches.
        app.fiscal_year.set("2028")
        conn = get_connection(project.operational_database)
        try:
            conn.execute("UPDATE sys_params SET value = '2' WHERE key = 'headcount_source_error_files'")
            conn.commit()
        finally:
            conn.close()
        _text_err, warn_err = app._read_headcount_source_status()
        assert warn_err is True
    finally:
        root.destroy()


def test_business_chat_auth_bar_handles_probe_exception_and_async_epoch_races():
    root = _make_root(mapped=False)
    try:
        # 1. probe_liveness raising while a session exists still leaves Refresh/Logout enabled under unreachable.
        class _ThrowingProbeGW:
            session_file = None
            endpoint_url = ""

            def get_status(self) -> dict:
                return {
                    "logged_in": True,
                    "state": "connected",
                    "username": "alice",
                    "expires_at": time.time() + 3600.0,
                    "expires_in_seconds": 3600.0,
                    "has_refresh_token": True,
                }

            def probe_liveness(self, force: bool = False) -> dict:
                raise RuntimeError("socket failure")

        dlg1 = OperationsBusinessChatDialog(root, "vi", open_history=lambda: None, ai_provider="cagent", cagent_gateway=_ThrowingProbeGW())
        try:
            deadline = time.monotonic() + 3.0
            while dlg1._probe_in_progress and time.monotonic() < deadline:
                dlg1._drain_ui_queue()
                time.sleep(0.01)
            assert str(dlg1.cagent_refresh_btn.cget("state")) == "normal"
            assert str(dlg1.cagent_logout_btn.cget("state")) == "normal"
        finally:
            dlg1.close()

        # 2. Stale connected probe finishing after logout must not re-enable Refresh/Logout.
        probe_entered = threading.Event()
        probe_release = threading.Event()

        class _SlowProbeGW:
            session_file = None
            endpoint_url = ""

            def __init__(self) -> None:
                self.logged_in = True

            def get_status(self) -> dict:
                return {
                    "logged_in": self.logged_in,
                    "state": "connected" if self.logged_in else "logged_out",
                    "username": "alice" if self.logged_in else "",
                    "expires_at": time.time() + 3600.0 if self.logged_in else 0.0,
                    "expires_in_seconds": 3600.0 if self.logged_in else 0.0,
                    "has_refresh_token": self.logged_in,
                }

            def probe_liveness(self, force: bool = False) -> dict:
                probe_entered.set()
                probe_release.wait(timeout=3.0)
                return {"code": "connected", "username": "alice"}

            def logout(self) -> bool:
                self.logged_in = False
                return True

        dlg2 = OperationsBusinessChatDialog(root, "vi", open_history=lambda: None, ai_provider="cagent", cagent_gateway=_SlowProbeGW())
        try:
            assert probe_entered.wait(timeout=2.0)
            probe_release.set()
            deadline = time.monotonic() + 2.0
            while dlg2._ui_queue.empty() and time.monotonic() < deadline:
                time.sleep(0.005)
            dlg2._logout_cagent()
            dlg2._drain_ui_queue()
            assert str(dlg2.cagent_refresh_btn.cget("state")) == "disabled"
            assert str(dlg2.cagent_logout_btn.cget("state")) == "disabled"
            assert "alice" not in str(dlg2.cagent_status_label.cget("text"))
        finally:
            dlg2.close()

        # 3. Stale manual refresh failure finishing after re-login must not reopen login dialog or set stale error text.
        ref_entered = threading.Event()
        ref_release = threading.Event()

        class _SlowRefreshGW:
            session_file = None
            endpoint_url = ""

            def __init__(self) -> None:
                self.user = "old_user"

            def get_status(self) -> dict:
                return {
                    "logged_in": True,
                    "state": "connected",
                    "username": self.user,
                    "expires_at": time.time() + 3600.0,
                    "expires_in_seconds": 3600.0,
                    "has_refresh_token": True,
                }

            def probe_liveness(self, force: bool = False) -> dict:
                return {"code": "connected", "username": self.user}

            def refresh_token(self, force: bool = True) -> tuple[bool, str]:
                ref_entered.set()
                ref_release.wait(timeout=3.0)
                return False, "Phiên đăng nhập C-Agent đã thay đổi trong lúc làm mới."

            def get_last_auth_state(self) -> str:
                return "session_expired"

            def login(self, username: str, password: str) -> tuple[bool, str]:
                self.user = username
                return True, "OK"

        dlg3 = OperationsBusinessChatDialog(root, "vi", open_history=lambda: None, ai_provider="cagent", cagent_gateway=_SlowRefreshGW())
        try:
            dlg3._trigger_background_refresh(manual=True)
            assert ref_entered.wait(timeout=2.0)
            login_win = dlg3.open_cagent_login_dialog()
            login_win._user_var.set("new_user")
            login_win._pwd_var.set("secret")
            login_win._submit()
            deadline = time.monotonic() + 3.0
            while dlg3._login_dialog is not None and time.monotonic() < deadline:
                dlg3._drain_ui_queue()
                root.update()
                time.sleep(0.01)
            ref_release.set()
            deadline = time.monotonic() + 3.0
            while dlg3._refresh_in_progress and time.monotonic() < deadline:
                dlg3._drain_ui_queue()
                time.sleep(0.01)
            assert dlg3._login_dialog is None
            assert dlg3.status.cget("text") == ""
            assert "new_user" in str(dlg3.cagent_status_label.cget("text"))
            assert str(dlg3.cagent_refresh_btn.cget("state")) == "normal"
        finally:
            dlg3.close()
    finally:
        root.destroy()
