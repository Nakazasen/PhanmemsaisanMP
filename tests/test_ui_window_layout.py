"""Automated layout, placement, Win32 chrome, modal grab, and scroll checks."""

from __future__ import annotations

import ctypes
import gc
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import tkinter as tk
from tkinter import font as tkfont, ttk
from unittest.mock import patch

from PIL import Image
import pytest

from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS
from src.services.i18n import get_current_language, set_current_language, t
from src.services.operations_case_service import EvidenceReference, OperationalCase
from src.services.operations_knowledge import GuidancePresentation
from src.services import uniform_policy_store as store
from src.services.project_config import ProjectConfig
from src.ui.fiscal_year_update_dialog import FiscalYearKnowledgeUpdateDialog
from src.ui.operations_assistant import OperationsAssistantDialog, OperationsBusinessChatDialog
from src.ui.tabs.variance_tab import VarianceTab
from src.ui.uniform_policy_dialog import (
    _prompt_add_cost_center,
    _prompt_edit_password,
    _prompt_pick_option,
    build_uniform_policy_editor,
)
from src.ui import window_layout
from src.universal_app import MPManagerApp
from tests.gui_source import GUI_SOURCE_FILES


_GEOM_RE = re.compile(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$")


def _parse_geometry(geom: str) -> tuple[int, int, int, int]:
    match = _GEOM_RE.match(geom)
    assert match, f"Unexpected Tk geometry string: {geom!r}"
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


_SHARED_ROOT: tk.Tk | None = None


@pytest.fixture(scope="module", autouse=True)
def _teardown_shared_tk_root():
    global _SHARED_ROOT
    yield
    if _SHARED_ROOT is not None:
        try:
            tk.Tk.destroy(_SHARED_ROOT)
        except tk.TclError:
            pass
        _SHARED_ROOT = None


def _reset_root(root: tk.Tk) -> None:
    try:
        current = root.grab_current()
        if current is not None:
            current.grab_release()
    except tk.TclError:
        pass
    for child in list(root.winfo_children()):
        try:
            child.destroy()
        except tk.TclError:
            pass
    try:
        root.update_idletasks()
    except tk.TclError:
        pass


def _acquire_shared_root(*, mapped: bool = False) -> tk.Tk:
    global _SHARED_ROOT
    if _SHARED_ROOT is None or not _SHARED_ROOT.winfo_exists():
        try:
            created = tk.Tk()
        except tk.TclError as exc:
            pytest.skip(f"Tkinter display unavailable: {exc}")
        created.destroy = lambda r=created: _reset_root(r)  # type: ignore[method-assign]
        _SHARED_ROOT = created
    root = _SHARED_ROOT
    _reset_root(root)
    if mapped:
        root.deiconify()
        root.geometry("200x200+10+10")
        try:
            root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        root.update()
    else:
        root.withdraw()
    return root


def _make_root(*, mapped: bool = False) -> tk.Tk:
    return _acquire_shared_root(mapped=mapped)


def _show_for_layout(win: tk.Toplevel) -> None:
    win.deiconify()
    win.update_idletasks()
    win.update()


def _assert_visible_in_window(window: tk.Misc, widget: tk.Widget, label: str = "") -> None:
    win_h = window.winfo_height()
    assert win_h > 200, f"Window not mapped/sized for {label}: height={win_h}"
    assert widget.winfo_height() > 15, f"Widget {label} collapsed vertically: {widget.winfo_height()}"
    assert widget.winfo_width() > 15, f"Widget {label} collapsed horizontally: {widget.winfo_width()}"
    top_px, bot_px = _bottom_in_window(window, widget)
    assert 0 <= top_px < bot_px <= win_h, f"{label} clipped: {top_px}..{bot_px} in {win_h}"


def _walk_widgets(root: tk.Misc):
    for child in root.winfo_children():
        yield child
        yield from _walk_widgets(child)


def _find_by_text(root: tk.Misc, text: str) -> tk.Widget | None:
    for widget in _walk_widgets(root):
        try:
            if widget.cget("text") == text:
                return widget
        except tk.TclError:
            continue
    return None


def _bottom_in_window(window: tk.Misc, widget: tk.Widget) -> tuple[int, int]:
    top_y = widget.winfo_rooty() - window.winfo_rooty()
    return top_y, top_y + widget.winfo_height()


def _sample_uniform_table() -> store.UniformPolicyTable:
    rows = []
    for idx in range(30):
        marks = {spec.key: (idx % 2 == 0 and spec.key == "pants") for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS}
        rows.append(store.UniformPolicyRow(cc_code=f"141200{idx:04d}", name_jp=f"Dept {idx}", seq_no=f"{idx + 1}.", marks=marks))
    return store.UniformPolicyTable(rows=rows)


def _make_lightweight_app(root: tk.Tk, tmp_path: Path) -> MPManagerApp:
    proj_dir = tmp_path / "project"
    proj_dir.mkdir(parents=True, exist_ok=True)
    project = ProjectConfig.create_legacy_compatible(str(proj_dir), 2027)
    project.save()
    paths = project.fiscal_paths(2027)
    Path(paths.source_dir).mkdir(parents=True, exist_ok=True)
    Path(paths.headcount_source_dir).mkdir(parents=True, exist_ok=True)
    Path(paths.history_root).mkdir(parents=True, exist_ok=True)

    app = MPManagerApp.__new__(MPManagerApp)
    app.root = root
    app.setup_styles()
    app.project = project
    app.fiscal_year = tk.StringVar(master=root, value="2027")
    app.template_path = tk.StringVar(master=root, value=paths.template_path)
    app.source_dir = tk.StringVar(master=root, value=paths.source_dir)
    app.headcount_source_dir = tk.StringVar(master=root, value=paths.headcount_source_dir)
    app._available_cc_choices = [f"141200{i:04d} - Dept {i}" for i in range(70)]
    app._selected_cc_values = []
    app._uniform_policy_editor = None
    app._uniform_policy_target_var = None
    app._user_guide_window = None
    app._run_history_window = None
    app._event_driver_editor = None
    app._output_cost_row_order_editor = None
    app._legacy_headcount_editor = None
    app._headcount_editor_v2 = None
    app._variance_editor = None
    app.log = lambda _msg: None
    app._mark_preflight_stale = lambda **_kw: None
    app._update_cc_selection_summary = lambda: None

    def _dispatch_ui(fn, *args, **kwargs):
        try:
            root.after(0, lambda: fn(*args, **kwargs))
        except (tk.TclError, RuntimeError):
            pass

    app._run_on_ui_thread = _dispatch_ui
    return app


@pytest.mark.parametrize(
    "work_area",
    [
        (0, 0, 1366, 720),
        (0, 0, 1280, 672),
        (-1920, -120, 0, 912),
        (-1366, 0, 0, 720),
    ],
)
@pytest.mark.parametrize(
    "pref_w,pref_h,min_w,min_h",
    [
        (1220, 700, 860, 460),
        (1260, 760, 860, 480),
        (780, 820, 680, 640),
    ],
)
def test_compute_clamped_geometry_fits_work_area_and_negative_monitors(
    work_area, pref_w, pref_h, min_w, min_h
):
    chrome_w, chrome_h = 16, 39
    w, h, x, y, eff_min_w, eff_min_h = window_layout.compute_clamped_geometry(
        pref_w,
        pref_h,
        work_area,
        min_width=min_w,
        min_height=min_h,
        chrome_width=chrome_w,
        chrome_height=chrome_h,
        margin=8,
    )
    left, top, right, bottom = work_area
    assert x >= left
    assert y >= top
    assert x + w + chrome_w <= right
    assert y + h + chrome_h <= bottom
    assert eff_min_w is not None and eff_min_w <= w
    assert eff_min_h is not None and eff_min_h <= h


def test_get_monitor_work_area_preserves_negative_monitor_rect(monkeypatch):
    class _FakeUser32:
        def __getattr__(self, _name):
            return SimpleNamespace()

    fake = _FakeUser32()
    fake.MonitorFromWindow = lambda _hwnd, _flags: 1234

    def fake_get_monitor_info(_monitor, info_ptr):
        info = ctypes.cast(info_ptr, ctypes.POINTER(window_layout._MONITORINFO)).contents
        info.rcWork.left = -1366
        info.rcWork.top = -40
        info.rcWork.right = 0
        info.rcWork.bottom = 680
        return 1

    fake.GetMonitorInfoW = fake_get_monitor_info
    monkeypatch.setattr(window_layout, "_win32_user32", lambda: fake)
    monkeypatch.setattr(window_layout, "resolve_outer_hwnd", lambda _w: 99)

    assert window_layout.get_monitor_work_area(object()) == (-1366, -40, 0, 680)


def test_place_window_accepts_negative_monitor_coordinates(monkeypatch):
    root = _make_root()
    try:
        win = tk.Toplevel(root)
        win.withdraw()
        monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: (-1366, -40, 0, 680))
        monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))
        placed = window_layout.place_window_in_work_area(win, 900, 600, min_width=600, min_height=400)
        assert placed is not None
        w, h, x, y = placed
        assert -1366 <= x <= -w
        assert -40 <= y <= 680 - h - 39
    finally:
        root.destroy()


