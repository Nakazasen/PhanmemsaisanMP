"""Windows that order output cost rows and source files.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from src.services.i18n import t
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    enable_window_minmax_buttons,
    place_window_in_work_area,
    transfer_modal_grab,
)
from src.utils.source_manifest import (
    CATEGORY_DISPLAY_NAMES,
    DEFAULT_DESCRIPTIONS,
    MANIFEST_COLUMNS,
    read_source_manifest,
    write_source_manifest_xlsx,
)


class RowOrderEditorsMixin:
    def _open_cost_row_ordering_dialog(self, workbook_path: str):
        if self._focus_existing_editor("_output_cost_row_order_editor"):
            return
        from src.engine.output_cost_row_ordering import (
            OutputCostRowOrderError,
            has_saved_cost_row_order,
            read_cost_rows,
            reorder_row_ids_by_delta,
            reorder_row_ids_by_drop,
            reset_cost_row_order,
            save_cost_row_order,
        )

        from src.utils.template_resolver import read_workbook_cc_code

        cc_code = read_workbook_cc_code(workbook_path, fallback_filename=True)
        if not cc_code:
            messagebox.showerror(
                t("output_cost_row_order_title"),
                t("output_cost_row_order_invalid_file"),
            )
            return
        try:
            rows = read_cost_rows(workbook_path, cc_code)
            has_override = has_saved_cost_row_order(workbook_path, cc_code)
        except (OutputCostRowOrderError, OSError, ValueError) as exc:
            messagebox.showerror(
                t("output_cost_row_order_title"),
                t("output_cost_row_order_error", error=str(exc)),
            )
            return
        if not rows:
            messagebox.showwarning(
                t("output_cost_row_order_title"),
                t("output_cost_row_order_error", error="Không có dòng chi phí để sắp xếp."),
            )
            return

        editor = tk.Toplevel(self.root)
        editor.title(f"{t('output_cost_row_order_title')} - {cc_code}")
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)
        editor.lift()
        editor.focus_force()
        close_editor_base = self._register_singleton_editor("_output_cost_row_order_editor", editor)
        frame = ttk.Frame(editor, padding=12)
        frame.pack(fill="both", expand=True)
        hint_lbl = ttk.Label(frame, text=t("output_cost_row_order_hint"), wraplength=900, justify="left")
        hint_lbl.pack(side="top", anchor="w", fill="x", pady=(0, 6))

        override_banner = ttk.Label(
            frame,
            text=t("output_cost_row_order_override_banner"),
            foreground="#8A4B08",
            wraplength=900,
            justify="left",
        )
        if has_override:
            override_banner.pack(side="top", anchor="w", fill="x", pady=(0, 6))
        bind_dynamic_wraplength(frame, (hint_lbl, override_banner), padding=24, min_wrap=280)

        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))

        tree_frame = ttk.Frame(frame)
        tree_frame.pack(side="top", fill="both", expand=True)
        tree = ttk.Treeview(
            tree_frame,
            columns=("no", "kind", "account", "description"),
            show="headings",
            height=10,
            selectmode="extended",
        )
        def _measure_description_width(items) -> int:
            try:
                from tkinter import font as tkfont

                style_font = ttk.Style(editor).lookup("Treeview", "font") or "TkDefaultFont"
                font_obj = (
                    tkfont.nametofont(style_font)
                    if style_font in tkfont.names(editor)
                    else tkfont.Font(root=editor, font=style_font)
                )
                max_px = max((font_obj.measure(str(row.description or "")) for row in items), default=320)
                return max(560, min(1800, max_px + 36))
            except tk.TclError:
                max_len = max((len(str(row.description or "")) for row in items), default=40)
                return max(560, min(1800, max_len * 12 + 48))

        desc_width = _measure_description_width(rows)
        for column, title, width, minwidth in (
            ("no", "#", 52, 42),
            ("kind", t("output_cost_row_order_col_kind"), 135, 100),
            ("account", t("col_account_code"), 145, 110),
            ("description", t("col_item_name"), desc_width, 300),
        ):
            tree.heading(column, text=title)
            tree.column(column, width=width, minwidth=minwidth, anchor="w", stretch=False)
        tree.grid(row=0, column=0, sticky="nsew")

        vertical_scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=tree.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        tree.configure(
            yscrollcommand=vertical_scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        ordered_rows = list(rows)
        drag_state: dict[str, object] = {
            "ids": [],
            "clicked": None,
            "start_y": 0,
            "last_y": 0,
            "moved": False,
            "deferred_single_select": False,
            "scroll_dir": 0,
            "scroll_job": None,
        }
        edge_margin = 28

        def cancel_auto_scroll():
            job = drag_state.get("scroll_job")
            if job is not None:
                try:
                    editor.after_cancel(job)
                except tk.TclError:
                    pass
                drag_state["scroll_job"] = None
            drag_state["scroll_dir"] = 0

        def reset_drag_state():
            cancel_auto_scroll()
            drag_state["ids"] = []
            drag_state["clicked"] = None
            drag_state["moved"] = False
            drag_state["deferred_single_select"] = False

        def close_editor():
            reset_drag_state()
            close_editor_base()

        editor.protocol("WM_DELETE_WINDOW", close_editor)
        editor.bind(
            "<Destroy>",
            lambda event: cancel_auto_scroll() if event.widget is editor else None,
            add="+",
        )

        def _data_top_y() -> int:
            for iid in tree.get_children():
                bbox = tree.bbox(iid)
                if bbox:
                    return max(int(bbox[1]), 0)
            return 0

        def redraw(
            select_row_ids: tuple[str, ...] | list[str] | str | None = None,
            focus_row_id: str | None = None,
        ):
            try:
                prev_top = tree.yview()[0] if tree.get_children() else 0.0
            except tk.TclError:
                prev_top = 0.0
            tree.delete(*tree.get_children())
            for index, row in enumerate(ordered_rows, start=1):
                kind_label = (
                    t("output_cost_row_order_manual")
                    if row.row_kind == "manual"
                    else t("output_cost_row_order_common")
                )
                tree.insert(
                    "",
                    "end",
                    iid=row.row_id,
                    values=(index, kind_label, row.account_code, row.description),
                )
            if ordered_rows and prev_top > 0.0:
                tree.yview_moveto(prev_top)
            if isinstance(select_row_ids, str):
                candidate_ids = [select_row_ids]
            elif select_row_ids:
                candidate_ids = list(select_row_ids)
            else:
                candidate_ids = []
            valid_ids = [row_id for row_id in candidate_ids if tree.exists(row_id)]
            if valid_ids:
                tree.selection_set(valid_ids)
                target_focus = (
                    focus_row_id
                    if focus_row_id and tree.exists(focus_row_id)
                    else valid_ids[0]
                )
                tree.focus(target_focus)
                tree.see(target_focus)

        def move_selected(delta: int):
            selected = list(tree.selection())
            if not selected:
                return
            current_ids = [row.row_id for row in ordered_rows]
            selected_in_order = [row_id for row_id in current_ids if row_id in set(selected)]
            if not selected_in_order:
                return
            new_ids = reorder_row_ids_by_delta(current_ids, selected_in_order, delta)
            focus_id = selected_in_order[0] if delta < 0 else selected_in_order[-1]
            if new_ids == current_ids:
                if tree.exists(focus_id):
                    tree.see(focus_id)
                return
            by_id = {row.row_id: row for row in ordered_rows}
            ordered_rows[:] = [by_id[row_id] for row_id in new_ids]
            redraw(selected_in_order, focus_row_id=focus_id)

        def _auto_scroll_step():
            drag_state["scroll_job"] = None
            direction = int(drag_state.get("scroll_dir") or 0)
            if direction == 0 or not drag_state.get("ids"):
                return
            try:
                tree.yview_scroll(direction, "units")
                drag_state["scroll_job"] = editor.after(60, _auto_scroll_step)
            except tk.TclError:
                drag_state["scroll_dir"] = 0

        def start_drag(event):
            reset_drag_state()
            region = tree.identify_region(event.x, event.y)
            if region not in {"cell", "tree"}:
                return None
            clicked = tree.identify_row(event.y) or None
            if not clicked:
                return None
            # Keep native Shift / Ctrl multi-selection behavior untouched.
            if int(getattr(event, "state", 0)) & (0x0001 | 0x0004):
                return None
            current_selection = set(tree.selection())
            drag_state["clicked"] = clicked
            drag_state["start_y"] = event.y
            drag_state["last_y"] = event.y
            if clicked in current_selection and len(current_selection) > 1:
                drag_state["ids"] = [
                    row.row_id for row in ordered_rows if row.row_id in current_selection
                ]
                drag_state["deferred_single_select"] = True
                return "break"
            drag_state["ids"] = [clicked]
            drag_state["deferred_single_select"] = False
            return None

        def on_drag_motion(event):
            dragged_ids = list(drag_state.get("ids") or [])
            if not dragged_ids:
                return
            drag_state["last_y"] = event.y
            hovered = tree.identify_row(event.y) or None
            if (hovered and hovered != drag_state.get("clicked")) or abs(
                event.y - int(drag_state.get("start_y") or 0)
            ) > 4:
                drag_state["moved"] = True
            height = max(tree.winfo_height(), 1)
            data_top = _data_top_y()
            if event.y < data_top + edge_margin:
                direction = -1
            elif event.y > height - edge_margin:
                direction = 1
            else:
                direction = 0
            drag_state["scroll_dir"] = direction
            if direction != 0 and drag_state.get("scroll_job") is None:
                tree.yview_scroll(direction, "units")
                drag_state["scroll_job"] = editor.after(60, _auto_scroll_step)
            elif direction == 0:
                cancel_auto_scroll()

        def finish_drag(event):
            dragged_ids = list(drag_state.get("ids") or [])
            clicked = drag_state.get("clicked")
            moved = bool(drag_state.get("moved"))
            deferred_single = bool(drag_state.get("deferred_single_select"))
            reset_drag_state()
            if not dragged_ids:
                return
            target_id = tree.identify_row(event.y) or ""
            if not moved:
                if deferred_single and isinstance(clicked, str) and tree.exists(clicked):
                    tree.selection_set(clicked)
                    tree.focus(clicked)
                return
            if not target_id and ordered_rows:
                height = max(tree.winfo_height(), 1)
                data_top = _data_top_y()
                release_region = tree.identify_region(event.x, event.y)
                if event.y <= data_top or release_region in {"heading", "separator"}:
                    try:
                        at_top = tree.yview()[0] <= 0.0
                    except tk.TclError:
                        at_top = True
                    target_id = (
                        ordered_rows[0].row_id
                        if at_top
                        else (tree.identify_row(data_top + 4) or ordered_rows[0].row_id)
                    )
                elif event.y >= height or release_region == "nothing":
                    target_id = ordered_rows[-1].row_id
            if not target_id or target_id in set(dragged_ids):
                return
            current_ids = [row.row_id for row in ordered_rows]
            target_orig_idx = current_ids.index(target_id)
            last_drag_idx = current_ids.index(dragged_ids[-1])
            new_ids = reorder_row_ids_by_drop(current_ids, dragged_ids, target_id)
            if new_ids == current_ids:
                return
            by_id = {row.row_id: row for row in ordered_rows}
            ordered_rows[:] = [by_id[row_id] for row_id in new_ids]
            focus_id = dragged_ids[-1] if target_orig_idx > last_drag_idx else dragged_ids[0]
            redraw(dragged_ids, focus_row_id=focus_id)

        def save():
            reset_drag_state()
            try:
                save_cost_row_order(workbook_path, cc_code, [row.row_id for row in ordered_rows])
            except (OutputCostRowOrderError, OSError, ValueError) as exc:
                messagebox.showerror(
                    t("output_cost_row_order_title"),
                    t("output_cost_row_order_error", error=str(exc)),
                    parent=editor,
                )
                return
            messagebox.showinfo(
                t("output_cost_row_order_title"),
                t("output_cost_row_order_saved", count=len(ordered_rows)),
                parent=editor,
            )
            close_editor()

        def reset_to_source_order():
            reset_drag_state()
            if not messagebox.askyesno(
                t("output_cost_row_order_title"),
                t("output_cost_row_order_reset_confirm", cc=cc_code),
                parent=editor,
            ):
                return
            try:
                result = reset_cost_row_order(workbook_path, cc_code)
                refreshed = read_cost_rows(workbook_path, cc_code)
            except (OutputCostRowOrderError, OSError, ValueError) as exc:
                messagebox.showerror(
                    t("output_cost_row_order_title"),
                    t("output_cost_row_order_error", error=str(exc)),
                    parent=editor,
                )
                return
            ordered_rows[:] = list(refreshed)
            tree.column("description", width=_measure_description_width(ordered_rows))
            override_banner.pack_forget()
            reset_btn.configure(state=tk.DISABLED)
            redraw()
            messagebox.showinfo(
                t("output_cost_row_order_title"),
                t(
                    "output_cost_row_order_reset_done",
                    cc=cc_code,
                    manual=result.get("manual_rows", 0),
                ),
                parent=editor,
            )

        ttk.Button(buttons, text=t("btn_move_up"), command=lambda: move_selected(-1)).pack(side="left")
        ttk.Button(buttons, text=t("btn_move_down"), command=lambda: move_selected(1)).pack(side="left", padx=(6, 0))
        reset_btn = ttk.Button(
            buttons,
            text=t("output_cost_row_order_reset_btn"),
            command=reset_to_source_order,
            state=tk.NORMAL if has_override else tk.DISABLED,
        )
        reset_btn.pack(side="left", padx=(12, 0))
        ttk.Button(buttons, text=t("btn_close"), command=close_editor).pack(side="right")
        ttk.Button(buttons, text=t("btn_save"), style="Primary.TButton", command=save).pack(side="right", padx=(0, 6))
        tree.bind("<ButtonPress-1>", start_drag)
        tree.bind("<B1-Motion>", on_drag_motion)
        tree.bind("<ButtonRelease-1>", finish_drag)
        editor.bind("<Escape>", lambda _event: reset_drag_state())
        redraw()
        place_window_in_work_area(editor, 960, 580, parent=self.root, min_width=680, min_height=400)

    def open_source_order_editor(self):
        source_dir = self.source_dir.get() or self._base_dir()
        if not os.path.isdir(source_dir):
            messagebox.showerror(
                t("dir_not_found_title"),
                t("source_dir_not_found_msg", path=source_dir),
            )
            return

        editor = tk.Toplevel(self.root)
        editor.title(t("source_order_title"))
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)

        frame = ttk.Frame(editor, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        instruction_lbl = ttk.Label(
            frame,
            text=t("source_order_instruction"),
            wraplength=900,
            justify="left",
        )
        instruction_lbl.pack(side="top", anchor="w", fill="x", pady=(0, 4))
        summary_var = tk.StringVar(master=editor)
        summary_lbl = ttk.Label(frame, textvariable=summary_var, wraplength=900, justify="left")
        summary_lbl.pack(side="top", anchor="w", fill="x", pady=(0, 8))
        bind_dynamic_wraplength(frame, (instruction_lbl, summary_lbl), padding=24, min_wrap=280)

        category_labels = {
            code: CATEGORY_DISPLAY_NAMES.get(code, code)
            for code in DEFAULT_DESCRIPTIONS
        }
        category_codes = {label: code for code, label in category_labels.items()}
        status_labels = {
            "recognized": t("source_status_recognized"),
            "needs_review": t("source_status_needs_review"),
            "ignored": t("source_status_ignored"),
        }
        status_codes = {label: code for code, label in status_labels.items()}
        detection_labels = {
            "manifest": t("source_detection_manifest"),
            "structure": t("source_detection_structure"),
            "system_structure": t("source_detection_system"),
            "manual": t("source_detection_manual"),
            "inventory": t("source_detection_inventory"),
        }
        detection_codes = {label: code for code, label in detection_labels.items()}

        def display_manifest_value(column: str, value: object) -> str:
            text = str(value or "").strip()
            if text.lower() in {"none", "null"}:
                text = ""
            if column == "category":
                return category_labels.get(text, text)
            if column == "status":
                return status_labels.get(text, text)
            if column == "detection_method":
                return detection_labels.get(text, text)
            return text

        def internal_manifest_value(column: str, value: object) -> str:
            text = str(value or "").strip()
            if text.lower() in {"none", "null"}:
                text = ""
            if column == "category":
                return category_codes.get(text, text)
            if column == "status":
                return status_codes.get(text, text)
            if column == "detection_method":
                return detection_codes.get(text, text)
            return text

        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        form = ttk.Frame(frame)
        form.pack(side="bottom", fill="x", pady=(8, 0))
        form.columnconfigure(1, weight=1)

        columns = MANIFEST_COLUMNS
        tree_frame = ttk.Frame(frame)
        tree_frame.pack(side="top", fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=10)
        headings = {
            "order": t("source_col_order"), "category": t("source_col_category"), "filename": t("source_col_filename"),
            "enabled": t("source_col_enabled"), "description": t("source_col_description"), "status": t("source_col_status"),
            "detection_method": t("source_col_detection"), "signature": t("source_col_signature"), "reason": t("source_col_reason"),
        }
        widths = {"order": 55, "category": 145, "filename": 330, "enabled": 50,
                  "description": 180, "status": 105, "detection_method": 165,
                  "signature": 90, "reason": 340}
        for column in columns:
            tree.heading(column, text=headings[column])
            tree.column(
                column,
                width=widths[column],
                minwidth=44,
                anchor="center" if column in {"order", "enabled", "status"} else "w",
                stretch=False,
            )
        tree.grid(row=0, column=0, sticky="nsew")

        vertical_scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=tree.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        tree.configure(
            yscrollcommand=vertical_scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        ttk.Label(form, text=t("source_form_category_label")).grid(row=0, column=0, sticky="w")
        category_var = tk.StringVar(master=editor)
        category_combo = ttk.Combobox(
            form,
            textvariable=category_var,
            values=[""] + list(category_labels.values()),
            width=22,
            state="readonly",
        )
        category_combo.grid(row=1, column=0, sticky="w", padx=(0, 8))

        ttk.Label(form, text=t("source_form_filename_label")).grid(row=0, column=1, sticky="w")
        filename_var = tk.StringVar(master=editor)
        ttk.Entry(form, textvariable=filename_var, width=36).grid(row=1, column=1, sticky="ew")
        ttk.Button(
            form,
            text=t("btn_browse_file"),
            command=lambda: browse_manifest_file(),
        ).grid(row=1, column=2, sticky="w", padx=(6, 8))

        enabled_var = tk.IntVar(master=editor, value=1)
        ttk.Checkbutton(form, text=t("source_use_row"), variable=enabled_var).grid(row=1, column=3, sticky="w")

        ttk.Label(form, text=t("source_col_description")).grid(row=2, column=0, sticky="w", pady=(8, 0))
        description_var = tk.StringVar(master=editor)
        ttk.Entry(form, textvariable=description_var, width=48).grid(
            row=3, column=0, columnspan=4, sticky="ew", pady=(0, 4)
        )
        editor._tk_vars = (summary_var, category_var, filename_var, enabled_var, description_var)

        def rows_from_tree() -> list[dict[str, str]]:
            rows: list[dict[str, str]] = []
            for index, item_id in enumerate(tree.get_children(), start=1):
                values = tree.item(item_id, "values")
                rows.append({
                    column: internal_manifest_value(column, values[column_index])
                    for column_index, column in enumerate(columns)
                    if column_index < len(values)
                })
                rows[-1]["order"] = str(index)
            return rows

        def refresh_order_numbers() -> None:
            for index, item_id in enumerate(tree.get_children(), start=1):
                values = list(tree.item(item_id, "values"))
                values[0] = str(index)
                tree.item(item_id, values=values)

        def update_summary() -> None:
            counts = {status: 0 for status in ("recognized", "needs_review", "ignored")}
            for item_id in tree.get_children():
                displayed_status = str(tree.item(item_id, "values")[5]).strip()
                status = internal_manifest_value("status", displayed_status).lower()
                if status in counts:
                    counts[status] += 1
            summary_var.set(
                t("source_summary", total=sum(counts.values()), recognized=counts['recognized'],
                  needs_review=counts['needs_review'], ignored=counts['ignored'])
            )

        def load_rows() -> None:
            for item_id in tree.get_children():
                tree.delete(item_id)
            for row in read_source_manifest(
                source_dir,
                include_missing=True,
                headcount_source_dir=self.headcount_source_dir.get().strip() or None,
                fiscal_year=self._current_fiscal_year(),
            ):
                tree.insert(
                    "",
                    tk.END,
                    values=tuple(
                        display_manifest_value(column, row.get(column, ""))
                        for column in columns
                    ),
                )
            refresh_order_numbers()
            update_summary()

        def selected_item() -> str | None:
            selection = tree.selection()
            return selection[0] if selection else None

        def fill_form_from_selection(_event=None) -> None:
            item_id = selected_item()
            if not item_id:
                return
            values = tree.item(item_id, "values")
            cat_text = str(values[1]).strip()
            if cat_text.lower() in {"none", "null"}:
                cat_text = ""
            category_var.set(cat_text)
            filename_var.set(str(values[2]))
            enabled_var.set(1 if str(values[3]).strip() not in {"0", "False", "false"} else 0)
            desc_text = str(values[4]).strip()
            if desc_text.lower() in {"none", "null"}:
                desc_text = ""
            description_var.set(desc_text)

        def browse_manifest_file() -> None:
            path = filedialog.askopenfilename(
                parent=editor,
                initialdir=source_dir,
                filetypes=[(t("excel_file_type"), "*.xlsx *.xls"), (t("all_files_type"), "*.*")],
            )
            if not path:
                return
            try:
                filename_var.set(os.path.relpath(path, source_dir))
            except ValueError:
                filename_var.set(os.path.basename(path))

        def add_or_update() -> None:
            category_label = category_var.get().strip()
            category = category_codes.get(category_label, category_label)
            filename = filename_var.get().strip()
            if not category or not filename:
                messagebox.showwarning(
                    t("missing_data_title"), t("source_order_missing_data_msg"), parent=editor
                )
                return
            description = description_var.get().strip() or DEFAULT_DESCRIPTIONS.get(category, "")
            enabled = "1" if enabled_var.get() else "0"
            displayed_category = category_labels.get(category, category)
            item_id = selected_item()
            if item_id:
                values = list(tree.item(item_id, "values"))
                values[1:5] = [displayed_category, filename, enabled, description]
                values[5] = status_labels["recognized"]
                values[6] = detection_labels["manual"]
                values[8] = t("manifest_user_confirmed_reason")
                tree.item(item_id, values=values)
            else:
                tree.insert(
                    "",
                    tk.END,
                    values=(
                        "", displayed_category, filename, enabled, description,
                        status_labels["recognized"], detection_labels["manual"], "",
                        t("manifest_user_confirmed_reason"),
                    ),
                )
            refresh_order_numbers()
            update_summary()

        def ignore_selected() -> None:
            item_id = selected_item()
            if not item_id:
                messagebox.showwarning(
                    t("no_file_selected_title"), t("source_order_no_file_selected_msg"), parent=editor
                )
                return
            values = list(tree.item(item_id, "values"))
            values[1] = ""
            values[3] = "0"
            values[5] = status_labels["ignored"]
            values[6] = detection_labels["manual"]
            values[8] = t("manifest_user_ignored_reason")
            tree.item(item_id, values=values)
            update_summary()

        def remove_selected() -> None:
            item_id = selected_item()
            if item_id:
                tree.delete(item_id)
                refresh_order_numbers()
                update_summary()

        def move_selected(delta: int) -> None:
            item_id = selected_item()
            if not item_id:
                return
            siblings = list(tree.get_children())
            current_index = siblings.index(item_id)
            target_index = current_index + delta
            if target_index < 0 or target_index >= len(siblings):
                return
            tree.move(item_id, "", target_index)
            tree.selection_set(item_id)
            tree.focus(item_id)
            tree.see(item_id)
            refresh_order_numbers()

        def save_manifest() -> None:
            try:
                saved_path = write_source_manifest_xlsx(source_dir, rows_from_tree())
                self.log(t("manifest_saved_notification", path=saved_path))
                messagebox.showinfo(
                    t("manifest_save_success_title"),
                    t("manifest_save_success_msg", path=saved_path),
                    parent=editor,
                )
                self._mark_preflight_stale(force_refresh=True)
            except Exception as exc:
                messagebox.showerror(
                    t("manifest_save_err_title"),
                    t("manifest_save_err_msg", error=str(exc)),
                    parent=editor,
                )

        tree.bind("<<TreeviewSelect>>", fill_form_from_selection)
        load_rows()

        row_actions = ttk.Frame(buttons)
        row_actions.pack(side="top", fill="x")
        ttk.Button(row_actions, text=t("btn_add_update"), command=add_or_update).pack(side="left", padx=(0, 6))
        ttk.Button(row_actions, text=t("btn_confirm_type"), command=add_or_update).pack(side="left", padx=(0, 6))
        ttk.Button(row_actions, text=t("btn_ignore_file"), command=ignore_selected).pack(side="left", padx=(0, 6))
        ttk.Button(row_actions, text=t("btn_delete_row"), command=remove_selected).pack(side="left", padx=(0, 6))
        ttk.Button(row_actions, text=t("btn_move_up"), command=lambda: move_selected(-1)).pack(side="left", padx=(0, 6))
        ttk.Button(row_actions, text=t("btn_move_down"), command=lambda: move_selected(1)).pack(side="left")

        dialog_actions = ttk.Frame(buttons)
        dialog_actions.pack(side="top", fill="x", pady=(6, 0))
        ttk.Button(dialog_actions, text=t("btn_close"), command=editor.destroy).pack(side="right")
        ttk.Button(dialog_actions, text=t("btn_save"), style="Primary.TButton", command=save_manifest).pack(
            side="right", padx=(0, 6)
        )
        editor.bind("<Escape>", lambda _event: editor.destroy())
        editor.protocol("WM_DELETE_WINDOW", editor.destroy)
        place_window_in_work_area(editor, 980, 560, parent=self.root, min_width=720, min_height=440)
        transfer_modal_grab(editor, force=True)
