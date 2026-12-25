from pathlib import Path
import shutil

import openpyxl

from src.services.fiscal_run import (
    create_fiscal_run_context,
    preflight_fiscal_run,
)
from src.universal_app import (
    MPManagerApp,
    _friendly_error_message,
    _is_missing_baseline_error,
    _pipeline_failure_summary,
    _validate_selected_template,
)
from src.utils import excel_helpers


ROOT = Path(__file__).resolve().parents[1]


def test_form_without_system_cost_account_is_valid():
    path = ROOT / "docs" / "MP2027" / "FORM.xlsx"
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=False)
    try:
        worksheet = workbook["内訳ﾘｽﾄ(4～3月)"]
        assert worksheet["B75"].value is None
    finally:
        workbook.close()

    assert _validate_selected_template(str(path)) is None


def test_form_validation_does_not_require_system_cost_text_or_account(tmp_path):
    source = ROOT / "docs" / "MP2027" / "FORM.xlsx"
    path = tmp_path / "FORM_neutral.xlsx"
    workbook = openpyxl.load_workbook(source)
    worksheet = workbook["内訳ﾘｽﾄ(4～3月)"]
    for row in worksheet.iter_rows(min_col=2, max_col=20):
        for cell in row:
            text = str(cell.value or "").lower()
            if "system cost" in text or "kdc" in text or "システム" in text:
                cell.value = None
    workbook.save(path)
    workbook.close()

    assert _validate_selected_template(str(path)) is None


def test_invalid_template_b2_clears_old_ui_rate():
    path = ROOT / "docs" / "MP2027" / "FORM 1.xlsx"

    class Variable:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    app = object.__new__(MPManagerApp)
    app.template_path = Variable(str(path))
    app.exchange_rate = Variable("26273")
    messages = []
    app.log = messages.append

    assert app._reload_exchange_rate_from_template() is False
    assert app.exchange_rate.get() == ""
    assert "B2" in messages[-1]


def test_missing_march_headcount_has_actionable_user_message():
    raw_error = (
        "Kiểm tra nguồn nhân sự & thời gian FY2027 không đạt.\n"
        "Chương trình dừng trước khi xuất FORM để tránh kết quả sai.\n"
        "- Phòng 1412000004 – 機器製造1課: chưa có Tổng số người tháng 03/2026. "
        "Dữ liệu này cần để tính chi phí tháng 04/2026. "
        "Hãy chọn “Nhập nhân sự thủ công”, nhập dữ liệu tháng này và lưu lại"
    )

    message = _friendly_error_message(ValueError(raw_error))

    assert message.startswith("Thiếu dữ liệu nhân sự để xuất báo cáo.")
    assert "Phòng 1412000004 – 機器製造1課" in message
    assert "Tổng số người tháng 03/2026" in message
    assert "tính chi phí tháng 04/2026" in message
    assert "Nhập nhân sự thủ công" in message
    assert "CHẠY TÍNH TOÁN" in message
    assert "kiểm tra lại Tệp mẫu FORM" not in message
    assert _is_missing_baseline_error(raw_error)


def test_non_baseline_staffing_error_does_not_open_baseline_recovery():
    assert not _is_missing_baseline_error(
        "Kiểm tra nguồn nhân sự & thời gian FY2027 không đạt.\n"
        "- Phòng 1412000004: thiếu thời gian làm việc các tháng: 202604"
    )


def test_manual_editor_target_uses_single_current_cost_center_selection():
    app = object.__new__(MPManagerApp)
    app._parse_selected_cc_codes = lambda: ("1412000006",)

    assert app._manual_editor_selected_cc() == "1412000006"


def test_manual_editor_target_is_empty_for_multiple_or_invalid_selection():
    app = object.__new__(MPManagerApp)
    app._parse_selected_cc_codes = lambda: ("1412000006", "1412000040")
    assert app._manual_editor_selected_cc() is None

    app._parse_selected_cc_codes = lambda: (_ for _ in ()).throw(ValueError("no selection"))
    assert app._manual_editor_selected_cc() is None


def test_ready_source_status_mentions_selected_missing_march_baseline():
    class Variable:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

    class Report:
        ok = True
        can_run = True
        skipped_issues = ()

    app = object.__new__(MPManagerApp)
    app.preflight_status = Variable()
    app._pending_baseline_ccs = ("1412000006",)
    app._preflight_status_state = {
        "kind": "completed",
        "summary": "ready",
        "report": Report(),
        "cache_hit": False,
        "elapsed_seconds": 1.0,
    }

    app._refresh_preflight_status()

    assert "1412000006" in app.preflight_status.value
    assert "T3" in app.preflight_status.value


