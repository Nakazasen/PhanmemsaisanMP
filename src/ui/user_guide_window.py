"""Window showing the searchable user guide.

Mixed into ``MPManagerApp``; every method runs on the application object.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import scrolledtext, ttk

from src.services.i18n import t
from src.services.user_guide_content import (
    filter_user_guide_text,
    get_user_guide_search_suggestions,
    get_user_guide_text,
)
from src.ui.window_layout import (
    bind_dynamic_wraplength,
    bind_mousewheel_to_canvas,
    enable_window_minmax_buttons,
    place_window_in_work_area,
)


class UserGuideWindowMixin:
    def open_user_guide(self):
        if self._focus_existing_editor("_user_guide_window"):
            return
        guide = tk.Toplevel(self.root)
        guide.title(t("user_guide_title"))
        guide.transient(self.root)
        enable_window_minmax_buttons(guide)
        guide.lift()
        guide.focus_force()
        close_guide = self._register_singleton_editor("_user_guide_window", guide)

        frame = ttk.Frame(guide, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=t("user_guide_title"), style="Header.TLabel").pack(side=tk.TOP, anchor="w")
        subtitle_lbl = ttk.Label(
            frame,
            text=t("user_guide_subtitle"),
            justify="left",
            wraplength=860,
        )
        subtitle_lbl.pack(side=tk.TOP, anchor="w", fill="x", pady=(2, 10))
        bind_dynamic_wraplength(frame, (subtitle_lbl,), padding=28, min_wrap=280)

        close_bar = ttk.Frame(frame)
        close_bar.pack(side=tk.BOTTOM, fill="x", pady=(10, 0))
        ttk.Button(close_bar, text=t("user_guide_close_btn"), command=close_guide).pack(side="right")

        notebook = ttk.Notebook(frame)
        notebook.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        quick_tab = ttk.Frame(notebook)
        details = ttk.Frame(notebook, padding=8)
        notebook.add(quick_tab, text=t("user_guide_quick_tab"))
        notebook.add(details, text=t("user_guide_detail_tab"))

        quick_canvas = tk.Canvas(quick_tab, highlightthickness=0, borderwidth=0)
        quick_scroll = ttk.Scrollbar(quick_tab, orient=tk.VERTICAL, command=quick_canvas.yview)
        quick = ttk.Frame(quick_canvas, padding=14)
        quick_window = quick_canvas.create_window((0, 0), window=quick, anchor="nw")
        quick.bind("<Configure>", lambda _e: quick_canvas.configure(scrollregion=quick_canvas.bbox("all")))
        quick_canvas.bind("<Configure>", lambda e: quick_canvas.itemconfigure(quick_window, width=e.width))
        quick_canvas.configure(yscrollcommand=quick_scroll.set)
        quick_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        quick_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        bind_mousewheel_to_canvas(
            guide,
            quick_canvas,
            should_scroll=lambda: notebook.index("current") == 0,
        )

        diagram = tk.Canvas(quick, height=220, bg="#f7f9fc", highlightthickness=1, highlightbackground="#d7deea")
        diagram.pack(fill="x")
        steps = (
            ("1", t("user_guide_step1"), t("user_guide_step1_hint")),
            ("2", t("user_guide_step2"), t("user_guide_step2_hint")),
            ("3", t("user_guide_step3"), t("user_guide_step3_hint")),
            ("4", t("user_guide_step4"), t("user_guide_step4_hint")),
            ("5", t("user_guide_step5"), t("user_guide_step5_hint")),
        )

        def draw_diagram(_event=None):
            diagram.delete("all")
            actual_w = diagram.winfo_width()
            width = max(actual_w if actual_w > 1 else 680, 520)
            margin = max(44, min(70, int(width * 0.09)))
            gap = (width - margin * 2) / 4
            label_width = max(76, int(gap) - 10)
            centers = [margin + gap * index for index in range(5)]
            for index in range(4):
                diagram.create_line(centers[index] + 24, 66, centers[index + 1] - 24, 66, fill="#6b82a6", width=3, arrow=tk.LAST)
            colors = ("#2457a6", "#2457a6", "#176b4d", "#5c3b8c", "#b56a00")
            for center, color, (number, title, subtitle) in zip(centers, colors, steps):
                diagram.create_oval(center - 24, 42, center + 24, 90, fill=color, outline="")
                diagram.create_text(center, 66, text=number, fill="white", font=("Segoe UI", 14, "bold"))
                diagram.create_text(
                    center,
                    118,
                    text=title,
                    fill="#1f344d",
                    font=("Segoe UI", 9, "bold"),
                    width=label_width,
                    justify="center",
                )
                diagram.create_text(
                    center,
                    150,
                    text=subtitle,
                    fill="#556273",
                    font=("Segoe UI", 8),
                    width=label_width,
                    justify="center",
                )
            diagram.create_text(
                width / 2,
                194,
                text=t("user_guide_diagram_tip"),
                fill="#33455d",
                font=("Segoe UI", 9, "italic"),
                width=max(240, int(width) - 24),
                justify="center",
            )

        diagram.bind("<Configure>", draw_diagram)

        ttk.Label(quick, text=t("user_guide_color_title"), style="WorkflowTitle.TLabel").pack(anchor="w", pady=(14, 8))
        legend = ttk.Frame(quick)
        legend.pack(fill="x")
        legend_items = (
            ("#dff4ea", "#176b4d", t("user_guide_green_title"), t("user_guide_green_desc")),
            ("#fff1cf", "#855b00", t("user_guide_yellow_title"), t("user_guide_yellow_desc")),
            ("#fde4e1", "#9b2c24", t("user_guide_red_title"), t("user_guide_red_desc")),
        )
        legend_labels = []
        for column, (background, foreground, title, body) in enumerate(legend_items):
            legend.columnconfigure(column, weight=1, uniform="legend")
            card = tk.Frame(legend, bg=background, highlightthickness=1, highlightbackground=foreground)
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 6, 0), ipadx=8, ipady=8)
            lbl_title = tk.Label(card, text=title, bg=background, fg=foreground, font=("Segoe UI", 9, "bold"), wraplength=200, justify="left")
            lbl_title.pack(anchor="w")
            lbl_body = tk.Label(card, text=body, bg=background, fg=foreground, font=("Segoe UI", 8), wraplength=200, justify="left")
            lbl_body.pack(anchor="w", pady=(4, 0))
            legend_labels.extend((lbl_title, lbl_body))

        def _resize_legend_wrap(event):
            if event.widget is not legend or event.width <= 1:
                return
            wrap = max(120, (event.width // 3) - 34)
            for lbl in legend_labels:
                if lbl.winfo_exists() and abs(int(float(lbl.cget("wraplength") or 0)) - wrap) >= 2:
                    lbl.configure(wraplength=wrap)

        legend.bind("<Configure>", _resize_legend_wrap, add="+")

        tip = tk.Frame(quick, bg="#e8f1ff", highlightthickness=1, highlightbackground="#6b82a6")
        tip.pack(fill="x", pady=(14, 0), ipady=8)
        tip_title = tk.Label(tip, text=t("user_guide_safety_tip_title"), bg="#e8f1ff", fg="#2457a6", font=("Segoe UI", 9, "bold"), justify="left", wraplength=760)
        tip_title.pack(anchor="w", padx=10)
        tip_body = tk.Label(tip, text=t("user_guide_safety_tip_body"), bg="#e8f1ff", fg="#2457a6", font=("Segoe UI", 9), justify="left", wraplength=760)
        tip_body.pack(anchor="w", padx=10, pady=(2, 0))
        bind_dynamic_wraplength(tip, (tip_title, tip_body), padding=24, min_wrap=240)

        search_bar = ttk.Frame(details)
        search_bar.pack(fill="x", pady=(0, 8))
        ttk.Label(search_bar, text=t("user_guide_search_label")).pack(side="left")
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_bar, textvariable=search_var)
        search_entry.pack(side="left", fill="x", expand=True, padx=(8, 6))
        search_status = ttk.Label(search_bar, text=t("user_guide_search_hint"))
        search_status.pack(side="right", padx=(8, 0))

        suggestions = ttk.Frame(details)
        suggestions.pack(fill="x", pady=(0, 8))
        ttk.Label(suggestions, text=t("user_guide_suggestions_label")).pack(side="left")
        for keyword in get_user_guide_search_suggestions():
            ttk.Button(
                suggestions,
                text=keyword,
                command=lambda value=keyword: search_var.set(value),
            ).pack(side="left", padx=(6, 0))

        guide_text = scrolledtext.ScrolledText(details, wrap=tk.WORD, font=("Segoe UI", 10))
        guide_text.pack(fill=tk.BOTH, expand=True)

        def refresh_search(*_args):
            rendered, count = filter_user_guide_text(get_user_guide_text(), search_var.get())
            guide_text.configure(state=tk.NORMAL)
            guide_text.delete("1.0", tk.END)
            guide_text.insert("1.0", rendered)
            guide_text.configure(state=tk.DISABLED)
            guide_text.yview_moveto(0.0)
            if search_var.get().strip():
                search_status.configure(text=t("user_guide_search_match", count=count) if count else t("user_guide_search_no_match"))
            else:
                search_status.configure(text=t("user_guide_search_hint"))

        search_var.trace_add("write", refresh_search)
        refresh_search()
        place_window_in_work_area(guide, 920, 680, parent=self.root, min_width=700, min_height=460)
