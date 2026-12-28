import logging

import pytest

from src.services import app_logging


@pytest.fixture(autouse=True)
def _restore_root_handlers():
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for handler in [h for h in root.handlers if h not in before]:
        root.removeHandler(handler)
        handler.close()


def test_warnings_reach_the_log_file_once():
    path = app_logging.configure_file_logging("sample")
    assert app_logging.configure_file_logging("sample") == path
    try:
        raise ValueError("nguyên nhân thật")
    except ValueError:
        logging.getLogger("src.demo").warning("Ignored error in demo", exc_info=True)
    logging.getLogger("src.demo").debug("hidden")
    text = path.read_text(encoding="utf-8")
    assert text.count("Ignored error in demo") == 1
    assert "nguyên nhân thật" in text and "hidden" not in text


def test_large_log_is_rotated_at_startup(monkeypatch):
    monkeypatch.setattr(app_logging, "MAX_LOG_BYTES", 10)
    path = app_logging.log_directory() / "big.log"
    path.parent.mkdir(parents=True)
    path.write_text("x" * 50, encoding="utf-8")
    app_logging.configure_file_logging("big")
    assert path.with_suffix(".old.log").read_text(encoding="utf-8") == "x" * 50


def test_unwritable_folder_does_not_stop_the_app(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(blocker))
    assert app_logging.configure_file_logging("x") is None


def test_window_errors_are_logged(caplog):
    error = RuntimeError("nút bấm hỏng")
    app_logging.log_tk_callback_error(RuntimeError, error, None)
    assert "nút bấm hỏng" in caplog.text
