"""Plain-language C-Agent sign-in help for non-technical users.

The repository is public, so anything about how company passwords are first
issued must not live here.  That sentence is read from an optional file in the
company-controlled LAN policy folder instead.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
from pathlib import Path
import re

from src.services.cagent_session import DEFAULT_CAGENT_BASE_URL
from src.services.i18n import translate_for_language

LOGGER = logging.getLogger(__name__)

CAGENT_LOGIN_PAGE_URL = f"{DEFAULT_CAGENT_BASE_URL}/login"
LOGIN_HINT_FILENAME = "cagent_login_hint.json"
MAX_LOGIN_HINT_CHARS = 600

_EMPLOYEE_ID_PATTERN = re.compile(r"tvn\d+", re.IGNORECASE)


def suggest_employee_id() -> str:
    """Return the Windows account name when it looks like an employee ID (``tvn...``)."""
    try:
        account = getpass.getuser()
    except Exception as exc:
        LOGGER.debug("Windows account name unavailable: %s", type(exc).__name__)
        return ""
    account = str(account or "").strip()
    return account.lower() if _EMPLOYEE_ID_PATTERN.fullmatch(account) else ""


def load_company_login_hint(language: str, shared_root: str | os.PathLike[str] | None = None) -> str:
    """Read the company's first-login hint. May block on a slow LAN; call off the UI thread."""
    if shared_root is None:
        from src.services.uniform_policy_store import default_shared_policy_root

        shared_root = default_shared_policy_root()
    if not shared_root:
        return ""
    path = Path(shared_root) / LOGIN_HINT_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        LOGGER.warning("C-Agent login hint unreadable: %s", type(exc).__name__)
        return ""
    if not isinstance(payload, dict):
        return ""
    text = payload.get(language) or payload.get("vi")
    return " ".join(text.split())[:MAX_LOGIN_HINT_CHARS] if isinstance(text, str) else ""


def build_login_steps(language: str, company_hint: str = "") -> str:
    """Return the numbered sign-in steps, ending with the company hint or who to ask."""
    first_time = company_hint.strip() or translate_for_language("cagent_login_help_ask_admin", language)
    return "\n".join(
        (
            translate_for_language("cagent_login_help_steps", language),
            translate_for_language("cagent_login_help_first_time", language, hint=first_time),
        )
    )
