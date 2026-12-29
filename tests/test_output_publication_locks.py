"""Công bố kết quả khi Windows đang giữ thư mục hoặc tệp kết quả.

Lỗi thật 2026-12-29: người dùng mở kết quả của một phòng trong Excel rồi chạy
tiếp; bản cũ đổi tên cả thư mục OUTPUT_FY nên mọi tệp đang mở đều làm hỏng việc lưu.
"""

import os
import sys
import threading
import queue
from pathlib import Path

import pytest

import src.services.run_history as run_history
from src.services.batch_publication import publish_selected_cc_batch
from src.services.fiscal_run import create_fiscal_run_context
from src.services.run_history import OutputPublicationLockedError, publish_run_output
from src.universal_app import MPManagerApp, _friendly_error_message

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Khóa tệp kiểu Windows")


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(run_history.time, "sleep", lambda _seconds: None)


@pytest.fixture
def folders(tmp_path):
    public = tmp_path / "OUTPUT_FY2028"
    public.mkdir()
    (public / "MP_CC_100.xlsx").write_text("old-100")
    (public / "MP_CC_200.xlsx").write_text("old-200")
    (public / "MP_CC_300.xlsx").write_text("old-300")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "MP_CC_100.xlsx").write_text("new-100")
    (stage / "MP_CC_200.xlsx").write_text("new-200")
    return public, stage


def _leftovers(public: Path) -> list[str]:
    return [item.name for item in public.parent.iterdir() if item.name.startswith(".OUTPUT")]


@windows_only
def test_batch_publishes_while_another_department_is_open(folders):
    public, stage = folders
    with open(public / "MP_CC_300.xlsx", "rb"):
        publish_selected_cc_batch(public, stage, ("100", "200"))
    assert (public / "MP_CC_100.xlsx").read_text() == "new-100"
    assert (public / "MP_CC_200.xlsx").read_text() == "new-200"
    assert (public / "MP_CC_300.xlsx").read_text() == "old-300"
    assert _leftovers(public) == []


@windows_only
def test_batch_publishes_while_a_program_works_inside_the_folder(folders, monkeypatch):
    public, stage = folders
    monkeypatch.chdir(public)
    publish_selected_cc_batch(public, stage, ("100", "200"))
    monkeypatch.undo()
    assert (public / "MP_CC_100.xlsx").read_text() == "new-100"
    assert _leftovers(public) == []


@windows_only
def test_locked_target_is_named_and_nothing_changes(folders):
    public, stage = folders
    with open(public / "MP_CC_200.xlsx", "rb"):
        with pytest.raises(OutputPublicationLockedError) as caught:
            publish_selected_cc_batch(public, stage, ("100", "200"))
    assert caught.value.locked_files == ("MP_CC_200.xlsx",)
    assert "MP_CC_200.xlsx" in str(caught.value)
    assert (public / "MP_CC_100.xlsx").read_text() == "old-100"
    assert (public / "MP_CC_200.xlsx").read_text() == "old-200"
    assert _leftovers(public) == []


@windows_only
def test_replace_removes_stale_files_even_when_folder_is_held(folders, tmp_path, monkeypatch):
    public, stage = folders
    (public / "BAO_CAO_KIEM_TRA").mkdir()
    (public / "BAO_CAO_KIEM_TRA" / "cu.xlsx").write_text("old-report")
    context = create_fiscal_run_context(2028, output_dir=public, history_root=tmp_path, run_id="held")
    monkeypatch.chdir(public)
    publish_run_output(context, str(stage))
    monkeypatch.undo()
    assert sorted(item.name for item in public.iterdir()) == ["MP_CC_100.xlsx", "MP_CC_200.xlsx"]
    assert _leftovers(public) == []


@windows_only
@pytest.mark.parametrize("stop_at", ["backed_up", "published"])
def test_failure_during_in_place_publication_restores_everything(folders, tmp_path, monkeypatch, stop_at):
    public, stage = folders
    (stage / "MP_CC_400.xlsx").write_text("new-400")
    context = create_fiscal_run_context(2028, output_dir=public, history_root=tmp_path, run_id="undo")

    def fail(step):
        if step == stop_at:
            raise RuntimeError("simulated")

    monkeypatch.chdir(public)
    with pytest.raises(RuntimeError, match="simulated"):
        publish_run_output(context, str(stage), failure_injector=fail)
    monkeypatch.undo()
    assert {item.name: item.read_text() for item in public.iterdir()} == {
        "MP_CC_100.xlsx": "old-100",
        "MP_CC_200.xlsx": "old-200",
        "MP_CC_300.xlsx": "old-300",
    }
    assert _leftovers(public) == []


