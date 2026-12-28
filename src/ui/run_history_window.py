"""Window listing previous runs.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import os
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from src.services.i18n import get_current_language, t
from src.services.operations_ai_provider import CagentProviderPolicy
from src.services.operations_case_service import assemble_operational_case
from src.services.run_history import filter_runs
from src.ui.operations_assistant import OperationsBusinessChatDialog
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    enable_window_minmax_buttons,
    place_window_in_work_area,
)


class RunHistoryWindowMixin:
    def open_run_history(self):
        if self._focus_existing_editor("_run_history_window"):
            return
        history_root = self._project_paths().history_root
        dialog = tk.Toplevel(self.root)
        dialog.title(t("run_history_dialog_title"))
        dialog.transient(self.root)
        enable_window_minmax_buttons(dialog)
        dialog.lift()
        dialog.focus_force()
        self._register_singleton_editor("_run_history_window", dialog)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        fiscal_var = tk.StringVar(value=str(self._current_fiscal_year()))
        status_labels = {
            "": t("history_status_all"),
            "PRECHECK_FAILED": t("history_status_precheck_failed"),
            "RUNNING": t("history_status_running"),
            "SUCCEEDED": t("history_status_succeeded"),
            "SUCCEEDED_INCOMPLETE": t("history_status_succeeded_incomplete"),
            "FAILED": t("history_status_failed"),
            "LEGACY_FY2027": t("history_status_legacy"),
        }
        status_values = {label: code for code, label in status_labels.items()}
        status_var = tk.StringVar(value=t("history_status_all"))
        cc_var = tk.StringVar()
        item_var = tk.StringVar()
        date_var = tk.StringVar()
        filters = ttk.Frame(frame)
        filters.pack(side=tk.TOP, fill=tk.X, pady=(0, 8))
        filter_specs = (
            (0, 0, t("history_filter_fiscal_year"), fiscal_var, 10),
            (0, 2, t("history_filter_status"), status_var, 18),
            (0, 4, t("history_filter_cc"), cc_var, 16),
            (1, 0, t("history_filter_item"), item_var, 18),
            (1, 2, t("history_filter_date"), date_var, 16),
        )
        for row_idx, col_idx, label, variable, width in filter_specs:
            ttk.Label(filters, text=label).grid(
                row=row_idx,
                column=col_idx,
                sticky="w",
                padx=(0 if col_idx == 0 else 10, 4),
                pady=(0 if row_idx == 0 else 6, 0),
            )
            if label == t("history_filter_status"):
                widget = ttk.Combobox(
                    filters,
                    textvariable=variable,
                    width=width,
                    state="readonly",
                    values=tuple(status_values),
                )
            else:
                widget = ttk.Entry(filters, textvariable=variable, width=width)
            widget.grid(row=row_idx, column=col_idx + 1, sticky="w", pady=(0 if row_idx == 0 else 6, 0))

        note_lbl = ttk.Label(frame, text=t("history_note"), justify="left", wraplength=1080)
        note_lbl.pack(side=tk.BOTTOM, anchor="w", fill=tk.X, pady=(6, 0))
        bind_dynamic_wraplength(frame, (note_lbl,), padding=24, min_wrap=280)

        actions = ttk.Frame(frame)
        actions.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))

        table_frame = ttk.Frame(frame)
        table_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        columns = ("run_id", "status", "started_at", "finished_at", "selected_cost_center", "output_path", "error_summary")
        table = ttk.Treeview(table_frame, columns=columns, show="headings")
        widths = {"run_id": 170, "status": 170, "started_at": 150, "finished_at": 150, "selected_cost_center": 120, "output_path": 210, "error_summary": 260}
        labels = {"run_id": t("history_col_run_id"), "status": t("history_col_status"), "started_at": t("history_col_started"), "finished_at": t("history_col_finished"), "selected_cost_center": t("history_col_cc"), "output_path": t("history_col_output"), "error_summary": t("history_col_error")}
        for column in columns:
            table.heading(column, text=labels[column])
            table.column(column, width=widths[column], minwidth=60, stretch=False)
        if isinstance(table_frame, tk.Misc) and hasattr(table, "grid") and hasattr(table, "yview"):
            y_scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=table.yview)
            x_scroll = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=table.xview)
            table.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
            table.grid(row=0, column=0, sticky="nsew")
            y_scroll.grid(row=0, column=1, sticky="ns")
            x_scroll.grid(row=1, column=0, sticky="ew")
            table_frame.rowconfigure(0, weight=1)
            table_frame.columnconfigure(0, weight=1)
        else:
            table.pack(fill=tk.BOTH, expand=True)
        selected_rows: dict[str, dict[str, object]] = {}

        assistant_button = None

        def on_table_select(_event=None) -> None:
            if assistant_button is None or not dialog.winfo_exists():
                return
            row = selected()
            if not row:
                assistant_button.configure(state=tk.DISABLED)
                return
            status = str(row.get("status") or "").strip().upper()
            if status in ("FAILED", "PRECHECK_FAILED", "SUCCEEDED", "SUCCEEDED_INCOMPLETE", "LEGACY_FY2027"):
                assistant_button.configure(state=tk.NORMAL)
            else:
                assistant_button.configure(state=tk.DISABLED)

        table.bind("<<TreeviewSelect>>", on_table_select)

        def render_rows(rows: list[dict[str, object]]) -> None:
            if not dialog.winfo_exists():
                return
            for node in table.get_children():
                table.delete(node)
            selected_rows.clear()
            for row in rows:
                values = [
                    status_labels.get(str(row.get(column) or ""), str(row.get(column) or ""))
                    if column == "status" else str(row.get(column) or "")
                    for column in columns
                ]
                node = table.insert("", tk.END, values=values)
                selected_rows[node] = row
            on_table_select()

        filter_button = None
        filter_token = {"value": 0}

        def finish_refresh(token: int, rows=None, error: Exception | None = None) -> None:
            if not dialog.winfo_exists() or token != filter_token["value"]:
                return
            if error is None:
                render_rows(rows or [])
            else:
                messagebox.showerror(
                    t("history_read_failed_title"),
                    str(error),
                    parent=dialog,
                )
            if filter_button is not None:
                filter_button.configure(state=tk.NORMAL, text=t("btn_filter"))

        def refresh():
            nonlocal filter_button
            try:
                fiscal_year = int(fiscal_var.get()) if fiscal_var.get().strip() else None
            except ValueError:
                messagebox.showerror(t("invalid_filter_title"), t("invalid_fiscal_year_number_msg"), parent=dialog)
                return

            filter_token["value"] += 1
            token = filter_token["value"]
            criteria = {
                "status": status_values.get(status_var.get(), ""),
                "cost_center": cc_var.get().strip(),
                "item": item_var.get().strip(),
                "run_date": date_var.get().strip(),
            }
            if filter_button is not None:
                filter_button.configure(state=tk.DISABLED, text=t("btn_filtering"))

            def worker() -> None:
                try:
                    rows = filter_runs(history_root, fiscal_year, **criteria)
                except Exception as exc:
                    self._run_on_ui_thread(finish_refresh, token, None, exc)
                else:
                    self._run_on_ui_thread(finish_refresh, token, rows, None)

            threading.Thread(target=worker, daemon=True).start()

        def selected() -> dict[str, object] | None:
            nodes = table.selection()
            return selected_rows.get(nodes[0]) if nodes else None

        def open_path(path: str):
            if not path or not os.path.exists(path):
                messagebox.showerror(t("not_found_title"), t("run_file_not_found_msg"), parent=dialog)
                return
            os.startfile(path)  # type: ignore[attr-defined]

        def open_output():
            row = selected()
            if row:
                open_path(str(row.get("output_path") or ""))

        def open_run_file(relative: str):
            row = selected()
            if not row:
                return
            database_path = str(row.get("database_path") or "")
            workspace = os.path.dirname(database_path) if database_path else ""
            open_path(os.path.join(workspace, relative))

        def open_operations_assistant():
            row = selected()
            if not row:
                messagebox.showwarning(
                    t("operations_assistant_window_title"),
                    t("operations_assistant_no_run_selected"),
                    parent=dialog,
                )
                return

            status = str(row.get("status") or "").strip().upper()
            if status == "RUNNING" or status not in ("FAILED", "PRECHECK_FAILED", "SUCCEEDED", "SUCCEEDED_INCOMPLETE", "LEGACY_FY2027"):
                messagebox.showinfo(
                    t("operations_assistant_window_title"),
                    t("operations_assistant_run_not_finished"),
                    parent=dialog,
                )
                return

            run_id = str(row.get("run_id") or "").strip()
            if not run_id:
                messagebox.showerror(
                    t("operations_assistant_window_title"),
                    t("operations_assistant_unable_to_load_case"),
                    parent=dialog,
                )
                return

            try:
                current_lang = get_current_language()
                case = assemble_operational_case(history_root, run_id, current_lang)
                policy = getattr(self, "cagent_policy", None) or CagentProviderPolicy()
                OperationsBusinessChatDialog.open_with_case(
                    self.root,
                    current_lang,
                    case,
                    policy=policy,
                    history_root=history_root,
                    open_history=lambda: self.open_run_history(initial_cost_center=row.get("selected_cost_center")),
                )
            except Exception:
                messagebox.showerror(
                    t("operations_assistant_window_title"),
                    t("operations_assistant_unable_to_load_case"),
                    parent=dialog,
                )

        filter_button = ttk.Button(filters, text=t("btn_filter"), command=refresh)
        filter_button.grid(row=1, column=4, columnspan=2, sticky="w", padx=(10, 0), pady=(6, 0))
        ttk.Button(actions, text=t("btn_open_output"), command=open_output).grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Button(actions, text=t("btn_open_preflight"), command=lambda: open_run_file(os.path.join("reports", "preflight_report.md"))).grid(row=0, column=1, sticky="w", padx=(0, 6))
        ttk.Button(actions, text=t("btn_open_uniform_log"), command=lambda: open_run_file("run.db")).grid(row=0, column=2, sticky="w", padx=(0, 6))
        ttk.Button(actions, text=t("btn_open_asset_log"), command=lambda: open_run_file("run.db")).grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(6, 0))
        ttk.Button(actions, text=t("btn_open_run_db"), command=lambda: open_run_file("run.db")).grid(row=1, column=1, sticky="w", padx=(0, 6), pady=(6, 0))
        assistant_button = ttk.Button(
            actions,
            text=t("operations_assistant_btn"),
            command=open_operations_assistant,
            state=tk.DISABLED,
        )
        assistant_button.grid(row=1, column=2, sticky="w", pady=(6, 0))
        refresh()
        place_window_in_work_area(dialog, 1180, 620, parent=self.root, min_width=760, min_height=440)
