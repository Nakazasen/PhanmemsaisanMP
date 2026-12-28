"""Regression tests for live exchange-rate recheck, two-way bus CSV sync,
preflight volatile cache exclusions, and shared headcount manifest handling.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
import threading
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace

import openpyxl
import pytest

import src.universal_app as universal_app_module
from src.db.schema import create_schema, get_connection
from src.parsers.manual_headcount import (
    BUS_DRIVER_COLUMNS,
    BUS_DRIVER_FILENAME,
    parse_manual_headcount,
    read_bus_headcount_csv,
    resolve_bus_headcount_record,
    upsert_bus_headcount_csv,
)
from src.services.fiscal_run import (
    RunPreflightReport,
    SourceCheck,
    _is_valid_exchange_rate,
    create_fiscal_run_context,
    preflight_fiscal_run,
)
from src.services.i18n import t
from src.services.manual_staffing_overrides import copy_annual_manual_inputs
from src.services.preflight_cache import (
    cached_preflight_fiscal_run,
    get_cached_preflight,
    preflight_fingerprint,
    save_cached_preflight,
)
from src.services.project_config import ProjectConfig
from src.ui import headcount_editor
from src.universal_app import MPManagerApp, _preflight_approval_signature
from src.utils import source_manifest as source_manifest_module
from src.utils.source_manifest import (
    classify_source_candidate,
    describe_manifest,
    merge_manifest_with_detected,
    read_source_manifest,
    write_source_manifest_xlsx,
)


@pytest.fixture(scope="module")
def tk_root():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk unavailable: {exc}")
    root.withdraw()
    try:
        yield root
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


def _walk_widgets(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk_widgets(child)


def _find_button(widget, text: str) -> ttk.Button:
    for child in _walk_widgets(widget):
        if isinstance(child, ttk.Button) and str(child.cget("text")) == text:
            return child
    raise AssertionError(f"Button not found: {text!r}")


def _write_valid_headcount_plan_xlsx(path: Path, cc_code: str = "1412000006") -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plan"
    ws.cell(1, 1, "FY2028 Plan")
    ws.cell(5, 1, cc_code)
    ws.cell(5, 2, "Test Dept")
    months = [4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3]
    for idx, month in enumerate(months, start=3):
        ws.cell(8, idx, month)
        # Headcount rows 10..14 (1-based)
        ws.cell(10, idx, 2)
        ws.cell(11, idx, 10)
        ws.cell(12, idx, 12)
        ws.cell(13, idx, 22)
        ws.cell(14, idx, 24)
        # Fixed hours rows 17..21
        ws.cell(17, idx, 320)
        ws.cell(18, idx, 1600)
        ws.cell(19, idx, 1920)
        ws.cell(20, idx, 3520)
        ws.cell(21, idx, 3840)
        # Overtime hours rows 24..28
        ws.cell(24, idx, 0)
        ws.cell(25, idx, 100)
        ws.cell(26, idx, 200)
        ws.cell(27, idx, 300)
        ws.cell(28, idx, 300)
    wb.save(path)
    wb.close()


def _make_project_app_stub(root: tk.Tk, tmp_path: Path, *, fiscal_year: int = 2028):
    project_root = tmp_path / "project"
    source_dir = tmp_path / "shared_source"
    headcount_dir = tmp_path / "shared_headcount"
    template_path = source_dir / "FORM.xlsx"
    source_dir.mkdir(parents=True, exist_ok=True)
    headcount_dir.mkdir(parents=True, exist_ok=True)
    template_path.write_bytes(b"placeholder")
    config_path = project_root / "project.json"
    project = ProjectConfig.create_legacy_compatible(
        str(project_root), fiscal_year=fiscal_year, config_path=str(config_path)
    )
    project.ensure_fiscal_year(fiscal_year)
    project.update_fiscal_paths(
        fiscal_year,
        template_path=str(template_path),
        source_dir=str(source_dir),
        headcount_source_dir=str(headcount_dir),
    )
    project.save()

    app = MPManagerApp.__new__(MPManagerApp)
    app.root = root
    app.project = project
    app.fiscal_year = tk.StringVar(master=root, value=str(fiscal_year))
    app.template_path = tk.StringVar(master=root, value=str(template_path))
    app.source_dir = tk.StringVar(master=root, value=str(source_dir))
    app.headcount_source_dir = tk.StringVar(master=root, value=str(headcount_dir))
    app.exchange_rate = tk.StringVar(master=root, value="")
    app.preflight_status = tk.StringVar(master=root, value="")
    app.start_btn = ttk.Button(root, text="RUN", state=tk.DISABLED)
    app._suspend_source_traces = False
    app._preflight_token = 0
    app._preflight_after_id = None
    app._preflight_pending_force_refresh = False
    app._preflight_in_progress_token = None
    app._preflight_checked_token = None
    app._preflight_checked_rate = None
    app._approved_preflight_signature = None
    app._approved_preflight_report = None
    app._approved_uniform_policy_path = None
    app._accepted_missing_categories = ()
    app._pipeline_busy = False
    app._available_cc_choices = ["1412000006 - Test Dept"]
    app._selected_cc_values = ["1412000006 - Test Dept"]
    app._headcount_editor_v2 = None
    app._get_cc_choices = lambda: list(app._available_cc_choices)
    app.log = lambda _msg: None
    app._run_on_ui_thread = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    return app, project, source_dir, headcount_dir, template_path


def _sync_thread(target, daemon=True):
    del daemon
    return SimpleNamespace(start=target)


# ---------------------------------------------------------------------------
# 1. Exchange-rate live reaction & duplicate stale prevention
# ---------------------------------------------------------------------------

def test_exchange_rate_trace_reapproves_on_valid_and_disables_immediately_on_invalid_or_change(
    tk_root, tmp_path, monkeypatch
):
    root = tk_root
    if True:
        app, project, source_dir, headcount_dir, template_path = _make_project_app_stub(root, tmp_path)
        cache_path = str(tmp_path / "preflight_cache.json")
        deep_calls: list[float] = []
        scheduled: list = []

        app.root = SimpleNamespace(
            after=lambda _ms, cb: (scheduled.append(cb), len(scheduled))[1],
            after_cancel=lambda _token: None,
        )
        app._selected_headcount_source_coverage = lambda *_a, **_kw: {"missing_cc_codes": []}
        monkeypatch.setattr(universal_app_module.threading, "Thread", _sync_thread)
        monkeypatch.setattr(
            universal_app_module,
            "get_cached_preflight",
            lambda ctx, extra_paths=(): get_cached_preflight(ctx, cache_path=cache_path, extra_paths=extra_paths),
        )
        monkeypatch.setattr(
            universal_app_module,
            "cached_preflight_fiscal_run",
            lambda ctx, force_refresh=False, extra_paths=(), checker=None: cached_preflight_fiscal_run(
                ctx,
                force_refresh=force_refresh,
                cache_path=cache_path,
                extra_paths=extra_paths,
                checker=checker,
            ),
        )

        def fake_preflight(ctx, progress=None):
            del progress
            deep_calls.append(ctx.exchange_rate)
            return RunPreflightReport(
                2028,
                issues=(),
                resolved_sources={},
                checks=(
                    SourceCheck("exchange_rate", ctx.exchange_rate_source, None, 2028, "OK", None),
                    SourceCheck("manual_inputs", str(ctx.manual_input_store or ""), None, 2028, "OK", None),
                ),
            )

        monkeypatch.setattr(universal_app_module, "preflight_fiscal_run", fake_preflight)
        monkeypatch.setattr(
            "src.services.fiscal_run.resolve_uniform_policy_path",
            lambda *_a, **_kw: None,
        )
        app.exchange_rate.trace_add("write", app._on_exchange_rate_changed)

        # Typing valid rate from blank schedules recheck and enables Start once executed.
        app.exchange_rate.set("26000")
        assert str(app.start_btn.cget("state")) == tk.DISABLED
        assert len(scheduled) == 1
        scheduled[-1]()
        assert str(app.start_btn.cget("state")) == tk.NORMAL
        assert app._approved_preflight_signature is not None
        assert app._approved_preflight_signature[4] == 26000.0
        assert deep_calls == [26000.0]

        # FocusOut/Return at the already-approved rate must not churn approval or trigger a new check.
        token_before = app._preflight_token
        app._on_exchange_rate_changed(immediate=True)
        assert app._preflight_token == token_before
        assert str(app.start_btn.cget("state")) == tk.NORMAL

        # Changing 26000 -> 25500 immediately disables Start and clears old approval signature.
        app.exchange_rate.set("25500")
        assert str(app.start_btn.cget("state")) == tk.DISABLED
        assert app._approved_preflight_signature is None
        assert app._approved_preflight_report is None

        # Pressing Return runs immediately and reuses the cached workbook report (no second deep scan).
        app._on_exchange_rate_changed(immediate=True)
        assert str(app.start_btn.cget("state")) == tk.NORMAL
        assert app._approved_preflight_signature[4] == 25500.0
        assert deep_calls == [26000.0]
        paths = project.fiscal_paths(2028)
        expected_sig = _preflight_approval_signature(
            2028,
            str(template_path),
            str(source_dir),
            str(headcount_dir),
            25500.0,
            None,
            paths.manual_input_store,
            project.operational_database,
        )
        assert app._approved_preflight_signature == expected_sig

        # Clearing or entering invalid / <= 0 rate disables immediately without scheduling a check.
        for bad_rate in ("", "0", "-100", "abc", "1000001"):
            scheduled_before = len(scheduled)
            prev_token = app._preflight_token
            app.exchange_rate.set(bad_rate)
            assert app._preflight_token > prev_token
            assert app._approved_preflight_signature is None
            assert str(app.start_btn.cget("state")) == tk.DISABLED
            assert len(scheduled) == scheduled_before
            assert app.preflight_status.get()
        app.start_btn.destroy()


def test_browse_template_and_dir_trigger_mark_preflight_stale_only_once(tk_root, tmp_path, monkeypatch):
    root = tk_root
    if True:
        app, _project, source_dir, _headcount_dir, _template_path = _make_project_app_stub(root, tmp_path)
        new_form = source_dir / "FORM_NEW.xlsx"
        new_dir = tmp_path / "forms_dir"
        new_form.write_bytes(b"form")
        new_dir.mkdir()
        stale_calls: list[bool] = []

        app.template_path.trace_add("write", app._on_source_selection_changed)
        app.exchange_rate.trace_add("write", app._on_exchange_rate_changed)
        app._mark_preflight_stale = lambda force_refresh=False: stale_calls.append(force_refresh)
        app._initial_exchange_rate = lambda _path: ""
        monkeypatch.setattr(universal_app_module, "_validate_selected_template", lambda _p, _fy: None)
        monkeypatch.setattr(universal_app_module.filedialog, "askopenfilename", lambda **_kw: str(new_form))
        monkeypatch.setattr(universal_app_module.filedialog, "askdirectory", lambda **_kw: str(new_dir))

        app.exchange_rate.set("26000")
        stale_calls.clear()
        app.browse_template()
        assert stale_calls == [False]
        assert app.exchange_rate.get() == ""

        app._initial_exchange_rate = lambda _path: "26100"
        stale_calls.clear()
        app.browse_template_dir()
        assert stale_calls == [False]
        assert app.exchange_rate.get() == "26100"
        app.start_btn.destroy()


def test_exchange_rate_immediate_preserves_force_refresh_skips_focusout_retry_and_busy(tk_root, tmp_path):
    app, *_rest = _make_project_app_stub(tk_root, tmp_path)
    started: list[tuple[int, bool]] = []
    app.root = SimpleNamespace(
        after=lambda _ms, _cb: "after-1",
        after_cancel=lambda _token: None,
    )
    app._start_preflight_check = lambda token, force_refresh=False: started.append((token, force_refresh))
    app.exchange_rate.set("26000")

    # Queued force_refresh=True must not be downgraded to False by FocusOut/Return.
    app._mark_preflight_stale(force_refresh=True)
    app._on_exchange_rate_changed(immediate=True, allow_retry=False)
    assert len(started) == 1 and started[0][1] is True

    # Completed check for the exact same rate/token skips redundant retry on FocusOut,
    # while explicit Return (allow_retry=True) still re-runs.
    app._preflight_after_id = None
    app._preflight_checked_token = app._preflight_token
    app._preflight_checked_rate = 26000.0
    app._on_exchange_rate_changed(immediate=True, allow_retry=False)
    assert len(started) == 1
    app._on_exchange_rate_changed(immediate=True, allow_retry=True)
    assert len(started) == 2 and started[1][1] is False

    # Pipeline busy suppresses FocusOut/write-triggered churn completely.
    app._pipeline_busy = True
    app._on_exchange_rate_changed(immediate=True, allow_retry=True)
    assert len(started) == 2
    assert _is_valid_exchange_rate(True) is False
    assert _is_valid_exchange_rate(False) is False
    app.start_btn.destroy()


def test_exchange_rate_immediate_does_not_restart_inflight_scan_for_same_rate(tk_root, tmp_path):
    root = tk_root
    if True:
        app, *_rest = _make_project_app_stub(root, tmp_path)
        started: list[int] = []
        app.exchange_rate.set("26000")
        app._preflight_token = 7
        app._preflight_in_progress_token = 7
        app._preflight_checked_rate = 26000.0
        app._start_preflight_check = lambda token, **_kw: started.append(token)

        app._on_exchange_rate_changed(immediate=True)
        assert started == []
        assert app._preflight_token == 7
        app.start_btn.destroy()


# ---------------------------------------------------------------------------
# 2. Preflight cache exclusions & fail-closed volatile revalidation
# ---------------------------------------------------------------------------

def _make_real_cache_context(
    tmp_path: Path,
    *,
    exchange_rate: float = 26000.0,
    exchange_rate_source: str = "FORM!B2",
    shared_dir: bool = False,
):
    project_root = tmp_path / "project"
    source_dir = tmp_path / "shared" if shared_dir else project_root / "docs" / "MP2028"
    headcount_dir = source_dir if shared_dir else project_root / "raw" / "FY2028"
    store_path = (source_dir if shared_dir else project_root / "raw" / "FY2028") / "manual_inputs.db"
    source_dir.mkdir(parents=True, exist_ok=True)
    headcount_dir.mkdir(parents=True, exist_ok=True)
    template_path = source_dir / "FORM.xlsx"
    if not template_path.exists():
        template_path.write_bytes(b"form")
    return create_fiscal_run_context(
        2028,
        template_path=str(template_path),
        source_dir=str(source_dir),
        headcount_source_dir=str(headcount_dir),
        exchange_rate=exchange_rate,
        exchange_rate_source=exchange_rate_source,
        manual_input_store=str(store_path),
        base_dir=project_root,
    )


def _ok_checked_report(ctx) -> RunPreflightReport:
    return RunPreflightReport(
        2028,
        issues=(),
        resolved_sources={},
        checks=(
            SourceCheck(
                "exchange_rate",
                ctx.exchange_rate_source,
                None,
                2028,
                "OK",
                None,
                reason=f"Tỷ giá {ctx.exchange_rate:,.6g} từ {ctx.exchange_rate_source}.",
            ),
            SourceCheck("manual_inputs", str(ctx.manual_input_store or ""), None, 2028, "OK", None),
        ),
    )


def test_preflight_cache_survives_valid_rate_and_manual_bus_edits_and_fails_closed(tmp_path):
    ctx_26000 = _make_real_cache_context(tmp_path, exchange_rate=26000.0, shared_dir=False)
    ctx_25500 = _make_real_cache_context(tmp_path, exchange_rate=25500.0, shared_dir=False)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls: list[float] = []

    def checker(ctx):
        calls.append(ctx.exchange_rate)
        return _ok_checked_report(ctx)

    assert preflight_fingerprint(ctx_26000) == preflight_fingerprint(ctx_25500)
    first, hit1 = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert first.ok and not hit1

    # Valid rate change hits cache and refreshes the exchange_rate SourceCheck display text.
    second, hit2 = cached_preflight_fiscal_run(ctx_25500, cache_path=cache_path, checker=checker)
    assert second.ok and hit2
    assert calls == [26000.0]
    fx_check = next(check for check in second.checks if check.category == "exchange_rate")
    assert "25,500" in fx_check.reason

    # Invalid rates never share the valid fingerprint and still fail closed on forced fingerprint lookup.
    valid_fp = preflight_fingerprint(ctx_26000)
    for bad_rate in (0.0, -5.0, math.nan, math.inf):
        bad_ctx = _make_real_cache_context(tmp_path, exchange_rate=bad_rate, shared_dir=False)
        assert preflight_fingerprint(bad_ctx) != valid_fp
        forced = get_cached_preflight(bad_ctx, cache_path=cache_path, fingerprint=valid_fp)
        assert forced is not None and not forced.ok
        assert any(issue.category == "exchange_rate" for issue in forced.blocking_issues)

    # Writing valid FY2028 rows to manual_inputs.db + SQLite sidecars inside headcount_source_dir hits cache.
    store_path = Path(str(ctx_26000.manual_input_store))
    conn = get_connection(str(store_path))
    create_schema(conn)
    conn.execute(
        "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source) "
        "VALUES('1412000006',2028,0,4,'manual')"
    )
    conn.commit()
    conn.close()
    Path(f"{store_path}-wal").write_bytes(b"wal")
    Path(f"{store_path}-shm").write_bytes(b"shm")

    third, hit3 = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert third.ok and hit3
    assert calls == [26000.0]

    # Foreign fiscal year row inside manual_inputs.db fails closed on cache hit without Excel rescan.
    conn = get_connection(str(store_path))
    conn.execute(
        "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source) "
        "VALUES('1412000007',2027,1,0,'manual')"
    )
    conn.commit()
    conn.close()
    foreign_report, hit_foreign = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert hit_foreign and not foreign_report.ok
    assert any(issue.category == "manual_inputs" for issue in foreign_report.blocking_issues)

    # Removing the sidecars and corrupting manual_inputs.db also fails closed.
    Path(f"{store_path}-wal").unlink(missing_ok=True)
    Path(f"{store_path}-shm").unlink(missing_ok=True)
    store_path.write_bytes(b"not-a-sqlite-db")
    corrupt_report, hit_corrupt = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert hit_corrupt and not corrupt_report.ok
    assert any(issue.category == "manual_inputs" for issue in corrupt_report.blocking_issues)

    # Restoring manual_inputs.db clears the error on cache hit.
    store_path.unlink()
    recovered, hit_recovered = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert hit_recovered and recovered.ok

    # Valid bus_headcount_manual.csv update hits cache; corrupt CSV fails closed.
    upsert_bus_headcount_csv(ctx_26000.source_dir, "1412000006", 0, 4, "ok")
    bus_ok, hit_bus_ok = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert hit_bus_ok and bus_ok.ok

    bus_csv = Path(ctx_26000.source_dir) / BUS_DRIVER_FILENAME
    bus_csv.write_text(
        "cc_code,bus_expat_count,bus_vietnamese_count,description\n1412000006,0,abc,bad\n",
        encoding="utf-8-sig",
    )
    bus_bad, hit_bus_bad = cached_preflight_fiscal_run(ctx_26000, cache_path=cache_path, checker=checker)
    assert hit_bus_bad and not bus_bad.ok
    assert any(issue.code == "BUS_HEADCOUNT_CSV_INVALID" for issue in bus_bad.blocking_issues)
    assert calls == [26000.0]

    # Editing source_file_order.csv must still invalidate the workbook fingerprint.
    fp_before = preflight_fingerprint(ctx_26000)
    (Path(ctx_26000.source_dir) / "source_file_order.csv").write_text("order,category,filename\n", encoding="utf-8")
    assert preflight_fingerprint(ctx_26000) != fp_before


def test_preflight_fingerprint_stable_when_bus_csv_atomically_replaced_in_shared_dir(tmp_path):
    ctx = _make_real_cache_context(tmp_path, exchange_rate=26000.0, shared_dir=True)
    fp_before = preflight_fingerprint(ctx)
    upsert_bus_headcount_csv(ctx.source_dir, "1412000006", 0, 4, "first")
    assert preflight_fingerprint(ctx) == fp_before
    upsert_bus_headcount_csv(ctx.source_dir, "1412000006", 1, 5, "second")
    assert preflight_fingerprint(ctx) == fp_before


# ---------------------------------------------------------------------------
# 3. Bus CSV atomic helpers, permission retry, precedence, and fiscal_year
# ---------------------------------------------------------------------------

def test_upsert_bus_csv_preserves_bom_extra_columns_and_peers_and_retries_permission_error(tmp_path, monkeypatch):
    assert read_bus_headcount_csv(str(tmp_path)) == {}
    csv_path = tmp_path / BUS_DRIVER_FILENAME
    assert not csv_path.exists()

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([*BUS_DRIVER_COLUMNS, "custom_tag"])
        writer.writerow(["1412000004", "4", "6", "peer", "keep-me"])

    attempts = {"count": 0}
    real_replace = __import__("os").replace

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("locked transiently")
        return real_replace(src, dst)

    monkeypatch.setattr("src.parsers.manual_headcount.os.replace", flaky_replace)
    written = upsert_bus_headcount_csv(str(tmp_path), "1412000006", 0, 4, "new note", retries=4, retry_delay=0.0)
    assert written == str(csv_path)
    assert attempts["count"] == 3
    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    assert not list(tmp_path.glob("*.tmp"))

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [*BUS_DRIVER_COLUMNS, "custom_tag"]
        rows = list(reader)
    assert rows == [
        {
            "cc_code": "1412000004",
            "bus_expat_count": "4",
            "bus_vietnamese_count": "6",
            "description": "peer",
            "custom_tag": "keep-me",
        },
        {
            "cc_code": "1412000006",
            "bus_expat_count": "0",
            "bus_vietnamese_count": "4",
            "description": "new note",
            "custom_tag": "",
        },
    ]

    # Exhausted PermissionError leaves original file intact and explains Excel lock.
    monkeypatch.setattr(
        "src.parsers.manual_headcount.os.replace",
        lambda _s, _d: (_ for _ in ()).throw(PermissionError("excel lock")),
    )
    with pytest.raises(PermissionError, match="Excel"):
        upsert_bus_headcount_csv(str(tmp_path), "1412000006", 2, 9, "blocked", retries=2, retry_delay=0.0)
    assert not list(tmp_path.glob("*.tmp"))
    assert read_bus_headcount_csv(str(tmp_path))["1412000006"]["bus_vietnamese_count"] == 4.0

    # Invalid inputs fail closed without mutating the CSV.
    monkeypatch.setattr("src.parsers.manual_headcount.os.replace", real_replace)
    for bad_val in (-1, 1.5, True, "abc"):
        with pytest.raises(ValueError):
            upsert_bus_headcount_csv(str(tmp_path), "1412000006", bad_val, 4)
    with pytest.raises(ValueError):
        upsert_bus_headcount_csv(str(tmp_path), "", 0, 4)
    assert read_bus_headcount_csv(str(tmp_path))["1412000006"]["bus_vietnamese_count"] == 4.0

    # Missing required columns and duplicate target CC fail closed without trashing CSV content.
    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    dup_csv = dup_dir / BUS_DRIVER_FILENAME
    dup_content = "cc_code,bus_expat_count,bus_vietnamese_count,description\r\n1412000006,0,1,a\r\n1412000006,0,2,b\r\n"
    dup_csv.write_bytes(dup_content.encode("utf-8-sig"))
    with pytest.raises(ValueError):
        upsert_bus_headcount_csv(str(dup_dir), "1412000006", 0, 5)
    assert dup_csv.read_bytes() == dup_content.encode("utf-8-sig")

    bad_hdr_dir = tmp_path / "bad_hdr"
    bad_hdr_dir.mkdir()
    bad_hdr_csv = bad_hdr_dir / BUS_DRIVER_FILENAME
    bad_hdr_csv.write_text("cc_code,wrong_col\n1412000006,1\n", encoding="utf-8-sig")
    with pytest.raises(ValueError):
        upsert_bus_headcount_csv(str(bad_hdr_dir), "1412000006", 0, 5)
    assert "wrong_col" in bad_hdr_csv.read_text(encoding="utf-8-sig")

    # Duplicate peer CC and duplicate non-empty header columns also fail closed consistently.
    dup_peer_dir = tmp_path / "dup_peer"
    dup_peer_dir.mkdir()
    dup_peer_csv = dup_peer_dir / BUS_DRIVER_FILENAME
    dup_peer_bytes = (
        "cc_code,bus_expat_count,bus_vietnamese_count,description\r\n"
        "1412000004,1,2,a\r\n"
        "1412000004,3,4,b\r\n"
    ).encode("utf-8-sig")
    dup_peer_csv.write_bytes(dup_peer_bytes)
    with pytest.raises(ValueError):
        upsert_bus_headcount_csv(str(dup_peer_dir), "1412000006", 0, 5)
    assert dup_peer_csv.read_bytes() == dup_peer_bytes

    dup_hdr_dir = tmp_path / "dup_hdr"
    dup_hdr_dir.mkdir()
    (dup_hdr_dir / BUS_DRIVER_FILENAME).write_text(
        "cc_code,bus_expat_count,bus_vietnamese_count,description,bus_vietnamese_count\n1412000006,0,4,ok,9\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError):
        read_bus_headcount_csv(str(dup_hdr_dir))
    with pytest.raises(ValueError):
        upsert_bus_headcount_csv(str(dup_hdr_dir), "1412000006", 0, 5)

    # mkstemp PermissionError raises the localized Excel-lock message.
    monkeypatch.setattr(
        "src.parsers.manual_headcount.tempfile.mkstemp",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("read-only share")),
    )
    with pytest.raises(PermissionError, match="Excel"):
        upsert_bus_headcount_csv(str(tmp_path), "1412000006", 0, 5, retries=1, retry_delay=0.0)


def test_parse_manual_headcount_sets_fiscal_year_and_csv_beats_stale_zero_db_row(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    upsert_bus_headcount_csv(str(source_dir), "1412000006", 0, 4, "shared")

    run_db = get_connection(str(tmp_path / "run.db"))
    manual_db_path = tmp_path / "manual_inputs.db"
    manual_db = get_connection(str(manual_db_path))
    try:
        create_schema(run_db)
        create_schema(manual_db)
        run_db.execute("INSERT OR REPLACE INTO sys_params(key, value) VALUES('fiscal_year', '2028')")
        run_db.execute(
            "INSERT INTO dim_cost_centers(code, name_jp, saisan_type, cost_type) "
            "VALUES('1412000006', 'Dept 6', 'direct', 'mfg')"
        )
        run_db.execute(
            "INSERT INTO dim_cost_centers(code, name_jp, saisan_type, cost_type) "
            "VALUES('1412000007', 'Dept 7', 'direct', 'mfg')"
        )
        run_db.commit()

        result = parse_manual_headcount(run_db, source_dir=str(source_dir))
        assert result["errors"] == 0
        assert result["bus_inserted"] == 1
        parsed_row = run_db.execute(
            "SELECT fiscal_year, bus_expat_count, bus_vietnamese_count, description "
            "FROM fact_bus_headcount_drivers WHERE cc_code='1412000006'"
        ).fetchone()
        assert tuple(parsed_row) == (2028, 0.0, 4.0, "shared")

        # Stale local DB (0, 0) for 1412000006 must NOT shadow CSV (0, 4); local-only 1412000007 fills in.
        manual_db.execute(
            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source,description) "
            "VALUES('1412000006',2028,0,0,'manual','stale')"
        )
        manual_db.execute(
            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source,description) "
            "VALUES('1412000007',2028,1,3,'manual','local-only')"
        )
        manual_db.commit()

        copied = copy_annual_manual_inputs(run_db, 2028, manual_db_path, preserve_existing_bus_rows=True)
        assert copied["fact_bus_headcount_drivers"] == 1

        effective_6 = dict(
            run_db.execute(
                "SELECT cc_code, bus_expat_count, bus_vietnamese_count, description "
                "FROM fact_bus_headcount_drivers WHERE cc_code='1412000006'"
            ).fetchone()
        )
        effective_7 = dict(
            run_db.execute(
                "SELECT cc_code, bus_expat_count, bus_vietnamese_count, description "
                "FROM fact_bus_headcount_drivers WHERE cc_code='1412000007'"
            ).fetchone()
        )
        csv_map = read_bus_headcount_csv(str(source_dir))
        resolved_6, src_6 = resolve_bus_headcount_record(
            csv_map.get("1412000006"),
            {"cc_code": "1412000006", "bus_expat_count": 0.0, "bus_vietnamese_count": 0.0, "description": "stale"},
        )
        resolved_7, src_7 = resolve_bus_headcount_record(
            csv_map.get("1412000007"),
            {"cc_code": "1412000007", "bus_expat_count": 1.0, "bus_vietnamese_count": 3.0, "description": "local-only"},
        )
        assert src_6 == "csv" and effective_6 == resolved_6
        assert src_7 == "db" and effective_7 == resolved_7
        assert resolve_bus_headcount_record(None, None) == (None, "none")
    finally:
        manual_db.close()
        run_db.close()


# ---------------------------------------------------------------------------
# 4. open_headcount_editor_v2() UI integration tests
# ---------------------------------------------------------------------------

def _open_editor_handles(app, root):
    app.open_headcount_editor_v2(selected_cc="1412000006 - Test Dept")
    editor = app._headcount_editor_v2
    assert editor is not None
    root.update_idletasks()
    bus_frame = next(
        w for w in _walk_widgets(editor)
        if isinstance(w, ttk.LabelFrame) and str(w.cget("text")) == t("hc_v2_bus_frame")
    )
    bus_entries = [w for w in _walk_widgets(bus_frame) if isinstance(w, ttk.Entry)]
    bus_labels = [w for w in _walk_widgets(bus_frame) if isinstance(w, ttk.Label)]
    source_lbl = next(lbl for lbl in bus_labels if str(lbl.cget("textvariable")))
    notebook = next(w for w in _walk_widgets(editor) if isinstance(w, ttk.Notebook))
    people_tab = root.nametowidget(notebook.tabs()[0])
    # Baseline row is grid row 1; columns 1=expat, 2=staff, 3=worker, 8=note.
    baseline_entries = {
        int(w.grid_info()["column"]): w
        for w in people_tab.winfo_children()
        if isinstance(w, ttk.Entry) and int(w.grid_info()["row"]) == 1
    }
    save_btn = _find_button(editor, t("hc_v2_save_btn"))
    return editor, bus_entries, source_lbl, baseline_entries, save_btn


def _set_entry(entry: ttk.Entry, value: str) -> None:
    var_name = str(entry.cget("textvariable"))
    entry.setvar(var_name, value)


def _get_entry(entry: ttk.Entry) -> str:
    var_name = str(entry.cget("textvariable"))
    return str(entry.getvar(var_name))


def test_headcount_editor_v2_loads_shared_csv_over_empty_and_stale_zero_db(tk_root, tmp_path, monkeypatch):
    root = tk_root
    try:
        app, project, source_dir, _hc_dir, _tpl = _make_project_app_stub(root, tmp_path)
        monkeypatch.setattr(threading, "Thread", _sync_thread)
        upsert_bus_headcount_csv(str(source_dir), "1412000006", 0, 4, "from share")

        # Empty manual_inputs.db still loads 4 from shared CSV.
        editor, bus_entries, source_lbl, _baseline, _save_btn = _open_editor_handles(app, root)
        assert (_get_entry(bus_entries[0]), _get_entry(bus_entries[1]), _get_entry(bus_entries[2])) == (
            "0",
            "4",
            "from share",
        )
        assert "CSV" in str(source_lbl.getvar(str(source_lbl.cget("textvariable"))))
        editor.destroy()

        # Stale local DB (0, 0) must not mask shared CSV (0, 4).
        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        create_schema(conn)
        conn.execute(
            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source,description) "
            "VALUES('1412000006',2028,0,0,'manual','stale')"
        )
        conn.commit()
        conn.close()

        editor2, bus_entries2, _source_lbl2, _baseline2, _save_btn2 = _open_editor_handles(app, root)
        assert _get_entry(bus_entries2[1]) == "4"
        editor2.destroy()

        # When CSV has no row for the CC, local DB fallback loads cleanly and shows DB source text.
        (source_dir / BUS_DRIVER_FILENAME).write_text(
            "cc_code,bus_expat_count,bus_vietnamese_count,description\n",
            encoding="utf-8-sig",
        )
        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        conn.execute(
            "UPDATE fact_bus_headcount_drivers SET bus_expat_count=1, bus_vietnamese_count=2 WHERE cc_code='1412000006'"
        )
        conn.commit()
        conn.close()
        editor3, bus_entries3, source_lbl3, _baseline3, _save_btn3 = _open_editor_handles(app, root)
        assert (_get_entry(bus_entries3[0]), _get_entry(bus_entries3[1])) == ("1", "2")
        assert "manual_inputs.db" in str(source_lbl3.getvar(str(source_lbl3.cget("textvariable"))))
        editor3.destroy()

        # Corrupt CSV surfaces an error message inside the bus section without crashing.
        (source_dir / BUS_DRIVER_FILENAME).write_text(
            "cc_code,bus_expat_count,bus_vietnamese_count,description\n1412000006,0,bad,\n",
            encoding="utf-8-sig",
        )
        editor4, _bus_entries4, source_lbl4, _baseline4, _save_btn4 = _open_editor_handles(app, root)
        assert str(source_lbl4.cget("foreground")) == "#b91c1c"
        editor4.destroy()
    finally:
        app.start_btn.destroy()


def test_headcount_editor_v2_standalone_bus_save_and_partial_edit_validation(tk_root, tmp_path, monkeypatch):
    root = tk_root
    try:
        app, project, source_dir, _hc_dir, _tpl = _make_project_app_stub(root, tmp_path)
        monkeypatch.setattr(threading, "Thread", _sync_thread)
        infos: list[tuple[str, str]] = []
        errors: list[tuple[str, str]] = []
        monkeypatch.setattr(universal_app_module.messagebox, "showinfo", lambda title, msg, **_kw: infos.append((title, msg)))
        monkeypatch.setattr(universal_app_module.messagebox, "showerror", lambda title, msg, **_kw: errors.append((title, msg)))

        upsert_bus_headcount_csv(str(source_dir), "1412000004", 2, 3, "keep peer")
        editor, bus_entries, _source_lbl, baseline, save_btn = _open_editor_handles(app, root)

        # Partial edit (baseline blank + baseline note edited + bus edited) must still be blocked.
        _set_entry(bus_entries[1], "4")
        _set_entry(baseline[8], "partial note")
        save_btn.invoke()
        assert len(errors) == 1
        assert "1412000006" not in read_bus_headcount_csv(str(source_dir))

        # Bus-only edit with blank March baseline (202703) succeeds atomically and preserves peer CC.
        _set_entry(baseline[8], "")
        _set_entry(bus_entries[2], "vn riders")
        save_btn.invoke()
        assert len(infos) == 1
        assert "202703" in infos[0][1]
        assert BUS_DRIVER_FILENAME in infos[0][1]

        csv_records = read_bus_headcount_csv(str(source_dir))
        assert set(csv_records) == {"1412000004", "1412000006"}
        assert csv_records["1412000004"]["bus_vietnamese_count"] == 3.0
        assert csv_records["1412000006"]["bus_vietnamese_count"] == 4.0
        assert csv_records["1412000006"]["description"] == "vn riders"

        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        row = conn.execute(
            "SELECT fiscal_year, bus_expat_count, bus_vietnamese_count, description "
            "FROM fact_bus_headcount_drivers WHERE cc_code='1412000006'"
        ).fetchone()
        baseline_count = conn.execute("SELECT COUNT(*) FROM fact_manual_headcount_baseline_override").fetchone()[0]
        conn.close()
        assert tuple(row) == (2028, 0.0, 4.0, "vn riders")
        assert baseline_count == 0
        editor.destroy()
    finally:
        app.start_btn.destroy()


def test_headcount_editor_v2_does_not_overwrite_bus_with_zero_and_rolls_back_on_csv_lock(tk_root, tmp_path, monkeypatch):
    root = tk_root
    try:
        app, project, source_dir, _hc_dir, _tpl = _make_project_app_stub(root, tmp_path)
        monkeypatch.setattr(threading, "Thread", _sync_thread)
        infos: list[tuple[str, str]] = []
        errors: list[tuple[str, str]] = []
        monkeypatch.setattr(universal_app_module.messagebox, "showinfo", lambda title, msg, **_kw: infos.append((title, msg)))
        monkeypatch.setattr(universal_app_module.messagebox, "showerror", lambda title, msg, **_kw: errors.append((title, msg)))

        # 1. No prior bus row: saving March baseline alone leaves DB bus table empty and does not create CSV.
        editor, _bus_entries, _source_lbl, baseline, save_btn = _open_editor_handles(app, root)
        _set_entry(baseline[1], "0")
        _set_entry(baseline[2], "10")
        _set_entry(baseline[3], "12")
        save_btn.invoke()
        assert not errors and len(infos) == 1
        assert not (source_dir / BUS_DRIVER_FILENAME).exists()
        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        assert conn.execute("SELECT COUNT(*) FROM fact_bus_headcount_drivers").fetchone()[0] == 0
        conn.close()
        editor.destroy()

        # 2. Prior CSV row (0, 4): editing baseline without touching bus leaves CSV at (0, 4).
        upsert_bus_headcount_csv(str(source_dir), "1412000006", 0, 4, "shared")
        editor2, bus_entries2, _source_lbl2, baseline2, save_btn2 = _open_editor_handles(app, root)
        _set_entry(baseline2[3], "15")
        save_btn2.invoke()
        assert read_bus_headcount_csv(str(source_dir))["1412000006"]["bus_vietnamese_count"] == 4.0

        # 3. Explicitly changing bus from 4 -> 0 when CSV is locked rolls back DB change.
        monkeypatch.setattr(
            headcount_editor,
            "upsert_bus_headcount_csv",
            lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked by Excel")),
        )
        _set_entry(bus_entries2[1], "0")
        save_btn2.invoke()
        assert len(errors) == 1 and "Excel" in errors[0][1]
        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        assert conn.execute("SELECT COUNT(*) FROM fact_bus_headcount_drivers").fetchone()[0] == 0
        conn.close()

        # 4. Once unlocked, explicit change 4 -> 0 updates both CSV and DB.
        monkeypatch.setattr("src.ui.headcount_editor.upsert_bus_headcount_csv", upsert_bus_headcount_csv)
        save_btn2.invoke()
        assert read_bus_headcount_csv(str(source_dir))["1412000006"]["bus_vietnamese_count"] == 0.0
        conn = get_connection(project.fiscal_paths(2028).manual_input_store)
        row = conn.execute(
            "SELECT bus_expat_count, bus_vietnamese_count FROM fact_bus_headcount_drivers WHERE cc_code='1412000006'"
        ).fetchone()
        conn.close()
        assert tuple(row) == (0.0, 0.0)
        editor2.destroy()
    finally:
        app.start_btn.destroy()


# ---------------------------------------------------------------------------
# 5. Source manifest headcount plan exclusion when sharing directory
# ---------------------------------------------------------------------------

def test_source_manifest_ignores_valid_headcount_plan_only_when_sharing_or_containing_headcount_dir(tmp_path):
    shared_dir = tmp_path / "shared"
    nested_hc_dir = shared_dir / "nested_hc"
    separate_hc_dir = tmp_path / "separate_hc"
    shared_dir.mkdir()
    nested_hc_dir.mkdir()
    separate_hc_dir.mkdir()

    valid_name = "14.Dept_FY2028マスタープラン人員・時間計画表(Ver01).xlsx"
    wrong_fy_name = "14.Dept_FY2027マスタープラン人員・時間計画表(Ver01).xlsx"
    fake_name = "99.Fake_FY2028マスタープラン人員・時間計画表(Ver01).xls"
    _write_valid_headcount_plan_xlsx(shared_dir / valid_name)
    _write_valid_headcount_plan_xlsx(shared_dir / wrong_fy_name)
    (shared_dir / fake_name).write_bytes(b"corrupt xls")

    # Same directory: valid FY2028 plan is ignored; wrong-FY and corrupt files stay needs_review.
    same_entries = {
        row["filename"]: row
        for row in read_source_manifest(str(shared_dir), include_missing=True, headcount_source_dir=str(shared_dir), fiscal_year=2028)
    }
    assert same_entries[valid_name]["status"] == "ignored"
    assert same_entries[wrong_fy_name]["status"] == "needs_review"
    assert same_entries[fake_name]["status"] == "needs_review"

    # source_dir containing headcount_source_dir also ignores valid FY2028 plan.
    contains_entries = {
        row["filename"]: row
        for row in read_source_manifest(str(shared_dir), include_missing=True, headcount_source_dir=str(nested_hc_dir), fiscal_year=2028)
    }
    assert contains_entries[valid_name]["status"] == "ignored"

    # Separate headcount folder: valid FY2028 plan remains needs_review so stray drops are never hidden.
    separate_entries = {
        row["filename"]: row
        for row in read_source_manifest(str(shared_dir), include_missing=True, headcount_source_dir=str(separate_hc_dir), fiscal_year=2028)
    }
    assert separate_entries[valid_name]["status"] == "needs_review"

    # Legacy saved manifest marking the valid plan as needs_review upgrades cleanly to ignored.
    write_source_manifest_xlsx(
        str(shared_dir),
        [
            {
                "order": "1",
                "category": "",
                "filename": valid_name,
                "enabled": "0",
                "description": "Cần xác nhận loại nguồn",
                "status": "needs_review",
                "detection_method": "structure",
                "signature": "",
                "reason": "old",
            }
        ],
    )
    upgraded = {
        row["filename"]: row
        for row in merge_manifest_with_detected(str(shared_dir), headcount_source_dir=str(shared_dir), fiscal_year=2028)
    }
    assert upgraded[valid_name]["status"] == "ignored"

    # Preflight report omits SOURCE_NEEDS_REVIEW for the valid FY2028 headcount plan.
    ctx = create_fiscal_run_context(
        2028,
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(shared_dir),
        headcount_source_dir=str(shared_dir),
        exchange_rate=26000.0,
        exchange_rate_source="FORM!B2",
        manual_input_store=str(tmp_path / "raw" / "FY2028" / "manual_inputs.db"),
        base_dir=tmp_path,
    )
    report = preflight_fiscal_run(ctx)
    review_files = {issue.path for issue in report.issues if issue.code == "SOURCE_NEEDS_REVIEW"}
    assert valid_name not in review_files
    assert wrong_fy_name in review_files
    assert fake_name in review_files


def test_save_cached_preflight_revalidates_bus_csv_on_direct_lookup(tmp_path):
    ctx = _make_real_cache_context(tmp_path, exchange_rate=26000.0)
    cache_path = str(tmp_path / "cache.json")
    save_cached_preflight(ctx, _ok_checked_report(ctx), cache_path=cache_path)

    (Path(ctx.source_dir) / BUS_DRIVER_FILENAME).write_bytes(b"\xff\xfeinvalid-utf8")
    loaded = get_cached_preflight(ctx, cache_path=cache_path)
    assert loaded is not None and not loaded.ok
    assert any(issue.code == "BUS_HEADCOUNT_CSV_INVALID" for issue in loaded.blocking_issues)


def test_parse_manual_headcount_rejects_bus_overflow_and_dup_headers_and_ignores_prior_fy_row(tmp_path):
    for name, body in (
        ("overflow", "cc_code,bus_expat_count,bus_vietnamese_count,description\n1412000006,0,4,a,EXTRA\n"),
        ("dup_hdr", "cc_code,bus_expat_count,bus_vietnamese_count,description,bus_vietnamese_count\n1412000006,0,4,a,9\n"),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        (case_dir / BUS_DRIVER_FILENAME).write_text(body, encoding="utf-8-sig")
        conn = get_connection(str(tmp_path / f"{name}.db"))
        try:
            create_schema(conn)
            conn.execute("INSERT OR REPLACE INTO sys_params(key, value) VALUES('fiscal_year', '2028')")
            conn.execute(
                "INSERT INTO dim_cost_centers(code, name_jp, saisan_type, cost_type) "
                "VALUES('1412000006', 'Dept 6', 'direct', 'mfg')"
            )
            conn.commit()
            result = parse_manual_headcount(conn, source_dir=str(case_dir))
            assert result["errors"] >= 1
            assert result["bus_inserted"] == 0
        finally:
            conn.close()

    # A stale prior-FY manual bus row already in target_conn must not block FY2028 manual_inputs.db.
    target = get_connection(str(tmp_path / "target.db"))
    manual_path = tmp_path / "manual_2028.db"
    manual = get_connection(str(manual_path))
    try:
        create_schema(target)
        create_schema(manual)
        target.execute(
            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source) "
            "VALUES('1412000006',2027,0,0,'manual')"
        )
        manual.execute(
            "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count,bus_vietnamese_count,source) "
            "VALUES('1412000006',2028,0,4,'manual')"
        )
        target.commit()
        manual.commit()
        copied = copy_annual_manual_inputs(target, 2028, manual_path, preserve_existing_bus_rows=True)
        assert copied["fact_bus_headcount_drivers"] == 1
        row = tuple(
            target.execute(
                "SELECT fiscal_year, bus_vietnamese_count FROM fact_bus_headcount_drivers WHERE cc_code='1412000006'"
            ).fetchone()
        )
        assert row == (2028, 4.0)
    finally:
        manual.close()
        target.close()


def test_run_e2e_logs_bus_inserted_and_bus_template_path():
    source = Path("scripts/run_e2e.py").read_text(encoding="utf-8")
    assert 'manual_hc_result.get("bus_inserted", 0)' in source
    assert 'manual_hc_result.get("bus_template_path", "")' in source
    assert "preserve_existing_bus_rows=True" in source
    assert "headcount_source_dir=staffing_dir" in source
    assert "base_dir=effective_base_dir" in source


def test_preflight_scans_shared_manifest_once_and_describe_manifest_marks_plan_ignored(tmp_path, monkeypatch):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    valid_name = "14.Dept_FY2028\u30de\u30b9\u30bf\u30fc\u30d7\u30e9\u30f3\u4eba\u54e1\u30fb\u6642\u9593\u8a08\u753b\u8868(Ver01).xlsx"
    _write_valid_headcount_plan_xlsx(shared_dir / valid_name)

    source_manifest_module._cached_manifest_snapshot.cache_clear()
    calls: list[tuple[bool, int | None]] = []
    original = source_manifest_module.merge_manifest_with_detected

    def spy(sd, saved_entries=None, *, headcount_source_dir=None, fiscal_year=None):
        calls.append((headcount_source_dir is not None, fiscal_year))
        return original(sd, saved_entries, headcount_source_dir=headcount_source_dir, fiscal_year=fiscal_year)

    monkeypatch.setattr(source_manifest_module, "merge_manifest_with_detected", spy)
    ctx = create_fiscal_run_context(
        2028,
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(shared_dir),
        headcount_source_dir=str(shared_dir),
        exchange_rate=26000.0,
        exchange_rate_source="FORM!B2",
        manual_input_store=str(tmp_path / "raw" / "FY2028" / "manual_inputs.db"),
        base_dir=tmp_path,
    )
    preflight_fiscal_run(ctx)
    assert calls == [(True, 2028)]

    lines = describe_manifest(str(shared_dir), headcount_source_dir=str(shared_dir), fiscal_year=2028)
    assert any(valid_name in line and "\u0110\u00c3 B\u1ece QUA" in line for line in lines)
    assert calls == [(True, 2028)]

    real_xls = sorted(Path("raw/FY2027").glob("01.*\u4eba\u54e1\u30fb\u6642\u9593\u8a08\u753b\u8868*.xls"))
    if real_xls:
        classified = classify_source_candidate(real_xls[0], exclude_headcount_plans=True, fiscal_year=2027)
        assert classified["status"] == "ignored"


def test_headcount_editor_v2_large_bus_count_avoids_scientific_notation_roundtrip(tk_root, tmp_path, monkeypatch):
    app, _project, source_dir, _hc_dir, _tpl = _make_project_app_stub(tk_root, tmp_path)
    monkeypatch.setattr(threading, "Thread", _sync_thread)
    monkeypatch.setattr(universal_app_module.messagebox, "showinfo", lambda *_a, **_kw: None)
    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(universal_app_module.messagebox, "showerror", lambda title, msg, **_kw: errors.append((title, msg)))
    try:
        editor, bus_entries, _source_lbl, _baseline, save_btn = _open_editor_handles(app, tk_root)
        _set_entry(bus_entries[1], "1000000")
        save_btn.invoke()
        assert not errors
        assert _get_entry(bus_entries[1]) == "1000000"
        _set_entry(bus_entries[2], "updated note")
        save_btn.invoke()
        assert not errors
        assert read_bus_headcount_csv(str(source_dir))["1412000006"]["bus_vietnamese_count"] == 1000000.0
        editor.destroy()
    finally:
        app.start_btn.destroy()
