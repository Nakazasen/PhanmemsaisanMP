from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest
from openpyxl.styles import PatternFill

from src.engine.output_cost_row_ordering import (
    OUTPUT_COST_ROW_ORDER_METADATA_SHEET,
    OutputCostRowOrderError,
    read_cost_rows,
    restore_cost_layout,
    save_cost_row_order,
)
from src.engine.manual_special_cost_sections import preserve_manual_special_cost_section


CC_CODE = "1412000030"
SHEET_NAME = "Chi tiết MP"


def _make_workbook(path: Path, common_labels: list[str]) -> Path:
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = SHEET_NAME
    for offset, label in enumerate(common_labels, start=38):
        worksheet.cell(offset, 2).value = 5000000000 + offset
        worksheet.cell(offset, 6).value = offset * 1_000
        worksheet.cell(offset, 18).value = f"=SUM(F{offset}:Q{offset})"
        worksheet.cell(offset, 19).value = label
    workbook.save(path)
    workbook.close()
    return path


def _add_legacy_manual_rows(path: Path, start_row: int = 40) -> None:
    workbook = openpyxl.load_workbook(path)
    try:
        worksheet = workbook[SHEET_NAME]
        worksheet.cell(start_row, 2).value = 5005246286
        worksheet.cell(start_row, 6).value = 1_250_000
        worksheet.cell(start_row, 18).value = f"=SUM(F{start_row}:Q{start_row})"
        worksheet.cell(start_row, 19).value = "manual-A"
        worksheet.cell(start_row, 19).fill = PatternFill("solid", fgColor="00FF00")
        worksheet.cell(start_row + 1, 2).value = 5005246288
        worksheet.cell(start_row + 1, 6).value = 2_500_000
        worksheet.cell(start_row + 1, 18).value = f"=SUM(F{start_row + 1}:Q{start_row + 1})"
        worksheet.cell(start_row + 1, 19).value = "manual-B"

        metadata = workbook.create_sheet("_mp2027_manual_special_cost_meta")
        metadata.sheet_state = "veryHidden"
        metadata.append((
            "sheet_name", "fiscal_year", "cc_code", "common_end_row",
            "manual_start_row", "manual_end_row", "schema_version",
        ))
        metadata.append((SHEET_NAME, None, CC_CODE, start_row - 1, start_row, start_row + 1, 1))
        workbook.save(path)
    finally:
        workbook.close()


def _rows_by_label(path: Path) -> dict[str, tuple[int, object, object, object]]:
    workbook = openpyxl.load_workbook(path, data_only=False)
    try:
        worksheet = workbook[SHEET_NAME]
        return {
            str(worksheet.cell(row, 19).value): (
                row,
                worksheet.cell(row, 2).value,
                worksheet.cell(row, 6).value,
                worksheet.cell(row, 18).value,
            )
            for row in range(38, worksheet.max_row + 1)
            if worksheet.cell(row, 19).value not in (None, "")
        }
    finally:
        workbook.close()


def _save_mixed_layout(path: Path) -> None:
    _make_workbook(path, ["common-A", "common-B"])
    _add_legacy_manual_rows(path)
    rows = read_cost_rows(path, CC_CODE)
    by_label = {row.description: row.row_id for row in rows}
    save_cost_row_order(
        path,
        CC_CODE,
        [by_label[label] for label in ("common-A", "manual-A", "common-B", "manual-B")],
    )


def test_save_order_marks_legacy_manual_rows_and_keeps_mixed_order(tmp_path):
    workbook = tmp_path / "MP_CC_1412000030.xlsx"
    _save_mixed_layout(workbook)

    rows = read_cost_rows(workbook, CC_CODE)

    assert [(row.description, row.row_kind) for row in rows] == [
        ("common-A", "common"),
        ("manual-A", "manual"),
        ("common-B", "common"),
        ("manual-B", "manual"),
    ]
    saved = openpyxl.load_workbook(workbook, data_only=False)
    try:
        assert saved[OUTPUT_COST_ROW_ORDER_METADATA_SHEET].sheet_state == "veryHidden"
        assert "_mp2027_manual_cost_meta" in saved.sheetnames
        assert "_mp2027_manual_special_cost_meta" not in saved.sheetnames
    finally:
        saved.close()


