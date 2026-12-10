"""Unit tests for stdlib C-Agent DPAPI session lifecycle and authenticated chat client."""

from __future__ import annotations

import base64
import io
import json
import logging
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from src.services import cagent_session as cs
from src.services.operations_ai_provider import CAGENT_RESULT_STATUSES
from src.services.operations_cagent_client import (
    MAX_CHAT_RESPONSE_BYTES,
    MAX_RESPONSE_BYTES,
    request_cagent_chat_guidance,
)


def _fake_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).rstrip(b"=").decode("ascii")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode("ascii")
    return f"{header}.{body}.signature"


class _FakeHttpResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(payload)
        self.status = status

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_args) -> bool:
        return False


def _http_error(code: int, body: bytes = b"{}", url: str = "https://example.invalid/api") -> HTTPError:
    return HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(body))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI protection check")
def test_dpapi_session_roundtrip_encrypts_tokens_on_disk(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    tokens = cs.CAgentAuthTokens(
        access_token="tok-access-secret-xyz",
        refresh_token="tok-refresh-secret-abc",
        username="u183660",
        expires_at=time.time() + 1800.0,
    )
    cs.save_session(tokens, session_file=session_file)
    raw_disk = session_file.read_text(encoding="utf-8")
    assert '"dpapi-v1"' in raw_disk
    assert "tok-access-secret-xyz" not in raw_disk
    assert "tok-refresh-secret-abc" not in raw_disk

    loaded = cs.load_session(session_file=session_file)
    assert loaded == tokens

    # Tampered ciphertext and plaintext envelope must fail closed on Windows.
    session_file.write_text(json.dumps({"format": "plain-v1", "payload": "e30="}), encoding="utf-8")
    assert cs.load_session(session_file=session_file) is None
    session_file.write_text(json.dumps({"format": "dpapi-v1", "payload": "AAAA"}), encoding="utf-8")
    assert cs.load_session(session_file=session_file) is None


def test_login_preserves_password_whitespace_and_strips_username(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    captured: dict = {}
    jwt_token = _fake_jwt({"username": "alice", "exp": int(time.time()) + 3600})

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeHttpResponse(json.dumps({"accessToken": jwt_token, "refreshToken": "ref-1"}).encode("utf-8"))

    with patch("src.services.cagent_session.urlopen", side_effect=fake_urlopen):
        ok, msg = cs.login_cagent("  alice  ", "  p@ss word  ", session_file=session_file)

    assert ok is True
    assert "alice" in msg
    assert captured["url"].endswith("/api/v1/user/login")
    assert captured["body"] == {"username": "alice", "password": "  p@ss word  "}
    loaded = cs.load_session(session_file=session_file)
    assert loaded is not None and loaded.access_token == jwt_token and loaded.refresh_token == "ref-1"


def test_login_reports_remaining_attempts_and_masks_password_and_disk_error(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    secret_pwd = "MySecret!Pass 99"

    err_body = json.dumps({"message": f"Invalid password {secret_pwd}", "remainingAttempts": 2}).encode("utf-8")
    with patch("src.services.cagent_session.urlopen", side_effect=_http_error(401, err_body)):
        ok, msg = cs.login_cagent("alice", secret_pwd, session_file=session_file)
    assert ok is False
    assert "2" in msg
    assert secret_pwd not in msg
    assert "[REDACTED]" in msg

    jwt_tok = _fake_jwt({"username": "alice", "exp": int(time.time()) + 3600})
    with (
        patch(
            "src.services.cagent_session.urlopen",
            return_value=_FakeHttpResponse(json.dumps({"accessToken": jwt_tok, "refreshToken": "ref-secret"}).encode()),
        ),
        patch("src.services.cagent_session.os.replace", side_effect=OSError(f"disk full {jwt_tok} ref-secret")),
    ):
        ok_save, msg_save = cs.login_cagent("alice", secret_pwd, session_file=session_file)
    assert ok_save is False
    assert jwt_tok not in msg_save
    assert "ref-secret" not in msg_save
    assert secret_pwd not in msg_save


def test_get_valid_access_token_proactive_refresh_jwt_exp_and_transient_grace(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    soon_jwt = _fake_jwt({"exp": int(time.time()) + 90})
    fresh_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(soon_jwt, "ref-keep", "bob", expires_at=0.0), session_file=session_file)

    # Transient refresh failure while access token is still unexpired falls back to remaining TTL.
    with patch("src.services.cagent_session.urlopen", side_effect=URLError(ConnectionResetError("drop"))):
        token = cs.get_valid_access_token(session_file=session_file)
    assert token == soon_jwt

    # Successful refresh rotates access token and preserves refresh token when server omits a new one.
    with patch(
        "src.services.cagent_session.urlopen",
        return_value=_FakeHttpResponse(json.dumps({"accessToken": fresh_jwt}).encode("utf-8")),
    ):
        renewed = cs.get_valid_access_token(session_file=session_file)
    assert renewed == fresh_jwt
    persisted = cs.load_session(session_file=session_file)
    assert persisted is not None and persisted.refresh_token == "ref-keep"


def test_refresh_401_retries_once_without_auth_and_single_flight(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    old_jwt = _fake_jwt({"exp": int(time.time()) + 60})
    new_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(old_jwt, "ref-1", "bob", expires_at=0.0), session_file=session_file)

    seen_auth_headers: list[str | None] = []

    def fake_urlopen(req, timeout=0):
        auth = req.get_header("Authorization")
        seen_auth_headers.append(auth)
        if auth:
            raise _http_error(401, b'{"message":"expired"}')
        time.sleep(0.05)
        return _FakeHttpResponse(json.dumps({"accessToken": new_jwt, "refreshToken": "ref-2"}).encode("utf-8"))

    results: list[tuple[bool, str]] = []

    def runner():
        results.append(cs.refresh_cagent_token(session_file=session_file, force=True, failed_access_token=old_jwt))

    with patch("src.services.cagent_session.urlopen", side_effect=fake_urlopen):
        t1 = threading.Thread(target=runner)
        t2 = threading.Thread(target=runner)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert results == [(True, results[0][1]), (True, results[1][1])]
    # Exactly one thread called the server (initial with Bearer -> 401 -> retry without Bearer).
    assert len(seen_auth_headers) == 2
    assert seen_auth_headers[0] == f"Bearer {old_jwt}"
    assert seen_auth_headers[1] is None


def test_refresh_omits_authorization_when_access_token_already_expired(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    expired_jwt = _fake_jwt({"exp": int(time.time()) - 120})
    new_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(expired_jwt, "ref-1", "bob", expires_at=0.0), session_file=session_file)
    headers_sent: list[str | None] = []

    def fake_urlopen(req, timeout=0):
        headers_sent.append(req.get_header("Authorization"))
        return _FakeHttpResponse(json.dumps({"data": {"accessToken": new_jwt}}).encode("utf-8"))

    with patch("src.services.cagent_session.urlopen", side_effect=fake_urlopen):
        ok, _ = cs.refresh_cagent_token(session_file=session_file, force=True)
    assert ok is True
    assert headers_sent == [None]


def test_probe_cagent_liveness_states_and_cache(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    cs.clear_liveness_cache(session_file)
    ping_calls = {"count": 0}

    def fail_then_ok(req, timeout=0):
        ping_calls["count"] += 1
        if ping_calls["count"] == 1:
            raise URLError(ConnectionResetError("blip"))
        raise _http_error(404)  # HTTP < 500 counts as reachable

    with patch("src.services.cagent_session.urlopen", side_effect=fail_then_ok):
        first = cs.probe_cagent_liveness(base_url="https://kdtvn-ai.cmcts.vn", session_file=session_file)
        cached = cs.probe_cagent_liveness(base_url="https://kdtvn-ai.cmcts.vn", session_file=session_file)
    assert first["code"] == "expired"
    assert cached["code"] == "expired"
    assert ping_calls["count"] == 2

    valid_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(valid_jwt, "ref-1", "bob", expires_at=0.0), session_file=session_file)
    with patch("src.services.cagent_session.urlopen", return_value=_FakeHttpResponse(b"ok", status=200)):
        connected = cs.probe_cagent_liveness(base_url="https://kdtvn-ai.cmcts.vn", session_file=session_file)
    assert connected["code"] == "connected"
    assert connected["username"] == "bob"

    with patch("src.services.cagent_session.urlopen", side_effect=_http_error(503)):
        down = cs.probe_cagent_liveness(base_url="https://kdtvn-ai.cmcts.vn", session_file=session_file, force=True)
    assert down["code"] == "unreachable"


def test_chat_guidance_never_calls_anonymously_and_respects_flow_a_contract(tmp_path: Path):
    assert CAGENT_RESULT_STATUSES == frozenset({"ready", "unavailable", "rejected", "failed", "timed_out"})
    assert MAX_RESPONSE_BYTES == 64 * 1024
    assert MAX_CHAT_RESPONSE_BYTES == 2 * 1024 * 1024

    session_file = tmp_path / "missing_session.json"
    called = {"count": 0}

    def transport(*_args):
        called["count"] += 1
        return 200, {}, b'{"text":"should not happen"}'

    res = request_cagent_chat_guidance("Xin chào", transport=transport, session_file=session_file)
    assert res.status == "unavailable"
    assert res.auth_state == "auth_required"
    assert called["count"] == 0


@pytest.mark.parametrize("via_exception", [False, True])
def test_chat_guidance_401_refreshes_and_retries_once(tmp_path: Path, via_exception: bool):
    session_file = tmp_path / "cagent_session.json"
    old_jwt = _fake_jwt({"exp": int(time.time()) + 1800})
    new_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(old_jwt, "ref-1", "bob", expires_at=0.0), session_file=session_file)
    seen_headers: list[str | None] = []

    def transport(url, headers, body, timeout):
        seen_headers.append(headers.get("Authorization"))
        if len(seen_headers) == 1:
            if via_exception:
                raise _http_error(401)
            return 401, {}, b'{"error":"unauthorized"}'
        return 200, {}, json.dumps({"text": "Câu trả lời mới"}).encode("utf-8")

    with patch(
        "src.services.cagent_session.urlopen",
        return_value=_FakeHttpResponse(json.dumps({"accessToken": new_jwt, "refreshToken": "ref-2"}).encode()),
    ):
        res = request_cagent_chat_guidance("Hỏi thử", transport=transport, session_file=session_file, retry_backoff_seconds=0)

    assert res.status == "ready"
    assert res.answer == "Câu trả lời mới"
    assert seen_headers == [f"Bearer {old_jwt}", f"Bearer {new_jwt}"]


@pytest.mark.parametrize("failure_mode,expected_calls,expected_status", [
    ("502", 2, "ready"),
    ("503", 2, "ready"),
    ("reset", 2, "ready"),
    ("500", 1, "failed"),
    ("504", 1, "failed"),
])
def test_chat_guidance_retry_matrix(tmp_path: Path, failure_mode: str, expected_calls: int, expected_status: str):
    session_file = tmp_path / "cagent_session.json"
    jwt_tok = _fake_jwt({"exp": int(time.time()) + 3600})
    cs.save_session(cs.CAgentAuthTokens(jwt_tok, "ref-1", "bob", expires_at=0.0), session_file=session_file)
    attempts = {"count": 0}

    def transport(*_args):
        attempts["count"] += 1
        if attempts["count"] == 1:
            if failure_mode == "reset":
                raise ConnectionResetError("peer reset")
            raise _http_error(int(failure_mode))
        return 200, {}, b'{"text":"Recovered"}'

    res = request_cagent_chat_guidance("test", transport=transport, session_file=session_file, retry_backoff_seconds=0)
    assert attempts["count"] == expected_calls
    assert res.status == expected_status


def test_chat_guidance_rejects_over_2mb_and_masks_tokens_in_logs(tmp_path: Path, caplog):
    session_file = tmp_path / "cagent_session.json"
    old_tok = "tok-old-secret-11111"
    new_tok = "tok-new-secret-22222"
    ref_tok = "tok-ref-secret-33333"
    cs.save_session(
        cs.CAgentAuthTokens(old_tok, ref_tok, "bob", expires_at=time.time() + 3600),
        session_file=session_file,
    )

    oversized = b'{"text":"' + (b"a" * (MAX_CHAT_RESPONSE_BYTES + 16)) + b'"}'
    res_big = request_cagent_chat_guidance(
        "big?",
        transport=lambda *_a: (200, {}, oversized),
        session_file=session_file,
    )
    assert res_big.status == "failed"

    calls = {"n": 0}

    def leak_transport(*_a):
        calls["n"] += 1
        if calls["n"] == 1:
            return 401, {}, b""
        raise RuntimeError(f"boom old={old_tok} new={new_tok} ref={ref_tok}")

    with (
        caplog.at_level(logging.WARNING),
        patch(
            "src.services.cagent_session.urlopen",
            return_value=_FakeHttpResponse(json.dumps({"accessToken": new_tok}).encode("utf-8")),
        ),
    ):
        res_err = request_cagent_chat_guidance(
            "leak?",
            transport=leak_transport,
            session_file=session_file,
            retry_backoff_seconds=0,
        )
    assert res_err.status == "failed"
    log_text = caplog.text
    assert old_tok not in log_text
    assert new_tok not in log_text
    assert ref_tok not in log_text


def test_logout_during_inflight_refresh_does_not_resurrect_session_and_rejects_bool_fields(tmp_path: Path):
    session_file = tmp_path / "cagent_session.json"
    soon_jwt = _fake_jwt({"exp": int(time.time()) + 30})
    fresh_jwt = _fake_jwt({"exp": int(time.time()) + 3600})
    assert cs.effective_expires_at(fresh_jwt, True) > time.time() + 3000
    assert cs._extract_token_pair({"accessToken": True, "refreshToken": 123}) == ("", "")

    cs.save_session(cs.CAgentAuthTokens(soon_jwt, "ref-1", "alice"), session_file=session_file)
    entered = threading.Event()
    proceed = threading.Event()
    outcome: list[tuple[bool, str]] = []

    def slow_urlopen(req, timeout=0):
        entered.set()
        proceed.wait(5)
        return _FakeHttpResponse(json.dumps({"accessToken": fresh_jwt, "refreshToken": "ref-2"}).encode("utf-8"))

    with patch("src.services.cagent_session.urlopen", side_effect=slow_urlopen):
        worker = threading.Thread(
            target=lambda: outcome.append(cs.refresh_cagent_token(session_file=session_file, force=True))
        )
        worker.start()
        assert entered.wait(5)
        assert cs.clear_session(session_file=session_file) is True
        proceed.set()
        worker.join(5)

    assert outcome and outcome[0][0] is False
    assert cs.load_session(session_file=session_file) is None