@pytest.mark.parametrize("work_area", [(0, 0, 1366, 720), (0, 0, 1280, 672)])
def test_uniform_policy_editor_layout_gc_toolbar_and_headers(monkeypatch, tmp_path, work_area):
    local_file = Path(store.default_uniform_policy_path(tmp_path, 2027))
    store.save_uniform_policy_table(local_file, _sample_uniform_table())
    lan_file = tmp_path / "lan" / "shared_policy" / "FY2027" / "uniform_policy_FY2027.xlsx"

    monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: work_area)
    monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))

    root = _make_root(mapped=True)
    try:
        editor = build_uniform_policy_editor(
            root,
            fiscal_year=2027,
            project_root=tmp_path,
            template_path=None,
            current_policy_path=None,
            on_saved=lambda _p: None,
            shared_policy_path=lan_file,
        )
        gc.collect()
        _show_for_layout(editor)

        w, h, x, y = _parse_geometry(editor.geometry())
        left, top, right, bottom = work_area
        assert x >= left and y >= top
        assert x + w + 16 <= right
        assert y + h + 39 <= bottom

        # Path StringVar must remain populated after GC.
        path_labels = [
            widget for widget in _walk_widgets(editor)
            if isinstance(widget, ttk.Label) and str(local_file.name) in str(widget.cget("text"))
        ]
        assert path_labels, "path_var label became empty after garbage collection"

        # Bottom action buttons stay inside visible bounds initially and at minsize.
        for target_geom in (None, "860x460+20+20"):
            if target_geom is not None:
                editor.geometry(target_geom)
                _show_for_layout(editor)
            for label in ("Mở bằng Excel", "Xóa bản cục bộ FY2027", "Lưu cục bộ", "Xuất lên LAN", "Hủy"):
                btn = _find_by_text(editor, label)
                assert btn is not None, f"Missing button: {label}"
                _assert_visible_in_window(editor, btn, label)

        # Row-1 toolbar buttons must not collide with the search box at minsize=860.
        sync_btn = _find_by_text(editor, "Đồng bộ FORM")
        search_lbl = _find_by_text(editor, "Tìm CC/tên:")
        assert sync_btn is not None and search_lbl is not None
        assert sync_btn.winfo_rootx() + sync_btn.winfo_width() <= search_lbl.winfo_rootx()

        # Treeview disables stretch, avoids '\n' (silently dropped by Tk 8.6.15 Treeheading.text),
        # preserves spec.header keys, and allocates enough width for each full heading string.
        tree = next(w for w in _walk_widgets(editor) if isinstance(w, ttk.Treeview))
        style = ttk.Style(editor)
        font_spec = (
            style.lookup("UniformPolicy.Treeview.Heading", "font")
            or style.lookup("Treeview.Heading", "font")
            or "TkHeadingFont"
        )
        heading_font = tkfont.nametofont(font_spec) if font_spec in tkfont.names() else tkfont.Font(font=font_spec)
        for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS:
            assert "\n" not in spec.header
            shown_heading = str(tree.heading(spec.key, "text"))
            assert "\n" not in shown_heading
            assert shown_heading.casefold() == spec.header.casefold()
            assert int(tree.column(spec.key, "width")) >= heading_font.measure(shown_heading) + 12
            assert not bool(tree.column(spec.key, "stretch"))

        # Unlocking refreshes path_lbl wraplength without clipping header controls at minsize.
        unlock_btn = _find_by_text(editor, "Mở khóa sửa...")
        assert unlock_btn is not None
        with patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True):
            unlock_btn.invoke()
        _show_for_layout(editor)
        assert unlock_btn.winfo_rootx() + unlock_btn.winfo_width() <= editor.winfo_rootx() + editor.winfo_width()

        # Deleting local policy refreshes path_var instead of keeping stale path.
        del_btn = _find_by_text(editor, "Xóa bản cục bộ FY2027")
        assert del_btn is not None
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
        ):
            del_btn.invoke()
        assert "(chưa có tệp)" in editor._path_var.get()
        assert not local_file.exists()
    finally:
        root.destroy()