def test_rerun_keeps_manual_money_when_rows_are_mixed(tmp_path):
    source = tmp_path / "FY2027.xlsx"
    generated = _make_workbook(tmp_path / "FY2027-rerun.xlsx", ["common-A", "common-B", "common-C"])
    _save_mixed_layout(source)

    result = restore_cost_layout(generated, CC_CODE, source, source_kind="current_fiscal_year")

    rows = _rows_by_label(generated)
    assert list(rows) == ["common-A", "manual-A", "common-B", "manual-B", "common-C"]
    assert rows["manual-A"][2:] == (1_250_000, "=SUM(F39:Q39)")
    assert result["manual_rows_preserved"] == 2
    assert result["new_common_rows"] == 1


def test_new_fy_keeps_manual_code_description_and_order_but_clears_money(tmp_path):
    source = tmp_path / "FY2026.xlsx"
    generated = _make_workbook(tmp_path / "FY2027.xlsx", ["common-A", "common-B", "common-C"])
    _save_mixed_layout(source)

    restore_cost_layout(generated, CC_CODE, source, source_kind="previous_fiscal_year")

    rows = _rows_by_label(generated)
    assert list(rows) == ["common-A", "manual-A", "common-B", "manual-B", "common-C"]
    assert rows["manual-A"][1:] == (5005246286, None, None)
    workbook = openpyxl.load_workbook(generated, data_only=False)
    try:
        assert workbook[SHEET_NAME]["S39"].fill.fgColor.rgb.endswith("00FF00")
    finally:
        workbook.close()


def test_pipeline_wrapper_restores_saved_mixed_layout(tmp_path):
    source = tmp_path / "FY2027.xlsx"
    generated = _make_workbook(tmp_path / "FY2027-rerun.xlsx", ["common-A", "common-B", "common-C"])
    _save_mixed_layout(source)

    result = preserve_manual_special_cost_section(
        generated,
        CC_CODE,
        source_workbook_path=source,
        source_kind="current_fiscal_year",
    )

    assert list(_rows_by_label(generated)) == ["common-A", "manual-A", "common-B", "manual-B", "common-C"]
    assert result["new_common_rows"] == 1


def test_unmarked_workbook_requires_manual_boundary_confirmation(tmp_path):
    workbook = _make_workbook(tmp_path / "unmarked.xlsx", ["common-A"])

    with pytest.raises(OutputCostRowOrderError, match="dấu mốc"):
        read_cost_rows(workbook, CC_CODE)


def test_reorder_helpers_handle_single_contiguous_noncontiguous_and_boundaries():
    from src.engine.output_cost_row_ordering import (
        reorder_row_ids_by_delta,
        reorder_row_ids_by_drop,
    )

    items = ["r1", "r2", "r3", "r4", "r5", "r6"]
    assert reorder_row_ids_by_delta(items, ["r3", "r4", "r5"], -1) == ["r1", "r3", "r4", "r5", "r2", "r6"]
    assert reorder_row_ids_by_delta(items, ["r3", "r4", "r5"], 1) == ["r1", "r2", "r6", "r3", "r4", "r5"]
    assert reorder_row_ids_by_delta(items, ["r1", "r2"], -1) == items
    assert reorder_row_ids_by_delta(items, ["r5", "r6"], 1) == items
    assert reorder_row_ids_by_delta(items, ["r2", "r4"], -1) == ["r2", "r1", "r4", "r3", "r5", "r6"]
    assert reorder_row_ids_by_delta(items, ["r1", "r4"], -1) == ["r1", "r2", "r4", "r3", "r5", "r6"]
    assert reorder_row_ids_by_delta(items, [], -1) == items
    assert reorder_row_ids_by_delta(items, ["r2"], 0) == items

    assert reorder_row_ids_by_drop(items, ["r2", "r3", "r4"], "r6") == ["r1", "r5", "r6", "r2", "r3", "r4"]
    assert reorder_row_ids_by_drop(items, ["r4", "r5", "r6"], "r1") == ["r4", "r5", "r6", "r1", "r2", "r3"]
    assert reorder_row_ids_by_drop(items, ["r2", "r5"], "r3") == ["r1", "r2", "r5", "r3", "r4", "r6"]
    assert reorder_row_ids_by_drop(items, ["r2", "r3"], "r3") == items
    assert reorder_row_ids_by_drop(items, ["r2"], "missing") == items


