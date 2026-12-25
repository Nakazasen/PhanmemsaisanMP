"""Regression tests for rows 1155-1243 improvements and FY2028 System Cost fixes."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from pathlib import Path

from openpyxl import Workbook
import pandas as pd
import pytest

from src.db.loader import load_uniform_entitlements
from src.db.schema import create_schema
from src.engine.complete_v1_source_order_writer import GENERATED_FILE_ORDER_POLICIES
from src.engine.hub_builder import HubBuilder
from src.engine.system_cost_preview import _summary_columns, preview_system_cost_file_order
from src.engine.system_cost_writer import NOTE_COL, apply_system_cost_to_open_workbook
from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS
from src.engine.variance_analyzer import scan_directories_and_pair_files
from src.parsers.it_sim import _parse_component_sheet
from src.services.batch_publication import BatchPublicationError, publish_selected_cc_batch
from src.services.fiscal_run import (
    ISSUE_WARNING,
    SourceIssue,
    create_fiscal_run_context,
    preflight_fiscal_run,
)
from src.services.preflight_cache import preflight_fingerprint
from src.services.run_history import publish_run_output
from src.services.uniform_policy_store import (
    UniformPolicyRow,
    UniformPolicyTable,
    default_uniform_policy_path,
    find_previous_uniform_policy,
    load_uniform_policy_table,
    save_uniform_policy_table,
    sync_policy_with_form,
)
from src.universal_app import _localized_preflight_issue_warning
from src.utils.fiscal_periods import (
    SystemSourcePeriodError,
    is_single_full_fy_system_source,
    map_system_source_periods,
)
from src.utils.template_resolver import (
    find_output_workbook_for_cc,
    read_workbook_cc_code,
    resolve_cc_template_and_output_name,
    resolve_master_template_file,
    scan_template_directory,
)


def _make_hub_workbook(
    path: Path,
    cc_code: str | None,
    *,
    cost_centers: list[tuple[str, str]] | None = None,
    exchange_rate: float = 25750.0,
) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "内訳ﾘｽﾄ(4～3月)"
    ws["B2"] = exchange_rate
    months = [4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3]
    for offset, month in enumerate(months):
        ws.cell(row=4, column=6 + offset, value=month)
    ws.cell(row=4, column=18, value="合計")
    if cc_code is not None:
        ws["B5"] = int(cc_code) if cc_code.isdigit() else cc_code

    cc_ws = wb.create_sheet("原価センタ")
    cc_ws.append(["原価センタ", "テキスト", "No.", "採算区分", "原価区分"])
    for idx, (code, name) in enumerate(cost_centers or [("1412000006", "メカ製造技術1課")], start=1):
        cc_ws.append([code, name, idx, "部外間接1", "製造"])

    acc_ws = wb.create_sheet("勘定科目")
    acc_ws.append(["勘定科目", "テキスト"])
    acc_ws.append([5005246282, "システム課金"])

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    wb.close()
    return path


def _make_policy_table(rows: list[tuple[str, str, set[str]]], extra_cols: list[str] | None = None) -> UniformPolicyTable:
    extras = list(extra_cols or [])
    policy_rows = []
    for cc_code, name_jp, ticked in rows:
        policy_rows.append(
            UniformPolicyRow(
                cc_code=cc_code,
                name_jp=name_jp,
                marks={spec.key: spec.key in ticked for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS},
                extra_values={col: f"note-{cc_code}" for col in extras},
            )
        )
    return UniformPolicyTable(rows=policy_rows, extra_columns=extras)


# --- Mục 1: Uniform policy store & partial per-CC coverage ---

def test_uniform_policy_store_roundtrip_inherit_and_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("MP_MANAGER_SHARED_POLICY_DIR", str(tmp_path / "_no_shared_policy"))
    p2028 = Path(default_uniform_policy_path(tmp_path, 2028))
    table = _make_policy_table(
        [
            ("1412000006", "メカ製造技術1課", {"pants", "long_sleeve"}),
            ("1412C00001", "労働組合", {"white_hat"}),
            ("1412000099", "旧課", {"polo"}),
        ],
        extra_cols=["Ghi chú nội bộ"],
    )
    save_uniform_policy_table(p2028, table)

    reloaded = load_uniform_policy_table(p2028)
    assert reloaded.extra_columns == ["Ghi chú nội bộ"]
    by_cc = {row.cc_code: row for row in reloaded.rows}
    assert set(by_cc) == {"1412000006", "1412C00001", "1412000099"}
    assert by_cc["1412000006"].marks["pants"] is True
    assert by_cc["1412000006"].marks["polo"] is False
    assert by_cc["1412C00001"].marks["white_hat"] is True
    assert by_cc["1412C00001"].extra_values["Ghi chú nội bộ"] == "note-1412C00001"

    found = find_previous_uniform_policy(tmp_path, 2029)
    assert found == (2028, str(p2028.resolve()))

    form_rows = [
        UniformPolicyRow(cc_code="1412000006", name_jp="メカ製造技術1課 (改)"),
        UniformPolicyRow(cc_code="1412C00001", name_jp="労働組合"),
        UniformPolicyRow(cc_code="1412000109", name_jp="KDTPS推進課"),
    ]
    merged, added, removed = sync_policy_with_form(reloaded, form_rows)
    assert added == ["1412000109"]
    assert removed == ["1412000099"]
    merged_by_cc = {row.cc_code: row for row in merged.rows}
    assert merged_by_cc["1412000006"].marks["pants"] is True
    assert merged_by_cc["1412000006"].name_jp == "メカ製造技術1課 (改)"
    assert merged_by_cc["1412000109"].has_any_mark() is False


def test_load_uniform_entitlements_allows_unmatched_ccs_when_enabled(tmp_path):
    policy_path = Path(default_uniform_policy_path(tmp_path, 2028))
    save_uniform_policy_table(
        policy_path,
        _make_policy_table([
            ("1412000006", "メカ製造技術1課", {"pants"}),
            ("1412000099", "旧課", {"polo"}),
        ]),
    )
    conn = sqlite3.connect(":memory:")
    try:
        create_schema(conn)
        conn.executemany(
            "INSERT INTO dim_cost_centers (code, name_jp, saisan_type, cost_type) VALUES (?, ?, '部外間接1', '製造')",
            [("1412000006", "メカ製造技術1課"), ("1412000109", "KDTPS推進課")],
        )
        conn.commit()
        with pytest.raises(ValueError, match="không khớp"):
            load_uniform_entitlements(conn, str(policy_path), fiscal_year=2028)

        inserted = load_uniform_entitlements(
            conn,
            str(policy_path),
            fiscal_year=2028,
            allow_unmatched_cost_centers=True,
        )
        assert inserted == len(SOURCE_BACKED_UNIFORM_ITEM_SPECS)
        stored_ccs = {row[0] for row in conn.execute("SELECT DISTINCT cc_code FROM map_cost_center_uniform_items")}
        assert stored_ccs == {"1412000006"}
    finally:
        conn.close()


def test_preflight_keeps_uniform_policy_usable_with_warning_for_new_ccs(tmp_path):
    form_path = _make_hub_workbook(
        tmp_path / "docs" / "MP2028" / "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver01).xlsx",
        "1412000006",
        cost_centers=[
            ("1412000006", "メカ製造技術1課"),
            ("1412000109", "KDTPS推進課"),
        ],
    )
    hc_dir = tmp_path / "raw" / "FY2028" / "hc"
    hc_dir.mkdir(parents=True)
    policy_path = Path(default_uniform_policy_path(tmp_path, 2028))
    save_uniform_policy_table(
        policy_path,
        _make_policy_table([("1412000006", "メカ製造技術1課", {"pants"})]),
    )
    context = create_fiscal_run_context(
        2028,
        template_path=str(form_path),
        source_dir=str(tmp_path / "docs" / "MP2028"),
        headcount_source_dir=str(hc_dir),
        uniform_policy_path=str(policy_path),
        exchange_rate=25750.0,
        exchange_rate_source="test",
        base_dir=tmp_path,
    )
    report = preflight_fiscal_run(context)
    warnings = [issue for issue in report.warning_issues if issue.code == "UNIFORM_CC_PARTIAL_COVERAGE"]
    assert len(warnings) == 1
    assert "1412000109" in warnings[0].reason
    assert report.usable_sources["uniform_policy"] == (str(policy_path.resolve()),)
    assert any(check.category == "form_uniform_master" and check.status == "WARNING" for check in report.checks)

    localized = _localized_preflight_issue_warning(
        SourceIssue("form_uniform_master", str(policy_path), 2028, warnings[0].reason, "", code="UNIFORM_CC_PARTIAL_COVERAGE", severity=ISSUE_WARNING)
    )
    assert "1412000109" in localized
    assert "Quy định đồng phục" in localized


def test_uniform_policy_editor_builds_in_tkinter(tmp_path):
    tk = pytest.importorskip("tkinter")
    from src.ui.uniform_policy_dialog import build_uniform_policy_editor

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    root.withdraw()
    try:
        form_path = _make_hub_workbook(tmp_path / "FORM.xlsx", "1412000006")
        editor = build_uniform_policy_editor(
            root,
            fiscal_year=2028,
            project_root=tmp_path,
            template_path=form_path,
            current_policy_path=None,
            on_saved=lambda _path: None,
        )
        assert "FY2028" in editor.title()
        editor.destroy()
    finally:
        root.destroy()


# --- Mục 2: Single-file full-FY System Cost ---

def test_single_system_cost_file_with_fy_marker_and_release_date_covers_full_fy():
    path = "docs/MP2028/システム課金金額(System charging amount)_FY2028_Simulation_20261209.xls"
    assignments = map_system_source_periods([path], 2028, allow_single_full_fy=True)
    assert len(assignments) == 1
    assert len(assignments[0].periods) == 12
    assert assignments[0].periods[0] == "202704"
    assert assignments[0].periods[-1] == "202803"
    assert is_single_full_fy_system_source(path, 2028, total_files=1) is True
    assert is_single_full_fy_system_source(path, 2028, total_files=2) is False


def test_single_system_cost_file_narrow_range_does_not_expand():
    path = "システム課金金額(Simulation)_FY2028_Apr.2027 ~ June.2027.xls"
    assignments = map_system_source_periods([path], 2028, require_complete=False, allow_single_full_fy=True)
    assert assignments[0].periods == ("202704", "202705", "202706")
    assert is_single_full_fy_system_source(path, 2028, total_files=1) is False


def test_multiple_or_unlabeled_system_cost_files_remain_fail_closed():
    with pytest.raises(SystemSourcePeriodError) as multi_exc:
        map_system_source_periods(
            [
                "システム課金金額_FY2028_Simulation_20261209.xls",
                "システム課金金額_FY2028_Simulation_20261215.xls",
            ],
            2028,
            require_complete=False,
            allow_single_full_fy=True,
        )
    assert multi_exc.value.code == "SYSTEM_PERIOD_UNRECOGNIZED"

    with pytest.raises(SystemSourcePeriodError) as no_fy_exc:
        map_system_source_periods(
            ["docs/MP2028/システム課金金額_Simulation_20261209.xls"],
            2028,
            require_complete=False,
            allow_single_full_fy=True,
        )
    assert no_fy_exc.value.code == "SYSTEM_PERIOD_UNRECOGNIZED"


def test_preflight_does_not_expand_single_valid_file_when_foreign_file_also_enabled(tmp_path):
    source_dir = tmp_path / "docs" / "MP2028"
    source_dir.mkdir(parents=True)
    (source_dir / "システム課金金額_FY2028_Simulation_20261209.xls").write_bytes(b"")
    (source_dir / "システム課金金額_FY2027_Simulation_20251209.xls").write_bytes(b"")
    form_path = _make_hub_workbook(tmp_path / "FORM.xlsx", None)
    hc_dir = tmp_path / "raw" / "FY2028" / "hc"
    hc_dir.mkdir(parents=True)

    context = create_fiscal_run_context(
        2028,
        template_path=str(form_path),
        source_dir=str(source_dir),
        headcount_source_dir=str(hc_dir),
        exchange_rate=25750.0,
        exchange_rate_source="test",
        base_dir=tmp_path,
    )
    report = preflight_fiscal_run(context)
    assert any(
        issue.category == "it_simulation" and issue.code == "SYSTEM_PERIOD_UNRECOGNIZED"
        for issue in report.skipped_issues
    )
    assert "it_simulation" not in report.usable_sources


# --- FY2028 System Cost bugfixes ---

def test_parse_component_sheet_reads_allocated_usd_header():
    df = pd.DataFrame([
        ["VPS明細 FY2028", "", "", "", ""],
        ["部門", "原価センター", "按分課金額(円）", "按分課金額(USD）", "課金金額（VND）"],
        ["メカ製造技術1課", 1412000006, 6200, 41.5, 1053685],
    ])
    aggregated, term_map = _parse_component_sheet(df)
    cc_key = next(iter(aggregated))
    assert str(cc_key) == "1412000006"
    assert aggregated[cc_key]["amount_usd"] == pytest.approx(41.5)
    assert aggregated[cc_key]["amount_vnd"] == pytest.approx(1053685.0)
    assert term_map == {}


def test_hub_builder_merges_allocated_usd_with_unit_price_terms():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        create_schema(conn)
        conn.execute(
            "INSERT INTO dim_cost_centers (code, name_jp, saisan_type, cost_type) VALUES ('1412000006', 'Test', '部外間接1', '製造')"
        )
        conn.executemany(
            """
            INSERT INTO fact_input_data
            (source, period, amount_vnd, amount_usd, cc_code, account_code, scenario_id, description)
            VALUES ('it_sim', '202704', ?, ?, '1412000006', 5005246282, 'base', ?)
            """,
            [
                (0.0, 50.0, "it_sim|component|mail|meta"),
                (0.0, 50.0, "it_sim|component_term|mail|qty=10|unit_usd=5|meta"),
                (1053685.0, 41.5, "it_sim|component|vps|meta"),
                (218743483.0, 8615.34, "it_sim|component|ams|meta"),
            ],
        )
        conn.commit()
        wb = Workbook()
        ws = wb.active
        builder = HubBuilder(conn, fiscal_year=2028, exchange_rate=25750.0)
        builder._resolved_it_system_row = 40
        builder._write_it_system_total_row(ws, "1412000006")
        assert ws.cell(row=40, column=6).value == "=ROUND((10*5+41.5+8615.34)*$B$2,0)"
        wb.close()
    finally:
        conn.close()


def test_summary_columns_detects_shifted_fy2028_total_and_writer_marks_unknown(monkeypatch):
    class _FakeSheet:
        def __init__(self, rows):
            self._rows = rows
            self.nrows = len(rows)
            self.ncols = len(rows[0])

        def cell_value(self, r, c):
            return self._rows[r][c]

    sheet = _FakeSheet([
        ["FY2028_SIMULATION"] + [""] * 12,
        ["部門", "原価センター", "VPN", "", "Mail", "R3", "MES", "PLM", "Qlik", "AMS", "Other", "VPS(VND)", "課金振替額（VND）"],
    ])
    assert _summary_columns(sheet) == (1, 12)

    monkeypatch.setattr(
        "src.engine.system_cost_preview._summary_total_for_cc",
        lambda _path, _cc: (103696315.0, "ev"),
    )
    preview = preview_system_cost_file_order(
        ["システム課金金額_FY2028_Apr.2027 ~ June.2027.xls"],
        fiscal_year=2028,
        cost_center="1412000006",
        start_row=179,
    )
    assert preview.items[0].confidence == "UNKNOWN"
    wb = Workbook()
    ws = wb.active
    ws.title = "内訳ﾘｽﾄ(4～3月)"
    apply_system_cost_to_open_workbook(
        wb,
        ["システム課金金額_FY2028_Apr.2027 ~ June.2027.xls"],
        fiscal_year=2028,
        cost_center="1412000006",
        start_row=179,
    )
    assert ws.cell(row=179, column=NOTE_COL).value == "UNKNOWN"
    assert ws.cell(row=179, column=NOTE_COL).value in GENERATED_FILE_ORDER_POLICIES
    wb.close()


# --- Mục 3: Preserve original workbook filenames & folder templates ---

def test_template_resolver_folder_single_and_duplicates(tmp_path):
    folder = tmp_path / "FORM_DIR"
    f14 = _make_hub_workbook(folder / "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver01).xlsx", "1412000006")
    f70 = _make_hub_workbook(folder / "70KDTVN 労働組合_MP FY2028_各予定(Ver01).xlsx", "1412C00001")

    cc_map, dups, missing = scan_template_directory(folder)
    assert set(cc_map) == {"1412000006", "1412C00001"}
    assert dups == {}
    assert missing == []
    assert resolve_master_template_file(folder) == str(f14.resolve())
    assert resolve_cc_template_and_output_name(folder, "1412000006", multi_cc=True) == (str(f14.resolve()), f14.name)
    assert resolve_cc_template_and_output_name(folder, "1412C00001", multi_cc=False) == (str(f70.resolve()), f70.name)

    assert resolve_cc_template_and_output_name(f14, "1412000006", multi_cc=False) == (str(f14.resolve()), f14.name)
    with pytest.raises(ValueError, match="không khớp"):
        resolve_cc_template_and_output_name(f14, "1412000004", multi_cc=False)

    generic = _make_hub_workbook(tmp_path / "FORM.xlsx", "1412000006")
    assert resolve_cc_template_and_output_name(generic, "1412000006", multi_cc=False) == (str(generic.resolve()), "MP_CC_1412000006.xlsx")

    _make_hub_workbook(folder / "dup.xlsx", "1412000006")
    with pytest.raises(ValueError, match="cùng mã phòng"):
        resolve_cc_template_and_output_name(folder, "1412000006", multi_cc=False)


def test_hub_builder_refuses_to_overwrite_template_path(tmp_path):
    tpl = _make_hub_workbook(tmp_path / "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver01).xlsx", "1412000006")
    conn = sqlite3.connect(":memory:")
    try:
        create_schema(conn)
        builder = HubBuilder(conn, fiscal_year=2028, exchange_rate=25750.0)
        with pytest.raises(ValueError, match="ghi đè"):
            builder._export_to_template_legacy(str(tpl), str(tpl), cc_code="1412000006")
    finally:
        conn.close()


def test_batch_and_merge_publication_preserve_names_and_replace_legacy(tmp_path):
    public_dir = tmp_path / "OUTPUT_FY2028"
    _make_hub_workbook(public_dir / "MP_CC_1412000006.xlsx", "1412000006")
    stage_dir = tmp_path / "stage_batch"
    preserved_name = "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver01).xlsx"
    _make_hub_workbook(stage_dir / preserved_name, "1412000006")

    publish_selected_cc_batch(public_dir, stage_dir, ("1412000006",))
    assert (public_dir / preserved_name).is_file()
    assert not (public_dir / "MP_CC_1412000006.xlsx").exists()

    with pytest.raises(BatchPublicationError):
        publish_selected_cc_batch(public_dir, stage_dir, ("1412000004",))

    merge_stage = tmp_path / "stage_merge"
    v2_name = "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver02).xlsx"
    _make_hub_workbook(merge_stage / v2_name, "1412000006")
    ctx = SimpleNamespace(output_dir=str(public_dir), run_id="run-test")
    publish_run_output(ctx, merge_stage, mode="merge", target_cc="1412000006")
    assert (public_dir / v2_name).is_file()
    assert not (public_dir / preserved_name).exists()
    assert find_output_workbook_for_cc(public_dir, "1412000006") == public_dir / v2_name


def test_variance_pairing_uses_b5_for_preserved_names_and_handles_alphanumeric(tmp_path):
    base_dir = tmp_path / "FY2027"
    curr_dir = tmp_path / "FY2028"
    _make_hub_workbook(base_dir / "14.KDTVN メカ製造技術1課_MP FY2027_各予定(Ver01).xlsx", "1412000006")
    _make_hub_workbook(curr_dir / "14.KDTVN メカ製造技術1課_MP FY2028_各予定(Ver01).xlsx", "1412000006")
    _make_hub_workbook(base_dir / "70KDTVN 労働組合_MP FY2027_各予定(Ver01).xlsx", "1412C00001")
    _make_hub_workbook(curr_dir / "70KDTVN 労働組合_MP FY2028_各予定(Ver01).xlsx", "1412C00001")
    _make_hub_workbook(curr_dir / "14_dup_MP FY2028.xlsx", "1412000006")

    pairs, unmatched = scan_directories_and_pair_files(str(base_dir), str(curr_dir))
    assert {cc for cc, _, _ in pairs} == {"1412000006", "1412C00001"}
    assert "14_dup_MP FY2028.xlsx" in unmatched
    assert read_workbook_cc_code(base_dir / "70KDTVN 労働組合_MP FY2027_各予定(Ver01).xlsx") == "1412C00001"


def test_preflight_fingerprint_tracks_template_directory_changes(tmp_path):
    folder = tmp_path / "FORM_DIR"
    _make_hub_workbook(folder / "14.KDTVN_MP FY2028.xlsx", "1412000006")
    ctx = create_fiscal_run_context(2028, template_path=str(folder), exchange_rate=25750.0, base_dir=tmp_path)
    before = preflight_fingerprint(ctx)
    _make_hub_workbook(folder / "15.KDTVN_MP FY2028.xlsx", "1412000007")
    after = preflight_fingerprint(ctx)
    assert before != after