def test_pipeline_failure_summary_excludes_import_log_but_keeps_error_block():
    summary = _pipeline_failure_summary(
        [
            "ĐÃ NẠP: file 1",
            "ĐÃ NẠP: file 2",
            "LỖI: Kiểm tra nguồn nhân sự không đạt.",
            "- Phòng 1412000004: chưa có Tổng số người tháng 03/2026.",
            "Chi tiết kỹ thuật đã được ẩn. Nếu cần điều tra sâu...",
        ],
        1,
    )
    assert "ĐÃ NẠP" not in summary
    assert summary.startswith("Kiểm tra nguồn nhân sự không đạt.")
    assert "chưa có Tổng số người tháng 03/2026" in summary


def test_refresh_cost_centers_seeds_empty_database_from_selected_form(tmp_path, monkeypatch):
    from src import universal_app
    from src.db.schema import get_connection

    class Variable:
        def __init__(self, value=""):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class Widget:
        def __init__(self):
            self.values = []
            self.states = []

        def __setitem__(self, key, value):
            assert key == "values"
            self.values = list(value)

        def configure(self, **kwargs):
            if "state" in kwargs:
                self.states.append(kwargs["state"])

    monkeypatch.setattr(universal_app, "BASE_DIR", str(tmp_path))
    notices = []
    monkeypatch.setattr(
        universal_app.messagebox,
        "showinfo",
        lambda title, message: notices.append((title, message)),
    )
    monkeypatch.setattr(
        universal_app.messagebox,
        "showerror",
        lambda title, message: notices.append((title, message)),
    )
    app = object.__new__(MPManagerApp)
    app.project = type("Project", (), {"operational_database": str(tmp_path / "mp2027.db")})()
    app.fiscal_year = Variable("2027")
    app.template_path = Variable(str(ROOT / "docs" / "MP2027" / "FORM.xlsx"))
    app.cc_code_filter = Variable()
    app._available_cc_choices = []
    app._selected_cc_values = []
    app.refresh_btn = Widget()
    app.messages = []
    app.log = app.messages.append

    app.refresh_cost_centers_from_form()

    conn = get_connection(str(tmp_path / "mp2027.db"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM dim_cost_centers").fetchone()[0] == 65
        assert conn.execute(
            "SELECT name_jp FROM dim_cost_centers WHERE code='1412000004'"
        ).fetchone()[0] == "機器製造1課"
    finally:
        conn.close()
    assert len(app._available_cc_choices) == 65
    assert "1412000004 - 機器製造1課" in app._available_cc_choices
    assert app.refresh_btn.states == [universal_app.tk.DISABLED, universal_app.tk.NORMAL]
    assert notices and notices[0][0] == "Nạp Trung tâm chi phí thành công"
    assert any("Đã nạp 65" in message for message in app.messages)


def test_refresh_cost_centers_uses_existing_database_without_reloading_form(tmp_path, monkeypatch):
    import sqlite3

    from src import universal_app
    from src.db.schema import create_schema

    class Variable:
        def __init__(self, value=""):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class Widget:
        def __init__(self):
            self.values = []
            self.states = []

        def __setitem__(self, key, value):
            assert key == "values"
            self.values = list(value)

        def configure(self, **kwargs):
            if "state" in kwargs:
                self.states.append(kwargs["state"])

    monkeypatch.setattr(universal_app, "BASE_DIR", str(tmp_path))
    conn = sqlite3.connect(tmp_path / "mp2027.db")
    conn.row_factory = sqlite3.Row
    create_schema(conn)
    with conn:
        conn.execute(
            "INSERT INTO dim_cost_centers(code,name_jp,saisan_type,cost_type) VALUES(?,?,?,?)",
            ("1412000004", "機器製造1課", "製造", "製造"),
        )
    conn.close()

    def fail_if_reloaded(*_args, **_kwargs):
        raise AssertionError("Existing master must not reload FORM")

    monkeypatch.setattr(universal_app, "load_cost_centers", fail_if_reloaded)
    monkeypatch.setattr(universal_app.messagebox, "showinfo", fail_if_reloaded)
    app = object.__new__(MPManagerApp)
    app.project = type("Project", (), {"operational_database": str(tmp_path / "mp2027.db")})()
    app.fiscal_year = Variable("2027")
    app.template_path = Variable(str(ROOT / "docs" / "MP2027" / "FORM.xlsx"))
    app.cc_code_filter = Variable("1412000004 - 機器製造1課")
    app._available_cc_choices = ["1412000004 - 機器製造1課"]
    app._selected_cc_values = ["1412000004 - 機器製造1課"]
    app.refresh_btn = Widget()
    app.messages = []
    app.log = app.messages.append

    app.refresh_cost_centers_from_form()

    assert app._available_cc_choices == ["1412000004 - 機器製造1課"]
    assert app._selected_cc_values == ["1412000004 - 機器製造1課"]
    assert app.cc_code_filter.get() == "Tất cả Trung tâm chi phí (1)"
    assert app.refresh_btn.states == [universal_app.tk.DISABLED, universal_app.tk.NORMAL]
    assert any("Đã làm mới danh sách 1" in message for message in app.messages)


def _write_hygiene_test_form(path: Path) -> None:
    """Create a clean copy of an approved FORM for payload-hygiene tests."""
    shutil.copy2(ROOT / "docs" / "MP2027" / "FORM.xlsx", path)
    workbook = openpyxl.load_workbook(path)
    worksheet = workbook["内訳ﾘｽﾄ(4～3月)"]
    worksheet["B5"] = None
    worksheet["G9"] = "=SUM(1, 1)"
    worksheet["S30"] = "=IFERROR(VLOOKUP(B30,A:H,2,0),\"\")"
    workbook.save(path)
    workbook.close()


def test_form_hygiene_ignores_structure_and_formulas_but_detects_payload(tmp_path):
    path = tmp_path / "FORM.xlsx"
    _write_hygiene_test_form(path)
    workbook = openpyxl.load_workbook(path, data_only=False)
    worksheet = workbook["内訳ﾘｽﾄ(4～3月)"]
    try:
        assert excel_helpers.find_form_template_hygiene_issues(workbook) == ()
        # Pre-filled B5 is allowed by default (QLLN FY2028 forms ship with B5 filled;
        # HubBuilder overwrites B5 on the copied output without mutating the template).
        worksheet["B5"] = 1412000006
        assert excel_helpers.find_form_template_hygiene_issues(workbook) == ()
        assert excel_helpers.find_form_template_hygiene_issues(
            workbook, allow_prefilled_cost_center=False
        ) == ("B5",)
        worksheet["G9"] = 42
        worksheet["T38"] = "WBS-OLD"
        assert excel_helpers.find_form_template_hygiene_issues(workbook) == (
            "G9",
            "T38",
        )
        assert excel_helpers.find_form_template_hygiene_issues(
            workbook, allow_prefilled_cost_center=False
        ) == ("B5", "G9", "T38")
    finally:
        workbook.close()


def test_fiscal_preflight_allows_prefilled_b5_and_blocks_old_department_payload(tmp_path):
    template_path = tmp_path / "docs" / "MP2027" / "FORM.xlsx"
    template_path.parent.mkdir(parents=True)
    _write_hygiene_test_form(template_path)
    workbook = openpyxl.load_workbook(template_path)
    workbook["内訳ﾘｽﾄ(4～3月)"]["B5"] = 1412000006
    workbook.save(template_path)
    workbook.close()

    context = create_fiscal_run_context(2027, template_path=template_path, base_dir=tmp_path)
    clean_report = preflight_fiscal_run(context)
    assert [issue for issue in clean_report.issues if issue.category == "template"] == []

    workbook = openpyxl.load_workbook(template_path)
    workbook["内訳ﾘｽﾄ(4～3月)"]["G9"] = 42
    workbook["内訳ﾘｽﾄ(4～3月)"]["T38"] = "WBS-OLD"
    workbook.save(template_path)
    workbook.close()

    dirty_report = preflight_fiscal_run(context)
    template_issues = [issue for issue in dirty_report.issues if issue.category == "template"]

    assert len(template_issues) == 1
    assert template_issues[0].code == "FORM_TEMPLATE_NOT_CLEAN"
    assert "G9" in template_issues[0].reason
    assert "T38" in template_issues[0].reason
    assert "FORM sạch" in template_issues[0].action


def test_form_structure_validation_allows_blank_s7_and_unreferenced_ref_but_blocks_corrupted_form(tmp_path):
    valid_path = tmp_path / "FORM_63_like.xlsx"
    _write_hygiene_test_form(valid_path)
    workbook = openpyxl.load_workbook(valid_path)
    ws = workbook["内訳ﾘｽﾄ(4～3月)"]
    ws["B5"] = 1412000096
    ws["S7"] = None  # Like valid 63.KDTVN
    ws["S5"] = "#REF!"  # Like unreferenced decorative cell in 31.KDTVN / 35.KDTVN
    ws["BF31"] = "=#REF!"  # Like unreferenced far-right auxiliary column in 01.KDTVN
    workbook.save(valid_path)
    workbook.close()

    wb_check = openpyxl.load_workbook(valid_path, read_only=True, data_only=False)
    try:
        assert excel_helpers.find_form_template_structure_issues(wb_check) == ()
    finally:
        wb_check.close()
    assert _validate_selected_template(str(valid_path), 2028) is None

    broken_path = tmp_path / "docs" / "MP2028" / "FORM_broken.xlsx"
    broken_path.parent.mkdir(parents=True)
    _write_hygiene_test_form(broken_path)
    workbook = openpyxl.load_workbook(broken_path)
    ws = workbook["内訳ﾘｽﾄ(4～3月)"]
    ws["F4"] = "合計"
    ws["R4"] = None
    ws["D3"] = "=#REF!"
    workbook["採算表(VND)"]["C14"] = "=SUM(#REF!)"
    workbook.save(broken_path)
    workbook.close()

    err = _validate_selected_template(str(broken_path), 2028)
    assert err is not None
    assert "F4:Q4" in err
    assert "R4" in err
    assert "#REF!" in err

    context = create_fiscal_run_context(2028, template_path=broken_path, base_dir=tmp_path)
    report = preflight_fiscal_run(context)
    template_issues = [issue for issue in report.issues if issue.category == "template"]
    assert len(template_issues) == 1
    assert template_issues[0].code == "FORM_TEMPLATE_INVALID_STRUCTURE"
    assert "F4:Q4" in template_issues[0].reason
    assert "採算表(VND)" in template_issues[0].reason


def test_staffing_selection_changed_ignores_partial_fiscal_year_and_browse_passes_fy(monkeypatch, tmp_path):
    from src import universal_app

    class Var:
        def __init__(self, value=""):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    ensured = []
    saved = []

    class DummyProject:
        def ensure_fiscal_year(self, fy):
            ensured.append(fy)
            return True

        def set_last_fiscal_year(self, fy):
            return False

        def fiscal_paths(self, fy):
            return type(
                "Paths",
                (),
                {
                    "template_path": str(tmp_path / f"MP{fy}" / "FORM.xlsx"),
                    "source_dir": str(tmp_path / f"MP{fy}"),
                    "headcount_source_dir": str(tmp_path / f"FY{fy}"),
                },
            )()

        def save(self):
            saved.append(True)

    app = object.__new__(MPManagerApp)
    app.project = DummyProject()
    app.fiscal_year = Var("")
    app.template_path = Var("")
    app.source_dir = Var("")
    app.headcount_source_dir = Var("")
    app.exchange_rate = Var("")
    app._refresh_fiscal_year_labels = lambda: None
    app._mark_preflight_stale = lambda: None

    for partial in ("", "2", "20", "202", "1999", "2101", "202a"):
        app.fiscal_year.set(partial)
        app._on_staffing_selection_changed()
    assert ensured == []
    assert saved == []

    app.fiscal_year.set("2028")
    app._on_staffing_selection_changed()
    assert ensured == [2028]
    assert saved == [True]

    seen_calls = []
    monkeypatch.setattr(universal_app.filedialog, "askopenfilename", lambda **_kw: str(tmp_path / "f.xlsx"))
    monkeypatch.setattr(universal_app.filedialog, "askdirectory", lambda **_kw: str(tmp_path))
    monkeypatch.setattr(universal_app.messagebox, "showerror", lambda *_a: None)
    monkeypatch.setattr(
        universal_app,
        "_validate_selected_template",
        lambda path, fy=2027: seen_calls.append(("tpl", path, fy)) or "stop",
    )
    monkeypatch.setattr(
        universal_app,
        "_validate_selected_source_dir",
        lambda path, fy=2027: seen_calls.append(("src", path, fy)) or "stop",
    )
    app.browse_template()
    app.browse_source_dir()
    assert seen_calls == [
        ("tpl", str(tmp_path / "f.xlsx"), 2028),
        ("src", str(tmp_path), 2028),
    ]


def test_form_structure_validation_rejects_ref_error_in_usd_profit_sheet(tmp_path):
    broken_usd = tmp_path / "FORM_broken_usd.xlsx"
    _write_hygiene_test_form(broken_usd)
    wb = openpyxl.load_workbook(broken_usd)
    usd = wb["採算表(USD)"] if "採算表(USD)" in wb.sheetnames else wb.create_sheet("採算表(USD)")
    usd["C62"] = "=ROUNDUP(#REF!/$N$1,2)"
    wb.save(broken_usd)
    wb.close()

    wb_ro = openpyxl.load_workbook(broken_usd, read_only=True, data_only=False)
    try:
        issues = excel_helpers.find_form_template_structure_issues(wb_ro)
    finally:
        wb_ro.close()
    assert any("採算表(USD)" in item and "#REF!" in item for item in issues)
    err = _validate_selected_template(str(broken_usd), 2028)
    assert err is not None and "採算表(USD)" in err