def test_uniform_policy_editor_dirty_close_confirmation(tmp_path):
    local_file = Path(store.default_uniform_policy_path(tmp_path, 2027))
    store.save_uniform_policy_table(local_file, _sample_uniform_table())
    root = _make_root()
    try:
        # Clean editor closes without prompting.
        clean_editor = build_uniform_policy_editor(
            root,
            fiscal_year=2027,
            project_root=tmp_path,
            template_path=None,
            current_policy_path=None,
            on_saved=lambda _p: None,
        )
        cancel_btn = _find_by_text(clean_editor, "Hủy")
        assert cancel_btn is not None
        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno") as mock_ask:
            cancel_btn.invoke()
            mock_ask.assert_not_called()
        assert not clean_editor.winfo_exists()

        # Dirty editor prompts on Cancel and respects No / Yes.
        dirty_editor = build_uniform_policy_editor(
            root,
            fiscal_year=2027,
            project_root=tmp_path,
            template_path=None,
            current_policy_path=None,
            on_saved=lambda _p: None,
        )
        clear_col_btn = _find_by_text(dirty_editor, "Bỏ tick cả cột...")
        cancel_btn = _find_by_text(dirty_editor, "Hủy")
        assert clear_col_btn is not None and cancel_btn is not None
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog._prompt_pick_option", return_value=0),
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
        ):
            clear_col_btn.invoke()

        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=False) as mock_no:
            cancel_btn.invoke()
            mock_no.assert_called_once()
        assert dirty_editor.winfo_exists()

        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True) as mock_yes:
            cancel_btn.invoke()
            mock_yes.assert_called_once()
        assert not dirty_editor.winfo_exists()
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 titlebar style test")
def test_transient_window_retains_minmax_buttons_after_map_and_refocus():
    root = _make_root(mapped=True)
    try:
        app = MPManagerApp.__new__(MPManagerApp)
        app.root = root
        win = tk.Toplevel(root)
        win.geometry("400x300+40+40")
        win.transient(root)
        window_layout.enable_window_minmax_buttons(win)
        app._sample_editor = win
        _show_for_layout(win)

        user32 = window_layout._win32_user32()
        assert user32 is not None
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        hwnd = window_layout.resolve_outer_hwnd(win)
        style_after_map = int(get_long(hwnd, window_layout._GWL_STYLE))
        assert style_after_map & window_layout._WS_MINIMIZEBOX
        assert style_after_map & window_layout._WS_MAXIMIZEBOX

        # Refocusing re-invokes transient(root); hook must keep min/max flags intact.
        assert app._focus_existing_editor("_sample_editor") is True
        win.update()
        hwnd_after = window_layout.resolve_outer_hwnd(win)
        style_after_focus = int(get_long(hwnd_after, window_layout._GWL_STYLE))
        assert style_after_focus & window_layout._WS_MINIMIZEBOX
        assert style_after_focus & window_layout._WS_MAXIMIZEBOX
    finally:
        root.destroy()


