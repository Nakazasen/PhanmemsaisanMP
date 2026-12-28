"""Write warnings and errors to a per-user log file so support can see the real cause."""

from __future__ import annotations

import logging
import os
from pathlib import Path

LOGGER = logging.getLogger(__name__)
MAX_LOG_BYTES = 2 * 1024 * 1024
DEBUG_ENV_VAR = "MP_MANAGER_DEBUG_LOG"


def log_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(root) / "MPManager" / "logs"


def configure_file_logging(name: str = "mpmanager") -> Path | None:
    """Attach the log file once. Never blocks startup: returns None when it cannot be written."""
    root = logging.getLogger()
    path = log_directory() / f"{name}.log"
    for handler in root.handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == path.absolute():
            return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Rotate only at startup: another open window may hold the file on Windows.
        if path.is_file() and path.stat().st_size > MAX_LOG_BYTES:
            try:
                os.replace(path, path.with_suffix(".old.log"))
            except OSError:
                LOGGER.debug("Log file is in use by another window; rotating later.")
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        return None
    level = logging.DEBUG if os.environ.get(DEBUG_ENV_VAR) == "1" else logging.WARNING
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    if level == logging.DEBUG:
        # Only this application's loggers; third-party debug output is noise.
        logging.getLogger("src").setLevel(logging.DEBUG)
    return path


def log_tk_callback_error(exc_type, exc_value, exc_traceback) -> None:
    """Replacement for Tk's default handler, whose output is lost in the packaged app."""
    LOGGER.error("Unhandled error in a window action", exc_info=(exc_type, exc_value, exc_traceback))