def _make_styled_source_order_workbook(path: Path) -> Path:
    from openpyxl.styles import Border, Side

    blue = PatternFill("solid", fgColor="FFCCFFFF")
    thin_border = Border(
        left=Side(style="medium"),
        right=Side(style="medium"),
        top=Side(style="hair"),
        bottom=Side(style="hair"),
    )
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    for r in range(38, 60):
        for c in range(6, 20):
            cell = ws.cell(r, c)
            cell.fill = PatternFill("solid", fgColor="FFCCFFFF")
            cell.border = Border(
                left=Side(style="medium"),
                right=Side(style="medium"),
                top=Side(style="hair"),
                bottom=Side(style="hair"),
            )
        ws.row_dimensions[r].height = 13.0

    meta = wb.create_sheet("_mp2027_source_order_meta")
    meta.sheet_state = "veryHidden"
    meta.append(("sheet", "row", "note"))

    def put(row: int, acc: int, desc: str, src: str | None = None):
        ws.cell(row, 2).value = acc
        ws.cell(row, 6).value = row * 100
        ws.cell(row, 18).value = f"=SUM(F{row}:Q{row})"
        ws.cell(row, 19).value = desc
        ws.cell(row, 6).fill = blue
        ws.cell(row, 6).border = thin_border
        if src:
            meta.append((SHEET_NAME, row, f"source_file={src}; original_row={row}; source-order-complete-v1"))

    put(38, 5005066281, "Electric", "facility.xlsx")
    # row 39 blank separator between facility and ga
    put(40, 5005056281, "Tiền gas", "ga.xlsx")
    # row 41 blank separator between ga and birthday
    put(42, 5004086291, "Birthday", "birthday.xlsx")
    # row 43 blank separator between birthday and detached ga items
    put(44, 5005016372, "Hand wash", "ga.xlsx")
    put(45, 5005016372, "Toilet paper", "ga.xlsx")
    ws.cell(46, 19).value = "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
    put(47, 5005246288, "Manual custom", None)

    manual_meta = wb.create_sheet("_mp2027_manual_cost_meta")
    manual_meta.sheet_state = "veryHidden"
    manual_meta.append((
        "sheet_name", "fiscal_year", "cc_code",
        "common_end_row", "manual_start_row", "manual_end_row", "schema_version",
    ))
    manual_meta.append((SHEET_NAME, None, CC_CODE, 45, 47, 47, 1))

    # Also simulate 2 trailing rows previously stripped with _style = None (like 82-87 bug).
    for stripped_row in (48, 49):
        for c in range(1, 21):
            ws.cell(stripped_row, c)._style = None

    wb.save(path)
    wb.close()
    return path


def test_save_and_restore_preserve_blank_group_rows_separator_ccffff_styles_and_sync_meta(tmp_path):
    wb_path = _make_styled_source_order_workbook(tmp_path / f"MP_CC_{CC_CODE}.xlsx")
    rows = read_cost_rows(wb_path, CC_CODE)
    by_desc = {row.description: row.row_id for row in rows}

    # Merge Hand wash + Toilet paper directly after Tiền gas (same source_file ga.xlsx -> 1 fewer blank row).
    new_order = [
        by_desc["Electric"],
        by_desc["Tiền gas"],
        by_desc["Hand wash"],
        by_desc["Toilet paper"],
        by_desc["Birthday"],
        by_desc["Manual custom"],
    ]
    res = save_cost_row_order(wb_path, CC_CODE, new_order)
    assert res["blank_rows_written"] == 2

    wb = openpyxl.load_workbook(wb_path, data_only=False)
    try:
        ws = wb[SHEET_NAME]
        assert ws.cell(38, 19).value == "Electric"
        assert ws.cell(39, 19).value is None
        assert ws.cell(40, 19).value == "Tiền gas"
        assert ws.cell(41, 19).value == "Hand wash"
        assert ws.cell(42, 19).value == "Toilet paper"
        assert ws.cell(43, 19).value is None
        assert ws.cell(44, 19).value == "Birthday"
        assert ws.cell(45, 19).value == "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
        assert ws.cell(46, 19).value == "Manual custom"
        assert ws.cell(46, 18).value == "=SUM(F46:Q46)"

        # Surplus row 47 and previously stripped rows 48-49 all retain/restore #CCFFFF + borders.
        for blank_r in (39, 43, 47, 48, 49):
            cell = ws.cell(blank_r, 6)
            assert cell.value is None
            assert cell.fill.fill_type == "solid"
            assert str(cell.fill.fgColor.rgb).upper().endswith("CCFFFF")
            assert cell.border.left.style == "medium"
            assert cell.border.top.style == "hair"

        # _mp2027_source_order_meta row indices are synced to the new physical rows.
        meta = wb["_mp2027_source_order_meta"]
        synced = {
            int(meta.cell(r, 2).value): str(meta.cell(r, 3).value)
            for r in range(2, meta.max_row + 1)
        }
        assert set(synced.keys()) == {38, 40, 41, 42, 44}
        assert "facility.xlsx" in synced[38]
        assert "ga.xlsx" in synced[41]
        assert "ga.xlsx" in synced[42]
        assert "birthday.xlsx" in synced[44]
    finally:
        wb.close()