def test_three_level_modal_grab_transfer_and_singleton_refocus(tmp_path):
    root = _make_root(mapped=True)
    try:
        app = _make_lightweight_app(root, tmp_path)
        local_file = Path(store.default_uniform_policy_path(app.project.root_dir, 2027))
        store.save_uniform_policy_table(local_file, _sample_uniform_table())

        # Level 1: modal storage dialog
        app.configure_project_storage()
        root.update()
        storage = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        assert root.grab_current() is storage

        # Level 2: open uniform editor from modal storage dialog
        target_var = tk.StringVar(master=storage, value="")
        app.open_uniform_policy_editor(target_var=target_var, parent=storage)
        root.update()
        editor = app._uniform_policy_editor
        assert editor is not None
        assert root.grab_current() is editor

        # Level 3: password prompt grabs from editor, then restores grab to editor on close
        seen_level3_grab: list[object] = []

        def close_prompt() -> None:
            pwd_win = root.grab_current()
            seen_level3_grab.append(pwd_win)
            if isinstance(pwd_win, tk.Toplevel) and pwd_win is not editor:
                pwd_win.destroy()

        editor.after(40, close_prompt)
        assert _prompt_edit_password(editor) is False
        root.update()
        assert seen_level3_grab and seen_level3_grab[0] not in (None, storage, editor)
        assert root.grab_current() is editor

        # Closing Level 2 returns grab to Level 1
        editor.destroy()
        root.update()
        assert root.grab_current() is storage
        storage.destroy()
        root.update()

        # Refocusing an already-open non-modal uniform editor from storage transfers grab & updates target_var
        app.open_uniform_policy_editor(target_var=None)
        root.update()
        existing = app._uniform_policy_editor
        assert existing is not None
        assert root.grab_current() is None

        storage2 = tk.Toplevel(root)
        storage2.update()
        window_layout.transfer_modal_grab(storage2, force=True)
        refreshed_var = tk.StringVar(master=storage2, value="")
        app.open_uniform_policy_editor(target_var=refreshed_var, parent=storage2)
        root.update()
        assert app._uniform_policy_editor is existing
        assert root.grab_current() is existing

        save_btn = _find_by_text(existing, "Lưu cục bộ")
        assert save_btn is not None
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.showinfo"),
        ):
            save_btn.invoke()
        root.update()
        assert refreshed_var.get() == str(local_file.resolve())
        assert root.grab_current() is storage2
    finally:
        root.destroy()


@pytest.mark.parametrize("lang", ("vi", "en", "ja"))
def test_fy_knowledge_update_and_business_chat_and_variance_across_locales(monkeypatch, lang):
    monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: (0, 0, 1280, 672))
    monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))
    prev_lang = get_current_language()
    set_current_language(lang)
    root = _make_root(mapped=True)
    try:
        # FiscalYearKnowledgeUpdateDialog
        fy_dlg = FiscalYearKnowledgeUpdateDialog(root, lang)
        _show_for_layout(fy_dlg.window)
        w, h, _x, y = _parse_geometry(fy_dlg.window.geometry())
        assert y + h + 39 <= 672
        assert fy_dlg.window.transient() == ""
        assert root.grab_current() is None
        fy_dlg.window.geometry("640x460+20+20")
        _show_for_layout(fy_dlg.window)
        for btn in (fy_dlg.btn_close, fy_dlg.btn_publish, fy_dlg.btn_draft):
            _assert_visible_in_window(fy_dlg.window, btn, f"fy:{lang}")
        scrollbars = [c for c in _walk_widgets(fy_dlg.window) if isinstance(c, ttk.Scrollbar)]
        assert scrollbars and scrollbars[0].winfo_height() > 200
        fy_dlg.close()

        # OperationsBusinessChatDialog
        chat = OperationsBusinessChatDialog(root, lang, open_history=lambda: None)
        _show_for_layout(chat.window)
        assert chat.window.transient() == ""
        assert root.grab_current() is None
        assert chat.image_preview_bar.master is chat.composer.master
        chat.window.geometry("640x460+20+20")
        _show_for_layout(chat.window)
        # Header controls (provider selector and FY update button) remain inside 640px width
        win_right = chat.window.winfo_rootx() + chat.window.winfo_width()
        assert chat.provider_combo.winfo_rootx() + chat.provider_combo.winfo_width() <= win_right
        fy_update_btn = next(
            w for w in _walk_widgets(chat.window)
            if isinstance(w, ttk.Button) and "✨" in str(w.cget("text"))
        )
        assert fy_update_btn.winfo_rootx() + fy_update_btn.winfo_width() <= win_right
        # Starter chips form a 2x2 grid
        coords = {(int(b.grid_info()["row"]), int(b.grid_info()["column"])) for b in chat.suggestion_buttons}
        assert coords == {(0, 0), (0, 1), (1, 0), (1, 1)}
        # Attaching a real image displays preview bar directly above composer without clipping send button
        chat._set_attached_image(Image.new("RGB", (320, 200), "steelblue"))
        _show_for_layout(chat.window)
        assert chat.image_preview_bar.winfo_ismapped()
        assert chat.image_preview_bar.winfo_rooty() + chat.image_preview_bar.winfo_height() <= chat.composer.winfo_rooty() + 2
        _assert_visible_in_window(chat.window, chat.send_button, f"chat-send:{lang}")
        chat.close()

        # VarianceTab (styled with clam + Primary.TButton padding)
        MPManagerApp.setup_styles(SimpleNamespace())
        var_win = tk.Toplevel(root)
        var_win.geometry("800x540+20+20")
        tab = VarianceTab(var_win)
        tab.pack(fill="both", expand=True)
        _show_for_layout(var_win)
        assert tab.btn_compare.cget("style") == "Primary.TButton"
        assert bool(tab.tree.cget("xscrollcommand"))
        for col in tab.tree["columns"]:
            assert not bool(tab.tree.column(col, "stretch"))
        tab_right = var_win.winfo_rootx() + var_win.winfo_width()
        assert tab.btn_batch.winfo_rootx() + tab.btn_batch.winfo_width() <= tab_right
        var_win.destroy()
    finally:
        set_current_language(prev_lang)
        root.destroy()


