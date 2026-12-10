import json
import os
from pathlib import Path

import pytest

from src.parsers.manual_event_drivers import _default_period_for_fiscal_year
from src.parsers.nnn_paperwork import month_map_for_fiscal_year
from src.services.fiscal_run import (
    FiscalRunContext,
    ISSUE_BLOCKING,
    ISSUE_SOURCE_SKIPPED,
    RunPreflightReport,
    SourceIssue,
    _filename_period_coverage,
    _is_uniform_policy,
    _validate_manual_input_store,
    annual_default_paths,
    create_fiscal_run_context,
    inspect_fiscal_year_evidence,
    preflight_fiscal_run,
    resolve_uniform_policy_path,
    validate_fiscal_year_evidence,
)
from src.utils.fiscal_periods import (
    SystemSourcePeriodError,
    fiscal_baseline_period,
    fiscal_periods,
    map_system_source_periods,
)
from src.utils.source_manifest import read_source_manifest
from src.services.project_config import (
    ProjectConfig,
    discover_or_create_project,
    read_last_project,
    remember_last_project,
)
from scripts.run_e2e import _resolve_primary_reference_path


def test_fiscal_periods_are_unbounded_and_keep_april_to_march_boundary():
    assert fiscal_periods(2028) == [
        "202704", "202705", "202706", "202707", "202708", "202709",
        "202710", "202711", "202712", "202801", "202802", "202803",
    ]
    assert fiscal_baseline_period(2028) == "202703"
    assert fiscal_periods(2029)[0] == "202804"
    assert fiscal_periods(2029)[-1] == "202903"


def test_new_fy_defaults_use_only_its_own_directories(tmp_path):
    defaults = annual_default_paths(2028, tmp_path)
    assert defaults["template_path"] == str(tmp_path / "docs" / "MP2028" / "FORM.xlsx")
    assert defaults["source_dir"] == str(tmp_path / "docs" / "MP2028")
    assert defaults["headcount_source_dir"] == str(tmp_path / "raw" / "FY2028")
    assert defaults["output_dir"] == str(tmp_path / "OUTPUT_FY2028")


def test_preflight_fy2028_never_falls_back_to_fy2027_sources(monkeypatch, tmp_path):
    monkeypatch.setenv("MP_MANAGER_SHARED_POLICY_DIR", "")
    legacy_dir = tmp_path / "raw"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "only_FY2027.xlsx").write_bytes(b"not an FY2028 policy")
    (tmp_path / "docs" / "MP2028").mkdir(parents=True)
    (tmp_path / "raw" / "FY2028").mkdir(parents=True)

    context = create_fiscal_run_context(2028, base_dir=tmp_path)
    report = preflight_fiscal_run(context)

    assert not report.ok
    assert context.uniform_policy_path is None
    assert not report.resolved_sources["uniform_policy"]
    assert any(issue.category == "uniform_policy" for issue in report.issues)
    assert all("FY2027" not in " ".join(paths) for paths in report.resolved_sources.values())
    checks = report.as_dict()["checks"]
    assert any(check["category"] == "uniform_policy" and check["status"] == "SKIPPED" for check in checks)
    assert "Kiểm tra nguồn trước khi chạy FY2028" in report.as_markdown()


def test_dynamic_event_and_nnn_month_mappings_use_selected_fiscal_year():
    assert _default_period_for_fiscal_year({"period": "202604"}, 2028) == "202704"
    assert _default_period_for_fiscal_year({"period": "202702"}, 2028) == "202802"

    mapping = month_map_for_fiscal_year(2028)
    assert mapping["202704"] == 0
    assert mapping["202803"] == 11
    assert "202604" not in mapping


def test_system_source_filename_ranges_cover_the_selected_fiscal_year():
    covered = set()
    for name in (
        "system_FY2028_Apr.2027 ~ June.2027.xls",
        "system_FY2028_July.2027 ~ Dec.2027.xls",
        "system_FY2028_Jan.2028 ~ March.2028.xls",
    ):
        covered.update(_filename_period_coverage(name, 2028))
    assert covered == set(fiscal_periods(2028))


@pytest.mark.parametrize(
    "paths",
    [
        ["system_FY2028_Apr.2027 ~ March.2028.xls"],
        [
            "system_FY2028_Apr.2027 ~ Sep.2027.xls",
            "system_FY2028_Oct.2027 ~ March.2028.xls",
        ],
        [
            "system_FY2028_Apr.2027 ~ June.2027.xls",
            "system_FY2028_July.2027 ~ Dec.2027.xls",
            "system_FY2028_Jan.2028 ~ March.2028.xls",
        ],
        [
            "system_FY2028_Apr.2027 ~ June.2027.xls",
            "system_FY2028_July.2027 ~ Sep.2027.xls",
            "system_FY2028_Oct.2027 ~ Dec.2027.xls",
            "system_FY2028_Jan.2028 ~ March.2028.xls",
        ],
    ],
)
def test_system_source_mapping_accepts_one_to_four_files(paths):
    assignments = map_system_source_periods(paths, 2028)
    covered = [period for assignment in assignments for period in assignment.periods]
    assert covered == fiscal_periods(2028)


def test_system_source_mapping_is_independent_of_input_order():
    paths = [
        "system_FY2028_Jan.2028 ~ March.2028.xls",
        "system_FY2028_Apr.2027 ~ June.2027.xls",
        "system_FY2028_July.2027 ~ Dec.2027.xls",
    ]
    assignments = map_system_source_periods(paths, 2028)
    assert [Path(item.path).name for item in assignments] == [
        "system_FY2028_Apr.2027 ~ June.2027.xls",
        "system_FY2028_July.2027 ~ Dec.2027.xls",
        "system_FY2028_Jan.2028 ~ March.2028.xls",
    ]


@pytest.mark.parametrize(
    ("paths", "expected_code"),
    [
        (["system_FY2028_Apr.2027 ~ Feb.2028.xls"], "SYSTEM_PERIOD_MISSING"),
        (
            [
                "system_FY2028_Apr.2027 ~ Dec.2027.xls",
                "system_FY2028_Dec.2027 ~ March.2028.xls",
            ],
            "SYSTEM_PERIOD_OVERLAP",
        ),
        (["system_FY2028_unknown.xls"], "SYSTEM_PERIOD_UNRECOGNIZED"),
        (["system_FY2028_March.2028 ~ Apr.2027.xls"], "SYSTEM_PERIOD_REVERSED"),
        (
            ["system_FY2028_Apr.2027 ~ Sep.2027 ~ March.2028.xls"],
            "SYSTEM_PERIOD_AMBIGUOUS",
        ),
        (["system_FY2028_March.2027 ~ March.2028.xls"], "SYSTEM_PERIOD_OUTSIDE_FY"),
    ],
)
def test_system_source_mapping_fails_closed(paths, expected_code):
    with pytest.raises(SystemSourcePeriodError) as exc_info:
        map_system_source_periods(paths, 2028)
    assert exc_info.value.code == expected_code


def test_manifest_cannot_escape_selected_annual_source_directory(tmp_path):
    source_dir = tmp_path / "docs" / "MP2028"
    source_dir.mkdir(parents=True)
    (tmp_path / "docs" / "MP2027.xlsx").write_bytes(b"legacy")
    (source_dir / "source_file_order.csv").write_text(
        "order,category,filename,enabled\n1,facility,../MP2027.xlsx,1\n",
        encoding="utf-8",
    )
    entries = read_source_manifest(str(source_dir), include_missing=True)
    assert entries[0]["_invalid_path"] == "1"


def test_future_manual_input_store_rejects_rows_from_another_fy(tmp_path):
    from src.db.schema import create_schema, get_connection

    annual_dir = tmp_path / "raw" / "FY2028"
    annual_dir.mkdir(parents=True)
    store = annual_dir / "manual_inputs.db"
    conn = get_connection(str(store))
    create_schema(conn)
    conn.execute(
        "INSERT INTO fact_bus_headcount_drivers(cc_code,fiscal_year,bus_expat_count) VALUES('CC',2027,1)"
    )
    conn.commit()
    conn.close()
    context = create_fiscal_run_context(
        2028,
        headcount_source_dir=annual_dir,
        manual_input_store=str(store),
        base_dir=tmp_path,
    )

    report = preflight_fiscal_run(context)

    assert any(issue.category == "manual_inputs" for issue in report.issues)