def test_reset_cost_row_order_separates_mixed_manual_rows_and_restores_source_order(tmp_path, caplog):
    from src.engine.output_cost_row_ordering import (
        has_saved_cost_row_order,
        reset_cost_row_order,
    )

    source = _make_styled_source_order_workbook(tmp_path / f"MP_CC_{CC_CODE}.xlsx")
    assert reset_cost_row_order(source, CC_CODE) == {"reset": False, "common_rows": 0, "manual_rows": 0}

    rows = read_cost_rows(source, CC_CODE)
    by_desc = {row.description: row.row_id for row in rows}
    save_cost_row_order(
        source,
        CC_CODE,
        [
            by_desc["Electric"],
            by_desc["Manual custom"],
            by_desc["Tiền gas"],
            by_desc["Hand wash"],
            by_desc["Toilet paper"],
            by_desc["Birthday"],
        ],
    )
    assert has_saved_cost_row_order(source, CC_CODE)

    # Rerunning while override exists warns and reports used_saved_cost_row_order=True.
    rerun = _make_styled_source_order_workbook(tmp_path / "rerun.xlsx")
    with caplog.at_level("WARNING"):
        result = preserve_manual_special_cost_section(
            rerun, CC_CODE, source_workbook_path=source, source_kind="current_fiscal_year"
        )
    assert result["used_saved_cost_row_order"] is True
    assert any(CC_CODE in rec.message for rec in caplog.records)

    # Reset safely groups Manual custom below CHI PHÍ RIÊNG and removes override sheet.
    reset_res = reset_cost_row_order(source, CC_CODE)
    assert reset_res == {"reset": True, "common_rows": 5, "manual_rows": 1}
    assert not has_saved_cost_row_order(source, CC_CODE)

    fresh = _make_workbook(tmp_path / "fresh_source_order.xlsx", ["Birthday", "Electric"])
    after_reset = preserve_manual_special_cost_section(
        fresh, CC_CODE, source_workbook_path=source, source_kind="current_fiscal_year"
    )
    assert after_reset["used_saved_cost_row_order"] is False
    assert after_reset["manual_rows_preserved"] == 1
    assert list(_rows_by_label(fresh)) == [
        "Birthday",
        "Electric",
        "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG",
        "Manual custom",
    ]