def test_operations_assistant_dialog_toggles_details_without_tclerror(monkeypatch):
    monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: (0, 0, 1280, 672))
    monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))
    root = _make_root(mapped=True)
    try:
        case = OperationalCase(
            case_id="case-run-1",
            run_id="run-1",
            fiscal_year=2027,
            cost_center_scope="1412000084",
            status="FAILED",
            stage="export",
            classification="locked_file",
            confidence="confirmed",
            summary="Output workbook is locked by Excel.",
            evidence=(
                EvidenceReference(
                    type="stage_evidence",
                    local_path="a.xlsx",
                    locator="export",
                    summary="Output file locked",
                    verification="verified",
                ),
            ),
            presentation=GuidancePresentation(
                language="vi",
                title="Tệp kết quả đang bị khóa",
                what_happened="Không thể ghi tệp Excel đầu ra.",
                why_it_happened="Một tiến trình Excel khác đang mở tệp.",
                what_to_do=("Đóng Excel và chạy lại.",),
                confidence_label="Đã xác nhận",
                evidence_label="Bằng chứng",
                technical_details_label="Chi tiết kỹ thuật",
            ),
        )
        with patch.object(OperationsAssistantDialog, "ask_cagent", lambda _self: None):
            dlg = OperationsAssistantDialog(root, case, language="vi")
        dlg.window.geometry("640x440+20+20")
        _show_for_layout(dlg.window)
        dlg._technical_details_toggle.invoke()
        _show_for_layout(dlg.window)
        assert dlg._technical_details_widget.winfo_manager() == "pack"
        _assert_visible_in_window(dlg.window, dlg._technical_details_toggle, "ops-details-toggle")
        dlg._technical_details_toggle.invoke()
        _show_for_layout(dlg.window)
        assert dlg._technical_details_widget.winfo_manager() == ""
        dlg.close()
    finally:
        root.destroy()


def test_universal_app_dialogs_fit_work_area_and_pin_actions(monkeypatch, tmp_path):
    monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: (0, 0, 1280, 672))
    monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))
    root = _make_root(mapped=True)
    try:
        app = _make_lightweight_app(root, tmp_path)

        # Event driver editor: tree + vertical scrollbar share row=0 and horizontal scrollbar is attached.
        app.open_event_driver_editor()
        ev = app._event_driver_editor
        assert ev is not None
        _show_for_layout(ev)
        _w, h, _x, y = _parse_geometry(ev.geometry())
        assert y + h + 39 <= 672
        ev_tree = next(c for c in _walk_widgets(ev) if isinstance(c, ttk.Treeview))
        assert int(ev_tree.grid_info()["row"]) == 0
        assert bool(ev_tree.cget("xscrollcommand"))
        assert all(not bool(ev_tree.column(col, "stretch")) for col in ev_tree["columns"])
        assert all(str(ev_tree.heading(col, "text")).strip() for col in ev_tree["columns"])
        close_btn = _find_by_text(ev, t("btn_close"))
        assert close_btn is not None
        _assert_visible_in_window(ev, close_btn, "event-close")
        ev.destroy()

        # Source order editor: stretch=False and bottom Save visible at minsize.
        app.open_source_order_editor()
        src_win = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        src_win.geometry("720x440+20+20")
        _show_for_layout(src_win)
        src_tree = next(c for c in _walk_widgets(src_win) if isinstance(c, ttk.Treeview))
        assert all(not bool(src_tree.column(col, "stretch")) for col in src_tree["columns"])
        save_btn = _find_by_text(src_win, t("btn_save"))
        assert save_btn is not None
        _assert_visible_in_window(src_win, save_btn, "source-order-save")
        src_win.destroy()

        # CC selection dialog: Apply visible at minsize.
        app._open_cc_selection_dialog()
        cc_win = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        cc_win.geometry("520x380+20+20")
        _show_for_layout(cc_win)
        apply_btn = _find_by_text(cc_win, t("btn_apply"))
        assert apply_btn is not None
        _assert_visible_in_window(cc_win, apply_btn, "cc-apply")
        cc_win.destroy()

        # User guide: Close visible at minsize and fits work area.
        app.open_user_guide()
        guide = app._user_guide_window
        assert guide is not None
        _show_for_layout(guide)
        _w, h, _x, y = _parse_geometry(guide.geometry())
        assert y + h + 39 <= 672
        guide.geometry("700x460+20+20")
        _show_for_layout(guide)
        g_close = _find_by_text(guide, t("user_guide_close_btn"))
        assert g_close is not None
        _assert_visible_in_window(guide, g_close, "guide-close")
        guide.destroy()

        # Run history: vertical + horizontal scrollbars attached, stretch=False, bottom action visible.
        with (
            patch("src.ui.run_history_window.filter_runs", return_value=[]),
            patch("src.universal_app.threading.Thread") as mock_thread,
        ):
            mock_thread.return_value.start = lambda: None
            app.open_run_history()
        hist = app._run_history_window
        assert hist is not None
        hist.geometry("760x440+20+20")
        _show_for_layout(hist)
        h_tree = next(c for c in _walk_widgets(hist) if isinstance(c, ttk.Treeview))
        assert bool(h_tree.cget("yscrollcommand"))
        assert bool(h_tree.cget("xscrollcommand"))
        assert all(not bool(h_tree.column(col, "stretch")) for col in h_tree["columns"])
        h_btn = _find_by_text(hist, t("operations_assistant_btn"))
        assert h_btn is not None
        _assert_visible_in_window(hist, h_btn, "history-assistant")
        hist.destroy()
    finally:
        root.destroy()


