"""Source text of the desktop window, wherever its parts live."""

from pathlib import Path

GUI_SOURCE_FILES = (
    "src/universal_app.py",
    "src/ui/main_layout.py",
    "src/ui/headcount_editor.py",
    "src/ui/headcount_validation.py",
    "src/ui/event_driver_editor.py",
    "src/ui/row_order_editors.py",
    "src/ui/run_history_window.py",
    "src/ui/user_guide_window.py",
)


def read_gui_source() -> str:
    return "\n".join(Path(name).read_text(encoding="utf-8") for name in GUI_SOURCE_FILES)