def test_tkinter_cost_row_ordering_dialog_scrollbars_see_multi_move_drag_and_reset(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    from src import universal_app
    from src.engine.output_cost_row_ordering import has_saved_cost_row_order

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tkinter display unavailable: {exc}")
    root.withdraw()

    wb_path = _make_styled_source_order_workbook(tmp_path / f"MP_CC_{CC_CODE}.xlsx")
    infos = []
    def _require_dialog_parent(parent):
        assert isinstance(parent, tk.Toplevel)

    monkeypatch.setattr(
        universal_app.messagebox,
        "showinfo",
        lambda title, msg, *, parent: (_require_dialog_parent(parent), infos.append((title, msg)))[1],
    )
    monkeypatch.setattr(
        universal_app.messagebox,
        "showerror",
        lambda title, msg, *, parent=None: (_ for _ in ()).throw(AssertionError(msg)),
    )
    monkeypatch.setattr(
        universal_app.messagebox,
        "askyesno",
        lambda _t, _m, *, parent: (_require_dialog_parent(parent), True)[1],
    )

    app = object.__new__(universal_app.MPManagerApp)
    app.root = root
    try:
        app._open_cost_row_ordering_dialog(str(wb_path))
        editor = app._output_cost_row_order_editor
        editor.update_idletasks()

        def walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)

        widgets = list(walk(editor))
        trees = [w for w in widgets if isinstance(w, ttk.Treeview)]
        scrollbars = [w for w in widgets if isinstance(w, ttk.Scrollbar)]
        buttons = {w.cget("text"): w for w in widgets if isinstance(w, ttk.Button)}
        assert len(trees) == 1
        assert len(scrollbars) == 2
        orients = {str(sb.cget("orient")) for sb in scrollbars}
        assert orients == {"vertical", "horizontal"}

        tree = trees[0]
        assert str(tree.cget("selectmode")) == "extended"
        assert tree.heading("kind", "text") == "Loại"
        assert str(buttons["Đặt lại theo thứ tự tệp nguồn"].cget("state")) == "disabled"

        see_calls = []
        orig_see = tree.see
        tree.see = lambda item: (see_calls.append(item), orig_see(item))

        # Select contiguous 3-row cluster (#3 Birthday, #4 Hand wash, #5 Toilet paper) and move Up.
        initial_ids = list(tree.get_children())
        cluster = initial_ids[2:5]
        tree.selection_set(cluster)
        buttons["Lên"].invoke()
        after_up = list(tree.get_children())
        assert after_up == [initial_ids[0], *cluster, initial_ids[1], initial_ids[5]]
        assert list(tree.selection()) == cluster
        assert see_calls and see_calls[-1] == cluster[0]

        # Move same 3-row cluster back Down.
        buttons["Xuống"].invoke()
        assert list(tree.get_children()) == initial_ids
        assert list(tree.selection()) == cluster
        assert see_calls[-1] == cluster[-1]

        # Shift / Ctrl clicks leave native multi-selection untouched; pressing on
        # a row inside a multi-selection preserves the cluster for drag-and-drop.
        row_at_y = {10: initial_ids[0], 50: cluster[1]}
        monkeypatch.setattr(tree, "identify_region", lambda _x, _y: "cell")
        monkeypatch.setattr(tree, "identify_row", lambda y: row_at_y.get(y, ""))
        scroll_calls = []
        orig_yscroll = tree.yview_scroll
        monkeypatch.setattr(
            tree,
            "yview_scroll",
            lambda number, what: (scroll_calls.append((number, what)), orig_yscroll(number, what)),
        )

        tree.selection_set(cluster)
        tree.event_generate("<ButtonPress-1>", x=10, y=50, state=0)
        assert list(tree.selection()) == cluster
        tree.event_generate("<B1-Motion>", x=10, y=10, state=0x0100)
        assert scroll_calls and scroll_calls[-1] == (-1, "units")
        tree.event_generate("<ButtonRelease-1>", x=10, y=10, state=0x0100)
        assert list(tree.get_children())[:3] == cluster
        assert list(tree.selection()) == cluster

        # Plain click without dragging collapses multi-selection on release.
        tree.event_generate("<ButtonPress-1>", x=10, y=50, state=0)
        tree.event_generate("<ButtonRelease-1>", x=10, y=50, state=0x0100)
        assert list(tree.selection()) == [cluster[1]]

        # Save via dialog button and verify #CCFFFF styles remain intact.
        buttons["Lưu"].invoke()
        assert has_saved_cost_row_order(wb_path, CC_CODE)
        saved_wb = openpyxl.load_workbook(wb_path)
        try:
            saved_ws = saved_wb[SHEET_NAME]
            for check_row in range(38, 50):
                assert saved_ws.cell(check_row, 6).fill.fgColor.rgb.endswith("CCFFFF")
                assert saved_ws.cell(check_row, 6).border.bottom.style is not None
        finally:
            saved_wb.close()

        # Re-open dialog: override banner is shown and Reset button is enabled.
        app._open_cost_row_ordering_dialog(str(wb_path))
        editor2 = app._output_cost_row_order_editor
        editor2.update_idletasks()
        widgets2 = list(walk(editor2))
        buttons2 = {w.cget("text"): w for w in widgets2 if isinstance(w, ttk.Button)}
        labels2 = [str(w.cget("text")) for w in widgets2 if isinstance(w, ttk.Label)]
        assert any("ghi đè" in text for text in labels2)
        assert str(buttons2["Đặt lại theo thứ tự tệp nguồn"].cget("state")) == "normal"
        buttons2["Đặt lại theo thứ tự tệp nguồn"].invoke()
        assert not has_saved_cost_row_order(wb_path, CC_CODE)
        assert str(buttons2["Đặt lại theo thứ tự tệp nguồn"].cget("state")) == "disabled"
        buttons2["Đóng"].invoke()
    finally:
        root.destroy()