def test_mousewheel_normalization_skips_self_scrolling_children_and_avoids_bind_all():
    assert window_layout.normalize_mousewheel_units(0) == 0
    assert window_layout.normalize_mousewheel_units(120) == -1
    assert window_layout.normalize_mousewheel_units(-120) == 1
    assert window_layout.normalize_mousewheel_units(24) == -1
    assert window_layout.normalize_mousewheel_units(-15) == 1
    assert window_layout.normalize_mousewheel_units(240) == -2
    assert window_layout.normalize_mousewheel_units(-360) == 3

    root = _make_root()
    try:
        win = tk.Toplevel(root)
        canvas = tk.Canvas(win, width=300, height=200, scrollregion=(0, 0, 300, 1200))
        canvas.pack(fill="both", expand=True)
        inner = ttk.Frame(canvas)
        lbl = ttk.Label(inner, text="scroll me")
        txt = tk.Text(inner, height=3)
        tree = ttk.Treeview(inner)
        lb = tk.Listbox(inner)
        cb = ttk.Combobox(inner)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        win.update()

        scrolled: list[tuple[int, str]] = []
        canvas.yview_scroll = lambda n, what: scrolled.append((int(n), str(what)))  # type: ignore[method-assign]
        handler = window_layout.bind_mousewheel_to_canvas(win, canvas)
        assert handler is not None
        assert not root.bind_all("<MouseWheel>")

        handler(SimpleNamespace(widget=lbl, delta=-15))
        handler(SimpleNamespace(widget=lbl, delta=24))
        assert scrolled == [(1, "units"), (-1, "units")]

        scrolled.clear()
        for widget in (txt, tree, lb, cb):
            handler(SimpleNamespace(widget=widget, delta=-120))
        assert scrolled == []
    finally:
        root.destroy()

    for rel in (
        *GUI_SOURCE_FILES,
        "src/ui/window_layout.py",
        "src/ui/uniform_policy_dialog.py",
        "src/ui/fiscal_year_update_dialog.py",
        "src/ui/operations_assistant.py",
        "src/ui/tabs/variance_tab.py",
    ):
        text = Path(rel).read_text(encoding="utf-8")
        assert 'bind_all("<MouseWheel>"' not in text
        assert 'unbind_all("<MouseWheel>"' not in text


def test_template_browse_buttons_localize_across_vi_en_ja():
    prev_lang = get_current_language()
    try:
        set_current_language("vi")
        assert t("btn_browse_file") == "Chọn tệp..."
        assert t("btn_browse_dir") == "Chọn thư mục..."
        assert t("btn_edit") == "Chỉnh sửa..."
        for lang in ("en", "ja"):
            set_current_language(lang)
            assert t("btn_browse_file") != "btn_browse_file"
            assert t("btn_browse_dir") != "btn_browse_dir"
            assert t("btn_edit") != "btn_edit"
    finally:
        set_current_language(prev_lang)


@pytest.mark.parametrize("lang", ("vi", "en", "ja"))
def test_event_driver_and_storage_fit_minsize_under_clam_across_locales(tmp_path, lang):
    prev_lang = get_current_language()
    set_current_language(lang)
    root = _make_root(mapped=True)
    try:
        app = _make_lightweight_app(root, tmp_path)

        app.open_event_driver_editor()
        ev = app._event_driver_editor
        assert ev is not None
        ev.geometry("860x520+20+20")
        _show_for_layout(ev)
        ev_left, ev_w = ev.winfo_rootx(), ev.winfo_width()
        for widget in _walk_widgets(ev):
            if isinstance(widget, (ttk.Entry, ttk.Combobox, ttk.Button)) and widget.winfo_ismapped():
                rel_x = widget.winfo_rootx() - ev_left
                w = widget.winfo_width()
                assert w >= 40, f"event:{lang} collapsed {widget.winfo_class()} width={w}"
                assert 0 <= rel_x and rel_x + w <= ev_w + 1, f"event:{lang} clipped {rel_x}..{rel_x + w} in {ev_w}"
        ev_tree = next(c for c in _walk_widgets(ev) if isinstance(c, ttk.Treeview))
        assert ev_tree.winfo_height() >= 60
        ev.destroy()

        app.configure_project_storage()
        st = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        st.geometry("640x410+20+20")
        _show_for_layout(st)
        for widget in _walk_widgets(st):
            if widget.winfo_manager() == "grid":
                assert widget.winfo_ismapped(), f"storage:{lang} unmapped grid child {widget.winfo_class()}"
        save_btn = _find_by_text(st, t("btn_save_config"))
        cancel_btn = _find_by_text(st, t("btn_cancel"))
        assert save_btn is not None and cancel_btn is not None
        _assert_visible_in_window(st, save_btn, f"storage-save:{lang}")
        _assert_visible_in_window(st, cancel_btn, f"storage-cancel:{lang}")
        st.destroy()
    finally:
        set_current_language(prev_lang)
        root.destroy()