def test_future_fy_reference_must_be_explicit_and_same_year(tmp_path):
    legacy = tmp_path / "reference FY2027.xlsx"
    legacy.write_bytes(b"not a workbook")
    try:
        _resolve_primary_reference_path("CC", str(legacy), fiscal_year=2028)
    except ValueError as exc:
        assert "FY2028" in str(exc)
    else:
        raise AssertionError("cross-year reference must be rejected")

    try:
        _resolve_primary_reference_path("CC", None, fiscal_year=2028)
    except ValueError as exc:
        assert "FY từ 2028" in str(exc)
    else:
        raise AssertionError("future FY reference must be explicit")

    unknown = tmp_path / "reference.xlsx"
    unknown.write_bytes(b"not a workbook")
    try:
        _resolve_primary_reference_path("CC", str(unknown), fiscal_year=2028)
    except ValueError as exc:
        assert "FY2028" in str(exc)
    else:
        raise AssertionError("future FY reference with no annual evidence must be rejected")


def test_fy_filename_cannot_mask_a_conflicting_business_sheet(tmp_path):
    from openpyxl import Workbook

    workbook_path = tmp_path / "reference_FY2028.xlsx"
    workbook = Workbook()
    workbook.active.title = "FY2027"
    workbook.active["A1"] = "FY2027 approved result"
    workbook.save(workbook_path)

    evidence = inspect_fiscal_year_evidence(workbook_path)
    assert evidence.conflict
    assert validate_fiscal_year_evidence(evidence, 2028)
    try:
        _resolve_primary_reference_path("CC", str(workbook_path), fiscal_year=2028)
    except ValueError as exc:
        assert "FY2028" in str(exc)
    else:
        raise AssertionError("conflicting evidence must be rejected")


