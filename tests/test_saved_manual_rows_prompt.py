"""Hand-typed (yellow) rows of an old result must never be copied without telling the user."""

from __future__ import annotations

from types import SimpleNamespace

import openpyxl
import pytest

from scripts.run_e2e import _stage_manual_special_cost_source
from src import universal_app
from src.engine.manual_special_cost_sections import (
    find_saved_manual_rows,
    preserve_manual_special_cost_section,
)
from src.universal_app import MPManagerApp
from tests.test_manual_special_cost_sections import _add_legacy_manual_rows, _make_output

CC = "1412000030"


@pytest.fixture
def old_result(tmp_path):
    output = tmp_path / "OUTPUT_FY2028"
    output.mkdir()
    # A colleague's copy under another name is still picked up by its cost center.
    path = output / f"MP_CC_{CC} so bo.xlsx"
    _make_output(path, common_end_row=86)
    _add_legacy_manual_rows(path, 87)
    preserve_manual_special_cost_section(path, CC, source_workbook_path=path, legacy_start_row=87)
    return path


def _app(tmp_path, monkeypatch, answer):
    app = object.__new__(MPManagerApp)
    app.template_path = SimpleNamespace(get=lambda: str(tmp_path / "form.xlsx"))
    app.messages, app.prompts = [], []
    app.log = app.messages.append
    monkeypatch.setattr(universal_app.messagebox, "askyesnocancel",
                        lambda _title, text: app.prompts.append(text) or answer)
    paths = SimpleNamespace(output_dir=str(tmp_path / "OUTPUT_FY2028"), history_root=str(tmp_path / "HISTORY"))
    return app, paths


def test_only_rows_with_money_are_reported(old_result, tmp_path):
    saved = find_saved_manual_rows(old_result, CC)
    assert saved is not None and len(saved.rows) == 2
    clean = tmp_path / "clean.xlsx"
    _make_output(clean, common_end_row=86)
    preserve_manual_special_cost_section(clean, CC)
    assert find_saved_manual_rows(clean, CC) is None


@pytest.mark.parametrize("answer", [True, None])
def test_keep_or_cancel_names_the_file_and_makes_no_backup(old_result, tmp_path, monkeypatch, answer):
    app, paths = _app(tmp_path, monkeypatch, answer)
    assert app._confirm_saved_manual_rows(paths, (CC,)) is answer
    assert old_result.name in app.prompts[0] and CC in app.prompts[0]
    assert not (tmp_path / "HISTORY").exists()


def test_declining_backs_up_the_old_file_first(old_result, tmp_path, monkeypatch):
    app, paths = _app(tmp_path, monkeypatch, False)
    assert app._confirm_saved_manual_rows(paths, (CC,)) is False
    backups = list((tmp_path / "HISTORY").rglob("*.xlsx"))
    assert [item.name for item in backups] == [old_result.name]
    assert backups[0].read_bytes() == old_result.read_bytes()


def test_no_prompt_without_old_rows(tmp_path, monkeypatch):
    app, paths = _app(tmp_path, monkeypatch, None)
    assert app._confirm_saved_manual_rows(paths, (CC,)) is True
    assert app.prompts == []


def test_skip_flag_stops_the_copy(old_result, tmp_path):
    context = SimpleNamespace(output_dir=str(old_result.parent), workspace_dir=str(tmp_path / "w"),
                              manual_special_inheritance_dir=None, manual_special_legacy_starts={})
    assert _stage_manual_special_cost_source(context, CC)[1] == "current_fiscal_year"
    context.manual_special_skip = True
    assert _stage_manual_special_cost_source(context, CC) == (None, "new_fiscal_year")


def test_result_states_the_origin_next_to_the_copied_rows(old_result, tmp_path):
    generated = tmp_path / "new.xlsx"
    _make_output(generated, common_end_row=90)
    preserve_manual_special_cost_section(generated, CC, source_workbook_path=old_result)
    workbook = openpyxl.load_workbook(generated)
    try:
        label = workbook.active["C91"].value
        assert "CHI PHÍ RIÊNG" in label and old_result.name in label
        assert workbook.active["D91"].value is None
    finally:
        workbook.close()