@windows_only
def test_late_lock_rolls_back_files_already_replaced(folders, monkeypatch):
    public, stage = folders
    real_replace = os.replace

    def lock_second(source, target):
        if Path(target) == public / "MP_CC_200.xlsx" and "publishing" in str(source):
            raise PermissionError(13, "late lock", str(target))
        return real_replace(source, target)

    monkeypatch.setattr(run_history.os, "replace", lock_second)
    with open(public / "MP_CC_300.xlsx", "rb"):
        with pytest.raises(OutputPublicationLockedError):
            publish_selected_cc_batch(public, stage, ("100", "200"))
    assert (public / "MP_CC_100.xlsx").read_text() == "old-100"
    assert (public / "MP_CC_200.xlsx").read_text() == "old-200"
    assert _leftovers(public) == []


def test_excel_owner_files_are_not_copied_into_the_result(folders):
    public, stage = folders
    (public / "~$MP_CC_100.xlsx").write_text("owner")
    publish_selected_cc_batch(public, stage, ("100", "200"))
    assert not (public / "~$MP_CC_100.xlsx").exists()


def test_lock_message_tells_the_user_which_file_to_close():
    error = OutputPublicationLockedError(
        Path("C:/x/OUTPUT_FY2028"), Path("C:/x/.b"), ("MP_CC_200.xlsx",)
    )
    for value in (error, RuntimeError(str(error))):
        message = _friendly_error_message(value)
        assert "MP_CC_200.xlsx" in message
        assert "Kiểm tra lại dữ liệu nguồn" not in message
    assert "Errno" not in _friendly_error_message(error)
    assert ".b" not in _friendly_error_message(error)


def _app_for_batch(tmp_path, public, stage, answers):
    app = object.__new__(MPManagerApp)
    app.ui_thread_id = threading.get_ident()
    app.ui_queue = queue.Queue()
    app.finished = []
    app.log = lambda *_a: None
    app._project_paths = lambda _fy: type("P", (), {"output_dir": str(public)})()
    app._run_pipeline_process = lambda *_a: (True, str(stage), None)
    app._stage_completed_cost_center_output = lambda _r, root, cc: (
        Path(root) / f"MP_CC_{cc}.xlsx"
    ).write_text(f"new-{cc}")
    app._finish_pipeline = lambda ok, result: app.finished.append((ok, result))
    app.asked = []

    def ask(error):
        app.asked.append(error.locked_files)
        return answers.pop(0)()

    app._ask_retry_publication = ask
    return app


@windows_only
def test_retry_saves_the_finished_calculation_without_running_again(folders, tmp_path):
    public, stage = folders
    handle = open(public / "MP_CC_200.xlsx", "rb")
    app = _app_for_batch(tmp_path, public, stage, [lambda: (handle.close(), True)[1]])
    app.run_process(2028, "t", "s", "h", 1.0, ("200",))
    assert app.asked == [("MP_CC_200.xlsx",)]
    assert app.finished == [(True, str(public))]
    assert (public / "MP_CC_200.xlsx").read_text() == "new-200"


@windows_only
def test_declining_the_retry_keeps_the_old_result(folders, tmp_path):
    public, stage = folders
    app = _app_for_batch(tmp_path, public, stage, [lambda: False])
    with open(public / "MP_CC_200.xlsx", "rb"):
        app.run_process(2028, "t", "s", "h", 1.0, ("200",))
    [(ok, error)] = app.finished
    assert not ok and isinstance(error, OutputPublicationLockedError)
    assert error.user_notified
    assert (public / "MP_CC_200.xlsx").read_text() == "old-200"


@windows_only
def test_backup_folder_failure_reports_the_lock_and_keeps_results(folders, monkeypatch):
    public, stage = folders
    real_mkdir = Path.mkdir

    def refuse_backup(path, *args, **kwargs):
        if path.name.endswith("backup"):
            raise PermissionError(13, "no backup", str(path))
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", refuse_backup)
    with open(public / "MP_CC_300.xlsx", "rb"):
        with pytest.raises(OutputPublicationLockedError):
            publish_selected_cc_batch(public, stage, ("100", "200"))
    assert (public / "MP_CC_100.xlsx").read_text() == "old-100"


@pytest.mark.parametrize("answer", [True, False])
def test_retry_question_names_the_open_file(monkeypatch, answer):
    app = object.__new__(MPManagerApp)
    app.ui_thread_id = threading.get_ident()
    shown = []
    monkeypatch.setattr(
        "src.universal_app.messagebox.askretrycancel",
        lambda _title, message: shown.append(message) or answer,
    )
    error = OutputPublicationLockedError(Path("C:/x/OUT"), Path("C:/x/.b"), ("MP_CC_200.xlsx",))
    assert app._ask_retry_publication(error) is answer
    assert "MP_CC_200.xlsx" in shown[0]
