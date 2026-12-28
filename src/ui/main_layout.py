"""Layout of the main window.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import scrolledtext, ttk

from src.services.i18n import get_supported_languages, t
from src.ui.window_layout import attach_tooltip, bind_dynamic_wraplength, bind_mousewheel_to_canvas


class MainLayoutMixin:
    def setup_ui(self):
        shell = ttk.Frame(self.root, padding=(10, 6, 10, 6))
        shell.pack(fill=tk.BOTH, expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(0, weight=1)

        content_shell = ttk.Frame(shell)
        content_shell.grid(row=0, column=0, sticky="nsew")
        content_shell.columnconfigure(0, weight=1)
        content_shell.rowconfigure(0, weight=1)
        content_canvas = tk.Canvas(content_shell, bg="#f8fafc", highlightthickness=0, borderwidth=0)
        vertical_scrollbar = ttk.Scrollbar(content_shell, orient=tk.VERTICAL, command=content_canvas.yview)
        horizontal_scrollbar = ttk.Scrollbar(content_shell, orient=tk.HORIZONTAL, command=content_canvas.xview)
        self.content_canvas = content_canvas
        self.vertical_scrollbar = vertical_scrollbar
        self.horizontal_scrollbar = horizontal_scrollbar
        content_canvas.configure(
            yscrollcommand=vertical_scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )
        content_canvas.grid(row=0, column=0, sticky="nsew")
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        vertical_scrollbar.grid_remove()
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        horizontal_scrollbar.grid_remove()

        container = ttk.Frame(content_canvas, padding=(4, 0, 6, 2))
        content_window = content_canvas.create_window((0, 0), window=container, anchor="nw")

        def _sync_scrollbars() -> None:
            # Measure outer content_shell rather than post-scrollbar content_canvas so
            # scrollbars cannot stay latched visible after expanding back past threshold.
            shell_w = int(content_shell.winfo_width())
            shell_h = int(content_shell.winfo_height())
            if shell_w <= 1 or shell_h <= 1:
                return
            req_w = int(container.winfo_reqwidth())
            req_h = int(container.winfo_reqheight())
            sb_w = max(1, int(vertical_scrollbar.winfo_reqwidth()))
            sb_h = max(1, int(horizontal_scrollbar.winfo_reqheight()))
            need_x = req_w > shell_w + 2
            need_y = req_h > shell_h + 2
            if need_y and not need_x:
                need_x = req_w > (shell_w - sb_w) + 2
            if need_x and not need_y:
                need_y = req_h > (shell_h - sb_h) + 2
            if need_x:
                if not horizontal_scrollbar.winfo_manager():
                    horizontal_scrollbar.grid()
            else:
                if horizontal_scrollbar.winfo_manager():
                    horizontal_scrollbar.grid_remove()
                content_canvas.xview_moveto(0.0)
            if need_y:
                if not vertical_scrollbar.winfo_manager():
                    vertical_scrollbar.grid()
            else:
                if vertical_scrollbar.winfo_manager():
                    vertical_scrollbar.grid_remove()
                content_canvas.yview_moveto(0.0)
            avail_w = max(1, shell_w - (sb_w if need_y else 0))
            target_w = max(avail_w, req_w)
            current_w = int(float(content_canvas.itemcget(content_window, "width") or 0))
            if current_w != target_w:
                content_canvas.itemconfigure(content_window, width=target_w)

        def refresh_scroll_region(_event=None):
            content_canvas.coords(content_window, 0, 0)
            _sync_scrollbars()
            bbox = content_canvas.bbox("all")
            if bbox is not None:
                content_canvas.configure(scrollregion=bbox)

        container.bind("<Configure>", refresh_scroll_region)
        content_shell.bind("<Configure>", refresh_scroll_region)
        content_canvas.after_idle(lambda: content_canvas.yview_moveto(0.0))
        bind_mousewheel_to_canvas(
            self.root,
            content_canvas,
            should_scroll=lambda: bool(vertical_scrollbar.winfo_manager()),
        )

        container.columnconfigure(0, weight=1)

        self._build_header(container)
        self._build_input_form(container)
        self._build_workflow_guide(container, content_canvas)
        self._build_action_buttons(container)
        self._build_footer(shell)
        self._build_log_panel(shell)

        self._refresh_uniform_policy_badge()
        self._refresh_ai_chat_status_dot()

    def _build_header(self, container: tk.Misc) -> None:
        """Header bar: title/version + utility actions on row 0, compact project bar on row 1."""
        header_top = ttk.Frame(container)
        header_top.grid(row=0, column=0, sticky="ew")
        header_top.columnconfigure(0, weight=1)

        title_box = ttk.Frame(header_top)
        title_box.grid(row=0, column=0, sticky="w")
        self.main_heading = ttk.Label(title_box, text="", style="Header.TLabel")
        self.main_heading.pack(side="left", anchor="w")
        self.version_lbl = ttk.Label(
            title_box,
            text=t("app_version", version=self.application_version),
            foreground="#64748b",
            font=("Segoe UI", 8),
        )
        self.version_lbl.pack(side="left", anchor="sw", padx=(10, 0), pady=(0, 3))

        utility_bar = ttk.Frame(header_top)
        utility_bar.grid(row=0, column=1, sticky="e")
        self.lang_lbl = ttk.Label(utility_bar, text=t("language_label"))
        self.lang_lbl.pack(side="left", padx=(0, 4))
        self.lang_combo = ttk.Combobox(
            utility_bar,
            textvariable=self.language_var,
            values=[name for _, name in get_supported_languages()],
            state="readonly",
            width=11,
        )
        self.lang_combo.pack(side="left", padx=(0, 8))
        self.lang_combo.bind("<<ComboboxSelected>>", self._on_language_selected)
        self.user_guide_btn = ttk.Button(
            utility_bar,
            text=t("user_guide_btn"),
            command=self.open_user_guide,
        )
        self.user_guide_btn.pack(side="left", padx=(0, 6))
        self.update_app_btn = ttk.Button(
            utility_bar,
            text=t("install_update_btn"),
            command=self.install_application_update,
        )
        self.update_app_btn.pack(side="left")

        project_bar = ttk.Frame(container)
        project_bar.grid(row=1, column=0, sticky="ew", pady=(3, 5))
        # Pack right-side project buttons first so narrow windows truncate only the path label.
        self.config_proj_btn = ttk.Button(project_bar, text=t("config_project_btn"), command=self.configure_project_storage)
        self.config_proj_btn.pack(side="right", padx=(6, 0))
        self.create_proj_btn = ttk.Button(project_bar, text=t("create_project_btn"), command=self.create_project)
        self.create_proj_btn.pack(side="right", padx=(6, 0))
        self.open_proj_btn = ttk.Button(project_bar, text=t("open_project_btn"), command=self.open_project)
        self.open_proj_btn.pack(side="right")
        self.project_file_lbl = ttk.Label(
            project_bar,
            textvariable=self.project_file_display,
            foreground="#475569",
            font=("Segoe UI", 8),
            anchor="w",
        )
        self.project_file_lbl.pack(side="left", fill="x", expand=True, padx=(0, 8))
        attach_tooltip(self.project_file_lbl, self.project_file.get)

    def _build_input_form(self, container: tk.Misc) -> None:
        """Elevated form card with aligned label (col 0), input (col 1), and action buttons (col 2)."""
        form_border = tk.Frame(container, bg="#e2e8f0", bd=0, highlightthickness=0)
        form_border.grid(row=2, column=0, sticky="ew")
        form_border.columnconfigure(0, weight=1)
        form_card = ttk.Frame(form_border, style="Card.TFrame", padding=(10, 5))
        form_card.grid(row=0, column=0, sticky="ew", padx=1, pady=1)
        form_card.columnconfigure(1, weight=1)

        self.fiscal_year_lbl = ttk.Label(form_card, text=t("fiscal_year_label"), style="Card.TLabel")
        self.fiscal_year_lbl.grid(row=0, column=0, sticky="w", padx=(0, 12), pady=1)
        fy_row = ttk.Frame(form_card, style="Card.TFrame")
        fy_row.grid(row=0, column=1, columnspan=2, sticky="ew", pady=1)
        self.fiscal_year_entry = ttk.Combobox(
            fy_row,
            textvariable=self.fiscal_year,
            values=self._fiscal_year_dropdown_values(),
            width=12,
        )
        self.fiscal_year_entry.pack(side="left")
        self.uniform_policy_badge = tk.Label(
            fy_row,
            text="",
            bg="#f1f5f9",
            fg="#64748b",
            highlightbackground="#cbd5e1",
            highlightthickness=1,
            padx=8,
            pady=1,
            font=("Segoe UI", 8, "bold"),
        )
        self.uniform_policy_badge.pack(side="left", padx=(10, 0))
        attach_tooltip(self.uniform_policy_badge, self._uniform_policy_badge_tooltip)

        # Tỷ giá (USD/VND)
        self.exchange_rate_lbl = ttk.Label(form_card, text=t("exchange_rate_label"), style="Card.TLabel")
        self.exchange_rate_lbl.grid(row=1, column=0, sticky="w", padx=(0, 12), pady=1)
        fx_row = ttk.Frame(form_card, style="Card.TFrame")
        fx_row.grid(row=1, column=1, columnspan=2, sticky="ew", pady=1)
        self.exchange_rate_entry = ttk.Entry(fx_row, textvariable=self.exchange_rate, width=14)
        self.exchange_rate_entry.pack(side="left")
        self.exchange_rate_entry.bind(
            "<FocusOut>",
            lambda _event: self._on_exchange_rate_changed(immediate=True, allow_retry=False),
        )
        self.exchange_rate_entry.bind("<Return>", lambda _event: self._on_exchange_rate_changed(immediate=True))
        self.exchange_rate_hint_lbl = ttk.Label(fx_row, text=t("exchange_rate_hint"), style="MutedCard.TLabel")
        self.exchange_rate_hint_lbl.pack(side="left", padx=(10, 0))

        self.template_lbl = ttk.Label(form_card, text=t("template_label"), style="Card.TLabel")
        self.template_lbl.grid(row=2, column=0, sticky="w", padx=(0, 12), pady=1)
        self.template_path_entry = ttk.Entry(form_card, textvariable=self.template_path)
        self.template_path_entry.grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=1)
        template_buttons = ttk.Frame(form_card, style="Card.TFrame")
        template_buttons.grid(row=2, column=2, sticky="ew", pady=1)
        self.browse_template_file_btn = ttk.Button(
            template_buttons,
            text=t("btn_browse_file"),
            command=self.browse_template,
        )
        self.browse_template_file_btn.pack(side="left")
        self.browse_template_dir_btn = ttk.Button(
            template_buttons,
            text=t("btn_browse_dir"),
            command=self.browse_template_dir,
        )
        self.browse_template_dir_btn.pack(side="left", padx=(6, 0))

        self.cost_source_lbl = ttk.Label(form_card, text=t("cost_source_dir_label"), style="Card.TLabel")
        self.cost_source_lbl.grid(row=3, column=0, sticky="w", padx=(0, 12), pady=1)
        self.source_dir_entry = ttk.Entry(form_card, textvariable=self.source_dir)
        self.source_dir_entry.grid(row=3, column=1, sticky="ew", padx=(0, 8), pady=1)
        cost_buttons = ttk.Frame(form_card, style="Card.TFrame")
        cost_buttons.grid(row=3, column=2, sticky="ew", pady=1)
        self.browse_source_dir_btn = ttk.Button(
            cost_buttons,
            text=t("btn_browse_dir"),
            command=self.browse_source_dir,
        )
        self.browse_source_dir_btn.pack(side="left")

        self.headcount_source_lbl = ttk.Label(form_card, text=t("headcount_source_dir_label"), style="Card.TLabel")
        self.headcount_source_lbl.grid(row=4, column=0, sticky="w", padx=(0, 12), pady=1)
        self.headcount_source_dir_entry = ttk.Entry(form_card, textvariable=self.headcount_source_dir)
        self.headcount_source_dir_entry.grid(row=4, column=1, sticky="ew", padx=(0, 8), pady=1)
        source_buttons = ttk.Frame(form_card, style="Card.TFrame")
        source_buttons.grid(row=4, column=2, sticky="ew", pady=1)
        self.browse_headcount_source_dir_btn = ttk.Button(
            source_buttons,
            text=t("btn_browse_dir"),
            command=self.browse_headcount_source_dir,
        )
        self.browse_headcount_source_dir_btn.pack(side="left")
        self.update_db_btn = ttk.Button(
            source_buttons,
            text=t("update_db_btn"),
            command=self.update_headcount_database,
        )
        self.update_db_btn.pack(side="left", padx=(6, 0))

        self.headcount_source_status_lbl = ttk.Label(
            form_card,
            textvariable=self.headcount_source_status,
            style="Card.TLabel",
            font=("Segoe UI", 8, "italic"),
            foreground="#b45309" if self._headcount_source_is_warning else "#475569",
        )
        self.headcount_source_status_lbl.grid(row=5, column=1, columnspan=2, sticky="w", pady=(0, 1))

        self.cc_lbl = ttk.Label(form_card, text=t("cost_center_label"), style="Card.TLabel")
        self.cc_lbl.grid(row=6, column=0, sticky="w", padx=(0, 12), pady=1)
        ttk.Entry(
            form_card,
            textvariable=self.cc_code_filter,
            state="readonly",
        ).grid(row=6, column=1, sticky="ew", padx=(0, 8), pady=1)
        cc_buttons = ttk.Frame(form_card, style="Card.TFrame")
        cc_buttons.grid(row=6, column=2, sticky="ew", pady=1)
        self.cc_select_btn = ttk.Button(
            cc_buttons,
            text=t("select_room_btn"),
            command=self._open_cc_selection_dialog,
        )
        self.cc_select_btn.pack(side="left")
        self.refresh_btn = ttk.Button(
            cc_buttons,
            text=t("reload_cc_btn"),
            command=self.refresh_cost_centers_from_form,
        )
        self.refresh_btn.pack(side="left", padx=(6, 0))
        attach_tooltip(self.refresh_btn, lambda: t("reload_cc_tooltip"))
        self.cc_hint_lbl = ttk.Label(form_card, text=t("cc_hint"), style="MutedCard.TLabel")
        self.cc_hint_lbl.grid(row=7, column=1, columnspan=2, sticky="w", pady=(0, 1))

    def _build_workflow_guide(self, container: tk.Misc, content_canvas: tk.Misc) -> None:
        """Five-step guided progress bar."""
        guide_panel = ttk.Frame(container, padding=(0, 6, 0, 2))
        guide_panel.grid(row=3, column=0, sticky="ew")
        self.workflow_guide_lbl = ttk.Label(guide_panel, text=t("workflow_guide_title"), style="WorkflowTitle.TLabel")
        self.workflow_guide_lbl.pack(anchor="w", pady=(0, 3))
        workflow_row = ttk.Frame(guide_panel)
        workflow_row.pack(fill="x")
        workflow_steps = (
            ("1", "step1_title", "step1_desc"),
            ("2", "step2_title", "step2_desc"),
            ("3", "step3_title", "step3_desc"),
            ("4", "step4_title", "step4_desc"),
            ("5", "step5_title", "step5_desc"),
        )
        self.workflow_cards = []
        for column, (number, title_key, detail_key) in enumerate(workflow_steps):
            workflow_row.columnconfigure(column, weight=1, uniform="workflow")
            card = tk.Frame(workflow_row, bg="#f0f2f5", highlightthickness=1, highlightbackground="#66707a")
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 5, 0), ipadx=6, ipady=2)
            card_header = tk.Frame(card, bg="#f0f2f5")
            card_header.pack(fill="x")
            badge = tk.Label(card_header, text=number, font=("Segoe UI", 9, "bold"), bg="#f0f2f5", fg="#66707a")
            badge.pack(side="left", padx=(0, 4))
            title = tk.Label(card_header, text=f"{number}. {t(title_key)}", font=("Segoe UI", 9, "bold"), bg="#f0f2f5", fg="#66707a")
            title.pack(side="left", anchor="w")
            detail = tk.Label(card, text=t(detail_key), font=("Segoe UI", 8), bg="#f0f2f5", fg="#66707a")
            detail.pack(anchor="w", pady=(1, 0))
            self.workflow_cards.append((card, badge, title, detail))
        self.workflow_next_action = ttk.Label(guide_panel, text="", wraplength=900, font=("Segoe UI", 9, "bold"))
        self.workflow_next_action.pack(anchor="w", pady=(4, 0))
        bind_dynamic_wraplength(content_canvas, (self.workflow_next_action,), padding=24, min_wrap=280)

    def _build_action_buttons(self, container: tk.Misc) -> None:
        """Secondary task buttons split into 2 compact rows to prevent horizontal scrolling."""
        actions = ttk.Frame(container)
        actions.grid(row=4, column=0, sticky="ew", pady=(4, 1))
        actions.columnconfigure(1, weight=1)
        self.action_buttons = [(self.update_app_btn, "install_update_btn")]

        self.action_inputs_lbl = ttk.Label(actions, text=t("action_group_inputs_label"), style="GroupLabel.TLabel")
        self.action_inputs_lbl.grid(row=0, column=0, sticky="w", padx=(0, 10), pady=1)
        inputs_row = ttk.Frame(actions)
        inputs_row.grid(row=0, column=1, sticky="w", pady=1)
        for key, command in (
            ("manual_headcount_btn", self.open_headcount_editor_v2),
            ("event_driver_btn", self.open_event_driver_editor),
            ("uniform_policy_btn", self.open_uniform_policy_editor),
        ):
            btn = ttk.Button(inputs_row, text=t(key), command=command)
            btn.pack(side="left", padx=(0, 6))
            self.action_buttons.append((btn, key))

        self.action_config_lbl = ttk.Label(actions, text=t("action_group_config_label"), style="GroupLabel.TLabel")
        self.action_config_lbl.grid(row=1, column=0, sticky="w", padx=(0, 10), pady=1)
        config_row = ttk.Frame(actions)
        config_row.grid(row=1, column=1, sticky="w", pady=1)
        for key, command in (
            ("source_order_btn", self.open_source_order_editor),
            ("output_cost_row_order_btn", self.open_output_cost_row_ordering),
            ("variance_analysis_btn", self.open_variance_tab),
        ):
            btn = ttk.Button(config_row, text=t(key), command=command)
            btn.pack(side="left", padx=(0, 6))
            self.action_buttons.append((btn, key))

    def _build_footer(self, shell: tk.Misc) -> None:
        """Pinned execution footer outside content_canvas so primary CTA and AI chat never clip or float over logs."""
        footer_border = tk.Frame(shell, bg="#cbd5e1", bd=0, highlightthickness=0)
        footer_border.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        footer_border.columnconfigure(0, weight=1)
        self.action_footer = ttk.Frame(footer_border, style="Card.TFrame", padding=(10, 5))
        self.action_footer.grid(row=0, column=0, sticky="ew", padx=1, pady=1)

        # Pack right-side primary CTA and AI button first so long preflight text cannot clip them.
        footer_right = ttk.Frame(self.action_footer, style="Card.TFrame")
        footer_right.pack(side="right")

        footer_left = ttk.Frame(self.action_footer, style="Card.TFrame")
        footer_left.pack(side="left", fill="x", expand=True)
        self.deep_scan_btn = ttk.Button(
            footer_left,
            text=t("deep_scan_btn"),
            command=lambda: self._mark_preflight_stale(force_refresh=True),
        )
        self.deep_scan_btn.pack(side="left")
        self.preflight_status_lbl = ttk.Label(
            footer_left,
            textvariable=self.preflight_status,
            style="Card.TLabel",
            foreground="#334155",
            font=("Segoe UI", 9, "italic"),
            wraplength=520,
        )
        self.preflight_status_lbl.pack(side="left", fill="x", expand=True, padx=(10, 10))
        bind_dynamic_wraplength(
            footer_left,
            (self.preflight_status_lbl,),
            padding=24,
            min_wrap=160,
            extra_padding_fn=self.deep_scan_btn.winfo_reqwidth,
        )

        self.ai_chat_frame = tk.Frame(
            footer_right,
            bg="#f0f9ff",
            highlightbackground="#7dd3fc",
            highlightthickness=1,
            padx=8,
            pady=4,
            cursor="hand2",
        )
        self.ai_chat_frame.pack(side="left", padx=(0, 8))
        self.ai_status_dot_lbl = tk.Label(
            self.ai_chat_frame,
            text="●",
            bg="#f0f9ff",
            fg="#94a3b8",
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.ai_status_dot_lbl.pack(side="left", padx=(0, 4))
        self.ai_chat_btn = tk.Button(
            self.ai_chat_frame,
            text=f"✦ {t('operations_business_chat_title')}",
            command=self.open_business_chat_assistant,
            bg="#f0f9ff",
            fg="#0369a1",
            activebackground="#e0f2fe",
            activeforeground="#0c4a6e",
            bd=0,
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        self.ai_chat_btn.pack(side="left")
        self.ai_chat_frame.bind("<Button-1>", lambda _e: self.open_business_chat_assistant())
        self.ai_status_dot_lbl.bind("<Button-1>", lambda _e: self.open_business_chat_assistant())
        attach_tooltip(self.ai_chat_frame, lambda: self._ai_dot_tooltip_text)
        attach_tooltip(self.ai_status_dot_lbl, lambda: self._ai_dot_tooltip_text)
        attach_tooltip(self.ai_chat_btn, lambda: self._ai_dot_tooltip_text)
        self._mascot_frame = self.ai_chat_frame
        self._mascot_text_lbl = self.ai_chat_btn

        self.start_btn = ttk.Button(
            footer_right,
            text=t("start_pipeline_btn"),
            style="Primary.TButton",
            command=self.start_pipeline,
            state=tk.DISABLED,
        )
        self.start_btn.pack(side="left")

    def _build_log_panel(self, shell: tk.Misc) -> None:
        """Processing log anchored cleanly at bottom with unobstructed scrollbars."""
        log_frame = ttk.Frame(shell)
        log_frame.grid(row=2, column=0, sticky="ew", pady=(5, 0))
        log_frame.columnconfigure(0, weight=1)
        self.log_title_lbl = ttk.Label(log_frame, text=t("process_log_title"), style="GroupLabel.TLabel")
        self.log_title_lbl.grid(row=0, column=0, sticky="w", pady=(0, 2))
        self.log_widget = scrolledtext.ScrolledText(
            log_frame,
            height=4,
            state=tk.DISABLED,
            font=("Consolas", 9),
            bg="#ffffff",
            fg="#0f172a",
            relief="solid",
            bd=1,
        )
        self.log_widget.grid(row=1, column=0, sticky="ew")
