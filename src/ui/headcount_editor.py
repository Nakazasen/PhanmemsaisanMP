"""Windows for entering headcount, working hours and bus passengers.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import csv
import os
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from src.db.schema import create_schema, get_connection
from src.parsers.manual_headcount import (
    bus_headcount_csv_path,
    ensure_manual_headcount_template,
    get_required_headcount_periods,
    parse_manual_headcount,
    read_bus_headcount_csv,
    resolve_bus_headcount_record,
    resolve_manual_headcount_source_dir,
    upsert_bus_headcount_csv,
)
from src.services.i18n import t
from src.services.manual_staffing_overrides import (
    normalize_manual_g6_to_g5_transitions,
    normalize_manual_time_rows,
    save_manual_baseline_override,
    save_manual_g6_to_g5_transitions,
    save_manual_time_overrides,
)
from src.ui.headcount_validation import (
    format_headcount_save_errors,
    validate_headcount_save_period_rows,
)
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    bind_mousewheel_to_canvas,
    enable_window_minmax_buttons,
    place_window_in_work_area,
)
from src.utils.excel_helpers import get_fy_months, normalize_cc_code


LOCKABLE_ENTRY_STYLE = "Lockable.TEntry"
LOCKED_CELL_COLOR = "#d9dee5"


class HeadcountEditorMixin:
    def open_headcount_editor(self):
        if self._focus_existing_editor("_legacy_headcount_editor"):
            return
        fiscal_year = self._current_fiscal_year()

        source_dir = resolve_manual_headcount_source_dir(self.source_dir.get() or self._base_dir(), base_dir=self._base_dir())
        os.makedirs(source_dir, exist_ok=True)
        csv_path = ensure_manual_headcount_template(source_dir, fiscal_year)

        editor = tk.Toplevel(self.root)
        editor.title(t("manual_headcount_title"))
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)
        editor.lift()
        editor.focus_force()
        close_editor = self._register_singleton_editor("_legacy_headcount_editor", editor)

        frame = ttk.Frame(editor, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=t("data_file_label", path=csv_path), font=("Segoe UI", 9, "italic")).grid(
            row=0, column=0, columnspan=6, sticky="w"
        )

        cc_var = tk.StringVar()
        period_var = tk.StringVar()
        staff_var = tk.StringVar()
        worker_var = tk.StringVar()
        desc_var = tk.StringVar()

        cc_choices = self._get_cc_choices()
        periods = get_required_headcount_periods(fiscal_year)

        ttk.Label(frame, text=t("event_label_cc")).grid(row=1, column=0, sticky="w", pady=5)
        cc_combo = ttk.Combobox(frame, textvariable=cc_var, values=cc_choices, width=34)
        cc_combo.grid(row=1, column=1, sticky="w")

        ttk.Label(frame, text=t("hc_time_header_period")).grid(row=1, column=2, sticky="w", pady=5, padx=(8, 0))
        period_combo = ttk.Combobox(frame, textvariable=period_var, values=periods, width=12)
        period_combo.grid(row=1, column=3, sticky="w")

        ttk.Label(frame, text=t("hc_header_staff")).grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(frame, textvariable=staff_var, width=14).grid(row=2, column=1, sticky="w")
        ttk.Label(frame, text=t("hc_header_worker")).grid(row=2, column=2, sticky="w", pady=5, padx=(8, 0))
        ttk.Entry(frame, textvariable=worker_var, width=14).grid(row=2, column=3, sticky="w")

        ttk.Label(frame, text=t("event_col_desc")).grid(row=3, column=0, sticky="w", pady=5)
        ttk.Entry(frame, textvariable=desc_var, width=66).grid(row=3, column=1, columnspan=4, sticky="w")

        columns = ("cc_code", "period", "headcount_staff", "headcount_worker", "description")
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=18)
        for col, width, anchor, text in [
            ("cc_code", 130, "w", t("event_label_cc")),
            ("period", 100, "w", t("event_col_period")),
            ("headcount_staff", 130, "w", t("hc_header_staff")),
            ("headcount_worker", 130, "w", t("hc_header_worker")),
            ("description", 470, "w", t("event_col_desc")),
        ]:
            tree.heading(col, text=text)
            tree.column(col, width=width, minwidth=60, anchor=anchor, stretch=False)
        tree.grid(row=5, column=0, columnspan=6, sticky="nsew", pady=(10, 0))

        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        h_scroll = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=tree.xview)
        tree.configure(yscrollcommand=scroll.set, xscrollcommand=h_scroll.set)
        scroll.grid(row=5, column=6, sticky="ns", pady=(10, 0))
        h_scroll.grid(row=6, column=0, columnspan=6, sticky="ew")

        frame.rowconfigure(5, weight=1)
        frame.columnconfigure(5, weight=1)

        def parse_cc_code(text: str) -> str:
            raw = (text or "").strip()
            if " - " in raw:
                raw = raw.split(" - ")[0].strip()
            return raw

        def clear_inputs():
            cc_var.set("")
            period_var.set("")
            staff_var.set("")
            worker_var.set("")
            desc_var.set("")

        def load_rows():
            for item in tree.get_children():
                tree.delete(item)
            if not os.path.exists(csv_path):
                return
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    tree.insert(
                        "",
                        tk.END,
                        values=(
                            str(row.get("cc_code", "")).strip(),
                            str(row.get("period", "")).strip(),
                            str(row.get("headcount_staff", "")).strip(),
                            str(row.get("headcount_worker", "")).strip(),
                            str(row.get("description", "")).strip(),
                        ),
                    )

        def add_or_update():
            cc_code = parse_cc_code(cc_var.get())
            period = period_var.get().strip()
            staff = staff_var.get().strip() or "0"
            worker = worker_var.get().strip() or "0"
            desc = desc_var.get().strip()
            if not cc_code or not period:
                messagebox.showerror(
                    t("missing_info_title"),
                    t("missing_info_msg"),
                    parent=editor,
                )
                return
            try:
                int(float(cc_code))
                float(staff)
                float(worker)
            except Exception:
                messagebox.showerror(
                    t("invalid_numeric_title"),
                    t("invalid_numeric_msg"),
                    parent=editor,
                )
                return
            selected = tree.selection()
            row_values = (cc_code, period, staff, worker, desc)
            if selected:
                tree.item(selected[0], values=row_values)
            else:
                tree.insert("", tk.END, values=row_values)
            clear_inputs()

        def remove_selected():
            selected = tree.selection()
            for item in selected:
                tree.delete(item)

        def on_select(_event):
            selected = tree.selection()
            if not selected:
                return
            values = tree.item(selected[0], "values")
            if not values:
                return
            cc_var.set(values[0])
            period_var.set(values[1])
            staff_var.set(values[2])
            worker_var.set(values[3])
            desc_var.set(values[4])

        def save_file():
            rows = []
            for item in tree.get_children():
                val = tree.item(item, "values")
                rows.append(
                    {
                        "cc_code": val[0],
                        "period": val[1],
                        "headcount_staff": val[2],
                        "headcount_worker": val[3],
                        "description": val[4],
                    }
                )
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["cc_code", "period", "headcount_staff", "headcount_worker", "description"],
                )
                writer.writeheader()
                writer.writerows(rows)
            db_path = self._operational_database()
            conn = get_connection(db_path)
            try:
                create_schema(conn)
                result = parse_manual_headcount(conn, source_dir=source_dir)
            finally:
                conn.close()
            self.log(
                t(
                    "hc_saved_manual_summary",
                    rows=len(rows),
                    path=csv_path,
                    inserted=result.get("inserted", 0),
                    errors=result.get("errors", 0),
                )
            )
            messagebox.showinfo(
                t("save_success_title"),
                t("manual_hc_save_success_msg", rows=len(rows), inserted=result.get("inserted", 0), errors=result.get("errors", 0)),
                parent=editor,
            )

        btn = ttk.Frame(frame)
        btn.grid(row=4, column=0, columnspan=6, sticky="w", pady=(6, 0))
        ttk.Button(btn, text=t("btn_add_update"), command=add_or_update).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(btn, text=t("btn_delete_selected"), command=remove_selected).grid(row=0, column=1, padx=(0, 6))
        ttk.Button(btn, text=t("btn_save_file"), command=save_file).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(btn, text=t("btn_close"), command=close_editor).grid(row=0, column=3, padx=(0, 6))

        tree.bind("<<TreeviewSelect>>", on_select)
        load_rows()
        place_window_in_work_area(editor, 1020, 600, parent=self.root, min_width=680, min_height=420)

    def open_headcount_editor_v2(self, selected_cc=None):
        if self._focus_existing_editor("_headcount_editor_v2"):
            return
        fiscal_year = self._current_fiscal_year()
        periods = get_required_headcount_periods(fiscal_year)
        fy_periods = set(get_fy_months(fiscal_year))
        editor = tk.Toplevel(self.root)
        editor.title(t("headcount_editor_title"))
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)
        place_window_in_work_area(editor, 1180, 760, parent=self.root, min_width=700, min_height=380)
        editor.lift()
        editor.focus_force()
        self._headcount_editor_v2 = editor

        def close_editor():
            if getattr(self, "_headcount_editor_v2", None) is editor:
                self._headcount_editor_v2 = None
            editor.destroy()

        def clear_editor_reference(event):
            if event.widget is editor and getattr(self, "_headcount_editor_v2", None) is editor:
                self._headcount_editor_v2 = None

        editor.protocol("WM_DELETE_WINDOW", close_editor)
        editor.bind("<Destroy>", clear_editor_reference, add="+")

        buttons = ttk.Frame(editor, padding=(10, 6))
        buttons.pack(side=tk.BOTTOM, fill="x")
        load_button = ttk.Button(buttons, text=t("hc_v2_load_cc"), command=lambda: load_cc())
        load_button.pack(side="left")
        ttk.Button(
            buttons, text=t("hc_v2_save_btn"), style="Primary.TButton", command=lambda: save()
        ).pack(side="left", padx=6)
        ttk.Button(buttons, text=t("btn_close"), command=close_editor).pack(side="left")

        main_shell = ttk.Frame(editor)
        main_shell.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        main_shell.columnconfigure(0, weight=1)
        main_shell.rowconfigure(0, weight=1)

        canvas = tk.Canvas(main_shell, highlightthickness=0, borderwidth=0)
        v_scrollbar = ttk.Scrollbar(main_shell, orient=tk.VERTICAL, command=canvas.yview)
        h_scrollbar = ttk.Scrollbar(main_shell, orient=tk.HORIZONTAL, command=canvas.xview)
        canvas.configure(yscrollcommand=v_scrollbar.set, xscrollcommand=h_scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        v_scrollbar.grid(row=0, column=1, sticky="ns")
        h_scrollbar.grid(row=1, column=0, sticky="ew")

        frame = ttk.Frame(canvas, padding=10)
        window_id = canvas.create_window((0, 0), window=frame, anchor="nw")

        def refresh_scroll_region(_event=None):
            canvas.coords(window_id, 0, 0)
            canvas.configure(scrollregion=canvas.bbox("all"))

        def resize_content_width(event):
            canvas.coords(window_id, 0, 0)
            canvas.itemconfigure(
                window_id,
                width=max(event.width, frame.winfo_reqwidth()),
            )

        frame.bind("<Configure>", refresh_scroll_region)
        canvas.bind("<Configure>", resize_content_width)
        canvas.after_idle(lambda: canvas.yview_moveto(0.0))
        bind_mousewheel_to_canvas(editor, canvas)
        hc_instruction_lbl = ttk.Label(
            frame, text=t("hc_v2_instruction"), font=("Segoe UI", 9, "italic"), justify="left", wraplength=1060
        )
        hc_instruction_lbl.pack(anchor="w", fill="x")
        top = ttk.Frame(frame); top.pack(fill="x", pady=8)
        ttk.Label(top,text=t("hc_v2_cc_label")).pack(side="left")
        cc_var=tk.StringVar(); cc_combo=ttk.Combobox(top,textvariable=cc_var,values=self._get_cc_choices(),width=42,state="readonly"); cc_combo.pack(side="left",padx=6)
        source_status=tk.StringVar(value=t("hc_v2_no_source")); ttk.Label(top,textvariable=source_status).pack(side="left",padx=8)
        bus_exp=tk.StringVar(value="0"); bus_vn=tk.StringVar(value="0"); bus_note=tk.StringVar()
        bus_source_status = tk.StringVar(value=t("hc_v2_bus_source_none"))
        bus=ttk.LabelFrame(frame,text=t("hc_v2_bus_frame")); bus.pack(fill="x",pady=(0,8))
        bus_inputs = ttk.Frame(bus); bus_inputs.pack(fill="x", pady=(2, 2))
        for label,var in ((t("hc_v2_bus_expat"),bus_exp),(t("hc_v2_bus_vn"),bus_vn)):
            ttk.Label(bus_inputs,text=label).pack(side="left",padx=(8,4)); ttk.Entry(bus_inputs,textvariable=var,width=10).pack(side="left")
        ttk.Label(bus_inputs,text=t("hc_v2_note")).pack(side="left",padx=(12,4)); ttk.Entry(bus_inputs,textvariable=bus_note).pack(side="left",fill="x",expand=True,padx=(0,8))
        bus_source_lbl = ttk.Label(
            bus,
            textvariable=bus_source_status,
            foreground="#475569",
            font=("Segoe UI", 8, "italic"),
            justify="left",
            wraplength=1040,
        )
        bus_source_lbl.pack(anchor="w", fill="x", padx=8, pady=(0, 4))
        bind_dynamic_wraplength(canvas, (hc_instruction_lbl, bus_source_lbl), padding=28, min_wrap=280)
        notebook=ttk.Notebook(frame); notebook.pack(fill="both",expand=True)
        people=ttk.Frame(notebook,padding=6); fixed=ttk.Frame(notebook,padding=6); overtime=ttk.Frame(notebook,padding=6)
        notebook.add(people, text=t("hc_v2_people_tab"))
        # Tạm ẩn hai tab nhập giờ; giữ nguyên frame, biến và logic để có thể bật lại khi cần.
        # notebook.add(fixed, text="Thời gian cố định")
        # notebook.add(overtime, text="Thời gian tăng ca")
        fields=("expat","staff","worker","g6_to_g5","male","female","total","note"); month_vars={p:{f:tk.StringVar() for f in fields} for p in periods}
        ttk.Style(editor).map(
            LOCKABLE_ENTRY_STYLE,
            fieldbackground=[("readonly", LOCKED_CELL_COLOR), ("disabled", LOCKED_CELL_COLOR)],
        )
        headers=(t("hc_time_header_period"),t("hc_header_expat"),t("hc_header_staff"),t("hc_header_worker"),t("hc_header_g6_to_g5"),"Nam (T12)","Nữ (T12)",t("hc_header_total"),t("hc_header_note"))
        for col,label in enumerate(headers): ttk.Label(people,text=label).grid(row=0,column=col,sticky="w",padx=3)
        def update_total(period):
            vals=month_vars[period]
            try: total=sum(float(vals[k].get() or 0) for k in ("expat","staff","worker")); vals["total"].set(f"{total:g}")
            except ValueError: vals["total"].set("?")
        for row,period in enumerate(periods,1):
            label=t("hc_month_label", month=int(period[-2:])) if period in fy_periods else t("hc_baseline_label", period=period)
            ttk.Label(people,text=label).grid(row=row,column=0,sticky="w",padx=3,pady=2)
            for col,key,width in ((1,"expat",9),(2,"staff",11),(3,"worker",11),(4,"g6_to_g5",10),(5,"male",10),(6,"female",10)):
                entry=ttk.Entry(people,textvariable=month_vars[period][key],width=width,style=LOCKABLE_ENTRY_STYLE); entry.grid(row=row,column=col,padx=3,pady=2)
                if key in ("expat","staff","worker") and period in fy_periods: entry.state(["readonly"])
                if key == "g6_to_g5" and period not in fy_periods: entry.state(["disabled"])
                if key in ("male","female") and not period.endswith("12"): entry.state(["disabled"])
                if key in ("expat","staff","worker"): month_vars[period][key].trace_add("write",lambda *_args,p=period:update_total(p))
            total=ttk.Entry(people,textvariable=month_vars[period]["total"],width=11,state="readonly",style=LOCKABLE_ENTRY_STYLE); total.grid(row=row,column=7,padx=3)
            ttk.Entry(people,textvariable=month_vars[period]["note"],width=42).grid(row=row,column=8,sticky="ew",padx=3)
            if period not in fy_periods:
                ttk.Label(people,text=t("hc_baseline_hint"),foreground="#8A4B08").grid(row=row,column=9,sticky="w",padx=4)
        people.columnconfigure(8,weight=1)
        time_fields=("fixed_hours_expat","fixed_hours_local","overtime_hours_expat","overtime_hours_local")
        time_vars={p:{f:tk.StringVar() for f in time_fields} for p in get_fy_months(fiscal_year)}
        ttk.Label(fixed,text=t("hc_hours_optional"),font=("Segoe UI",9,"italic")).grid(row=0,column=0,columnspan=4,sticky="w",pady=(0,6))
        ttk.Label(overtime,text=t("hc_hours_optional"),font=("Segoe UI",9,"italic")).grid(row=0,column=0,columnspan=4,sticky="w",pady=(0,6))
        for tab in (fixed,overtime):
            for col,label in enumerate((t("hc_time_header_period"),t("hc_time_header_expat"),t("hc_time_header_local"),t("hc_time_header_total"))):
                ttk.Label(tab,text=label).grid(row=1,column=col,sticky="w",padx=4)
        def update_time_total(period, kind, total_var):
            jp_key=f"{kind}_hours_expat"; local_key=f"{kind}_hours_local"
            try: total_var.set(f"{float(time_vars[period][jp_key].get() or 0)+float(time_vars[period][local_key].get() or 0):g}")
            except ValueError: total_var.set("?")
        for row,period in enumerate(get_fy_months(fiscal_year),2):
            for tab,kind in ((fixed,"fixed"),(overtime,"overtime")):
                ttk.Label(tab,text=t("hc_time_month_label", month=int(period[-2:]), period=period)).grid(row=row,column=0,sticky="w",padx=4,pady=2)
                jp_key=f"{kind}_hours_expat"; local_key=f"{kind}_hours_local"; total_var=tk.StringVar(value="0")
                ttk.Entry(tab,textvariable=time_vars[period][jp_key],width=18).grid(row=row,column=1,padx=4,pady=2)
                ttk.Entry(tab,textvariable=time_vars[period][local_key],width=18).grid(row=row,column=2,padx=4,pady=2)
                ttk.Entry(tab,textvariable=total_var,width=18,state="readonly").grid(row=row,column=3,padx=4,pady=2)
                time_vars[period][jp_key].trace_add("write",lambda *_args,p=period,k=kind,t=total_var:update_time_total(p,k,t))
                time_vars[period][local_key].trace_add("write",lambda *_args,p=period,k=kind,t=total_var:update_time_total(p,k,t))
        for tab in (fixed,overtime): tab.columnconfigure(4,weight=1)
        def cc_code():
            raw = cc_var.get().strip()
            return raw.split(" - ")[0].strip() if " - " in raw else raw

        def _format_bus_count(value) -> str:
            number = float(value or 0)
            return str(int(number)) if number.is_integer() else f"{number:g}"
        def _active_bus_source_context() -> tuple[str, str]:
            project_root = self.project.root_dir
            selected_source = self.source_dir.get().strip() if hasattr(self, "source_dir") else ""
            if not selected_source:
                selected_source = self._project_paths(fiscal_year).source_dir
            return selected_source, project_root

        def _set_bus_source_label(source_kind: str, *, csv_path: str = "", db_path: str = "", error=None) -> None:
            if source_kind == "csv":
                bus_source_status.set(t("hc_v2_bus_source_csv", path=csv_path))
                bus_source_lbl.configure(foreground="#166534")
            elif source_kind == "db":
                bus_source_status.set(t("hc_v2_bus_source_db", path=db_path))
                bus_source_lbl.configure(foreground="#8A4B08")
            elif source_kind == "error":
                bus_source_status.set(t("hc_v2_bus_source_error", error=self._friendly_error(error)))
                bus_source_lbl.configure(foreground="#b91c1c")
            else:
                bus_source_status.set(t("hc_v2_bus_source_none"))
                bus_source_lbl.configure(foreground="#475569")

        def _snapshot_bus_state() -> tuple[str, str, str]:
            return (
                bus_exp.get().strip(),
                bus_vn.get().strip(),
                bus_note.get().strip(),
            )

        def _snapshot_period_state() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
            month_snap = {
                period: {
                    field: values[field].get().strip()
                    for field in ("expat", "staff", "worker", "g6_to_g5", "male", "female", "note")
                }
                for period, values in month_vars.items()
            }
            time_snap = {
                period: {field: values[field].get().strip() for field in time_fields}
                for period, values in time_vars.items()
            }
            return month_snap, time_snap

        loaded_state: dict = {
            "loading": False,
            "cc": "",
            "bus_exists": False,
            "bus_source": "none",
            "bus_values": ("0", "0", ""),
            "bus_csv_error": None,
            "month_values": {},
            "time_values": {},
        }

        def clear():
            for vals in month_vars.values():
                for var in vals.values(): var.set("")
            for vals in time_vars.values():
                for var in vals.values(): var.set("")
            bus_exp.set("0"); bus_vn.set("0"); bus_note.set("")
            _set_bus_source_label("none")
        load_request = {"id": 0}

        def load_cc(*_):
            """Load one CC without blocking Tkinter while SQLite is busy."""
            load_request["id"] += 1
            request_id = load_request["id"]
            clear()
            cc = cc_code()
            if not cc:
                loaded_state.update({"loading": False, "cc": ""})
                source_status.set(t("hc_no_cc_selected"))
                return

            loaded_state.update({"loading": True, "cc": ""})
            active_source_dir, project_root = _active_bus_source_context()
            # Pre-create the per-FY project entry strictly on the UI thread before launching worker.
            manual_db_path = self._manual_input_store(fiscal_year)
            csv_path = bus_headcount_csv_path(active_source_dir, base_dir=project_root)
            source_status.set(t("hc_loading_cc", cc=cc))
            cc_combo.state(["disabled"])
            load_button.state(["disabled"])

            def read_cc_data():
                source_conn = None
                manual_conn = None
                try:
                    source_conn = get_connection(self._operational_database())
                    manual_conn = get_connection(self._manual_input_store(fiscal_year))
                    create_schema(source_conn)
                    create_schema(manual_conn)
                    fy_period_list = get_fy_months(fiscal_year)
                    period_placeholders = ",".join("?" for _ in fy_period_list)
                    source_rows = [
                        dict(row) for row in source_conn.execute(
                            f"""SELECT * FROM fact_monthly_headcount
                            WHERE CAST(cc_code AS TEXT)=? AND source='department_plan'
                            AND period IN ({period_placeholders}) ORDER BY period""",
                            (cc, *fy_period_list),
                        ).fetchall()
                    ]
                    manual_periods = periods
                    manual_placeholders = ",".join("?" for _ in manual_periods)
                    manual = {
                        row["period"]: dict(row)
                        for row in manual_conn.execute(
                            f"""SELECT * FROM fact_monthly_headcount
                            WHERE CAST(cc_code AS TEXT)=? AND source='manual'
                            AND period IN ({manual_placeholders})""",
                            (cc, *manual_periods),
                        ).fetchall()
                    }
                    cc_key = normalize_cc_code(cc) or cc
                    busrow = manual_conn.execute(
                        "SELECT * FROM fact_bus_headcount_drivers "
                        "WHERE (CAST(cc_code AS TEXT)=? OR CAST(cc_code AS TEXT)=?) AND fiscal_year=? "
                        "ORDER BY CASE WHEN CAST(cc_code AS TEXT)=? THEN 0 ELSE 1 END LIMIT 1",
                        (cc_key, cc, fiscal_year, cc_key),
                    ).fetchone()
                    db_bus = dict(busrow) if busrow else None
                    bus_csv_error = None
                    try:
                        csv_bus_map = read_bus_headcount_csv(active_source_dir, base_dir=project_root)
                    except (OSError, ValueError) as exc:
                        bus_csv_error = exc
                        resolved_bus, bus_source = None, "error"
                    else:
                        resolved_bus, bus_source = resolve_bus_headcount_record(
                            csv_bus_map.get(cc_key),
                            db_bus,
                        )
                    timerows = [
                        dict(row) for row in source_conn.execute(
                            f"""SELECT * FROM fact_headcount_time_source
                            WHERE CAST(cc_code AS TEXT)=? AND period IN ({period_placeholders}) ORDER BY period""",
                            (cc, *fy_period_list),
                        ).fetchall()
                    ]
                    time_overrides = {
                        row["period"]: dict(row)
                        for row in manual_conn.execute(
                            f"""SELECT * FROM fact_manual_headcount_time_override
                            WHERE fiscal_year=? AND CAST(cc_code AS TEXT)=?
                            AND period IN ({period_placeholders}) ORDER BY period""",
                            (fiscal_year, cc, *fy_period_list),
                        ).fetchall()
                    }
                    transitions = {
                        row["period"]: dict(row)
                        for row in manual_conn.execute(
                            f"""SELECT * FROM fact_manual_g6_to_g5_transition
                            WHERE fiscal_year=? AND CAST(cc_code AS TEXT)=?
                            AND period IN ({period_placeholders}) ORDER BY period""",
                            (fiscal_year, cc, *fy_period_list),
                        ).fetchall()
                    }
                    return {
                        "source_rows": source_rows,
                        "manual": manual,
                        "busrow": resolved_bus,
                        "bus_source": bus_source,
                        "bus_csv_path": csv_path,
                        "bus_db_path": manual_db_path,
                        "bus_csv_error": bus_csv_error,
                        "timerows": timerows,
                        "time_overrides": time_overrides,
                        "transitions": transitions,
                    }
                finally:
                    if manual_conn is not None:
                        manual_conn.close()
                    if source_conn is not None:
                        source_conn.close()

            def apply_result(result=None, error=None):
                if request_id != load_request["id"] or not editor.winfo_exists():
                    return
                cc_combo.state(["!disabled"])
                load_button.state(["!disabled"])
                if error is not None:
                    loaded_state.update({"loading": False, "cc": ""})
                    source_status.set(t("hc_load_error", cc=cc, error=self._friendly_error(error)))
                    return
                for row in result["source_rows"]:
                    period = row["period"]
                    if period in month_vars:
                        values = month_vars[period]
                        values["expat"].set(f"{float(row['headcount_expat'] or 0):g}")
                        values["staff"].set(f"{float(row['headcount_staff'] or 0):g}")
                        values["worker"].set(f"{float(row['headcount_worker'] or 0):g}")
                for period, row in result["manual"].items():
                    if period not in month_vars:
                        continue
                    values = month_vars[period]
                    if period not in fy_periods:
                        values["expat"].set(f"{float(row['headcount_expat'] or 0):g}")
                        values["staff"].set(f"{float(row['headcount_staff'] or 0):g}")
                        values["worker"].set(f"{float(row['headcount_worker'] or 0):g}")
                    values["male"].set(f"{float(row['headcount_male'] or 0):g}" if period.endswith("12") else "")
                    values["female"].set(f"{float(row['headcount_female'] or 0):g}" if period.endswith("12") else "")
                    values["note"].set(row["description"] or "")
                busrow = result["busrow"]
                if busrow:
                    bus_exp.set(_format_bus_count(busrow["bus_expat_count"]))
                    bus_vn.set(_format_bus_count(busrow["bus_vietnamese_count"]))
                    bus_note.set(busrow["description"] or "")
                _set_bus_source_label(
                    result["bus_source"],
                    csv_path=result["bus_csv_path"],
                    db_path=result["bus_db_path"],
                    error=result["bus_csv_error"],
                )
                for row in result["timerows"]:
                    period = row["period"]
                    if period in time_vars:
                        for key in time_fields:
                            time_vars[period][key].set(f"{float(row[key] or 0):g}")
                for period, row in result["time_overrides"].items():
                    if period in time_vars:
                        for key in time_fields:
                            time_vars[period][key].set(f"{float(row[key] or 0):g}")
                for period, row in result["transitions"].items():
                    if period in month_vars:
                        month_vars[period]["g6_to_g5"].set(f"{float(row['transition_count'] or 0):g}")
                month_snap, time_snap = _snapshot_period_state()
                loaded_state.update({
                    "loading": False,
                    "cc": cc,
                    "bus_exists": busrow is not None,
                    "bus_source": result["bus_source"],
                    "bus_values": _snapshot_bus_state(),
                    "bus_csv_error": result["bus_csv_error"],
                    "month_values": month_snap,
                    "time_values": time_snap,
                })
                source_status.set(
                    t("hc_has_source_data", count=len(result['source_rows']), fy=fiscal_year)
                    if result["source_rows"]
                    else t("hc_no_source_data", fy=fiscal_year)
                )

            def worker():
                try:
                    result = read_cc_data()
                except Exception as exc:
                    self._run_on_ui_thread(apply_result, None, exc)
                else:
                    self._run_on_ui_thread(apply_result, result)

            threading.Thread(target=worker, daemon=True).start()
        def nonneg(text,label):
            value = str(text or "").strip() or "0"
            if not value.isdecimal():
                raise ValueError(t("hc_err_non_negative_int", label=label))
            return float(value)
        def save():
            cc = cc_code()
            if not cc or loaded_state["loading"] or loaded_state["cc"] != cc:
                return
            baseline_period = periods[0]
            try:
                be = nonneg(bus_exp.get(), t("event_name_bus_jp"))
                bv = nonneg(bus_vn.get(), t("event_name_bus_vn"))
                bus_note_text = bus_note.get().strip()
                current_bus = (_format_bus_count(be), _format_bus_count(bv), bus_note_text)
                bus_dirty = current_bus != loaded_state["bus_values"]
                current_month_snap, current_time_snap = _snapshot_period_state()
                period_dirty = (
                    current_month_snap != loaded_state["month_values"]
                    or current_time_snap != loaded_state["time_values"]
                )
                baseline = month_vars[baseline_period]
                baseline_blank = not any(
                    str(baseline[field].get() or "").strip()
                    for field in ("expat", "staff", "worker")
                )
                bus_only_save = bus_dirty and not period_dirty and baseline_blank
                time_payload: dict[str, dict[str, str]] = {}
                transition_payload: dict[str, str] = {}
                if not bus_only_save:
                    month_values = {
                        period: {
                            "expat": values["expat"].get(),
                            "staff": values["staff"].get(),
                            "worker": values["worker"].get(),
                            "male": values["male"].get(),
                            "female": values["female"].get(),
                            "description": values["note"].get(),
                        }
                        for period, values in month_vars.items()
                    }
                    _, headcount_errors = validate_headcount_save_period_rows(
                        periods,
                        month_values,
                        {period: (t("hc_val_month_label", month=int(period[-2:])) if period in fy_periods else t("hc_val_baseline_label", period=period)) for period in periods},
                    )
                    if headcount_errors:
                        messagebox.showerror(
                            t("invalid_data_title"), format_headcount_save_errors(headcount_errors), parent=editor
                        )
                        return
                    time_payload = {p: {f: v[f].get() for f in time_fields} for p, v in time_vars.items()}
                    transition_payload = {p: v["g6_to_g5"].get() for p, v in month_vars.items() if p in fy_periods}
                    normalize_manual_time_rows(get_fy_months(fiscal_year), time_payload)
                    normalize_manual_g6_to_g5_transitions(fiscal_year, transition_payload)
            except ValueError as exc:
                messagebox.showerror(t("invalid_data_title"), self._friendly_error(exc), parent=editor)
                return

            active_source_dir, project_root = _active_bus_source_context()
            manual_db_path = self._manual_input_store(fiscal_year)
            bus_cc_key = normalize_cc_code(cc) or cc
            saved_csv_path = ""
            conn = get_connection(manual_db_path)
            create_schema(conn)
            try:
                with conn:
                    if bus_dirty:
                        if bus_cc_key != cc:
                            conn.execute(
                                "DELETE FROM fact_bus_headcount_drivers WHERE CAST(cc_code AS TEXT)=? AND fiscal_year=?",
                                (cc, fiscal_year),
                            )
                        conn.execute(
                            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source,description) "
                            "VALUES(?,?,?,?,'manual',?) "
                            "ON CONFLICT(cc_code) DO UPDATE SET "
                            "fiscal_year=excluded.fiscal_year,"
                            "bus_expat_count=excluded.bus_expat_count,"
                            "bus_vietnamese_count=excluded.bus_vietnamese_count,"
                            "source='manual',"
                            "description=excluded.description,"
                            "created_at=CURRENT_TIMESTAMP",
                            (bus_cc_key, fiscal_year, be, bv, bus_note_text),
                        )
                    if not bus_only_save:
                        expat = nonneg(baseline["expat"].get(), f"{t('hc_field_expat_short')} {baseline_period}")
                        staff = nonneg(baseline["staff"].get(), f"{t('hc_field_staff_short')} {baseline_period}")
                        worker = nonneg(baseline["worker"].get(), f"{t('hc_field_worker_short')} {baseline_period}")
                        save_manual_baseline_override(conn,fiscal_year,cc,expat,staff,worker,baseline["note"].get().strip())
                        for period, v in month_vars.items():
                            if period not in fy_periods:
                                continue
                            male = nonneg(v["male"].get(), f"{t('hc_field_male_short')} {period}") if period.endswith("12") else 0
                            female = nonneg(v["female"].get(), f"{t('hc_field_female_short')} {period}") if period.endswith("12") else 0
                            note = v["note"].get().strip()
                            conn.execute("DELETE FROM fact_monthly_headcount WHERE cc_code=? AND period=? AND source='manual'",(cc,period))
                            if male or female or note:
                                conn.execute("INSERT INTO fact_monthly_headcount(period,cc_code,headcount_all,headcount_expat,headcount_staff,headcount_worker,headcount_male,headcount_female,source,description) VALUES(?,?,0,0,0,0,?,?,'manual',?)",(period,cc,male,female,note))
                        save_manual_time_overrides(conn,fiscal_year,cc,time_payload)
                        save_manual_g6_to_g5_transitions(conn,fiscal_year,cc,transition_payload)
                    if bus_dirty:
                        saved_csv_path = upsert_bus_headcount_csv(
                            active_source_dir,
                            cc,
                            int(be),
                            int(bv),
                            bus_note_text,
                            base_dir=project_root,
                        )
            except ValueError as exc:
                conn.rollback()
                messagebox.showerror(t("invalid_data_title"), self._friendly_error(exc), parent=editor)
                return
            except OSError as exc:
                conn.rollback()
                messagebox.showerror(t("hc_v2_bus_save_error_title"), self._friendly_error(exc), parent=editor)
                return
            finally:
                conn.close()

            if bus_dirty:
                bus_exp.set(current_bus[0])
                bus_vn.set(current_bus[1])
                bus_note.set(current_bus[2])
                loaded_state["bus_exists"] = True
                loaded_state["bus_source"] = "csv"
                loaded_state["bus_values"] = current_bus
                loaded_state["bus_csv_error"] = None
                _set_bus_source_label("csv", csv_path=saved_csv_path)
            if not bus_only_save:
                loaded_state["month_values"] = current_month_snap
                loaded_state["time_values"] = current_time_snap

            if bus_only_save:
                message = t(
                    "headcount_bus_only_save_success_msg",
                    db_path=manual_db_path,
                    csv_path=saved_csv_path,
                    period=baseline_period,
                )
            elif bus_dirty:
                message = t(
                    "headcount_save_with_bus_success_msg",
                    db_path=manual_db_path,
                    csv_path=saved_csv_path,
                )
            else:
                message = t("headcount_save_without_bus_success_msg", db_path=manual_db_path)
            messagebox.showinfo(t("save_success_title"), message, parent=editor)

        cc_combo.bind("<<ComboboxSelected>>",load_cc)
        if cc_combo["values"]:
            initial=selected_cc if selected_cc in cc_combo["values"] else cc_combo["values"][0]
            cc_var.set(initial); load_cc()