def test_uniform_policy_dirty_wm_delete_from_modal_and_destroyed_refocus_parent(tmp_path):
    root = _make_root(mapped=True)
    try:
        app = _make_lightweight_app(root, tmp_path)
        local_file = Path(store.default_uniform_policy_path(app.project.root_dir, 2027))
        store.save_uniform_policy_table(local_file, _sample_uniform_table())

        # Dirty WM_DELETE_WINDOW from modal configure_project_storage preserves/restores grab cleanly.
        app.configure_project_storage()
        root.update()
        storage = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        target_var = tk.StringVar(master=storage, value="")
        app.open_uniform_policy_editor(target_var=target_var, parent=storage)
        root.update()
        editor = app._uniform_policy_editor
        assert editor is not None and root.grab_current() is editor

        clear_col_btn = _find_by_text(editor, "Bỏ tick cả cột...")
        assert clear_col_btn is not None
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog._prompt_pick_option", return_value=0),
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
        ):
            clear_col_btn.invoke()

        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=False) as mock_no:
            editor._request_close()
            mock_no.assert_called_once()
            assert mock_no.call_args.kwargs.get("parent") is editor
        root.update()
        assert editor.winfo_exists()
        assert root.grab_current() is editor

        with patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True) as mock_yes:
            editor._request_close()
            mock_yes.assert_called_once()
        root.update()
        assert not editor.winfo_exists()
        assert root.grab_current() is storage
        storage.destroy()
        root.update()

        # Destroying modal caller while refocused standalone editor is open releases orphaned grab & saves cleanly.
        app.open_uniform_policy_editor(target_var=None)
        root.update()
        standalone = app._uniform_policy_editor
        assert standalone is not None and root.grab_current() is None

        storage2 = tk.Toplevel(root)
        storage2.update()
        window_layout.transfer_modal_grab(storage2, force=True)
        stale_var = tk.StringVar(master=storage2, value="")
        app.open_uniform_policy_editor(target_var=stale_var, parent=storage2)
        root.update()
        assert root.grab_current() is standalone

        storage2.destroy()
        root.update()
        assert standalone.winfo_exists()
        assert root.grab_current() is None
        assert str(standalone.transient()) == str(root)
        assert app._uniform_policy_target_var is None

        save_btn = _find_by_text(standalone, "Lưu cục bộ")
        assert save_btn is not None
        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.showinfo"),
        ):
            save_btn.invoke()
        root.update()
        assert not standalone.winfo_exists()
    finally:
        root.destroy()