def test_project_paths_are_relative_and_portable_when_project_moves(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    project = ProjectConfig.create_legacy_compatible(str(original), 2027)
    project.save()

    payload = json.loads((original / "project.json").read_text(encoding="utf-8"))
    assert payload["operational_database"] == "mp2027.db"
    assert payload["fiscal_years"]["2027"]["manual_input_store"] == "raw/FY2027/manual_inputs.db"

    moved = tmp_path / "moved"
    original.rename(moved)
    reloaded = ProjectConfig.load(str(moved / "project.json"))
    paths = reloaded.fiscal_paths(2027)

    assert reloaded.operational_database == os.path.abspath(moved / "mp2027.db")
    assert paths.template_path == os.path.abspath(moved / "docs" / "MP2027" / "FORM.xlsx")
    assert paths.manual_input_store == os.path.abspath(moved / "raw" / "FY2027" / "manual_inputs.db")


def test_manual_input_store_is_physically_isolated_by_fiscal_year(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.ensure_fiscal_year(2028)

    fy2027 = project.fiscal_paths(2027)
    fy2028 = project.fiscal_paths(2028)

    assert fy2027.manual_input_store != fy2028.manual_input_store
    assert fy2027.manual_input_store.endswith(os.path.join("raw", "FY2027", "manual_inputs.db"))
    assert fy2028.manual_input_store.endswith(os.path.join("raw", "FY2028", "manual_inputs.db"))


def test_project_keeps_manual_special_inheritance_configuration_per_fiscal_year(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.ensure_fiscal_year(2028)
    inherited = tmp_path / "OUTPUT_FY2027"

    project.update_fiscal_paths(
        2028,
        manual_special_inheritance_dir=str(inherited),
        manual_special_legacy_starts={"1412000030": 87},
    )

    paths = project.fiscal_paths(2028)
    assert paths.manual_special_inheritance_dir == os.path.abspath(inherited)
    assert paths.manual_special_legacy_starts == {"1412000030": 87}
    assert project.fiscal_paths(2027).manual_special_inheritance_dir is None


def test_recent_project_is_loaded_automatically_from_local_app_data(tmp_path):
    app_dir = tmp_path / "application"
    project_dir = tmp_path / "business-data"
    local_app_data = tmp_path / "local-app-data"
    app_dir.mkdir()
    project_dir.mkdir()

    project = ProjectConfig.create_legacy_compatible(str(project_dir), 2027)
    project.save()
    remember_last_project(project.config_path, local_app_data=str(local_app_data))

    assert read_last_project(local_app_data=str(local_app_data)) == project.config_path
    discovered, created = discover_or_create_project(
        str(app_dir), 2027, local_app_data=str(local_app_data)
    )

    assert created is False
    assert discovered.config_path == project.config_path
    assert not (app_dir / "project.json").exists()


def test_project_rejects_shared_manual_store_without_partial_mutation(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.ensure_fiscal_year(2028)
    original = json.dumps(project.data, sort_keys=True)
    shared_store = project.fiscal_paths(2027).manual_input_store

    try:
        project.update_fiscal_paths(2028, manual_input_store=shared_store)
    except ValueError as exc:
        assert "không được dùng chung kho nhập tay" in str(exc)
    else:
        raise AssertionError("two fiscal years must not share one manual input store")

    assert json.dumps(project.data, sort_keys=True) == original


def test_project_rejects_operational_database_that_is_a_manual_store(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    original = json.dumps(project.data, sort_keys=True)
    manual_store = project.fiscal_paths(2027).manual_input_store

    try:
        project.set_operational_database(manual_store)
    except ValueError as exc:
        assert "không được trùng kho nhập tay FY2027" in str(exc)
    else:
        raise AssertionError("operational database must not also be a manual input store")

    assert json.dumps(project.data, sort_keys=True) == original


def test_project_load_rejects_manual_store_reused_by_two_fiscal_years(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.ensure_fiscal_year(2028)
    project.data["fiscal_years"]["2028"]["manual_input_store"] = (
        project.data["fiscal_years"]["2027"]["manual_input_store"]
    )
    project.save()

    try:
        ProjectConfig.load(project.config_path)
    except ValueError as exc:
        assert "không được dùng chung kho nhập tay" in str(exc)
    else:
        raise AssertionError("invalid manually edited project.json must be rejected at load time")


def _write_minimal_uniform_policy(path: Path) -> None:
    from openpyxl import Workbook
    from src.engine.uniform_cup_rules import UNIFORM_ITEM_SPECS

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "原価センタ"
    sheet.cell(1, 1, "原価センタ")
    for column, spec in enumerate(UNIFORM_ITEM_SPECS, start=2):
        sheet.cell(1, column, spec.header)
    workbook.save(path)
    workbook.close()


def test_uniform_policy_accepts_source_backed_columns_without_internal_amendment_columns(tmp_path):
    from openpyxl import Workbook
    from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS

    policy = tmp_path / "source_backed_only.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "原価センタ"
    sheet.cell(1, 1, "原価センタ")
    for column, spec in enumerate(SOURCE_BACKED_UNIFORM_ITEM_SPECS, start=2):
        sheet.cell(1, column, spec.header)
    workbook.save(policy)
    workbook.close()

    assert _is_uniform_policy(policy)


def test_uniform_policy_still_rejects_a_missing_source_backed_column(tmp_path):
    from openpyxl import Workbook
    from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS

    policy = tmp_path / "missing_source_backed_column.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "原価センタ"
    sheet.cell(1, 1, "原価センタ")
    for column, spec in enumerate(SOURCE_BACKED_UNIFORM_ITEM_SPECS[:-1], start=2):
        sheet.cell(1, column, spec.header)
    workbook.save(policy)
    workbook.close()

    assert not _is_uniform_policy(policy)


def test_new_project_leaves_uniform_policy_unset_for_annual_discovery(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)

    assert project.data["fiscal_years"]["2027"]["uniform_policy"] == ""
    assert project.fiscal_paths(2027).uniform_policy_path is None


def test_missing_generated_uniform_placeholder_is_migrated_as_unset(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.data["fiscal_years"]["2027"]["uniform_policy"] = (
        "docs/MP2027/uniform_eligibility.xlsx"
    )

    assert project.fiscal_paths(2027).uniform_policy_path is None


def test_missing_custom_uniform_policy_remains_explicit_and_fail_closed(tmp_path):
    project = ProjectConfig.create_legacy_compatible(str(tmp_path), 2027)
    project.data["fiscal_years"]["2027"]["uniform_policy"] = "custom/missing.xlsx"

    selected = project.fiscal_paths(2027).uniform_policy_path
    context = create_fiscal_run_context(2027, uniform_policy_path=selected, base_dir=tmp_path)
    report = preflight_fiscal_run(context)
    uniform_issues = [issue for issue in report.issues if issue.category == "uniform_policy"]

    assert selected == os.path.abspath(tmp_path / "custom" / "missing.xlsx")
    assert context.uniform_policy_path == selected
    assert len(uniform_issues) == 1
    assert "không tồn tại" in uniform_issues[0].reason
    assert not any(issue.category == "form_uniform_master" for issue in report.issues)


def test_uniform_discovery_follows_moved_project_root(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    policy = original / "raw" / "canonical.xlsx"
    _write_minimal_uniform_policy(policy)
    project = ProjectConfig.create_legacy_compatible(str(original), 2027)
    project.save()

    moved = tmp_path / "moved"
    original.rename(moved)
    reloaded = ProjectConfig.load(str(moved / "project.json"))
    paths = reloaded.fiscal_paths(2027)
    context = create_fiscal_run_context(
        2027,
        uniform_policy_path=paths.uniform_policy_path,
        base_dir=reloaded.root_dir,
    )

    assert context.uniform_policy_path == os.path.abspath(moved / "raw" / "canonical.xlsx")


def test_future_fy_uniform_discovery_is_annual_and_rejects_ambiguity(monkeypatch, tmp_path):
    monkeypatch.setenv("MP_MANAGER_SHARED_POLICY_DIR", "")
    legacy = tmp_path / "raw" / "legacy_FY2027.xlsx"
    annual_a = tmp_path / "raw" / "FY2028" / "policy_a_FY2028.xlsx"
    annual_b = tmp_path / "raw" / "FY2028" / "policy_b_FY2028.xlsx"
    _write_minimal_uniform_policy(legacy)
    _write_minimal_uniform_policy(annual_a)

    assert resolve_uniform_policy_path(2028, base_dir=tmp_path) == str(annual_a.resolve())

    annual_a.unlink()
    assert resolve_uniform_policy_path(2028, base_dir=tmp_path) is None

    _write_minimal_uniform_policy(annual_a)
    _write_minimal_uniform_policy(annual_b)
    try:
        resolve_uniform_policy_path(2028, base_dir=tmp_path)
    except ValueError as exc:
        assert "nhiều file" in str(exc)
    else:
        raise AssertionError("ambiguous annual uniform policies must be rejected")


def _preflight_cache_context(tmp_path):
    from src.services.fiscal_run import create_fiscal_run_context

    source_dir = tmp_path / "sources"
    headcount_dir = tmp_path / "headcount"
    source_dir.mkdir()
    headcount_dir.mkdir()
    return create_fiscal_run_context(
        2028,
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(source_dir),
        headcount_source_dir=str(headcount_dir),
        manual_input_store=str(tmp_path / "manual.db"),
        base_dir=tmp_path,
    )


def test_preflight_cache_hit_avoids_second_deep_check(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    first, first_hit = cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)
    second, second_hit = cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)

    assert first.ok and second.ok
    assert not first_hit
    assert second_hit
    assert calls == ["deep"]


def test_preflight_cache_misses_when_source_changes(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)
    (tmp_path / "sources" / "facility.xlsx").write_bytes(b"changed")
    _, cache_hit = cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)

    assert not cache_hit
    assert calls == ["deep", "deep"]


def test_preflight_cache_force_refresh_bypasses_valid_entry(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)
    _, cache_hit = cached_preflight_fiscal_run(
        context, cache_path=cache_path, force_refresh=True, checker=checker
    )

    assert not cache_hit
    assert calls == ["deep", "deep"]


def test_preflight_cache_corruption_falls_back_to_deep_check(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = tmp_path / "preflight_cache.json"
    cache_path.write_text("not-json", encoding="utf-8")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    report, cache_hit = cached_preflight_fiscal_run(
        context, cache_path=str(cache_path), checker=checker
    )

    assert report.ok
    assert not cache_hit
    assert calls == ["deep"]


def test_preflight_skips_unknown_source_without_making_it_a_global_blocker(tmp_path):
    import openpyxl

    source_dir = tmp_path / "sources"
    headcount_dir = tmp_path / "headcount"
    source_dir.mkdir()
    headcount_dir.mkdir()
    workbook = openpyxl.Workbook()
    workbook.active["A1"] = "unrecognized business source"
    workbook.save(source_dir / "new_cost_source.xlsx")
    context = create_fiscal_run_context(
        2028,
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(source_dir),
        headcount_source_dir=str(headcount_dir),
        manual_input_store=str(tmp_path / "manual.db"),
        base_dir=tmp_path,
    )

    report = preflight_fiscal_run(context)

    review_issues = [issue for issue in report.issues if issue.code == "SOURCE_NEEDS_REVIEW"]
    assert review_issues
    assert review_issues[0].severity == "SOURCE_SKIPPED"
    assert "new_cost_source.xlsx" in review_issues[0].path
    assert review_issues[0] not in report.blocking_issues


def test_preflight_cache_ignores_nested_annual_source_files(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)
    nested = tmp_path / "sources" / "archive"
    nested.mkdir()
    (nested / "old.xlsx").write_bytes(b"not consumed by top-level scanner")
    _, cache_hit = cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)

    assert cache_hit
    assert calls == ["deep"]


def test_preflight_cache_tracks_nested_headcount_files(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        return RunPreflightReport(2028)

    cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)
    nested = tmp_path / "headcount" / "monthly"
    nested.mkdir()
    (nested / "apr.xlsx").write_bytes(b"tracked recursively")
    _, cache_hit = cached_preflight_fiscal_run(context, cache_path=cache_path, checker=checker)

    assert not cache_hit
    assert calls == ["deep", "deep"]


def test_preflight_cache_saves_report_against_post_check_state(tmp_path):
    from src.services.fiscal_run import RunPreflightReport
    from src.services.preflight_cache import cached_preflight_fiscal_run

    context = _preflight_cache_context(tmp_path)
    cache_path = str(tmp_path / "preflight_cache.json")
    calls = []

    def checker(_context):
        calls.append("deep")
        (tmp_path / "manual.db").write_bytes(b"initialized during preflight")
        return RunPreflightReport(2028)

    _, first_hit = cached_preflight_fiscal_run(
        context, cache_path=cache_path, checker=checker
    )
    _, second_hit = cached_preflight_fiscal_run(
        context, cache_path=cache_path, checker=checker
    )

    assert not first_hit
    assert second_hit
    assert calls == ["deep"]


def test_future_manual_input_store_allows_external_headcount_dir(tmp_path):
    from src.db.schema import create_schema, get_connection

    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    source_dir = tmp_path / "external" / "cost"
    external_hc.mkdir(parents=True)
    source_dir.mkdir(parents=True)
    store = project_root / "raw" / "FY2028" / "manual_inputs.db"
    operational_db = project_root / "mp2027.db"

    context = create_fiscal_run_context(
        2028,
        template_path=str(source_dir / "FORM.xlsx"),
        source_dir=str(source_dir),
        headcount_source_dir=str(external_hc),
        manual_input_store=str(store),
        operational_database_path=str(operational_db),
        base_dir=project_root,
    )

    assert context.project_root == str(project_root.resolve())
    assert context.operational_database_path == str(operational_db.resolve())
    assert _validate_manual_input_store(context) is None
    report = preflight_fiscal_run(context)
    assert not any(issue.category == "manual_inputs" for issue in report.issues)

    # Also valid once initialized on disk with empty schema tables.
    store.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(str(store))
    try:
        create_schema(conn)
        conn.commit()
    finally:
        conn.close()
    assert _validate_manual_input_store(context) is None


def test_future_manual_input_store_ignores_foreign_fy_above_project_root(tmp_path):
    project_root = tmp_path / "FY2027_archive" / "MP2027"
    external_hc = tmp_path / "external" / "Form"
    external_hc.mkdir(parents=True)
    store = project_root / "raw" / "FY2028" / "manual_inputs.db"

    context = create_fiscal_run_context(
        2028,
        headcount_source_dir=str(external_hc),
        manual_input_store=str(store),
        base_dir=project_root,
    )

    assert _validate_manual_input_store(context) is None
    report = preflight_fiscal_run(context)
    assert not any(issue.category == "manual_inputs" for issue in report.issues)

    # Headcount folder inside project_root must also ignore FY2027 above project_root.
    in_project_hc = project_root / "custom_hc"
    in_project_hc.mkdir(parents=True)
    in_project_ctx = create_fiscal_run_context(
        2028,
        headcount_source_dir=str(in_project_hc),
        manual_input_store=str(in_project_hc / "manual_inputs.db"),
        base_dir=project_root,
    )
    assert _validate_manual_input_store(in_project_ctx) is None


def test_future_manual_input_store_allows_custom_fy_labeled_and_headcount_dir(tmp_path):
    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    external_hc.mkdir(parents=True)

    valid_stores = (
        external_hc / "manual_inputs.db",
        tmp_path / "shared" / "FY2028" / "manual_inputs.db",
        tmp_path / "shared" / "FY2028" / "nested" / "manual_inputs.db",
        tmp_path / "shared" / "data" / "manual_inputs_FY2028.db",
        tmp_path / "shared" / "MPFY2028" / "manual_inputs.db",
    )
    for store in valid_stores:
        ctx = create_fiscal_run_context(
            2028,
            headcount_source_dir=str(external_hc),
            manual_input_store=str(store),
            base_dir=project_root,
        )
        assert _validate_manual_input_store(ctx) is None, f"expected valid: {store}"

    # Direct FiscalRunContext without project_root still accepts raw/FY2028/manual_inputs.db.
    direct_ctx = FiscalRunContext(
        run_id="direct-2028",
        fiscal_year=2028,
        fiscal_periods=tuple(fiscal_periods(2028)),
        baseline_period=fiscal_baseline_period(2028),
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(tmp_path / "cost"),
        headcount_source_dir=str(external_hc),
        uniform_policy_path=None,
        output_dir=str(tmp_path / "out"),
        exchange_rate=25450.0,
        manual_input_store=str(project_root / "raw" / "FY2028" / "manual_inputs.db"),
    )
    assert _validate_manual_input_store(direct_ctx) is None

    # Legacy FY2027 remains exempt for one-time migration compatibility.
    fy2027_ctx = create_fiscal_run_context(
        2027,
        headcount_source_dir=str(external_hc),
        manual_input_store=str(tmp_path / "unscoped.db"),
        base_dir=project_root,
    )
    assert _validate_manual_input_store(fy2027_ctx) is None


def test_future_manual_input_store_rejects_unscoped_cross_fy_operational_empty_and_dir(tmp_path):
    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    external_hc.mkdir(parents=True)
    foreign_hc = tmp_path / "archive" / "FY2027" / "Form"
    foreign_hc.mkdir(parents=True)
    existing_dir = project_root / "raw" / "FY2028" / "subdir"
    existing_dir.mkdir(parents=True)
    custom_op_db = project_root / "raw" / "FY2028" / "custom_op.db"
    corrupt_db = project_root / "raw" / "FY2028" / "corrupt.db"
    corrupt_db.write_text("not a sqlite file", encoding="utf-8")

    # Cross-FY store must be a blocking preflight issue.
    cross_fy_ctx = create_fiscal_run_context(
        2028,
        headcount_source_dir=str(external_hc),
        manual_input_store=str(project_root / "raw" / "FY2027" / "manual_inputs.db"),
        base_dir=project_root,
    )
    report = preflight_fiscal_run(cross_fy_ctx)
    manual_issues = [issue for issue in report.issues if issue.category == "manual_inputs"]
    assert manual_issues and manual_issues[0].severity == ISSUE_BLOCKING

    rejected_cases = [
        (project_root / "raw" / "manual_inputs.db", external_hc, None),
        (project_root / "raw" / "FY2028" / "FY2027_old" / "manual_inputs.db", external_hc, None),
        (project_root / "raw" / "FY2028" / "manual_inputs_FY2027.db", external_hc, None),
        (foreign_hc / "manual_inputs.db", foreign_hc, None),
        (tmp_path / "shared" / "FY2027_old" / "FY2028" / "manual_inputs.db", external_hc, None),
        (tmp_path / "shared" / "FY2028" / "a" / "b" / "c" / "manual_inputs.db", external_hc, None),
        (custom_op_db, external_hc, custom_op_db),
        (project_root / "raw" / "FY2028" / "mp2027.db", external_hc, None),
        (project_root / "raw" / "FY2028" / "MP2027.DB", external_hc, None),
        (existing_dir, external_hc, None),
        (project_root / "raw" / "FY2028", external_hc, None),
        (external_hc, external_hc, None),
        (corrupt_db, external_hc, None),
    ]
    for store, hc_dir, op_db in rejected_cases:
        ctx = create_fiscal_run_context(
            2028,
            headcount_source_dir=str(hc_dir),
            manual_input_store=str(store),
            operational_database_path=str(op_db) if op_db else None,
            base_dir=project_root,
        )
        assert _validate_manual_input_store(ctx) is not None, f"expected rejection: {store}"

    # Non-existent directory matching expected raw/FY2028 path must also be rejected.
    fresh_root = tmp_path / "fresh_project"
    uncreated_dir_ctx = create_fiscal_run_context(
        2028,
        headcount_source_dir=str(external_hc),
        manual_input_store=str(fresh_root / "raw" / "FY2028"),
        base_dir=fresh_root,
    )
    assert _validate_manual_input_store(uncreated_dir_ctx) is not None

    # Empty and whitespace-only manual_input_store on direct FiscalRunContext must be rejected.
    for blank in ("", "   ", None):
        blank_ctx = FiscalRunContext(
            run_id="blank",
            fiscal_year=2028,
            fiscal_periods=tuple(fiscal_periods(2028)),
            baseline_period=fiscal_baseline_period(2028),
            template_path=str(tmp_path / "FORM.xlsx"),
            source_dir=str(tmp_path / "cost"),
            headcount_source_dir=str(external_hc),
            uniform_policy_path=None,
            output_dir=str(tmp_path / "out"),
            exchange_rate=25450.0,
            manual_input_store=blank,
            project_root=str(project_root),
        )
        assert _validate_manual_input_store(blank_ctx) is not None


def test_future_manual_input_store_validates_g6_transition_null_fy_and_manual_headcount_periods(tmp_path):
    import sqlite3

    from src.db.schema import create_schema, get_connection
    from src.services.manual_staffing_overrides import save_manual_baseline_override

    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    external_hc.mkdir(parents=True)
    annual_dir = project_root / "raw" / "FY2028"
    annual_dir.mkdir(parents=True)

    def _ctx(name: str) -> tuple[Path, FiscalRunContext]:
        path = annual_dir / name
        ctx = create_fiscal_run_context(
            2028,
            headcount_source_dir=str(external_hc),
            manual_input_store=str(path),
            base_dir=project_root,
        )
        return path, ctx

    # 1. Valid FY2028 g6 transition + baseline 202703 (via save_manual_baseline_override) + period 202704.
    valid_path, valid_ctx = _ctx("valid.db")
    conn = get_connection(str(valid_path))
    try:
        create_schema(conn)
        conn.execute(
            """INSERT INTO fact_manual_g6_to_g5_transition(period, cc_code, fiscal_year, transition_count)
               VALUES('202704', '1412000006', 2028, 2)"""
        )
        save_manual_baseline_override(conn, 2028, "1412000006", 1, 10, 4)
        conn.execute(
            """INSERT INTO fact_monthly_headcount
               (period, cc_code, headcount_all, headcount_expat, headcount_staff,
                headcount_worker, headcount_local_total, source, split_status)
               VALUES('202704', '1412000006', 15, 1, 10, 4, 14, 'manual', 'READY')"""
        )
        conn.commit()
    finally:
        conn.close()
    assert _validate_manual_input_store(valid_ctx) is None

    # 2. Foreign FY2027 row in fact_manual_g6_to_g5_transition must be rejected.
    g6_foreign_path, g6_foreign_ctx = _ctx("g6_foreign.db")
    conn = get_connection(str(g6_foreign_path))
    try:
        create_schema(conn)
        conn.execute(
            """INSERT INTO fact_manual_g6_to_g5_transition(period, cc_code, fiscal_year, transition_count)
               VALUES('202604', '1412000006', 2027, 1)"""
        )
        conn.commit()
    finally:
        conn.close()
    error = _validate_manual_input_store(g6_foreign_ctx)
    assert error and "fact_manual_g6_to_g5_transition" in error

    # 3. NULL fiscal_year in fact_manual_g6_to_g5_transition must be rejected.
    g6_null_path, g6_null_ctx = _ctx("g6_null.db")
    raw_conn = sqlite3.connect(g6_null_path)
    try:
        raw_conn.execute(
            "CREATE TABLE fact_manual_g6_to_g5_transition (period TEXT, cc_code TEXT, fiscal_year INTEGER)"
        )
        raw_conn.execute(
            "INSERT INTO fact_manual_g6_to_g5_transition VALUES ('202704', '1412000006', NULL)"
        )
        raw_conn.commit()
    finally:
        raw_conn.close()
    error = _validate_manual_input_store(g6_null_ctx)
    assert error and "fact_manual_g6_to_g5_transition" in error

    # 4. Out-of-FY manual headcount period (202604) must be rejected.
    hc_foreign_path, hc_foreign_ctx = _ctx("hc_foreign.db")
    conn = get_connection(str(hc_foreign_path))
    try:
        create_schema(conn)
        conn.execute(
            """INSERT INTO fact_monthly_headcount
               (period, cc_code, headcount_all, headcount_expat, headcount_staff,
                headcount_worker, headcount_local_total, source, split_status)
               VALUES('202604', '1412000006', 15, 1, 10, 4, 14, 'manual', 'READY')"""
        )
        conn.commit()
    finally:
        conn.close()
    error = _validate_manual_input_store(hc_foreign_ctx)
    assert error and "fact_monthly_headcount" in error

    # 5. NULL period on manual headcount row must be rejected.
    hc_null_path, hc_null_ctx = _ctx("hc_null.db")
    raw_conn = sqlite3.connect(hc_null_path)
    try:
        raw_conn.execute("CREATE TABLE fact_monthly_headcount (period TEXT, source TEXT)")
        raw_conn.execute("INSERT INTO fact_monthly_headcount VALUES (NULL, 'manual')")
        raw_conn.commit()
    finally:
        raw_conn.close()
    error = _validate_manual_input_store(hc_null_ctx)
    assert error and "fact_monthly_headcount" in error

    # 6. fact_monthly_headcount missing required period/source column must fail closed.
    hc_schema_path, hc_schema_ctx = _ctx("hc_bad_schema.db")
    raw_conn = sqlite3.connect(hc_schema_path)
    try:
        raw_conn.execute("CREATE TABLE fact_monthly_headcount (cc_code TEXT)")
        raw_conn.commit()
    finally:
        raw_conn.close()
    error = _validate_manual_input_store(hc_schema_ctx)
    assert error and "fact_monthly_headcount" in error


def test_run_e2e_uses_project_config_parent_as_base_dir_and_matches_gui_cache(monkeypatch, tmp_path):
    import scripts.run_e2e as run_e2e_module
    from src.services.preflight_cache import (
        FINGERPRINT_RULE_VERSION,
        preflight_fingerprint,
        preflight_fingerprint_payload,
    )

    project_dir = tmp_path / "external_project"
    project_dir.mkdir()
    project = ProjectConfig.create_legacy_compatible(str(project_dir), 2027)
    project.ensure_fiscal_year(2028)
    project.save()
    paths = project.fiscal_paths(2028)

    external_hc = tmp_path / "external_hc"
    external_cost = tmp_path / "external_cost"
    external_hc.mkdir()
    external_cost.mkdir()
    template = external_cost / "FORM.xlsx"
    rate_source = "FORM!B2 / người dùng xác nhận trên giao diện"

    captured: list[FiscalRunContext] = []

    def fake_cached_preflight(context, *, extra_paths=(), **_kwargs):
        captured.append(context)
        return (
            RunPreflightReport(
                2028,
                issues=(
                    SourceIssue(
                        "template",
                        str(template),
                        None,
                        "stop early after capturing context",
                        "none",
                    ),
                ),
            ),
            False,
        )

    monkeypatch.setattr(run_e2e_module, "cached_preflight_fiscal_run", fake_cached_preflight)

    ok, _message = run_e2e_module.run_universal_pipeline(
        fiscal_year=2028,
        template_path=str(template),
        source_dir=str(external_cost),
        headcount_source_dir=str(external_hc),
        exchange_rate=25750.0,
        exchange_rate_source=rate_source,
        operational_db_path=project.operational_database,
        manual_input_store=paths.manual_input_store,
        output_dir=paths.output_dir,
        run_history_root=paths.history_root,
        project_config_path=project.config_path,
        preserve_run_history=False,
        log_callback=lambda _msg: None,
    )

    assert not ok
    assert len(captured) == 1
    cli_context = captured[0]
    assert cli_context.project_root == str(project_dir.resolve())
    assert cli_context.operational_database_path == str(Path(project.operational_database).resolve())

    gui_context = create_fiscal_run_context(
        2028,
        template_path=str(template),
        source_dir=str(external_cost),
        headcount_source_dir=str(external_hc),
        uniform_policy_path=paths.uniform_policy_path,
        output_dir=paths.output_dir,
        exchange_rate=25750.0,
        exchange_rate_source=rate_source,
        history_root=paths.history_root,
        manual_input_store=paths.manual_input_store,
        operational_database_path=project.operational_database,
        base_dir=project.root_dir,
    )

    assert FINGERPRINT_RULE_VERSION == 2
    assert preflight_fingerprint(cli_context, extra_paths=(project.config_path,)) == (
        preflight_fingerprint(gui_context, extra_paths=(project.config_path,))
    )
    payload = preflight_fingerprint_payload(gui_context)
    assert payload["fingerprint_rule_version"] == 2
    assert payload["project_root"] == os.path.normcase(str(Path(project.root_dir).resolve()))
    assert payload["operational_database_path"] == os.path.normcase(
        str(Path(project.operational_database).resolve())
    )

    alt_op_context = create_fiscal_run_context(
        2028,
        template_path=str(template),
        source_dir=str(external_cost),
        headcount_source_dir=str(external_hc),
        manual_input_store=paths.manual_input_store,
        exchange_rate=25750.0,
        exchange_rate_source=rate_source,
        operational_database_path=str(tmp_path / "other_op.db"),
        base_dir=project.root_dir,
    )
    assert preflight_fingerprint(alt_op_context) != preflight_fingerprint(gui_context)


def test_gui_preflight_labels_punctuation_signature_and_save_db_picker(monkeypatch, tmp_path):
    from src.services.i18n import DEFAULT_LANGUAGE, set_current_language
    from src.universal_app import (
        MPManagerApp,
        _localized_preflight_issue_warning,
        _normalized_store_signature,
    )
    from src.utils.source_manifest import CATEGORY_DISPLAY_NAMES

    assert "manual_inputs" not in CATEGORY_DISPLAY_NAMES
    assert len(CATEGORY_DISPLAY_NAMES) == 7

    app = object.__new__(MPManagerApp)
    blocking_report = RunPreflightReport(
        2028,
        issues=(
            SourceIssue(
                "manual_inputs",
                str(tmp_path / "manual_inputs.db"),
                2028,
                "Kho dữ liệu nhập tay phải nằm trong raw/FY2028.",
                "Chọn đúng kho FY2028.",
                severity=ISSUE_BLOCKING,
            ),
        ),
    )
    warning_issue = SourceIssue(
        "facility",
        str(tmp_path / "facility.xlsx"),
        2027,
        "Nguồn thuộc FY2027。",
        "Thay nguồn FY2028.",
        severity=ISSUE_SOURCE_SKIPPED,
        impact="Bỏ qua nguồn này.",
    )
    try:
        for lang in ("vi", "en", "ja"):
            set_current_language(lang)
            summary = app._localized_preflight_summary(blocking_report)
            assert "Kho dữ liệu nhập tay" in summary
            assert "manual_inputs —" not in summary
            assert ".." not in summary
            assert "。。" not in summary
            warning = _localized_preflight_issue_warning(warning_issue)
            assert ".." not in warning
            assert "。。" not in warning
    finally:
        set_current_language(DEFAULT_LANGUAGE)

    # Signature tracks manual_input_store path changes without breaking when file is created/updated.
    store_a = tmp_path / "raw" / "FY2028" / "manual_inputs.db"
    store_b = tmp_path / "raw" / "FY2028" / "manual_inputs_alt.db"
    sig_before = _normalized_store_signature(str(store_a))
    store_a.parent.mkdir(parents=True)
    store_a.write_bytes(b"created during baseline recovery")
    assert _normalized_store_signature(str(store_a)) == sig_before
    assert _normalized_store_signature(str(store_b)) != sig_before
    assert _normalized_store_signature("") == ""

    # Storage picker for manual_input uses asksaveasfilename(confirmoverwrite=False) for new .db paths.
    captured_kwargs = {}
    chosen_new_path = str(tmp_path / "custom" / "FY2028" / "new_manual_inputs.db")

    def fake_asksaveasfilename(**kwargs):
        captured_kwargs.update(kwargs)
        return chosen_new_path

    monkeypatch.setattr("src.universal_app.filedialog.asksaveasfilename", fake_asksaveasfilename)

    class _DummyVar:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    var = _DummyVar(str(store_a))
    MPManagerApp._choose_project_save_db(var, "Kho nhập tay theo năm")
    assert captured_kwargs["confirmoverwrite"] is False
    assert captured_kwargs["defaultextension"] == ".db"
    assert var.get() == chosen_new_path


def test_future_manual_input_store_rejects_trailing_slash_invalid_chars_and_broad_hc_roots(tmp_path):
    from src.services.preflight_cache import (
        _normalized_path,
        cached_preflight_fiscal_run,
    )

    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    cost_dir = tmp_path / "external" / "cost"
    (project_root / "raw" / "FY2028").mkdir(parents=True)
    external_hc.mkdir(parents=True)
    cost_dir.mkdir(parents=True)

    # Trailing separators (both direct FiscalRunContext and create_fiscal_run_context) are rejected.
    trailing_annual = str(project_root / "raw" / "FY2028" / "new_folder") + "\\"
    trailing_custom = str(tmp_path / "custom" / "FY2028") + "/"
    for bad_store in (trailing_annual, trailing_custom):
        direct_ctx = FiscalRunContext(
            run_id="trailing",
            fiscal_year=2028,
            fiscal_periods=tuple(fiscal_periods(2028)),
            baseline_period=fiscal_baseline_period(2028),
            template_path=str(cost_dir / "FORM.xlsx"),
            source_dir=str(cost_dir),
            headcount_source_dir=str(external_hc),
            uniform_policy_path=None,
            output_dir=str(tmp_path / "out"),
            exchange_rate=25750.0,
            manual_input_store=bad_store,
            project_root=str(project_root),
        )
        assert _validate_manual_input_store(direct_ctx) is not None
        factory_ctx = create_fiscal_run_context(
            2028,
            headcount_source_dir=str(external_hc),
            manual_input_store=bad_store,
            base_dir=project_root,
        )
        assert _validate_manual_input_store(factory_ctx) is not None

    # Invalid path characters (\x00, *, ?, quotes, stray colon) must fail closed without crashing cache.
    invalid_paths = [
        str(project_root / "raw" / "FY2028" / "bad\x00.db"),
        str(project_root / "raw" / "FY2028" / "bad*.db"),
        str(project_root / "raw" / "FY2028" / "bad?.db"),
        f'"{project_root / "raw" / "FY2028" / "quoted.db"}"',
        str(project_root / "raw" / "FY2028" / "bad:stream.db"),
    ]
    cache_path = str(tmp_path / "cache.json")
    for bad_store in invalid_paths:
        ctx = create_fiscal_run_context(
            2028,
            template_path=str(cost_dir / "FORM.xlsx"),
            source_dir=str(cost_dir),
            headcount_source_dir=str(external_hc),
            manual_input_store=bad_store,
            base_dir=project_root,
        )
        assert _validate_manual_input_store(ctx) is not None, f"expected invalid rejection: {bad_store!r}"
        report, _ = cached_preflight_fiscal_run(ctx, cache_path=cache_path)
        manual_issues = [issue for issue in report.issues if issue.category == "manual_inputs"]
        assert manual_issues and manual_issues[0].severity == ISSUE_BLOCKING

    # Whitespace-only manual_input_store in factory falls back to raw/FY2028/manual_inputs.db, not CWD.
    ws_ctx = create_fiscal_run_context(
        2028,
        headcount_source_dir=str(external_hc),
        manual_input_store="   ",
        base_dir=project_root,
    )
    assert ws_ctx.manual_input_store == str((project_root / "raw" / "FY2028" / "manual_inputs.db").resolve())
    assert _validate_manual_input_store(ws_ctx) is None
    assert _normalized_path("   ") == ""

    # Setting headcount_source_dir to project_root, raw/, or drive root must not unlock unscoped stores.
    unscoped_store = project_root / "raw" / "manual_inputs.db"
    for broad_root in (project_root, project_root / "raw", Path(project_root.anchor)):
        ctx = create_fiscal_run_context(
            2028,
            headcount_source_dir=str(broad_root),
            manual_input_store=str(unscoped_store),
            base_dir=project_root,
        )
        assert _validate_manual_input_store(ctx) is not None, f"broad root bypassed: {broad_root}"


def test_future_manual_input_store_readonly_uri_wal_case_source_and_table_periods(monkeypatch, tmp_path):
    import sqlite3
    import stat

    from src.db.schema import create_schema, get_connection
    from src.services.fiscal_run import _sqlite_readonly_uri

    # UNC & extended-length URIs must use four slashes so SQLite does not fail with invalid uri authority.
    assert _sqlite_readonly_uri(Path(r"\\10.170.162.32\Data\a #1\manual.db")) == (
        "file:////10.170.162.32/Data/a%20%231/manual.db?mode=ro"
    )
    assert _sqlite_readonly_uri(Path(r"\\?\UNC\10.170.162.32\Data\a #1\manual.db")) == (
        "file:////10.170.162.32/Data/a%20%231/manual.db?mode=ro"
    )

    project_root = tmp_path / "project"
    external_hc = tmp_path / "external" / "Form"
    annual_dir = project_root / "raw" / "FY2028"
    annual_dir.mkdir(parents=True)
    external_hc.mkdir(parents=True)

    def _ctx(path: Path) -> FiscalRunContext:
        return create_fiscal_run_context(
            2028,
            headcount_source_dir=str(external_hc),
            manual_input_store=str(path),
            base_dir=project_root,
        )

    # Read-only DB with Unicode, #, and % passes without writing.
    special_db = annual_dir / "dữ liệu #1%20 製造.db"
    conn = get_connection(str(special_db))
    try:
        create_schema(conn)
        conn.execute(
            "INSERT INTO fact_manual_g6_to_g5_transition(period, cc_code, fiscal_year, transition_count) "
            "VALUES('202704', '1412000006', 2028, 1)"
        )
        conn.commit()
    finally:
        conn.close()
    os.chmod(special_db, stat.S_IREAD)
    try:
        assert _validate_manual_input_store(_ctx(special_db)) is None
    finally:
        os.chmod(special_db, stat.S_IWRITE | stat.S_IREAD)

    # WAL-mode DB with uncheckpointed foreign-FY row is still caught in read-only mode.
    wal_db = annual_dir / "wal_foreign.db"
    writer = sqlite3.connect(wal_db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "CREATE TABLE fact_manual_g6_to_g5_transition (period TEXT, cc_code TEXT, fiscal_year INTEGER)"
        )
        writer.execute(
            "INSERT INTO fact_manual_g6_to_g5_transition VALUES ('202604', '1412000006', 2027)"
        )
        writer.commit()
        err = _validate_manual_input_store(_ctx(wal_db))
        assert err and "fact_manual_g6_to_g5_transition" in err
    finally:
        writer.close()

    # If the file vanishes between exists() and sqlite3.connect(), mode=ro must NOT create a new file.
    vanished = annual_dir / "vanished.db"
    orig_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: True if self == vanished.resolve() else orig_exists(self))
    err = _validate_manual_input_store(_ctx(vanished))
    assert err is not None
    assert not orig_exists(vanished)
    monkeypatch.undo()

    # Uppercase/padded manual source with foreign period must be rejected.
    for idx, src_val in enumerate(("MANUAL", "Manual", "manual ")):
        p = annual_dir / f"hc_src_{idx}.db"
        c = sqlite3.connect(p)
        try:
            c.execute("CREATE TABLE fact_monthly_headcount (period TEXT, cc_code TEXT, source TEXT)")
            c.execute("INSERT INTO fact_monthly_headcount VALUES ('202604', '1412000006', ?)", (src_val,))
            c.commit()
        finally:
            c.close()
        err = _validate_manual_input_store(_ctx(p))
        assert err and "fact_monthly_headcount" in err

    # Direct FiscalRunContext with empty baseline_period still allows canonical baseline 202703.
    base_db = annual_dir / "baseline_only.db"
    c = sqlite3.connect(base_db)
    try:
        c.execute("CREATE TABLE fact_monthly_headcount (period TEXT, cc_code TEXT, source TEXT)")
        c.execute("INSERT INTO fact_monthly_headcount VALUES ('202703', '1412000006', 'manual')")
        c.commit()
    finally:
        c.close()
    direct_empty_base = FiscalRunContext(
        run_id="empty-base",
        fiscal_year=2028,
        fiscal_periods=tuple(fiscal_periods(2028)),
        baseline_period="",
        template_path=str(tmp_path / "FORM.xlsx"),
        source_dir=str(tmp_path / "cost"),
        headcount_source_dir=str(external_hc),
        uniform_policy_path=None,
        output_dir=str(tmp_path / "out"),
        exchange_rate=25750.0,
        manual_input_store=str(base_db),
        project_root=str(project_root),
    )
    assert _validate_manual_input_store(direct_empty_base) is None

    # Period-bearing FY-scoped manual tables reject out-of-FY periods, NULL periods, NULL fiscal_year, and missing period col.
    for table in (
        "fact_manual_headcount_time_override",
        "fact_manual_headcount_baseline_override",
        "fact_manual_g6_to_g5_transition",
    ):
        for suffix, sql in (
            ("wrong_period", f"CREATE TABLE {table} (period TEXT, fiscal_year INTEGER); INSERT INTO {table} VALUES ('202604', 2028)"),
            ("null_period", f"CREATE TABLE {table} (period TEXT, fiscal_year INTEGER); INSERT INTO {table} VALUES (NULL, 2028)"),
            ("null_fy", f"CREATE TABLE {table} (period TEXT, fiscal_year INTEGER); INSERT INTO {table} VALUES ('202704', NULL)"),
            ("no_period_col", f"CREATE TABLE {table} (fiscal_year INTEGER)"),
        ):
            p = annual_dir / f"{table}_{suffix}.db"
            c = sqlite3.connect(p)
            try:
                c.executescript(sql)
                c.commit()
            finally:
                c.close()
            err = _validate_manual_input_store(_ctx(p))
            assert err and table in err, f"expected rejection for {table} ({suffix})"


def test_run_e2e_resolves_operational_db_from_project_config_when_omitted(monkeypatch, tmp_path):
    import scripts.run_e2e as run_e2e_module
    from src.services.preflight_cache import preflight_fingerprint

    project_dir = tmp_path / "ext_proj"
    project_dir.mkdir()
    project = ProjectConfig.create_legacy_compatible(str(project_dir), 2027)
    project.ensure_fiscal_year(2028)
    custom_op = project_dir / "raw" / "FY2028" / "ops_custom.db"
    project.set_operational_database(str(custom_op))
    project.save()
    paths = project.fiscal_paths(2028)

    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    template = ext_dir / "FORM.xlsx"
    captured: list[FiscalRunContext] = []

    def fake_cached_preflight(context, *, extra_paths=(), **_kwargs):
        captured.append(context)
        return (
            RunPreflightReport(
                2028,
                issues=(SourceIssue("template", str(template), None, "stop", "none"),),
            ),
            False,
        )

    monkeypatch.setattr(run_e2e_module, "cached_preflight_fiscal_run", fake_cached_preflight)

    # 1. Omitting operational_db_path still reads custom operational_database from project.json and catches collision.
    run_e2e_module.run_universal_pipeline(
        fiscal_year=2028,
        template_path=str(template),
        source_dir=str(ext_dir),
        headcount_source_dir=str(ext_dir),
        exchange_rate=25750.0,
        exchange_rate_source="FORM!B2",
        manual_input_store=str(custom_op),
        project_config_path=project.config_path,
        preserve_run_history=False,
        log_callback=lambda _msg: None,
    )
    assert captured[0].operational_database_path == str(custom_op.resolve())
    collision_err = _validate_manual_input_store(captured[0])
    assert collision_err and "CSDL vận hành" in collision_err

    # 2. With normal manual_input_store, CLI fingerprint matches GUI fingerprint without passing --operational-db.
    run_e2e_module.run_universal_pipeline(
        fiscal_year=2028,
        template_path=str(template),
        source_dir=str(ext_dir),
        headcount_source_dir=str(ext_dir),
        exchange_rate=25750.0,
        exchange_rate_source="FORM!B2",
        manual_input_store=paths.manual_input_store,
        project_config_path=project.config_path,
        preserve_run_history=False,
        log_callback=lambda _msg: None,
    )
    gui_ctx = create_fiscal_run_context(
        2028,
        template_path=str(template),
        source_dir=str(ext_dir),
        headcount_source_dir=str(ext_dir),
        uniform_policy_path=paths.uniform_policy_path,
        exchange_rate=25750.0,
        exchange_rate_source="FORM!B2",
        manual_input_store=paths.manual_input_store,
        operational_database_path=project.operational_database,
        base_dir=project.root_dir,
    )
    assert preflight_fingerprint(captured[1], extra_paths=(project.config_path,)) == (
        preflight_fingerprint(gui_ctx, extra_paths=(project.config_path,))
    )

    # 3. Whitespace-only project_config_path falls back to BASE_DIR without triggering cached_preflight.
    direct_captured: list[FiscalRunContext] = []

    def fake_direct_preflight(context):
        direct_captured.append(context)
        return RunPreflightReport(
            2028,
            issues=(SourceIssue("template", str(template), None, "stop", "none"),),
        )

    monkeypatch.setattr(run_e2e_module, "preflight_fiscal_run", fake_direct_preflight)
    run_e2e_module.run_universal_pipeline(
        fiscal_year=2028,
        template_path=str(template),
        source_dir=str(ext_dir),
        headcount_source_dir=str(ext_dir),
        exchange_rate=25750.0,
        exchange_rate_source="FORM!B2",
        project_config_path="   ",
        preserve_run_history=False,
        log_callback=lambda _msg: None,
    )
    assert len(direct_captured) == 1
    assert direct_captured[0].project_root == str(Path(run_e2e_module.BASE_DIR).resolve())


def test_gui_save_db_picker_edge_cases_signature_and_tkinter_baseline_flow(monkeypatch, tmp_path):
    import ctypes
    import tkinter as tk
    from tkinter import ttk

    from src.db.schema import create_schema, get_connection
    from src.services.fiscal_run import resolve_uniform_policy_path
    from src.services.manual_staffing_overrides import save_manual_baseline_override
    from src.universal_app import (
        MPManagerApp,
        _clean_preflight_reason,
        _localized_preflight_issue_warning,
        _normalized_store_signature,
        _preflight_approval_signature,
        _preflight_category_label,
    )

    # Labels, reason trimming, and trailing-slash filename rendering.
    assert _preflight_category_label("source_dir") == "Thư mục nguồn chi phí"
    assert _preflight_category_label("source_inventory") == "Kiểm kê tệp nguồn"
    assert _preflight_category_label("form_uniform_master") == "Bảng quyền lợi đồng phục & cốc xếp"
    assert _clean_preflight_reason("Kho sai . ") == "Kho sai"
    trailing_issue = SourceIssue(
        "source_dir",
        str(tmp_path / "cost_dir") + "\\",
        None,
        "Thư mục nguồn chi phí không tồn tại.",
        "Chọn lại.",
        severity=ISSUE_SOURCE_SKIPPED,
        impact="Bỏ qua.",
    )
    rendered = _localized_preflight_issue_warning(trailing_issue)
    assert "cost_dir:" in rendered and ".." not in rendered

    # Signature ignores whitespace-only paths, tracks operational_database, and normalizes 8.3 short paths.
    assert _normalized_store_signature("   ") == ""
    long_dir = tmp_path / "Very Long Project Directory Name"
    long_dir.mkdir()
    buf = ctypes.create_unicode_buffer(512)
    short_len = ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, 512)
    if short_len:
        assert _normalized_store_signature(str(long_dir / "manual_inputs.db")) == (
            _normalized_store_signature(str(Path(buf.value) / "manual_inputs.db"))
        )
    sig_1 = _preflight_approval_signature(
        2028, "t.xlsx", "s", "h", 25750.0, None, str(long_dir / "m.db"), str(long_dir / "op1.db")
    )
    sig_2 = _preflight_approval_signature(
        2028, "t.xlsx", "s", "h", 25750.0, None, str(long_dir / "m.db"), str(long_dir / "op2.db")
    )
    assert sig_1 != sig_2

    # _choose_project_save_db edge cases: uncreated raw/FY2028, trailing slash, existing dir, quoted path, parent.
    raw_dir = tmp_path / "fresh" / "raw"
    raw_dir.mkdir(parents=True)
    existing_fy = tmp_path / "existing" / "raw" / "FY2028"
    existing_fy.mkdir(parents=True)

    class _DummyVar:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    def _probe_picker(initial_value, *, parent=None):
        seen = {}
        monkeypatch.setattr(
            "src.universal_app.filedialog.asksaveasfilename",
            lambda **kw: (seen.update(kw), "")[1],
        )
        MPManagerApp._choose_project_save_db(_DummyVar(initial_value), "Kho nhập tay", parent=parent)
        return seen

    uncreated = _probe_picker(str(raw_dir / "FY2028" / "manual_inputs.db"))
    assert uncreated["initialdir"] == str(raw_dir)
    assert uncreated["initialfile"] == "manual_inputs.db"

    trailing = _probe_picker(str(existing_fy) + "\\")
    assert trailing["initialdir"] == str(existing_fy)
    assert trailing["initialfile"] == "manual_inputs.db"

    as_dir = _probe_picker(str(existing_fy))
    assert as_dir["initialdir"] == str(existing_fy)
    assert as_dir["initialfile"] == "manual_inputs.db"

    quoted = _probe_picker(f'"{existing_fy / "custom.db"}"')
    assert quoted["initialdir"] == str(existing_fy)
    assert quoted["initialfile"] == "custom.db"

    # Real hidden Tkinter test: configure_project_storage save_db button wiring + baseline recovery flow.
    root = tk.Tk()
    root.withdraw()
    try:
        proj_dir = tmp_path / "tk_proj"
        proj_dir.mkdir()
        project = ProjectConfig.create_legacy_compatible(str(proj_dir), 2027)
        project.ensure_fiscal_year(2028)
        project.save()
        paths = project.fiscal_paths(2028)

        ext_hc = tmp_path / "tk_hc"
        ext_cost = tmp_path / "tk_cost"
        ext_hc.mkdir()
        ext_cost.mkdir()
        template = ext_cost / "FORM.xlsx"
        template.write_bytes(b"placeholder")

        app = object.__new__(MPManagerApp)
        app.root = root
        app.project = project
        app.fiscal_year = tk.StringVar(value="2028")
        app.template_path = tk.StringVar(value=str(template))
        app.source_dir = tk.StringVar(value=str(ext_cost))
        app.headcount_source_dir = tk.StringVar(value=str(ext_hc))
        app.exchange_rate = tk.StringVar(value="25750")
        app.syncing_master = False
        app.is_running = False
        app._available_cc_choices = ["1412000006 - Test", "1412000007 - Other"]
        app._selected_cc_values = ["1412000006 - Test"]
        app.log = lambda _msg: None
        stale_calls = []
        app._mark_preflight_stale = lambda **_kw: stale_calls.append(True)

        # (a) configure_project_storage manual_input row triggers asksaveasfilename(confirmoverwrite=False, parent=dialog).
        picker_kwargs = {}
        new_db_target = str(proj_dir / "raw" / "FY2028" / "picked_new.db")
        monkeypatch.setattr(
            "src.universal_app.filedialog.asksaveasfilename",
            lambda **kw: (picker_kwargs.update(kw), new_db_target)[1],
        )
        app.configure_project_storage()
        root.update_idletasks()
        storage_dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        choose_buttons = [
            w for w in storage_dialog.winfo_children()
            if isinstance(w, ttk.Button) and w.grid_info().get("row") == 2 and w.grid_info().get("column") == 2
        ]
        assert len(choose_buttons) == 1
        choose_buttons[0].invoke()
        assert picker_kwargs["confirmoverwrite"] is False
        assert picker_kwargs["defaultextension"] == ".db"
        assert picker_kwargs["parent"] is storage_dialog
        assert picker_kwargs["initialdir"] == str(proj_dir)
        assert picker_kwargs["initialfile"] == "manual_inputs.db"
        storage_dialog.destroy()

        # (b) start_pipeline with uncreated manual_inputs.db -> baseline recovery use_april() -> resumes without stale signature error.
        assert not Path(paths.manual_input_store).exists()
        app._approved_preflight_report = RunPreflightReport(2028)
        app._approved_preflight_signature = _preflight_approval_signature(
            2028,
            str(template),
            str(ext_cost),
            str(ext_hc),
            25750.0,
            resolve_uniform_policy_path(2028, paths.uniform_policy_path, base_dir=project.root_dir),
            paths.manual_input_store,
            project.operational_database,
        )
        errors_shown = []
        launched = []
        monkeypatch.setattr("src.universal_app._validate_selected_template", lambda _p, _fy: None)
        monkeypatch.setattr("src.universal_app._validate_selected_source_dir", lambda _s, _fy: None)
        monkeypatch.setattr("src.universal_app.messagebox.showerror", lambda title, msg, **_kw: errors_shown.append((title, msg)))
        app._confirm_selected_form = lambda _t, _fy: True
        app._selected_headcount_source_coverage = lambda _fy, _h, _ccs: {"missing_cc_codes": ()}
        app._set_pipeline_ui_busy = lambda _busy: None

        def fake_copy_from_april(fy, missing):
            conn = get_connection(paths.manual_input_store)
            try:
                create_schema(conn)
                for cc in missing:
                    save_manual_baseline_override(conn, fy, cc, 1, 10, 4)
                conn.commit()
            finally:
                conn.close()
            return list(missing)

        app._copy_missing_baselines_from_selected_headcount_source = fake_copy_from_april

        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=False):
                launched.append((target, args))

            def start(self):
                pass

        monkeypatch.setattr("src.universal_app.threading.Thread", _FakeThread)

        app.start_pipeline()
        root.update_idletasks()
        assert Path(paths.manual_input_store).is_file()
        recovery_dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
        button_frame = next(w for w in recovery_dialog.winfo_children() if isinstance(w, ttk.Frame))
        use_april_btn = button_frame.winfo_children()[0]
        use_april_btn.invoke()
        root.update_idletasks()

        assert errors_shown == []
        assert len(launched) == 1
        assert stale_calls == []
        # Verify the DB created & populated with baseline 202703 still passes strict FY2028 validation.
        post_ctx = create_fiscal_run_context(
            2028,
            template_path=str(template),
            source_dir=str(ext_cost),
            headcount_source_dir=str(ext_hc),
            manual_input_store=paths.manual_input_store,
            operational_database_path=project.operational_database,
            base_dir=project.root_dir,
        )
        assert _validate_manual_input_store(post_ctx) is None

        # (c) Changing manual_input_store or operational_database invalidates approval signature in start_pipeline.
        alt_store = proj_dir / "raw" / "FY2028" / "other_manual.db"
        conn = get_connection(str(alt_store))
        try:
            create_schema(conn)
            save_manual_baseline_override(conn, 2028, "1412000006", 1, 10, 4)
            conn.commit()
        finally:
            conn.close()
        project.update_storage_paths(2028, manual_input_store=str(alt_store))
        app.start_pipeline()
        assert len(errors_shown) == 1
        assert len(stale_calls) == 1
        assert len(launched) == 1
    finally:
        root.destroy()