def test_heal_trailing_stripped_rows_at_sheet_end_and_preserve_manual_meta_fy(tmp_path):
    from openpyxl.styles import Border, Side

    path = tmp_path / f"MP_CC_{CC_CODE}.xlsx"
    ccffff = PatternFill("solid", fgColor="FFCCFFFF")
    thin = Border(left=Side("thin"), right=Side("thin"), top=Side("thin"), bottom=Side("thin"))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    for r in range(38, 42):
        for c in range(6, 19):
            ws.cell(r, c).fill = ccffff
            ws.cell(r, c).border = thin
    ws.cell(38, 2, 5001)
    ws.cell(38, 19, "GA gas")
    # Row 39 stays an intact #CCFFFF blank row; rows 42..45 are stripped at end of sheet.
    ws.cell(40, 2, 5002)
    ws.cell(40, 19, "IT sys")
    ws.cell(41, 19, "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG")
    for r in range(42, 46):
        ws.row_dimensions[r].height = 13.0
        for c in range(1, 21):
            ws.cell(r, c)._style = None
    mm = wb.create_sheet("_mp2027_manual_cost_meta")
    mm.append(
        ["sheet_name", "fiscal_year", "cc_code", "common_end_row", "manual_start_row", "manual_end_row", "schema_version"]
    )
    mm.append([SHEET_NAME, 2027, CC_CODE, 40, 42, 41, 1])
    wb.save(path)
    wb.close()

    rows = read_cost_rows(path, CC_CODE)
    save_cost_row_order(path, CC_CODE, [r.row_id for r in rows])

    wb_after = openpyxl.load_workbook(path)
    try:
        ws_after = wb_after[SHEET_NAME]
        for r in range(42, 46):
            assert ws_after.cell(r, 6).fill.fgColor.rgb.endswith("CCFFFF")
            assert ws_after.cell(r, 6).border.bottom.style == "thin"
        assert wb_after["_mp2027_manual_cost_meta"].cell(2, 2).value == 2027
    finally:
        wb_after.close()


