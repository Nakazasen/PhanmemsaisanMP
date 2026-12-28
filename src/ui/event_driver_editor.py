"""Window for entering event counts and amounts.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk

from src.parsers.manual_event_drivers import TEMPLATE_COLUMNS, ensure_manual_event_drivers_template
from src.services.i18n import t
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    enable_window_minmax_buttons,
    place_window_in_work_area,
)
from src.utils.excel_helpers import get_fy_months


class EventDriverEditorMixin:
    def open_event_driver_editor(self):
        if self._focus_existing_editor("_event_driver_editor"):
            return
        fiscal_year = self._current_fiscal_year()

        source_dir = self.source_dir.get() or self._base_dir()
        os.makedirs(source_dir, exist_ok=True)
        csv_path = ensure_manual_event_drivers_template(source_dir, fiscal_year)
        periods = get_fy_months(fiscal_year)

        editor = tk.Toplevel(self.root)
        editor.title(t("event_driver_title"))
        editor.transient(self.root)
        enable_window_minmax_buttons(editor)
        editor.lift()
        editor.focus_force()
        close_editor = self._register_singleton_editor("_event_driver_editor", editor)

        frame = ttk.Frame(editor, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)

        top_section = ttk.Frame(frame)
        top_section.pack(side=tk.TOP, fill=tk.X)

        event_path_lbl = ttk.Label(
            top_section,
            text=t("event_file_path_label", path=csv_path),
            font=("Segoe UI", 9, "italic"),
            justify="left",
            wraplength=1120,
        )
        event_path_lbl.pack(anchor="w", fill="x")
        event_instr_lbl = ttk.Label(
            top_section,
            text=t("event_instruction"),
            wraplength=1120,
            justify="left",
        )
        event_instr_lbl.pack(anchor="w", fill="x", pady=(4, 6))

        guide = ttk.LabelFrame(top_section, text=t("event_guide_frame_title"))
        guide.pack(fill="x", pady=(0, 4))
        guide.columnconfigure(0, weight=1)
        guide_text_lbl = ttk.Label(
            guide,
            text=t("event_guide_text"),
            wraplength=1100,
            justify="left",
        )
        guide_text_lbl.grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        event_help_var = tk.StringVar(
            master=editor,
            value=t("event_default_help"),
        )
        guide_help_lbl = ttk.Label(
            guide,
            textvariable=event_help_var,
            foreground="#7a3f00",
            wraplength=1100,
            justify="left",
        )
        guide_help_lbl.grid(row=1, column=0, sticky="w", padx=8, pady=(0, 6))
        bind_dynamic_wraplength(
            frame, (event_path_lbl, event_instr_lbl, guide_text_lbl, guide_help_lbl), padding=38, min_wrap=320
        )

        form_frame = ttk.Frame(top_section)
        form_frame.pack(fill="x")
        for input_col in (1, 3, 5):
            form_frame.columnconfigure(input_col, weight=1)

        cc_var = tk.StringVar()
        period_var = tk.StringVar()
        event_var = tk.StringVar()
        event_type_var = tk.StringVar(value=t("event_type_month_specific"))
        count_var = tk.StringVar()
        unit_price_var = tk.StringVar()
        unit_price_key_var = tk.StringVar()
        amount_var = tk.StringVar()
        bus_expat_people_var = tk.StringVar(value="0")
        bus_vietnamese_people_var = tk.StringVar(value="0")
        account_var = tk.StringVar()
        account_jp_name_var = tk.StringVar()
        form_row_var = tk.StringVar()
        desc_var = tk.StringVar()

        cc_choices = self._get_cc_choices()
        event_display_to_value = {
            "Câu chuyện của tôi": "My Episode",
            t("event_name_my_episode"): "My Episode",
            t("event_name_bus_jp"): "Xe bus JP",
            t("event_name_bus_vn"): "Xe bus VN",
            t("event_name_visa"): "VISA/Passport dòng khác 137",
        }
        event_value_to_display = {value: key for key, value in event_display_to_value.items()}
        event_type_display_to_value = {
            "Theo số lượng và đơn giá": "manual_count_unit_price",
            "Theo số tiền trực tiếp": "manual_amount",
            "Theo tháng riêng": "month_specific_driver",
            t("event_type_count_unit"): "manual_count_unit_price",
            t("event_type_direct_amount"): "manual_amount",
            t("event_type_month_specific"): "month_specific_driver",
        }
        event_type_value_to_display = {value: key for key, value in event_type_display_to_value.items()}
        event_help = {
            t("event_name_cup"): t("event_help_cup"),
            t("event_name_travel"): t("event_help_travel"),
            t("event_name_no_travel_gift"): t("event_help_no_travel_gift"),
            t("event_name_my_episode"): t("event_help_my_episode"),
            t("event_name_10yr_party"): t("event_help_10yr_party"),
            t("event_name_10yr_gift"): t("event_help_10yr_gift"),
            t("event_name_anniversary"): t("event_help_anniversary"),
            t("event_name_bus_jp"): t("event_help_bus_jp"),
            t("event_name_bus_vn"): t("event_help_bus_vn"),
            t("event_name_mar_prev"): t("event_help_mar_prev"),
            t("event_name_apr_event"): t("event_help_apr_event"),
            t("event_name_visa"): t("event_help_visa"),
            t("event_name_other"): t("event_help_other"),
        }
        event_choices = [
            t("event_name_cup"),
            t("event_name_travel"),
            t("event_name_no_travel_gift"),
            t("event_name_my_episode"),
            t("event_name_10yr_party"),
            t("event_name_10yr_gift"),
            t("event_name_anniversary"),
            t("event_name_bus_jp"),
            t("event_name_bus_vn"),
            t("event_name_mar_prev"),
            t("event_name_apr_event"),
            t("event_name_visa"),
            t("event_name_other"),
        ]

        def add_label_entry(row, column, label, variable, width=16, values=None, columnspan=1):
            ttk.Label(form_frame, text=label).grid(row=row, column=column, sticky="w", padx=(0, 4), pady=2)
            if values is None:
                widget = ttk.Entry(form_frame, textvariable=variable, width=width)
            else:
                widget = ttk.Combobox(form_frame, textvariable=variable, values=values, width=width, state="readonly")
            pad_right = 0 if (column + columnspan) >= 5 else 10
            widget.grid(row=row, column=column + 1, columnspan=columnspan, sticky="ew", padx=(0, pad_right), pady=2)
            return widget

        # Arrange inputs as 3 label/field pairs per row so min_width=860 fits vi/en/ja without clipping.
        add_label_entry(0, 0, t("event_label_cc"), cc_var, width=22, values=cc_choices)
        add_label_entry(0, 2, t("event_label_period"), period_var, width=11, values=periods)
        event_combo = add_label_entry(0, 4, t("event_label_event"), event_var, width=20, values=event_choices)
        add_label_entry(
            1,
            0,
            t("event_label_input_method"),
            event_type_var,
            width=18,
            values=list(event_type_display_to_value),
        )
        add_label_entry(1, 2, t("event_label_count"), count_var, width=12)
        add_label_entry(1, 4, t("event_label_unit_price"), unit_price_var, width=12)
        add_label_entry(2, 0, t("event_label_unit_price_key"), unit_price_key_var, width=18)
        add_label_entry(2, 2, t("event_label_direct_amount"), amount_var, width=14)
        add_label_entry(2, 4, t("event_label_bus_expat"), bus_expat_people_var, width=12)
        add_label_entry(3, 0, t("event_label_bus_vn"), bus_vietnamese_people_var, width=12)
        add_label_entry(3, 2, t("event_label_account"), account_var, width=12)
        add_label_entry(3, 4, t("event_label_account_jp"), account_jp_name_var, width=14)
        add_label_entry(4, 0, t("event_label_form_row"), form_row_var, width=10)
        add_label_entry(4, 2, t("event_label_note"), desc_var, width=28, columnspan=3)

        button_row = ttk.Frame(frame)
        button_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))

        tree_frame = ttk.Frame(frame)
        tree_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(4, 0))
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        columns = tuple(TEMPLATE_COLUMNS)
        tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=10)
        headings = [
            ("cc_code", 105, t("event_col_cc")),
            ("period", 80, t("event_col_period")),
            ("target_month", 90, t("event_col_month")),
            ("event_name", 170, t("event_col_event")),
            ("event_type", 150, t("event_col_input_method")),
            ("count", 70, t("event_col_count")),
            ("unit_price", 100, t("event_col_unit_price")),
            ("unit_price_key", 120, t("event_col_unit_price_key")),
            ("allocation_content", 130, t("event_col_allocation")),
            ("amount_vnd", 115, t("event_col_amount")),
            ("bus_expat_people", 115, t("event_col_bus_expat")),
            ("bus_vietnamese_people", 115, t("event_col_bus_vn")),
            ("account_code", 95, t("event_col_account_code")),
            ("account_jp_name", 120, t("event_col_account_jp")),
            ("account_name", 120, t("event_col_account_alt")),
            ("account_group", 100, t("event_col_account_group")),
            ("form_row", 75, t("event_col_form_row")),
            ("row", 65, t("event_col_row")),
            ("source_month", 100, t("event_col_source_month")),
            ("headcount_basis", 120, t("event_col_hc_basis")),
            ("description", 180, t("event_col_desc")),
            ("note", 220, t("event_col_note")),
        ]
        configured_cols: set[str] = set()
        for col, width, text in headings:
            tree.heading(col, text=text)
            tree.column(col, width=width, minwidth=55, anchor="w", stretch=False)
            configured_cols.add(col)
        for col in columns:
            if col not in configured_cols:
                tree.heading(col, text=col)
                tree.column(col, width=120, minwidth=55, anchor="w", stretch=False)
        scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        h_scroll = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=tree.xview)
        tree.configure(yscrollcommand=scroll.set, xscrollcommand=h_scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        h_scroll.grid(row=1, column=0, sticky="ew")

        def parse_cc_code(text: str) -> str:
            raw = (text or "").strip()
            if " - " in raw:
                raw = raw.split(" - ")[0].strip()
            return raw

        def clear_inputs():
            for variable in (
                cc_var,
                period_var,
                event_var,
                event_type_var,
                count_var,
                unit_price_var,
                unit_price_key_var,
                amount_var,
                bus_expat_people_var,
                bus_vietnamese_people_var,
                account_var,
                account_jp_name_var,
                form_row_var,
                desc_var,
            ):
                variable.set("")
            event_type_var.set(t("event_type_month_specific"))
            bus_expat_people_var.set("0")
            bus_vietnamese_people_var.set("0")

        def load_rows():
            for item in tree.get_children():
                tree.delete(item)
            for row in self._read_csv_rows(csv_path):
                values = []
                for col in columns:
                    value = str(row.get(col, "") or "").strip()
                    if col == "target_month" and not value:
                        value = str(row.get("period", "") or "").strip()
                    elif col == "row" and not value:
                        value = str(row.get("form_row", "") or "").strip()
                    elif col == "note" and not value:
                        value = str(row.get("description", "") or "").strip()
                    if col == "event_name":
                        value = event_value_to_display.get(value, value)
                    elif col == "event_type":
                        value = event_type_value_to_display.get(value, value)
                    values.append(value)
                tree.insert("", tk.END, values=tuple(values))

        def validate_numeric(raw, label, required=False):
            text = str(raw or "").strip()
            if not text:
                if required:
                    raise ValueError(t("event_err_missing_field", label=label))
                return ""
            float(text)
            return text

        def validate_non_negative_int(raw, label):
            text = str(raw or "").strip()
            if not text:
                return "0"
            if not text.isdecimal():
                raise ValueError(t("hc_err_non_negative_int", label=label))
            return str(int(text))

        def add_or_update():
            cc_code = parse_cc_code(cc_var.get())
            period = period_var.get().strip()
            event_name = event_var.get().strip()
            try:
                if not cc_code or not period or not event_name:
                    raise ValueError(t("event_err_required_fields"))
                count = validate_numeric(count_var.get(), t("field_quantity"))
                if event_name in (t("event_name_cup"), "Cốc xếp định kỳ"):
                    count = validate_non_negative_int(count_var.get(), t("event_name_cup"))
                    if int(period[-2:]) not in {2, 8}:
                        raise ValueError(t("event_err_cup_month"))
                unit_price = validate_numeric(unit_price_var.get(), t("field_unit_price"))
                unit_price_key = unit_price_key_var.get().strip()
                amount_vnd = validate_numeric(amount_var.get(), t("field_amount"))
                bus_expat_people = validate_non_negative_int(
                    bus_expat_people_var.get(), t("field_bus_expat")  # Người biệt phái đi xe bus
                )
                bus_vietnamese_people = validate_non_negative_int(
                    bus_vietnamese_people_var.get(), t("field_bus_vn")  # Người Việt Nam đi xe bus
                )
                account_code = validate_numeric(account_var.get(), t("field_account_code"))
                account_jp_name = account_jp_name_var.get().strip()
                form_row = validate_numeric(form_row_var.get(), t("field_form_row"))
                if not account_code and not account_jp_name:
                    raise ValueError(t("event_err_account_required"))
                if not ((count and (unit_price or unit_price_key)) or amount_vnd):
                    raise ValueError(t("event_err_pricing_required"))
            except Exception as exc:
                messagebox.showerror(t("invalid_data_title"), self._friendly_error(exc), parent=editor)
                return

            row_data = {col: "" for col in columns}
            row_data.update(
                {
                    "cc_code": cc_code,
                    "period": period,
                    "target_month": period,
                    "event_name": event_name,
                    "event_type": event_type_var.get().strip() or t("event_type_month_specific"),
                    "count": count,
                    "unit_price": unit_price,
                    "unit_price_key": unit_price_key,
                    "allocation_content": unit_price_key,
                    "amount_vnd": amount_vnd,
                    "bus_expat_people": bus_expat_people,
                    "bus_vietnamese_people": bus_vietnamese_people,
                    "account_code": account_code,
                    "account_jp_name": account_jp_name,
                    "account_name": account_jp_name,
                    "form_row": form_row,
                    "row": form_row,
                    "description": desc_var.get().strip(),
                    "note": desc_var.get().strip(),
                }
            )
            values = tuple(row_data[col] for col in columns)
            selected = tree.selection()
            if selected:
                tree.item(selected[0], values=values)
            else:
                tree.insert("", tk.END, values=values)
            clear_inputs()

        def remove_selected():
            for item in tree.selection():
                tree.delete(item)

        def on_select(_event):
            selected = tree.selection()
            if not selected:
                return
            values = tree.item(selected[0], "values")
            row_data = {col: str(values[index]) if index < len(values) else "" for index, col in enumerate(columns)}
            cc_var.set(row_data.get("cc_code", ""))
            period_var.set(row_data.get("target_month") or row_data.get("period", ""))
            event_var.set(row_data.get("event_name", ""))
            event_type_var.set(row_data.get("event_type", "") or t("event_type_month_specific"))
            count_var.set(row_data.get("count", ""))
            unit_price_var.set(row_data.get("unit_price", ""))
            unit_price_key_var.set(row_data.get("unit_price_key") or row_data.get("allocation_content", ""))
            amount_var.set(row_data.get("amount_vnd", ""))
            bus_expat_people_var.set(row_data.get("bus_expat_people", "") or "0")
            bus_vietnamese_people_var.set(row_data.get("bus_vietnamese_people", "") or "0")
            account_var.set(row_data.get("account_code", ""))
            account_jp_name_var.set(row_data.get("account_jp_name") or row_data.get("account_name", ""))
            form_row_var.set(row_data.get("row") or row_data.get("form_row", ""))
            desc_var.set(row_data.get("note") or row_data.get("description", ""))

        def save_file():
            rows = []
            for item in tree.get_children():
                values = tree.item(item, "values")
                row = {col: values[index] if index < len(values) else "" for index, col in enumerate(columns)}
                row["event_name"] = event_display_to_value.get(row["event_name"], row["event_name"])
                row["event_type"] = event_type_display_to_value.get(row["event_type"], row["event_type"])
                rows.append(row)
            self._write_csv_rows(csv_path, columns, rows)
            self.log(t("event_saved_log", count=len(rows), path=csv_path))
            messagebox.showinfo(t("save_success_title"), t("event_save_success_msg", count=len(rows)), parent=editor)

        ttk.Button(button_row, text=t("btn_add_update"), command=add_or_update).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("btn_delete_selected"), command=remove_selected).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("btn_save_file"), style="Primary.TButton", command=save_file).pack(side="left", padx=(0, 6))
        ttk.Button(button_row, text=t("btn_close"), command=close_editor).pack(side="right")

        def refresh_event_help(*_args):
            selected = event_var.get().strip()
            event_help_var.set(event_help.get(selected, t("event_default_help")))
            if selected == t("event_name_cup"):
                event_type_var.set(t("event_type_count_unit"))
                unit_price_var.set("")
                unit_price_key_var.set("折りたたみコップ Cốc xếp")
                account_var.set("")
                account_jp_name_var.set("福利厚生費")
                amount_var.set("")

        event_combo.bind("<<ComboboxSelected>>", refresh_event_help)
        tree.bind("<<TreeviewSelect>>", on_select)
        load_rows()
        place_window_in_work_area(editor, 1220, 680, parent=self.root, min_width=860, min_height=520)
