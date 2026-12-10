"""Interactive Tkinter matrix editor for per-FY uniform and cup entitlements."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Callable
import zipfile

from openpyxl.utils.exceptions import InvalidFileException

from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS
from src.services.uniform_policy_store import (
    UniformPolicyRow,
    UniformPolicyTable,
    default_uniform_policy_path,
    find_previous_uniform_policy,
    load_uniform_policy_table,
    read_form_cost_centers,
    save_uniform_policy_table,
    shared_uniform_policy_path,
    sync_policy_with_form,
    verify_uniform_policy_edit_password,
)
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    enable_window_minmax_buttons,
    place_window_in_work_area,
    transfer_modal_grab,
)
from src.utils.excel_helpers import normalize_cc_code

_FIXED_COLUMNS = (
    ("status", "Trạng thái", 96, "center"),
    ("cc_code", "Mã CC", 104, "center"),
    ("name_jp", "Tên phòng ban", 210, "w"),
    ("seq_no", "STT", 48, "center"),
)
_ITEM_SPECS = SOURCE_BACKED_UNIFORM_ITEM_SPECS
# Display-only single-line label overrides; Tk 8.6.15 Treeheading.text drops text after '\n' on Windows,
# so headings stay single-line and column widths are measured dynamically (keeping spec.header intact).
_ITEM_DISPLAY_LABELS: dict[str, str] = {
    "coat": "Áo khoác xanh Kyocera",
}


def _resolve_heading_font(style: ttk.Style | None) -> tkfont.Font | None:
    if style is None:
        return None
    try:
        font_spec = (
            style.lookup("UniformPolicy.Treeview.Heading", "font")
            or style.lookup("Treeview.Heading", "font")
            or "TkHeadingFont"
        )
        if font_spec in tkfont.names():
            return tkfont.nametofont(font_spec)
        return tkfont.Font(font=font_spec)
    except tk.TclError:
        return None


def _measure_heading_width(heading_font: tkfont.Font | None, text: str, *, min_width: int, pad: int = 20) -> int:
    if heading_font is not None:
        try:
            return max(min_width, int(heading_font.measure(text)) + pad)
        except tk.TclError:
            pass
    return max(min_width, len(text) * 7 + pad)


def _prompt_add_cost_center(parent: tk.Misc, existing_codes: set[str]) -> UniformPolicyRow | None:
    dialog = tk.Toplevel(parent)
    dialog.title("Thêm phòng vào bảng đồng phục")
    dialog.transient(parent)
    dialog.columnconfigure(1, weight=1)

    fields = (
        ("cc_code", "Mã CC (*):"),
        ("name_jp", "Tên phòng ban (*):"),
        ("seq_no", "STT (No.):"),
        ("saisan_type", "採算区分:"),
        ("cost_type", "原価区分:"),
    )
    vars_map: dict[str, tk.StringVar] = {}
    for row_index, (key, label) in enumerate(fields):
        ttk.Label(dialog, text=label).grid(row=row_index, column=0, sticky="w", padx=12, pady=6)
        var = tk.StringVar(master=dialog)
        vars_map[key] = var
        entry = ttk.Entry(dialog, textvariable=var, width=30)
        entry.grid(row=row_index, column=1, sticky="ew", padx=(0, 12), pady=6)
        if row_index == 0:
            entry.focus_set()

    result: list[UniformPolicyRow] = []

    def confirm(_event: tk.Event | None = None) -> None:
        code = normalize_cc_code(vars_map["cc_code"].get())
        name = vars_map["name_jp"].get().strip()
        if not code:
            messagebox.showerror("Thiếu thông tin", "Vui lòng nhập mã CC hợp lệ.", parent=dialog)
            return
        if code in existing_codes:
            messagebox.showerror("Trùng mã phòng", f"Mã phòng {code} đã có trong bảng.", parent=dialog)
            return
        if not name:
            messagebox.showerror("Thiếu thông tin", "Vui lòng nhập tên phòng ban.", parent=dialog)
            return
        result.append(
            UniformPolicyRow(
                cc_code=code,
                name_jp=name,
                seq_no=vars_map["seq_no"].get().strip(),
                saisan_type=vars_map["saisan_type"].get().strip(),
                cost_type=vars_map["cost_type"].get().strip(),
                marks={spec.key: False for spec in _ITEM_SPECS},
            )
        )
        dialog.destroy()

    def cancel(_event: tk.Event | None = None) -> None:
        dialog.destroy()

    bar = ttk.Frame(dialog)
    bar.grid(row=len(fields), column=0, columnspan=2, sticky="e", padx=12, pady=12)
    ttk.Button(bar, text="Hủy", command=cancel).pack(side="right")
    ttk.Button(bar, text="Thêm", command=confirm).pack(side="right", padx=(0, 8))
    dialog.bind("<Return>", confirm)
    dialog.bind("<Escape>", cancel)
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    place_window_in_work_area(
        dialog,
        440,
        250,
        parent=parent,
        min_width=360,
        min_height=220,
        fit_content=True,
    )
    restore_grab = transfer_modal_grab(dialog, force=True)
    try:
        dialog.wait_window()
    finally:
        restore_grab()
    return result[0] if result else None


def _prompt_pick_option(parent: tk.Misc, title: str, prompt: str, options: list[str]) -> int | None:
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.columnconfigure(0, weight=1)

    prompt_lbl = ttk.Label(dialog, text=prompt, wraplength=410, justify="left")
    prompt_lbl.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
    selected = tk.StringVar(master=dialog, value=options[0] if options else "")
    combo = ttk.Combobox(dialog, textvariable=selected, values=options, state="readonly", width=44)
    combo.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
    combo.focus_set()

    chosen: list[int] = []

    def confirm(_event: tk.Event | None = None) -> None:
        index = combo.current()
        if index >= 0:
            chosen.append(index)
        dialog.destroy()

    def cancel(_event: tk.Event | None = None) -> None:
        dialog.destroy()

    bar = ttk.Frame(dialog)
    bar.grid(row=2, column=0, sticky="e", padx=12, pady=12)
    ttk.Button(bar, text="Hủy", command=cancel).pack(side="right")
    ttk.Button(bar, text="Áp dụng", command=confirm).pack(side="right", padx=(0, 8))
    bind_dynamic_wraplength(dialog, (prompt_lbl,), padding=24, min_wrap=260)
    dialog.bind("<Return>", confirm)
    dialog.bind("<Escape>", cancel)
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    place_window_in_work_area(
        dialog,
        440,
        160,
        parent=parent,
        min_width=360,
        min_height=145,
        fit_content=True,
    )
    restore_grab = transfer_modal_grab(dialog, force=True)
    try:
        dialog.wait_window()
    finally:
        restore_grab()
    return chosen[0] if chosen else None


def _prompt_edit_password(parent: tk.Misc) -> bool:
    """Prompt for the admin password required before editing or saving uniform policy."""
    dialog = tk.Toplevel(parent)
    dialog.title("Xác thực quyền chỉnh sửa")
    dialog.resizable(False, False)
    dialog.transient(parent)
    dialog.columnconfigure(0, weight=1)

    prompt_lbl = ttk.Label(
        dialog,
        text="Nhập mật khẩu quản trị để chỉnh sửa bảng quy định đồng phục:",
        wraplength=410,
        justify="left",
    )
    prompt_lbl.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
    password_var = tk.StringVar(master=dialog)
    entry = ttk.Entry(dialog, textvariable=password_var, show="*", width=42)
    entry.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
    entry.focus_set()

    verified = [False]

    def confirm(_event: tk.Event | None = None) -> None:
        if verify_uniform_policy_edit_password(password_var.get()):
            verified[0] = True
            dialog.destroy()
            return
        messagebox.showerror("Sai mật khẩu", "Mật khẩu không đúng. Vui lòng thử lại.", parent=dialog)
        password_var.set("")
        entry.focus_set()

    def cancel(_event: tk.Event | None = None) -> None:
        dialog.destroy()

    bar = ttk.Frame(dialog)
    bar.grid(row=2, column=0, sticky="e", padx=12, pady=12)
    ttk.Button(bar, text="Hủy", command=cancel).pack(side="right")
    ttk.Button(bar, text="Mở khóa", command=confirm).pack(side="right", padx=(0, 8))
    bind_dynamic_wraplength(dialog, (prompt_lbl,), padding=24, min_wrap=260)
    dialog.bind("<Return>", confirm)
    dialog.bind("<Escape>", cancel)
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    place_window_in_work_area(
        dialog,
        440,
        165,
        parent=parent,
        min_width=360,
        min_height=150,
        fit_content=True,
    )
    restore_grab = transfer_modal_grab(dialog, force=True)
    try:
        dialog.wait_window()
    finally:
        restore_grab()
    return verified[0]


def build_uniform_policy_editor(
    parent: tk.Misc,
    *,
    fiscal_year: int,
    project_root: str | os.PathLike[str],
    template_path: str | os.PathLike[str] | None,
    current_policy_path: str | os.PathLike[str] | None,
    on_saved: Callable[[str], None],
    on_deleted: Callable[[str], None] | None = None,
    shared_policy_path: str | os.PathLike[str] | None = None,
    on_published_lan: Callable[[str], None] | None = None,
    get_pinned_policy_path: Callable[[], str | None] | None = None,
    on_use_lan_default: Callable[[str], None] | None = None,
    on_lan_reloaded: Callable[[str], None] | None = None,
) -> tk.Toplevel:
    """Create and populate the per-FY uniform/cup entitlement window (locked read-only until unlocked)."""
    year = int(fiscal_year)
    canonical_path = default_uniform_policy_path(project_root, year)
    lan_target = (
        str(shared_policy_path).strip()
        if shared_policy_path is not None
        else (shared_uniform_policy_path(year, runtime_root=project_root) or "")
    )
    pinned_source = str(current_policy_path).strip() if current_policy_path else ""
    active_source = pinned_source

    def _same_policy_path(left: str, right: str) -> bool:
        if not left or not right:
            return False
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))

    def _format_file_mtime(path: str) -> str:
        if not path:
            return ""
        try:
            if not os.path.isfile(path):
                return ""
            return datetime.fromtimestamp(os.stat(path).st_mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            return ""

    def _current_pinned_path() -> str:
        if get_pinned_policy_path is not None:
            try:
                return str(get_pinned_policy_path() or "").strip()
            except Exception:
                return ""
        return pinned_source

    lan_mtime_text = _format_file_mtime(lan_target)
    if not active_source and lan_target and lan_mtime_text:
        active_source = lan_target
    if not active_source and os.path.isfile(canonical_path):
        active_source = canonical_path

    form_rows: list[UniformPolicyRow] = []
    form_error: str | None = None
    if template_path and os.path.exists(str(template_path)):
        try:
            form_rows = read_form_cost_centers(template_path)
        except Exception as exc:
            form_error = str(exc)
    form_cc_set = {row.cc_code for row in form_rows}

    existing_table: UniformPolicyTable | None = None
    load_error: str | None = None
    if active_source and os.path.isfile(active_source):
        try:
            existing_table = load_uniform_policy_table(active_source)
        except Exception as exc:
            load_error = str(exc)

    if form_rows:
        table, added_list, removed_list = sync_policy_with_form(existing_table, form_rows)
    elif existing_table is not None:
        table = existing_table
        added_list, removed_list = [], []
    else:
        table = UniformPolicyTable()
        added_list, removed_list = [], []

    new_unconfigured: set[str] = set(added_list)
    outside_form: set[str] = set(removed_list)
    modified_ccs: set[str] = set()
    dirty = False
    unlocked = False

    editor = tk.Toplevel(parent)
    editor.title(f"Quy định đồng phục & cốc xếp - FY{year}")
    editor.transient(parent)
    enable_window_minmax_buttons(editor)
    editor.lift()
    editor.focus_force()

    container = ttk.Frame(editor, padding=10)
    container.pack(fill="both", expand=True)

    header_bar = ttk.Frame(container)
    header_bar.pack(side="top", fill="x")
    header_bar.columnconfigure(0, weight=1)

    def _format_path_text() -> str:
        source_display = active_source if active_source else "(chưa có tệp)"
        pinned = _current_pinned_path()
        if pinned and (not lan_target or not _same_policy_path(pinned, lan_target)):
            badge = " [Đang ghim bản cục bộ]"
        elif lan_target and active_source and _same_policy_path(active_source, lan_target):
            badge = f" [Tự động theo LAN · {lan_mtime_text}]" if lan_mtime_text else " [Tự động theo LAN]"
        elif active_source:
            badge = " [Tự động cục bộ]"
        else:
            badge = ""
        lan_suffix = f" (cập nhật {lan_mtime_text})" if lan_mtime_text else ""
        lan_display = f"\nLAN dùng chung FY{year}: {lan_target}{lan_suffix}" if lan_target else ""
        return f"Nguồn đang nạp FY{year}: {source_display}{badge}{lan_display}"

    path_var = tk.StringVar(master=editor, value=_format_path_text())
    path_lbl = ttk.Label(header_bar, textvariable=path_var, font=("Segoe UI", 9, "bold"), justify="left", wraplength=820)
    path_lbl.grid(row=0, column=0, sticky="ew")
    lock_frame = ttk.Frame(header_bar)
    lock_frame.grid(row=0, column=1, sticky="ne", padx=(12, 0))
    lock_status_lbl = ttk.Label(
        lock_frame,
        text="[Chỉ xem - Đã khóa]",
        foreground="#9A3412",
        font=("Segoe UI", 9, "bold"),
    )
    lock_status_lbl.pack(side="left", padx=(0, 6))

    refresh_path_wrap: Callable[[], None] = lambda: None

    def _ensure_unlocked() -> bool:
        nonlocal unlocked
        if unlocked:
            return True
        if not _prompt_edit_password(editor):
            return False
        unlocked = True
        lock_status_lbl.configure(text="[Đã mở khóa chỉnh sửa]", foreground="#0F5132")
        unlock_btn.configure(text="Đã mở khóa", state="disabled")
        refresh_path_wrap()
        return True

    unlock_btn = ttk.Button(lock_frame, text="Mở khóa sửa...", command=_ensure_unlocked)
    unlock_btn.pack(side="left")

    summary_var = tk.StringVar(master=editor)
    summary_lbl = ttk.Label(container, textvariable=summary_var, foreground="#334155", justify="left", wraplength=960)
    summary_lbl.pack(side="top", anchor="w", fill="x", pady=(4, 6))

    toolbar = ttk.Frame(container)
    toolbar.pack(side="top", fill="x", pady=(0, 8))
    toolbar_row1 = ttk.Frame(toolbar)
    toolbar_row1.pack(side="top", fill="x", pady=(0, 4))
    toolbar_row2 = ttk.Frame(toolbar)
    toolbar_row2.pack(side="top", fill="x")

    filter_frame = ttk.Frame(toolbar_row1)
    filter_frame.pack(side="right")
    ttk.Label(filter_frame, text="Tìm CC/tên:").pack(side="left", padx=(0, 4))
    search_var = tk.StringVar(master=editor)
    search_entry = ttk.Entry(filter_frame, textvariable=search_var, width=22)
    search_entry.pack(side="left")

    # Retain explicit references on the Toplevel so Python GC never clears displayed StringVars.
    editor._path_var = path_var  # type: ignore[attr-defined]
    editor._tk_vars = (path_var, summary_var, search_var)  # type: ignore[attr-defined]

    # Pack bottom bar and hint before tree_frame so actions stay visible at reduced heights.
    bottom = ttk.Frame(container)
    bottom.pack(side="bottom", fill="x")

    hint_text = (
        f"Mặc định bảng mở ở chế độ chỉ xem; nhập mật khẩu quản trị khi bấm sửa/lưu. "
        f"Bấm vào ô trong 18 cột đồng phục để bật/tắt 〇. Dùng 'Xuất lên LAN' để toàn bộ máy cùng tự động nhận bản FY{year} "
        f"(ưu tiên LAN trước bản cục bộ {canonical_path}). Để ngừng áp dụng 1 mục hiện có, dùng 'Bỏ tick cả cột...'."
    )
    hint_lbl = ttk.Label(
        container,
        text=hint_text,
        wraplength=960,
        justify="left",
        foreground="#475569",
        font=("Segoe UI", 8),
    )
    hint_lbl.pack(side="bottom", anchor="w", fill="x", pady=(6, 8))

    refresh_path_wrap = bind_dynamic_wraplength(
        header_bar,
        (path_lbl,),
        padding=16,
        min_wrap=260,
        extra_padding_fn=lock_frame.winfo_reqwidth,
    )
    bind_dynamic_wraplength(container, (summary_lbl, hint_lbl), padding=24, min_wrap=320)

    tree_frame = ttk.Frame(container)
    tree_frame.pack(side="top", fill="both", expand=True)
    tree_frame.columnconfigure(0, weight=1)
    tree_frame.rowconfigure(0, weight=1)

    style: ttk.Style | None = None
    try:
        style = ttk.Style(editor)
        style.configure("UniformPolicy.Treeview.Heading", padding=(6, 4))
    except tk.TclError:
        style = None
    heading_font = _resolve_heading_font(style)

    column_ids = [col[0] for col in _FIXED_COLUMNS] + [spec.key for spec in _ITEM_SPECS]
    tree = ttk.Treeview(
        tree_frame,
        columns=column_ids,
        show="headings",
        selectmode="extended",
        style="UniformPolicy.Treeview",
    )
    for col_id, heading, width, anchor in _FIXED_COLUMNS:
        col_width = _measure_heading_width(heading_font, heading, min_width=width, pad=18)
        tree.heading(col_id, text=heading)
        tree.column(col_id, width=col_width, minwidth=44, anchor=anchor, stretch=False)
    for spec in _ITEM_SPECS:
        display_heading = _ITEM_DISPLAY_LABELS.get(spec.key, spec.header)
        col_width = _measure_heading_width(heading_font, display_heading, min_width=68, pad=20)
        tree.heading(spec.key, text=display_heading, anchor="center")
        tree.column(spec.key, width=col_width, minwidth=64, anchor="center", stretch=False)

    y_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    x_scroll = ttk.Scrollbar(tree_frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
    tree.grid(row=0, column=0, sticky="nsew")
    y_scroll.grid(row=0, column=1, sticky="ns")
    x_scroll.grid(row=1, column=0, sticky="ew")

    tree.tag_configure("new_from_form", background="#FFF4CC")
    tree.tag_configure("outside_form", background="#ECEFF1", foreground="#546E7A")
    tree.tag_configure("modified", background="#E8F5E9")

    def _row_by_cc(cc_code: str) -> UniformPolicyRow | None:
        for item in table.rows:
            if item.cc_code == cc_code:
                return item
        return None

    def _status_label(cc_code: str) -> str:
        if cc_code in new_unconfigured:
            return "Mới từ FORM"
        if cc_code in outside_form:
            return "Ngoài FORM"
        if cc_code in modified_ccs:
            return "Đã sửa"
        return "Đã lưu"

    def _row_values(row: UniformPolicyRow) -> tuple[str, ...]:
        return (
            _status_label(row.cc_code),
            row.cc_code,
            row.name_jp,
            row.seq_no,
            *("〇" if row.marks.get(spec.key, False) else "" for spec in _ITEM_SPECS),
        )

    def _row_tags(cc_code: str) -> tuple[str, ...]:
        if cc_code in new_unconfigured:
            return ("new_from_form",)
        if cc_code in outside_form:
            return ("outside_form",)
        if cc_code in modified_ccs:
            return ("modified",)
        return ()

    def _update_summary() -> None:
        total = len(table.rows)
        new_count = sum(1 for row in table.rows if row.cc_code in new_unconfigured)
        out_count = sum(1 for row in table.rows if row.cc_code in outside_form)
        saved_count = total - new_count
        extra_note = f" • Giữ nguyên {len(table.extra_columns)} cột phụ ngoài 18 mục chuẩn" if table.extra_columns else ""
        source_note = (
            " • Chưa có file FY này (hãy bấm 'Kế thừa năm trước' để kéo dấu 〇 cũ)."
            if existing_table is None and not dirty
            else ""
        )
        summary_var.set(
            f"Tổng: {total} phòng • Đã cấu hình: {saved_count} • Mới từ FORM: {new_count} • Ngoài FORM: {out_count}"
            f"{extra_note}{source_note}"
        )

    def _refresh_tree() -> None:
        selected = set(tree.selection())
        query = search_var.get().strip().casefold()
        tree.delete(*tree.get_children())
        ordered = sorted(
            table.rows,
            key=lambda row: (0 if row.cc_code in new_unconfigured else 1, row.cc_code),
        )
        for row in ordered:
            if query and query not in row.cc_code.casefold() and query not in row.name_jp.casefold():
                continue
            tree.insert("", "end", iid=row.cc_code, values=_row_values(row), tags=_row_tags(row.cc_code))
        restored = [iid for iid in selected if tree.exists(iid)]
        if restored:
            tree.selection_set(restored)
        _update_summary()

    def _apply_policy_source(source_table: UniformPolicyTable, label: str) -> None:
        nonlocal table, new_unconfigured, outside_form, modified_ccs, dirty
        if form_rows:
            merged, added_ccs, removed_ccs = sync_policy_with_form(source_table, form_rows)
            table = merged
            new_unconfigured = set(added_ccs)
            outside_form = set(removed_ccs)
        else:
            table = source_table
            new_unconfigured = set()
            outside_form = set()
        modified_ccs = {row.cc_code for row in table.rows if row.cc_code not in new_unconfigured}
        dirty = True
        _refresh_tree()
        messagebox.showinfo(
            "Đã nạp dữ liệu",
            f"Đã nạp dấu 〇 từ {label}.\n"
            f"- Phòng khớp/đã có dấu: {len(table.rows) - len(new_unconfigured)}\n"
            f"- Phòng mới từ FORM cần rà soát: {len(new_unconfigured)}\n"
            f"- Phòng không còn trong FORM: {len(outside_form)}\n\n"
            "Hãy rà soát rồi bấm Lưu để ghi vào tệp của FY này.",
            parent=editor,
        )

    def inherit_previous() -> None:
        found = find_previous_uniform_policy(project_root, year)
        if not found:
            messagebox.showwarning(
                "Không tìm thấy năm trước",
                f"Không tìm thấy bảng đồng phục hợp lệ nào trước FY{year}. "
                "Bạn có thể dùng 'Nạp từ Excel...' hoặc tick trực tiếp trên bảng.",
                parent=editor,
            )
            return
        prev_fy, prev_path = found
        try:
            source_table = load_uniform_policy_table(prev_path)
        except Exception as exc:
            messagebox.showerror("Lỗi đọc tệp", f"Không đọc được bảng FY{prev_fy}: {exc}", parent=editor)
            return
        _apply_policy_source(source_table, f"FY{prev_fy} ({os.path.basename(prev_path)})")

    def import_from_excel() -> None:
        chosen = filedialog.askopenfilename(
            parent=editor,
            title="Chọn file Excel chứa sheet 原価センタ (18 cột đồng phục)",
            filetypes=[("Excel Workbook", "*.xlsx")],
        )
        if not chosen:
            return
        try:
            source_table = load_uniform_policy_table(chosen)
        except Exception as exc:
            messagebox.showerror("Lỗi đọc tệp", str(exc), parent=editor)
            return
        _apply_policy_source(source_table, os.path.basename(chosen))

    def sync_from_form() -> None:
        nonlocal form_rows, form_cc_set, table, new_unconfigured, outside_form, dirty
        if not template_path or not os.path.exists(str(template_path)):
            messagebox.showerror("Thiếu FORM", "Chưa chọn tệp hoặc thư mục mẫu FORM hợp lệ.", parent=editor)
            return
        try:
            form_rows = read_form_cost_centers(template_path)
        except Exception as exc:
            messagebox.showerror("Lỗi đọc FORM", str(exc), parent=editor)
            return
        form_cc_set = {row.cc_code for row in form_rows}
        configured_only = UniformPolicyTable(
            rows=[row for row in table.rows if row.cc_code not in new_unconfigured],
            extra_columns=list(table.extra_columns),
            source_path=table.source_path,
        )
        table, added_ccs, removed_ccs = sync_policy_with_form(configured_only, form_rows)
        new_unconfigured = set(added_ccs)
        outside_form = set(removed_ccs)
        dirty = True
        _refresh_tree()

    def add_room() -> None:
        nonlocal dirty
        existing_codes = {row.cc_code for row in table.rows}
        created = _prompt_add_cost_center(editor, existing_codes)
        if created is None:
            return
        created.extra_values = {col: "" for col in table.extra_columns}
        table.rows.append(created)
        if form_cc_set and created.cc_code not in form_cc_set:
            outside_form.add(created.cc_code)
        modified_ccs.add(created.cc_code)
        dirty = True
        _refresh_tree()
        if tree.exists(created.cc_code):
            tree.selection_set(created.cc_code)
            tree.see(created.cc_code)

    def delete_selected_rooms() -> None:
        nonlocal dirty
        selected = list(tree.selection())
        if not selected:
            messagebox.showinfo("Chưa chọn phòng", "Hãy chọn ít nhất một dòng phòng để xóa.", parent=editor)
            return
        if not messagebox.askyesno(
            "Xác nhận xóa phòng",
            f"Xóa {len(selected)} phòng đã chọn khỏi bảng FY{year}?\n"
            "(Nếu phòng vẫn có trong FORM, khi chạy phần mềm sẽ cảnh báo và bỏ qua riêng phần đồng phục của phòng đó.)",
            parent=editor,
        ):
            return
        drop = set(selected)
        table.rows = [row for row in table.rows if row.cc_code not in drop]
        new_unconfigured.difference_update(drop)
        outside_form.difference_update(drop)
        modified_ccs.difference_update(drop)
        dirty = True
        _refresh_tree()

    def remove_outside_form_rooms() -> None:
        nonlocal dirty
        if not outside_form:
            messagebox.showinfo("Không có phòng dư", "Không có phòng nào nằm ngoài FORM hiện tại.", parent=editor)
            return
        count = len(outside_form)
        table.rows = [row for row in table.rows if row.cc_code not in outside_form]
        modified_ccs.difference_update(outside_form)
        outside_form.clear()
        dirty = True
        _refresh_tree()
        messagebox.showinfo("Đã gỡ", f"Đã gỡ {count} phòng không còn trong FORM.", parent=editor)

    def copy_marks_from_room() -> None:
        nonlocal dirty
        selected = list(tree.selection())
        if not selected:
            messagebox.showinfo("Chưa chọn phòng đích", "Hãy chọn phòng muốn dán dấu 〇 trước.", parent=editor)
            return
        source_options = [f"{row.cc_code} - {row.name_jp}" for row in table.rows]
        if not source_options:
            return
        chosen_idx = _prompt_pick_option(
            editor,
            "Sao chép dấu 〇 từ phòng khác",
            f"Chọn phòng nguồn để sao chép 18 mục đồng phục sang {len(selected)} phòng đã chọn:",
            source_options,
        )
        if chosen_idx is None:
            return
        template_row = table.rows[chosen_idx]
        for cc_code in selected:
            target_row = _row_by_cc(cc_code)
            if target_row is None:
                continue
            target_row.marks = dict(template_row.marks)
            new_unconfigured.discard(cc_code)
            modified_ccs.add(cc_code)
        dirty = True
        _refresh_tree()

    def clear_entire_column() -> None:
        nonlocal dirty
        labels = [spec.header for spec in _ITEM_SPECS]
        chosen_idx = _prompt_pick_option(
            editor,
            "Bỏ tick 〇 cả cột",
            "Chọn mục đồng phục muốn tắt (bỏ toàn bộ dấu 〇 trong FY này):",
            labels,
        )
        if chosen_idx is None:
            return
        spec = _ITEM_SPECS[chosen_idx]
        if not messagebox.askyesno(
            "Xác nhận bỏ tick cả cột",
            f"Bỏ dấu 〇 ở cột '{spec.header}' cho toàn bộ {len(table.rows)} phòng của FY{year}?",
            parent=editor,
        ):
            return
        for row in table.rows:
            if row.marks.get(spec.key):
                row.marks[spec.key] = False
                modified_ccs.add(row.cc_code)
        dirty = True
        _refresh_tree()

    def _on_tree_click(event: tk.Event) -> None:
        nonlocal dirty
        if reloading_lan:
            return
        region = tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        row_id = tree.identify_row(event.y)
        col_ref = tree.identify_column(event.x)
        if not row_id or not col_ref.startswith("#"):
            return
        col_index = int(col_ref[1:]) - 1
        if col_index < len(_FIXED_COLUMNS) or col_index >= len(column_ids):
            return
        if not _ensure_unlocked():
            return
        item_key = column_ids[col_index]
        row = _row_by_cc(row_id)
        if row is None:
            return
        row.marks[item_key] = not bool(row.marks.get(item_key, False))
        new_unconfigured.discard(row_id)
        modified_ccs.add(row_id)
        dirty = True
        tree.item(row_id, values=_row_values(row), tags=_row_tags(row_id))
        _update_summary()

    def _guarded(action: Callable[[], None]) -> Callable[[], None]:
        def wrapped() -> None:
            if reloading_lan:
                return
            if _ensure_unlocked():
                action()
        return wrapped

    for text, command in (
        ("Kế thừa năm trước", inherit_previous),
        ("Nạp từ Excel...", import_from_excel),
        ("Đồng bộ FORM", sync_from_form),
    ):
        ttk.Button(toolbar_row1, text=text, command=_guarded(command)).pack(side="left", padx=(0, 6))

    for text, command in (
        ("Thêm phòng", add_room),
        ("Sao chép dấu 〇...", copy_marks_from_room),
        ("Xóa phòng", delete_selected_rooms),
        ("Gỡ ngoài FORM", remove_outside_form_rooms),
        ("Bỏ tick cả cột...", clear_entire_column),
    ):
        ttk.Button(toolbar_row2, text=text, command=_guarded(command)).pack(side="left", padx=(0, 6))

    reloading_lan = False
    reload_lan_btn: ttk.Button

    def _finish_reload_from_lan(
        loaded_table: UniformPolicyTable | None,
        mtime_text: str,
        error: Exception | None,
    ) -> None:
        nonlocal reloading_lan, table, existing_table, active_source, lan_mtime_text
        nonlocal new_unconfigured, outside_form, modified_ccs, dirty, pinned_source
        reloading_lan = False
        try:
            if not editor.winfo_exists():
                return
        except tk.TclError:
            return
        reload_lan_btn.configure(state="normal", text="Tải lại từ LAN")
        if error is not None or loaded_table is None:
            messagebox.showerror(
                "Không tải được từ LAN",
                f"Không thể đọc bảng quy định đồng phục từ LAN:\n{lan_target}\n\nChi tiết: {error}",
                parent=editor,
            )
            return

        if form_rows:
            merged, added_ccs, removed_ccs = sync_policy_with_form(loaded_table, form_rows)
            table = merged
            new_unconfigured = set(added_ccs)
            outside_form = set(removed_ccs)
        else:
            table = loaded_table
            new_unconfigured = set()
            outside_form = set()
        existing_table = loaded_table
        active_source = lan_target
        lan_mtime_text = mtime_text
        modified_ccs.clear()
        dirty = False
        path_var.set(_format_path_text())
        refresh_path_wrap()
        _refresh_tree()

        pinned = _current_pinned_path()
        if pinned and not _same_policy_path(pinned, lan_target):
            updated_note = f" (cập nhật {mtime_text})" if mtime_text else ""
            unpin = messagebox.askyesno(
                "Bỏ ghim bản cục bộ?",
                f"Đã tải bản mới nhất FY{year} từ LAN ({len(loaded_table.rows)} phòng{updated_note}).\n\n"
                f"Dự án hiện vẫn đang ghim tệp:\n{pinned}\n\n"
                "Bạn có muốn bỏ ghim bản cục bộ để lần chạy tính toán dùng đúng bản dùng chung trên LAN luôn không?",
                parent=editor,
            )
            if unpin:
                try:
                    if on_use_lan_default is not None:
                        on_use_lan_default(lan_target)
                    pinned_source = ""
                except Exception as exc:
                    messagebox.showerror(
                        "Không thể bỏ ghim bản cục bộ",
                        f"Không lưu được cấu hình dùng bản LAN mặc định:\n{exc}",
                        parent=editor,
                    )
                path_var.set(_format_path_text())
                refresh_path_wrap()
            return

        if on_lan_reloaded is not None:
            on_lan_reloaded(lan_target)
        updated_note = f", cập nhật {mtime_text}" if mtime_text else ""
        messagebox.showinfo(
            "Đã tải lại từ LAN",
            f"Đã tải bản mới nhất FY{year} từ LAN ({len(loaded_table.rows)} phòng{updated_note}).",
            parent=editor,
        )

    def reload_from_lan() -> None:
        nonlocal reloading_lan
        if not lan_target or reloading_lan:
            return
        if dirty:
            discard = messagebox.askyesno(
                "Thay đổi chưa lưu",
                "Bảng hiện tại có thay đổi chưa lưu.\n"
                "Tải lại bản mới nhất từ LAN sẽ bỏ các thay đổi chưa lưu đó.\n\n"
                "Bạn có chắc muốn tiếp tục không?",
                parent=editor,
            )
            if not discard:
                return
        reloading_lan = True
        reload_lan_btn.configure(state="disabled", text="Đang tải LAN...")
        result_queue: queue.Queue[tuple[UniformPolicyTable | None, str, Exception | None]] = queue.Queue(maxsize=1)

        def worker() -> None:
            loaded: UniformPolicyTable | None = None
            mtime_text = ""
            err: Exception | None = None
            try:
                if not os.path.isfile(lan_target):
                    raise FileNotFoundError(f"Chưa tìm thấy tệp đồng phục dùng chung trên LAN: {lan_target}")
                loaded = load_uniform_policy_table(lan_target)
                mtime_text = _format_file_mtime(lan_target)
            except (OSError, PermissionError, ValueError, zipfile.BadZipFile, InvalidFileException, KeyError) as exc:
                err = exc
            except Exception as exc:
                err = exc
            finally:
                result_queue.put((loaded, mtime_text, err))

        def _poll_reload() -> None:
            try:
                if not editor.winfo_exists():
                    return
            except tk.TclError:
                return
            try:
                loaded, mtime_text, err = result_queue.get_nowait()
            except queue.Empty:
                try:
                    editor.after(20, _poll_reload)
                except tk.TclError:
                    pass
                return
            _finish_reload_from_lan(loaded, mtime_text, err)

        thread = threading.Thread(target=worker, daemon=True)
        editor._reload_lan_thread = thread  # type: ignore[attr-defined]
        thread.start()
        editor.after(20, _poll_reload)

    reload_lan_btn = ttk.Button(toolbar_row2, text="Tải lại từ LAN", command=reload_from_lan)
    if not lan_target:
        reload_lan_btn.configure(state="disabled")
    reload_lan_btn.pack(side="right")

    restore_grab: Callable[[], None] = lambda: None

    def request_close() -> None:
        if dirty:
            discard = messagebox.askyesno(
                "Thay đổi chưa lưu",
                "Bạn có thay đổi chưa lưu trong bảng quy định đồng phục.\n"
                "Bạn có chắc muốn đóng mà không lưu không?",
                parent=editor,
            )
            if not discard:
                return
        restore_grab()
        if editor.winfo_exists():
            editor.destroy()

    editor._request_close = request_close  # type: ignore[attr-defined]
    editor.protocol("WM_DELETE_WINDOW", request_close)

    def open_in_excel() -> None:
        target_to_open = ""
        for candidate in (active_source, lan_target, canonical_path):
            if not candidate:
                continue
            try:
                if os.path.isfile(candidate):
                    target_to_open = candidate
                    break
            except OSError:
                continue
        if not target_to_open:
            messagebox.showinfo("Chưa có tệp", "Hãy bấm Lưu cục bộ hoặc Xuất lên LAN trước khi mở bằng Excel.", parent=editor)
            return
        try:
            os.startfile(target_to_open)  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("Không mở được tệp", str(exc), parent=editor)

    def delete_year_policy() -> None:
        nonlocal active_source, pinned_source, existing_table, dirty, modified_ccs
        if reloading_lan or not _ensure_unlocked():
            return
        if not os.path.isfile(canonical_path):
            messagebox.showinfo("Chưa có tệp", f"Chưa có tệp cấu hình cục bộ cho FY{year}.", parent=editor)
            return
        if not messagebox.askyesno(
            "Xóa bản cấu hình cục bộ",
            f"Xóa tệp cấu hình đồng phục cục bộ của FY{year}?\n{canonical_path}\n\n"
            "Bản dùng chung trên LAN và các năm tài chính khác không bị ảnh hưởng.",
            parent=editor,
        ):
            return
        canonical_norm = os.path.normcase(os.path.realpath(canonical_path))
        active_norm = os.path.normcase(os.path.realpath(active_source)) if active_source else ""
        try:
            os.remove(canonical_path)
        except OSError as exc:
            messagebox.showerror("Không xóa được tệp", str(exc), parent=editor)
            return
        if active_norm and active_norm == canonical_norm:
            active_source = ""
        if pinned_source and os.path.normcase(os.path.realpath(pinned_source)) == canonical_norm:
            pinned_source = ""
        existing_table = None
        modified_ccs.clear()
        dirty = False
        if on_deleted is not None:
            on_deleted(canonical_path)
        path_var.set(_format_path_text())
        refresh_path_wrap()
        if form_rows:
            sync_from_form()
            dirty = False
            _update_summary()
        else:
            table.rows.clear()
            _refresh_tree()

    def _prepare_payload_for_save(target_path: str) -> UniformPolicyTable | None:
        rows_to_save = list(table.rows)
        untouched_new = [row for row in table.rows if row.cc_code in new_unconfigured and not row.has_any_mark()]
        if untouched_new:
            preview = ", ".join(row.cc_code for row in untouched_new[:8])
            if len(untouched_new) > 8:
                preview += f" (+{len(untouched_new) - 8})"
            choice = messagebox.askyesnocancel(
                "Phòng mới chưa tick mục 〇",
                f"Có {len(untouched_new)} phòng mới từ FORM chưa tick mục nào: {preview}.\n\n"
                "- Chọn Có: lưu các phòng này là 'không hưởng đồng phục/cốc xếp'.\n"
                "- Chọn Không: chỉ lưu các phòng đã cấu hình (khi chạy sẽ cảnh báo và bỏ qua riêng các phòng mới này).\n"
                "- Chọn Hủy: quay lại bảng để tick bổ sung.",
                parent=editor,
            )
            if choice is None:
                return None
            if choice is False:
                skip_codes = {row.cc_code for row in untouched_new}
                rows_to_save = [row for row in table.rows if row.cc_code not in skip_codes]

        if not rows_to_save:
            messagebox.showwarning(
                "Chưa có phòng để lưu",
                "Cần có ít nhất 1 phòng đã cấu hình (hãy bấm 'Kế thừa năm trước' hoặc tick trực tiếp trên bảng).",
                parent=editor,
            )
            return None

        return UniformPolicyTable(
            rows=rows_to_save,
            extra_columns=list(table.extra_columns),
            source_path=target_path,
        )

    def save_local_and_close() -> None:
        nonlocal dirty
        if reloading_lan or not _ensure_unlocked():
            return
        payload = _prepare_payload_for_save(canonical_path)
        if payload is None:
            return
        try:
            saved_path = save_uniform_policy_table(canonical_path, payload)
        except Exception as exc:
            messagebox.showerror("Lỗi lưu bảng đồng phục", str(exc), parent=editor)
            return
        dirty = False
        on_saved(saved_path)
        share_hint = "\n\nLưu ý: tệp này chỉ lưu cục bộ trên máy này. Bấm 'Xuất lên LAN' để chia sẻ cho mọi người." if lan_target else ""
        messagebox.showinfo(
            "Đã lưu bản cục bộ",
            f"Đã lưu {len(payload.rows)} phòng cho FY{year} tại:\n{saved_path}{share_hint}",
            parent=editor,
        )
        restore_grab()
        editor.destroy()

    def publish_to_lan_and_close() -> None:
        nonlocal dirty
        if reloading_lan:
            return
        if not lan_target:
            messagebox.showwarning("Chưa cấu hình LAN", "Chưa xác định được thư mục shared_policy trên LAN.", parent=editor)
            return
        if not _ensure_unlocked():
            return
        payload = _prepare_payload_for_save(lan_target)
        if payload is None:
            return
        if not messagebox.askyesno(
            "Xuất quy định đồng phục lên LAN",
            f"Xuất {len(payload.rows)} phòng của FY{year} lên thư mục LAN dùng chung?\n{lan_target}\n\n"
            "Toàn bộ máy sử dụng chương trình (khi không trỏ file riêng) sẽ tự động ưu tiên dùng bản này.",
            parent=editor,
        ):
            return
        try:
            published_path = save_uniform_policy_table(lan_target, payload)
        except PermissionError as exc:
            messagebox.showerror(
                "Không ghi được lên LAN",
                f"Bị từ chối ghi tệp trên LAN:\n{lan_target}\n\n"
                f"Hãy kiểm tra xem có máy nào đang mở tệp này bằng Microsoft Excel hoặc thiếu quyền ghi thư mục.\nChi tiết: {exc}",
                parent=editor,
            )
            return
        except Exception as exc:
            messagebox.showerror("Lỗi xuất bảng đồng phục lên LAN", str(exc), parent=editor)
            return
        dirty = False
        if on_published_lan is not None:
            on_published_lan(published_path)
        else:
            on_saved(published_path)
        messagebox.showinfo(
            "Đã xuất lên LAN dùng chung",
            f"Đã xuất {len(payload.rows)} phòng cho FY{year} tới:\n{published_path}",
            parent=editor,
        )
        restore_grab()
        editor.destroy()

    ttk.Button(bottom, text="Mở bằng Excel", command=open_in_excel).pack(side="left", padx=(0, 6))
    ttk.Button(bottom, text=f"Xóa bản cục bộ FY{year}", command=delete_year_policy).pack(side="left")
    ttk.Button(bottom, text="Hủy", command=request_close).pack(side="right")
    publish_btn = ttk.Button(
        bottom,
        text="Xuất lên LAN",
        style="Primary.TButton" if lan_target else "TButton",
        command=publish_to_lan_and_close,
    )
    if not lan_target:
        publish_btn.configure(state="disabled")
    publish_btn.pack(side="right", padx=(0, 8))
    ttk.Button(
        bottom,
        text="Lưu cục bộ",
        style="TButton" if lan_target else "Primary.TButton",
        command=save_local_and_close,
    ).pack(side="right", padx=(0, 8))

    tree.bind("<Button-1>", _on_tree_click)
    search_var.trace_add("write", lambda *_args: _refresh_tree())
    _refresh_tree()
    place_window_in_work_area(editor, 1220, 680, parent=parent, min_width=860, min_height=460)
    restore_grab = transfer_modal_grab(editor, force=False)

    if load_error:
        messagebox.showwarning(
            "Cảnh báo tệp hiện tại",
            f"Không nạp được tệp đồng phục hiện tại ({os.path.basename(active_source)}):\n{load_error}",
            parent=editor,
        )
    elif form_error and not table.rows:
        messagebox.showwarning(
            "Không đọc được FORM",
            f"Chưa nạp được danh sách phòng từ FORM:\n{form_error}",
            parent=editor,
        )

    return editor