def test_mapped_tkinter_cost_row_ordering_cjk_width_heading_and_empty_drop_top_scroll_and_source_editor_see(tmp_path):
    import time
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk

    from src import universal_app
    from src.utils.source_manifest import write_source_manifest_xlsx

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tkinter display unavailable: {exc}")
    root.geometry("200x200-3000-3000")
    root.update_idletasks()

    def walk(widget):
        yield widget
        for child in widget.winfo_children():
            yield from walk(child)

    try:
        long_jp = "Row 01 " + ("日本語の長い費目説明テスト" * 4)
        p_long = tmp_path / f"MP_CC_{CC_CODE}.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = SHEET_NAME
        for i in range(1, 35):
            r = 37 + i
            ws.cell(r, 2, 5005000000 + i)
            ws.cell(r, 19, long_jp if i == 1 else f"Row {i:02d} item")
        ws.cell(72, 19, "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG")
        mm = wb.create_sheet("_mp2027_manual_cost_meta")
        mm.append(
            ["sheet_name", "fiscal_year", "cc_code", "common_end_row", "manual_start_row", "manual_end_row", "schema_version"]
        )
        mm.append([SHEET_NAME, 2027, CC_CODE, 71, 73, 72, 1])
        wb.save(p_long)
        wb.close()

        app = object.__new__(universal_app.MPManagerApp)
        app.root = root
        app._output_cost_row_order_editor = None
        app._open_cost_row_ordering_dialog(str(p_long))
        editor = app._output_cost_row_order_editor
        editor.geometry("960x580-3000-3000")
        editor.update()

        tree = next(w for w in walk(editor) if isinstance(w, ttk.Treeview))
        style_font = ttk.Style(editor).lookup("Treeview", "font") or "TkDefaultFont"
        font_obj = (
            tkfont.nametofont(style_font)
            if style_font in tkfont.names(editor)
            else tkfont.Font(root=editor, font=style_font)
        )
        assert int(tree.column("description", "width")) >= font_obj.measure(long_jp)

        # Drag row 5 onto heading bar (y=8) -> moves to top.
        children = list(tree.get_children())
        b5 = tree.bbox(children[4])
        assert b5, "Expected mapped Treeview row bbox"
        tree.event_generate("<ButtonPress-1>", x=50, y=b5[1] + b5[3] // 2, state=0)
        tree.event_generate("<B1-Motion>", x=50, y=8, state=0x0100)
        tree.event_generate("<ButtonRelease-1>", x=50, y=8, state=0x0100)
        editor.update()
        assert next(iter(tree.get_children())) == children[4]

        # When scrolled down, hovering 10px below heading triggers upward edge auto-scroll; <Escape> stops it.
        tree.yview_moveto(0.4)
        editor.update()
        yv_before = tree.yview()[0]
        first_vis_y = tree.bbox(tree.identify_row(35))[1]
        tree.event_generate("<ButtonPress-1>", x=50, y=first_vis_y + 30, state=0)
        tree.event_generate("<B1-Motion>", x=50, y=first_vis_y + 8, state=0x0100)
        editor.update()
        assert tree.yview()[0] < yv_before
        editor.event_generate("<Escape>")
        editor.update()
        yv_esc = tree.yview()[0]
        time.sleep(0.1)
        editor.update()
        assert tree.yview()[0] == yv_esc
        before_rel = list(tree.get_children())
        tree.event_generate("<ButtonRelease-1>", x=50, y=first_vis_y + 8, state=0x0100)
        editor.update()
        assert list(tree.get_children()) == before_rel
        editor.destroy()

        # Short list: drop row 0 into empty space below last row -> moves to bottom.
        p_short_named = tmp_path / "MP_CC_1412000041.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = SHEET_NAME
        for i in range(1, 4):
            ws.cell(37 + i, 2, 5000 + i)
            ws.cell(37 + i, 19, f"Short {i}")
        mm = wb.create_sheet("_mp2027_manual_cost_meta")
        mm.append(
            ["sheet_name", "fiscal_year", "cc_code", "common_end_row", "manual_start_row", "manual_end_row", "schema_version"]
        )
        mm.append([SHEET_NAME, 2027, "1412000041", 40, 42, 41, 1])
        wb.save(p_short_named)
        wb.close()

        app._open_cost_row_ordering_dialog(str(p_short_named))
        editor2 = app._output_cost_row_order_editor
        editor2.geometry("960x580-3000-3000")
        editor2.update()
        t2 = next(w for w in walk(editor2) if isinstance(w, ttk.Treeview))
        ch2 = list(t2.get_children())
        b0 = t2.bbox(ch2[0])
        empty_y = t2.winfo_height() - 40
        t2.event_generate("<ButtonPress-1>", x=50, y=b0[1] + b0[3] // 2, state=0)
        t2.event_generate("<B1-Motion>", x=50, y=empty_y, state=0x0100)
        t2.event_generate("<ButtonRelease-1>", x=50, y=empty_y, state=0x0100)
        editor2.update()
        assert list(t2.get_children()) == [ch2[1], ch2[2], ch2[0]]
        editor2.destroy()

        # open_source_order_editor.move_selected() calls tree.focus() and tree.see().
        src_dir = tmp_path / "src_order"
        src_dir.mkdir()
        entries = []
        for idx in range(1, 5):
            fname = f"file_{idx:02d}.xlsx"
            (src_dir / fname).write_bytes(b"fixture")
            entries.append({"order": str(idx), "category": "ga", "filename": fname, "enabled": "1", "status": "recognized"})
        write_source_manifest_xlsx(str(src_dir), entries)
        app.source_dir = tk.StringVar(root, value=str(src_dir))
        app.headcount_source_dir = tk.StringVar(root, value="")
        app.fiscal_year = tk.StringVar(root, value="2027")
        app._source_order_editor = None
        app.log = lambda _msg: None
        app._mark_preflight_stale = lambda **_kw: None
        app.open_source_order_editor()
        src_editor = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
        src_editor.geometry("960x580-3000-3000")
        src_editor.update()
        stree = next(w for w in walk(src_editor) if isinstance(w, ttk.Treeview))
        sbuttons = {w.cget("text"): w for w in walk(src_editor) if isinstance(w, ttk.Button)}
        seen_items = []
        orig_see = stree.see
        stree.see = lambda item: (seen_items.append(item), orig_see(item))
        first_item = stree.get_children()[0]
        stree.selection_set(first_item)
        sbuttons["Xuống"].invoke()
        src_editor.update()
        assert stree.get_children()[1] == first_item
        assert stree.focus() == first_item
        assert seen_items and seen_items[-1] == first_item
        src_editor.destroy()
    finally:
        root.destroy()


def test_cost_row_ordering_ignores_template_formula_tail_and_restores_formulas_on_save_reset_and_restore(tmp_path):
    from openpyxl.styles import PatternFill
    from src.engine.output_cost_row_ordering import (
        read_cost_rows,
        reset_cost_row_order,
        restore_cost_layout,
        save_cost_row_order,
    )

    wb_path = tmp_path / f"MP_CC_{CC_CODE}.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    blue = PatternFill("solid", fgColor="FFCCFFFF")
    for r in range(38, 121):
        ws.cell(r, 6).fill = blue
    ws.cell(38, 2).value = 5005066281
    ws.cell(38, 6).value = 1000
    ws.cell(38, 18).value = "=SUM(F38:Q38)"
    ws.cell(38, 19).value = "Electric"
    ws.cell(39, 2).value = 5005056281
    ws.cell(39, 6).value = 2000
    ws.cell(39, 18).value = "=SUM(F39:Q39)"
    ws.cell(39, 19).value = "Tiền gas"
    wb.create_sheet("勘定科目")
    wb.save(wb_path)
    wb.close()

    # Initial preservation writes separator at 40 and restores formulas 40..120.
    preserve_manual_special_cost_section(wb_path, CC_CODE)

    # User adds a manual cost row directly in Excel at row 41 (above the 42..120 formula tail).
    wb_edit = openpyxl.load_workbook(wb_path, data_only=False)
    try:
        ws_edit = wb_edit[SHEET_NAME]
        ws_edit["B41"].value = 5005246288
        ws_edit["F41"].value = 50000
        ws_edit["S41"].value = "Manual added in Excel"
        wb_edit.save(wb_path)
    finally:
        wb_edit.close()

    # read_cost_rows must ignore blank formula-only rows 42..120 and classify row 41 as manual.
    rows = read_cost_rows(wb_path, CC_CODE)
    assert [(r.row_kind, r.description) for r in rows] == [
        ("common", "Electric"),
        ("common", "Tiền gas"),
        ("manual", "Manual added in Excel"),
    ]

    # Interleave manual row between Electric and Tiền gas, then save.
    save_cost_row_order(wb_path, CC_CODE, [rows[0].row_id, rows[2].row_id, rows[1].row_id])
    wb_saved = openpyxl.load_workbook(wb_path, data_only=False)
    try:
        ws_saved = wb_saved[SHEET_NAME]
        assert ws_saved["S39"].value == "Manual added in Excel"
        assert ws_saved["S41"].value == "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
        assert "VLOOKUP($B41,勘定科目!$A:$H" in str(ws_saved["C41"].value)
        assert ws_saved["D41"].value == '=IF(C41="","",VLOOKUP($B41,勘定科目!$A:$E,4,0))'
        for blank_r in (42, 80, 120):
            assert f"VLOOKUP($B{blank_r},勘定科目!$A:$H" in str(ws_saved.cell(blank_r, 3).value)
            assert ws_saved.cell(blank_r, 4).value == f'=IF(C{blank_r}="","",VLOOKUP($B{blank_r},勘定科目!$A:$E,4,0))'
            assert ws_saved.cell(blank_r, 18).value == f"=SUM(F{blank_r}:Q{blank_r})"
    finally:
        wb_saved.close()

    # Restore layout onto a freshly generated FY2028 workbook (previous_fiscal_year).
    fresh_path = tmp_path / f"MP_CC_{CC_CODE}_fy2028.xlsx"
    wb_fresh = openpyxl.Workbook()
    ws_fresh = wb_fresh.active
    ws_fresh.title = SHEET_NAME
    for r in range(38, 121):
        ws_fresh.cell(r, 6).fill = blue
    ws_fresh.cell(38, 2).value = 5005066281
    ws_fresh.cell(38, 6).value = 1500
    ws_fresh.cell(38, 18).value = "=SUM(F38:Q38)"
    ws_fresh.cell(38, 19).value = "Electric"
    ws_fresh.cell(39, 2).value = 5005056281
    ws_fresh.cell(39, 6).value = 2500
    ws_fresh.cell(39, 18).value = "=SUM(F39:Q39)"
    ws_fresh.cell(39, 19).value = "Tiền gas"
    wb_fresh.create_sheet("勘定科目")
    wb_fresh.save(fresh_path)
    wb_fresh.close()

    restore_cost_layout(fresh_path, CC_CODE, wb_path, source_kind="previous_fiscal_year")
    wb_restored = openpyxl.load_workbook(fresh_path, data_only=False)
    try:
        ws_r = wb_restored[SHEET_NAME]
        assert ws_r["S39"].value == "Manual added in Excel"
        assert ws_r["F39"].value is None
        assert "VLOOKUP($B39,勘定科目!$A:$H" in str(ws_r["C39"].value)
        assert ws_r["R39"].value == "=SUM(F39:Q39)"
        assert ws_r["S41"].value == "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
        assert "VLOOKUP($B42,勘定科目!$A:$H" in str(ws_r["C42"].value)
        assert ws_r["R120"].value == "=SUM(F120:Q120)"
    finally:
        wb_restored.close()

    # Reset order back to default and confirm formulas below CHI PHÍ RIÊNG remain intact.
    reset_cost_row_order(fresh_path, CC_CODE)
    wb_reset = openpyxl.load_workbook(fresh_path, data_only=False)
    try:
        ws_rs = wb_reset[SHEET_NAME]
        assert ws_rs["S40"].value == "CHI PHÍ RIÊNG - NHẬP THỦ CÔNG"
        assert ws_rs["S41"].value == "Manual added in Excel"
        assert "VLOOKUP($B40,勘定科目!$A:$H" in str(ws_rs["C40"].value)
        assert ws_rs["R41"].value == "=SUM(F41:Q41)"
        assert "VLOOKUP($B42,勘定科目!$A:$H" in str(ws_rs["C42"].value)
        assert ws_rs["R120"].value == "=SUM(F120:Q120)"
    finally:
        wb_reset.close()