def test_secondary_dialogs_prompts_variance_chart_and_mascot_clamp(monkeypatch, tmp_path):
    monkeypatch.setattr(window_layout, "get_monitor_work_area", lambda _w=None: (0, 0, 1280, 672))
    monkeypatch.setattr(window_layout, "get_window_frame_chrome", lambda: (16, 39))
    prev_lang = get_current_language()
    set_current_language("vi")
    root = _make_root(mapped=True)
    try:
        app = _make_lightweight_app(root, tmp_path)

        # Prompt dialogs acquire and restore modal grab without clipping buttons.
        seen_prompts: list[str] = []

        def _inspect_and_close(label: str, btn_text: str) -> None:
            dlg = root.grab_current()
            assert isinstance(dlg, tk.Toplevel)
            _show_for_layout(dlg)
            btn = _find_by_text(dlg, btn_text)
            assert btn is not None
            assert btn.winfo_rooty() + btn.winfo_height() <= dlg.winfo_rooty() + dlg.winfo_height() + 1
            seen_prompts.append(label)
            dlg.destroy()

        root.after(40, lambda: _inspect_and_close("add", "Thêm"))
        assert _prompt_add_cost_center(root, set()) is None
        root.after(40, lambda: _inspect_and_close("pick", "Áp dụng"))
        assert _prompt_pick_option(root, "Chọn", "Chọn một mục trong danh sách", ["A", "B"]) is None
        assert seen_prompts == ["add", "pick"]
        assert root.grab_current() is None

        # Headcount source exceptions confirmation pins bottom buttons at minsize.
        dummy = SimpleNamespace(
            cc_code="9999999999",
            department_name="Unknown Dept",
            department_name_jp="Sample Dept",
            department_name_vn="",
            path=str(tmp_path / "unknown_headcount.xlsx"),
        )
        exc_checked: list[bool] = []

        def _check_exc() -> None:
            dlg = root.grab_current()
            assert isinstance(dlg, tk.Toplevel)
            dlg.geometry("680x420+20+20")
            _show_for_layout(dlg)
            btn = _find_by_text(dlg, t("btn_continue_selection"))
            assert btn is not None
            _assert_visible_in_window(dlg, btn, "hc-exc-continue")
            exc_checked.append(True)
            dlg.destroy()

        root.after(40, _check_exc)
        assert app._confirm_headcount_source_exceptions({"unknown_cost_centers": [dummy], "name_mismatches": []}) is None
        assert exc_checked == [True]
        assert root.grab_current() is None

        # Headcount editor v2: transient, horizontal scrollbar attached, Save button pinned at minsize.
        app.open_headcount_editor_v2()
        hc2 = app._headcount_editor_v2
        assert hc2 is not None and str(hc2.transient()) == str(root)
        hc2.geometry("700x380+20+20")
        _show_for_layout(hc2)
        hc2_canvas = next(c for c in _walk_widgets(hc2) if isinstance(c, tk.Canvas))
        assert bool(hc2_canvas.cget("xscrollcommand"))
        hc2_save = _find_by_text(hc2, t("hc_v2_save_btn"))
        assert hc2_save is not None
        _assert_visible_in_window(hc2, hc2_save, "hc-v2-save")
        hc2.destroy()

        # Legacy headcount editor: horizontal scrollbar attached and stretch=False.
        app.open_headcount_editor()
        hc_leg = app._legacy_headcount_editor
        assert hc_leg is not None
        hc_leg.geometry("680x420+20+20")
        _show_for_layout(hc_leg)
        leg_tree = next(c for c in _walk_widgets(hc_leg) if isinstance(c, ttk.Treeview))
        assert bool(leg_tree.cget("xscrollcommand"))
        assert all(not bool(leg_tree.column(col, "stretch")) for col in leg_tree["columns"])
        hc_leg.destroy()

        # Baseline recovery dialog fits content with Cancel button visible.
        app._open_baseline_recovery_dialog(2027, None, ["1412000084", "1412000086"])
        base_dlg = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        _show_for_layout(base_dlg)
        base_cancel = _find_by_text(base_dlg, t("baseline_option_cancel"))
        assert base_cancel is not None
        _assert_visible_in_window(base_dlg, base_cancel, "baseline-cancel")
        base_dlg.destroy()

        # VarianceTab._show_variance_chart pins source note before canvas at minsize.
        var_win = tk.Toplevel(root)
        var_win.geometry("800x540+20+20")
        tab = VarianceTab(var_win)
        tab.pack(fill="both", expand=True)
        tab._current_report = SimpleNamespace(lines=[SimpleNamespace()])
        from src.ui.variance_chart import VarianceChartRow

        fake_row = VarianceChartRow(label="6101 Uniform", amount=500.0, color="#2563eb")
        with patch("src.ui.variance_chart.build_variance_chart_rows", return_value=[fake_row]):
            tab._show_variance_chart()
        chart_win = tab._chart_window
        assert chart_win is not None
        chart_win.geometry("640x420+20+20")
        _show_for_layout(chart_win)
        note_lbl = _find_by_text(chart_win, t("variance_chart_source_note"))
        assert note_lbl is not None
        _assert_visible_in_window(chart_win, note_lbl, "variance-chart-note")
        assert tab._focus_existing_chart() is True
        if sys.platform == "win32":
            user32 = window_layout._win32_user32()
            assert user32 is not None
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            style_bits = int(get_long(window_layout.resolve_outer_hwnd(chart_win), window_layout._GWL_STYLE))
            assert style_bits & window_layout._WS_MINIMIZEBOX
            assert style_bits & window_layout._WS_MAXIMIZEBOX
        chart_win.destroy()
        var_win.destroy()
    finally:
        set_current_language(prev_lang)
        root.destroy()

    # Main MPManagerApp floating mascot clamping on shrink and template browse button localization.
    root2 = _make_root(mapped=False)
    try:
        with patch("src.universal_app.threading.Thread") as mock_thread:
            mock_thread.return_value.start = lambda: None
            full_app = MPManagerApp(root2)
        assert root2.state() == "withdrawn"
        assert full_app.browse_template_file_btn.cget("text") == "Chọn tệp..."
        assert full_app.browse_template_dir_btn.cget("text") == "Chọn thư mục..."
        set_current_language("en")
        full_app._refresh_localized_ui()
        assert full_app.browse_template_file_btn.cget("text") == t("btn_browse_file")
        assert full_app.browse_template_dir_btn.cget("text") == t("btn_browse_dir")
        assert not hasattr(full_app, "_mascot_canvas")
        assert hasattr(full_app, "ai_chat_frame") and full_app.ai_chat_frame.winfo_exists()
        assert full_app.browse_source_dir_btn.cget("text") == t("btn_browse_dir")
        assert full_app.browse_headcount_source_dir_btn.cget("text") == t("btn_browse_dir")
        assert full_app.user_guide_btn.cget("text") == t("user_guide_btn")
        try:
            root2.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        root2.deiconify()
        root2.geometry("1024x640+20+20")
        root2.update()
        _assert_visible_in_window(root2, full_app.start_btn, "main-start-btn-1024x640")
        _assert_visible_in_window(root2, full_app.ai_chat_frame, "main-ai-chat-1024x640")
        _assert_visible_in_window(root2, full_app.deep_scan_btn, "main-deep-scan-1024x640")
    finally:
        set_current_language(prev_lang)
        root2.destroy()


def test_transfer_modal_grab_deferred_idle_guards():
    root = _make_root(mapped=True)
    try:
        parent_modal = tk.Toplevel(root)
        mid_modal = tk.Toplevel(root)
        child_modal = tk.Toplevel(root)
        parent_modal.update()
        mid_modal.update()
        child_modal.update()
        parent_modal.grab_set()

        # Simulate initial grab_set failure on mid_modal with a queued after_idle callback.
        queued_acquire: list[object] = []
        orig_grab_set = mid_modal.grab_set
        mid_modal.grab_set = lambda: (_ for _ in ()).throw(tk.TclError("not viewable"))  # type: ignore[method-assign]
        mid_modal.after_idle = lambda fn: queued_acquire.append(fn)  # type: ignore[method-assign]
        restore_mid = window_layout.transfer_modal_grab(mid_modal, force=False)
        assert len(queued_acquire) == 1

        # Before idle fires, child_modal acquires grab; deferred acquire must NOT steal it back.
        mid_modal.grab_set = orig_grab_set  # type: ignore[method-assign]
        child_modal.grab_set()
        queued_acquire[0]()  # type: ignore[operator]
        assert root.grab_current() is child_modal

        # Deferred restore must swallow TclError cleanly and leave child_modal's grab intact.
        queued_restore: list[object] = []
        parent_modal.grab_set = lambda: (_ for _ in ()).throw(tk.TclError("withdrawn"))  # type: ignore[method-assign]
        parent_modal.after_idle = lambda fn: queued_restore.append(fn)  # type: ignore[method-assign]
        restore_mid()
        assert len(queued_restore) == 1
        queued_restore[0]()  # type: ignore[operator]
        assert root.grab_current() is child_modal
        child_modal.grab_release()
    finally:
        root.destroy()
