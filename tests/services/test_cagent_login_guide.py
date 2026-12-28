"""Sign-in help shown to non-technical C-Agent users."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
import time

import pytest

from src.services import cagent_login_guide as guide
from src.services import cagent_session as session_mod
from src.services import operations_cagent_client as client


@pytest.mark.parametrize(
    ("account", "expected"),
    [("TVN183660", "tvn183660"), ("tvn000001", "tvn000001"), ("Administrator", ""), ("tvn", ""), ("xtvn1", "")],
)
def test_employee_id_is_suggested_only_for_company_accounts(monkeypatch, account, expected):
    monkeypatch.setattr(guide.getpass, "getuser", lambda: account)
    assert guide.suggest_employee_id() == expected


def test_steps_show_page_and_company_hint_or_admin_contact(tmp_path):
    assert guide.CAGENT_LOGIN_PAGE_URL == "https://kdtvn-ai.cmcts.vn/login"
    assert guide.load_company_login_hint("vi", tmp_path) == ""
    (tmp_path / guide.LOGIN_HINT_FILENAME).write_text(
        json.dumps({"vi": "gợi ý\n nội bộ", "ja": "社内"}), encoding="utf-8"
    )
    assert guide.load_company_login_hint("vi", tmp_path) == "gợi ý nội bộ"
    assert guide.load_company_login_hint("ja", tmp_path) == "社内"
    assert guide.load_company_login_hint("en", tmp_path) == "gợi ý nội bộ"
    for language in ("vi", "ja", "en"):
        without_hint = guide.build_login_steps(language)
        assert "kdtvn-ai.cmcts.vn" in without_hint
        assert "{" not in without_hint
        assert guide.build_login_steps(language, "HINT").endswith("HINT")


@pytest.mark.parametrize("content", ["not json", "[]", '{"vi": 5}'])
def test_broken_company_hint_is_ignored(tmp_path, content):
    (tmp_path / guide.LOGIN_HINT_FILENAME).write_text(content, encoding="utf-8")
    assert guide.load_company_login_hint("vi", tmp_path) == ""


def test_built_in_text_refers_password_questions_to_the_administrator():
    """The repository is public; company account details belong in the LAN hint file only."""
    from src.services.i18n import translate_for_language

    for language in ("vi", "ja", "en"):
        last_step = guide.build_login_steps(language).splitlines()[-1]
        assert last_step.endswith(translate_for_language("cagent_login_help_ask_admin", language))


def test_history_keeps_newest_turns_within_budget():
    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i}-" + "x" * 500} for i in range(20)]
    text = client._format_chat_history(turns)
    assert "turn-19-" in text and "turn-8-" in text and "turn-7-" not in text
    assert text.index("turn-8-") < text.index("turn-19-")
    assert "x" * 500 in text

    big = [{"role": "user", "content": "OLD" + "o" * 9000}, {"role": "assistant", "content": "NEW" + "n" * 9000}]
    text = client._format_chat_history(big)
    assert "NEW" in text and "OLD" not in text
    assert client._format_chat_history([]) == "" == client._format_chat_history(None)


def _tokens(refresh="r1", expires_in=-10.0):
    return session_mod.CAgentAuthTokens("access-old", refresh, "tvn1", time.time() + expires_in)


def test_rejected_refresh_token_is_not_sent_again(monkeypatch, tmp_path):
    path = tmp_path / "session.json"
    session_mod.save_session(_tokens(), path)
    calls = []

    def reject(request, timeout):
        calls.append(request.full_url)
        raise session_mod.HTTPError(request.full_url, 401, "no", {}, None)

    monkeypatch.setattr(session_mod, "urlopen", reject)
    assert session_mod.refresh_cagent_token(session_file=path, force=True)[0] is False
    assert session_mod.refresh_cagent_token(session_file=path, force=True)[0] is False
    assert len(calls) == 1
    assert session_mod.get_last_auth_state(path) == "session_expired"

    # A fresh login clears the memory.
    session_mod.save_session(_tokens("r2"), path)
    session_mod.refresh_cagent_token(session_file=path, force=True)
    assert len(calls) == 2


def _hold_lock(path: str, ready, renewed_until: float) -> None:
    with session_mod._cross_process_refresh_lock(path, 5):
        ready.set()
        time.sleep(1.0)
        session_mod.save_session(session_mod.CAgentAuthTokens("access-new", "r2", "tvn1", renewed_until), path)


@pytest.mark.skipif(session_mod.sys.platform != "win32", reason="Windows file locking")
def test_second_window_reuses_the_session_renewed_by_the_first(monkeypatch, tmp_path):
    path = tmp_path / "session.json"
    session_mod.save_session(_tokens(), path)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    other = ctx.Process(target=_hold_lock, args=(str(path), ready, time.time() + 3600))
    other.start()
    try:
        assert ready.wait(30)

        def unexpected(*_args, **_kwargs):
            raise AssertionError("must not rotate the refresh token twice")

        monkeypatch.setattr(session_mod, "urlopen", unexpected)
        assert session_mod.refresh_cagent_token(session_file=path, force=True)[0] is True
        assert session_mod.load_session(Path(path)).access_token == "access-new"
    finally:
        other.join(30)


@pytest.mark.parametrize(
    ("status", "needle"), [(500, "500"), (504, "504")]
)
def test_server_errors_tell_the_user_what_happened(monkeypatch, status, needle):
    monkeypatch.setattr(client, "get_valid_access_token", lambda **_k: "token")
    monkeypatch.setattr(client, "load_session", lambda **_k: None)
    result = client.request_cagent_chat_guidance("hỏi", transport=lambda *_a: (status, b""))
    assert result.status == "failed"
    assert needle in result.limitation and "https://" not in result.limitation


def test_network_failure_is_reported_as_network(monkeypatch):
    monkeypatch.setattr(client, "get_valid_access_token", lambda **_k: "token")
    monkeypatch.setattr(client, "load_session", lambda **_k: None)

    def broken(*_args):
        raise ConnectionResetError("reset")

    result = client.request_cagent_chat_guidance("hỏi", transport=broken, retry_backoff_seconds=0)
    assert "mạng công ty" in result.limitation
