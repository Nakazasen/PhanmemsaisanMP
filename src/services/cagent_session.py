"""Stdlib-only C-Agent authentication and DPAPI-protected session store."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import http.client
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

LOGGER = logging.getLogger(__name__)

DEFAULT_CAGENT_BASE_URL: str = "https://kdtvn-ai.cmcts.vn"
DEFAULT_CAGENT_PREDICTION_URL: str = (
    "https://kdtvn-ai.cmcts.vn/api/v1/prediction/1881aa32-c996-4e6f-9257-78246177ba9f"
)
SESSION_FILENAME: str = "cagent_session.json"
MARGIN_SECONDS_BEFORE_REFRESH: float = 180.0
LIVENESS_CACHE_TTL_SECONDS: float = 10.0
MAX_AUTH_RESPONSE_BYTES: int = 256 * 1024
MAX_ERROR_EXCERPT_CHARS: int = 300

_DPAPI_FORMAT = "dpapi-v1"
_PLAIN_FORMAT = "plain-v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")

_SESSION_IO_LOCK = threading.Lock()
_REFRESH_LOCK = threading.RLock()
_STATE_LOCK = threading.Lock()
_LAST_REFRESH_ERROR_KIND_BY_FILE: dict[str, str] = {}
_SESSION_GENERATION_BY_FILE: dict[str, int] = {}
# Digest of the last refresh token the server rejected, per session file.
_REJECTED_REFRESH_DIGEST_BY_FILE: dict[str, str] = {}
_LIVENESS_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


@dataclass(frozen=True)
class CAgentAuthTokens:
    """In-memory representation of a persisted C-Agent user session."""

    access_token: str
    refresh_token: str
    username: str = ""
    expires_at: float = 0.0


def default_session_file(local_app_data: str | None = None) -> Path:
    """Return the per-user MPManager C-Agent session path."""
    root = local_app_data or os.environ.get("LOCALAPPDATA") or str(Path.home() / ".mp_manager")
    return Path(os.path.abspath(root)) / "MPManager" / SESSION_FILENAME


def _resolve_session_file(session_file: Path | str | None) -> Path:
    return Path(session_file) if session_file is not None else default_session_file()


def _session_key(session_file: Path | str | None) -> str:
    target = _resolve_session_file(session_file)
    try:
        return os.path.normcase(str(target.resolve()))
    except OSError:
        return os.path.normcase(str(target))


def _set_refresh_error_kind(session_file: Path | str | None, kind: str) -> None:
    key = _session_key(session_file)
    with _STATE_LOCK:
        if kind:
            _LAST_REFRESH_ERROR_KIND_BY_FILE[key] = kind
        else:
            _LAST_REFRESH_ERROR_KIND_BY_FILE.pop(key, None)
            _REJECTED_REFRESH_DIGEST_BY_FILE.pop(key, None)


def _refresh_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _remember_rejected_refresh_token(session_file: Path | str | None, token: str) -> None:
    with _STATE_LOCK:
        _REJECTED_REFRESH_DIGEST_BY_FILE[_session_key(session_file)] = _refresh_token_digest(token)


def _is_rejected_refresh_token(session_file: Path | str | None, token: str) -> bool:
    with _STATE_LOCK:
        known = _REJECTED_REFRESH_DIGEST_BY_FILE.get(_session_key(session_file))
    return known is not None and known == _refresh_token_digest(token)


@contextmanager
def _cross_process_refresh_lock(session_file: Path | str | None, timeout_seconds: float):
    """Serialize refreshes between app windows: the server rotates the refresh token on use."""
    if sys.platform != "win32":
        yield
        return
    import msvcrt

    target = _resolve_session_file(session_file)
    lock_path = target.with_name(f"{target.name}.refresh.lock")
    handle = None
    locked = False
    try:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+b")
            deadline = time.monotonic() + max(0.2, float(timeout_seconds))
            while not locked:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        LOGGER.warning("Timed out waiting for another window to refresh the C-Agent session.")
                        break
                    time.sleep(0.05)
        except OSError as exc:
            LOGGER.warning("C-Agent refresh lock unavailable: %s", type(exc).__name__)
        yield
    finally:
        if handle is not None:
            if locked:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as exc:
                    LOGGER.debug("C-Agent refresh unlock failed: %s", type(exc).__name__)
            handle.close()


def _get_refresh_error_kind(session_file: Path | str | None) -> str:
    key = _session_key(session_file)
    with _STATE_LOCK:
        return _LAST_REFRESH_ERROR_KIND_BY_FILE.get(key, "")


def _get_session_generation(session_file: Path | str | None) -> int:
    key = _session_key(session_file)
    with _STATE_LOCK:
        return _SESSION_GENERATION_BY_FILE.get(key, 0)


def _bump_session_generation(session_file: Path | str | None) -> int:
    key = _session_key(session_file)
    with _STATE_LOCK:
        next_gen = _SESSION_GENERATION_BY_FILE.get(key, 0) + 1
        _SESSION_GENERATION_BY_FILE[key] = next_gen
        return next_gen


def clear_liveness_cache(session_file: Path | str | None = None) -> None:
    """Drop cached liveness probe entries (all entries if *session_file* is None)."""
    with _STATE_LOCK:
        if session_file is None:
            _LIVENESS_CACHE.clear()
            return
        key = _session_key(session_file)
        stale = [cache_key for cache_key in _LIVENESS_CACHE if cache_key[1] == key]
        for cache_key in stale:
            _LIVENESS_CACHE.pop(cache_key, None)


def mask_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Redact raw secrets and inline Bearer credentials from diagnostic strings."""
    result = str(text or "")
    if not result:
        return ""
    for secret in sorted({str(item) for item in secrets if item}, key=len, reverse=True):
        result = result.replace(secret, "[REDACTED]")
    return _BEARER_PATTERN.sub(r"\1[REDACTED]", result)


def extract_base_url(endpoint_or_base: str = "") -> str:
    """Return ``scheme://netloc`` for a C-Agent endpoint or base URL."""
    raw = str(endpoint_or_base or os.environ.get("CAGENT_API_URL", "") or DEFAULT_CAGENT_BASE_URL).strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("https", "http") and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc}"
    return DEFAULT_CAGENT_BASE_URL


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode JWT claims without signature verification to read ``exp`` and ``username``."""
    parts = str(token or "").split(".")
    if len(parts) < 2 or not parts[1]:
        return {}
    payload_b64 = parts[1]
    padding = len(payload_b64) % 4
    if padding:
        payload_b64 += "=" * (4 - padding)
    try:
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def effective_expires_at(access_token: str, expires_at: float = 0.0) -> float:
    """Return a finite positive expiry timestamp, decoding JWT ``exp`` when stored value is <= 0."""
    if isinstance(expires_at, bool):
        numeric = 0.0
    else:
        try:
            numeric = float(expires_at)
        except (TypeError, ValueError):
            numeric = 0.0
    if math.isfinite(numeric) and numeric > 0.0:
        return numeric
    claims = decode_jwt_payload(access_token)
    raw_exp = claims.get("exp", 0.0)
    if isinstance(raw_exp, bool):
        return 0.0
    try:
        claim_exp = float(raw_exp)
    except (TypeError, ValueError):
        return 0.0
    return claim_exp if math.isfinite(claim_exp) and claim_exp > 0.0 else 0.0


def is_token_expired(expires_at: float, margin_seconds: float = 0.0) -> bool:
    """Return True when a positive expiry timestamp falls within *margin_seconds* of now."""
    if expires_at <= 0.0:
        return False
    return (time.time() + float(margin_seconds)) >= expires_at


def is_transient_transport_error(exc: Exception) -> bool:
    """Return True only for transient gateway/socket disruptions safe to retry once."""
    if isinstance(exc, HTTPError):
        return int(getattr(exc, "code", 0) or 0) in (502, 503)
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        return isinstance(
            reason,
            (
                ConnectionRefusedError,
                ConnectionResetError,
                BrokenPipeError,
                ConnectionAbortedError,
                socket.gaierror,
            ),
        )
    return isinstance(
        exc,
        (
            ConnectionResetError,
            http.client.RemoteDisconnected,
            BrokenPipeError,
            ConnectionAbortedError,
        ),
    )


def _read_bounded_bytes(stream: Any, max_bytes: int) -> bytes:
    data = stream.read(max_bytes + 1)
    if isinstance(data, str):
        encoded = data.encode("utf-8", errors="replace")
    else:
        encoded = bytes(data or b"")
    if len(encoded) > max_bytes:
        raise ValueError(f"C-Agent response exceeded limit ({max_bytes} bytes).")
    return encoded


def _read_http_error_excerpt(err: HTTPError, secrets: Sequence[str] = (), max_chars: int = MAX_ERROR_EXCERPT_CHARS) -> str:
    excerpt = ""
    try:
        raw = err.read(1024)
        if isinstance(raw, (bytes, bytearray)):
            excerpt = raw.decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            excerpt = raw[:1024]
    except Exception:
        excerpt = ""
    collapsed = " ".join(excerpt.split()).strip()
    return mask_secrets(collapsed, secrets)[:max_chars]


def _read_str_field(mapping: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return ""


def _extract_token_pair(payload: dict[str, Any]) -> tuple[str, str]:
    access_token = _read_str_field(payload, "accessToken", "access_token")
    refresh_token = _read_str_field(payload, "refreshToken", "refresh_token")
    if not access_token and isinstance(payload.get("data"), dict):
        inner = payload["data"]
        access_token = _read_str_field(inner, "accessToken", "access_token")
        refresh_token = _read_str_field(inner, "refreshToken", "refresh_token")
    return access_token, refresh_token


def _dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes bound to the current Windows user account via DPAPI."""
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(plaintext, max(1, len(plaintext)))
    in_blob = _DataBlob(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "MPManager C-Agent Session",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        err_code = ctypes.get_last_error()
        raise OSError(f"Windows DPAPI CryptProtectData failed (error {err_code}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt Windows DPAPI bytes protected for the current user account."""
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(ciphertext, max(1, len(ciphertext)))
    in_blob = _DataBlob(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        err_code = ctypes.get_last_error()
        raise OSError(f"Windows DPAPI CryptUnprotectData failed (error {err_code}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _encode_session_envelope(tokens: CAgentAuthTokens) -> str:
    raw_bytes = json.dumps(asdict(tokens), ensure_ascii=False).encode("utf-8")
    if sys.platform == "win32":
        protected = _dpapi_protect(raw_bytes)
        envelope = {
            "format": _DPAPI_FORMAT,
            "payload": base64.b64encode(protected).decode("ascii"),
        }
    else:
        envelope = {
            "format": _PLAIN_FORMAT,
            "payload": base64.b64encode(raw_bytes).decode("ascii"),
        }
    return json.dumps(envelope, indent=2) + "\n"


def _decode_session_envelope(content: str) -> dict[str, Any] | None:
    envelope = json.loads(content)
    if not isinstance(envelope, dict):
        return None
    fmt = envelope.get("format")
    encoded = envelope.get("payload")
    if not isinstance(encoded, str) or not encoded:
        return None
    blob = base64.b64decode(encoded.encode("ascii"), validate=True)
    if fmt == _DPAPI_FORMAT:
        if sys.platform != "win32":
            return None
        raw_bytes = _dpapi_unprotect(blob)
    elif fmt == _PLAIN_FORMAT and sys.platform != "win32":
        raw_bytes = blob
    else:
        return None
    data = json.loads(raw_bytes.decode("utf-8"))
    return data if isinstance(data, dict) else None


def load_session(session_file: Path | str | None = None) -> CAgentAuthTokens | None:
    """Load and decrypt the stored C-Agent session, returning None when absent or unreadable."""
    target_file = _resolve_session_file(session_file)
    for attempt in range(3):
        with _SESSION_IO_LOCK:
            if not target_file.is_file():
                return None
            try:
                content = target_file.read_text(encoding="utf-8")
                data = _decode_session_envelope(content)
                if not data:
                    return None
                access_token = str(data.get("access_token", "") or "").strip()
                if not access_token:
                    return None
                refresh_token = str(data.get("refresh_token", "") or "").strip()
                username = str(data.get("username", "") or "").strip()
                expires_at = effective_expires_at(access_token, data.get("expires_at", 0.0))
                return CAgentAuthTokens(
                    access_token=access_token,
                    refresh_token=refresh_token,
                    username=username,
                    expires_at=expires_at,
                )
            except (PermissionError, OSError) as exc:
                if attempt >= 2:
                    LOGGER.warning("Unable to read C-Agent session file (%s): %s", target_file.name, type(exc).__name__)
                    return None
            except Exception as exc:
                LOGGER.warning("Invalid C-Agent session file (%s): %s", target_file.name, type(exc).__name__)
                return None
        time.sleep(0.04)
    return None


def save_session(tokens: CAgentAuthTokens, session_file: Path | str | None = None) -> None:
    """Encrypt and atomically persist *tokens*. Propagates OSError on persistence failure."""
    target_file = _resolve_session_file(session_file)
    tmp_file = target_file.with_name(f".{target_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    serialized = _encode_session_envelope(tokens)
    with _SESSION_IO_LOCK:
        try:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_file, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            if sys.platform != "win32":
                os.chmod(tmp_file, 0o600)
            for attempt in range(5):
                try:
                    os.replace(str(tmp_file), str(target_file))
                    break
                except PermissionError:
                    if attempt >= 4:
                        raise
                    time.sleep(0.04)
        finally:
            try:
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
    _bump_session_generation(target_file)
    _set_refresh_error_kind(target_file, "")
    clear_liveness_cache(target_file)


def clear_session(session_file: Path | str | None = None) -> bool:
    """Delete the stored C-Agent session file and invalidate cached state."""
    target_file = _resolve_session_file(session_file)
    removed = True
    with _SESSION_IO_LOCK:
        try:
            if target_file.is_file():
                target_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOGGER.warning("Unable to remove C-Agent session file (%s): %s", target_file.name, type(exc).__name__)
            removed = False
    if removed:
        _bump_session_generation(target_file)
    _set_refresh_error_kind(target_file, "no_session" if removed else "")
    clear_liveness_cache(target_file)
    return removed


def login_cagent(
    username: str,
    password: str,
    base_url: str = "",
    timeout_seconds: float = 15.0,
    session_file: Path | str | None = None,
) -> tuple[bool, str]:
    """Authenticate against C-Agent (preserving password whitespace) and save encrypted tokens."""
    user = str(username or "").strip()
    pwd = "" if password is None else str(password)
    if not user or not pwd:
        return False, "Vui lòng nhập đầy đủ tên đăng nhập và mật khẩu."

    secrets: list[str] = [pwd]
    root_url = extract_base_url(base_url)
    login_endpoint = f"{root_url}/api/v1/user/login"
    payload = json.dumps({"username": user, "password": pwd}, ensure_ascii=False).encode("utf-8")
    req = Request(
        login_endpoint,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    eff_timeout = max(1.0, float(timeout_seconds))

    try:
        with urlopen(req, timeout=eff_timeout) as response:
            raw_bytes = _read_bounded_bytes(response, MAX_AUTH_RESPONSE_BYTES)
            res_data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except HTTPError as err:
        try:
            err_bytes = _read_bounded_bytes(err, MAX_AUTH_RESPONSE_BYTES)
            err_json = json.loads(err_bytes.decode("utf-8", errors="replace"))
            if isinstance(err_json, dict):
                msg = str(err_json.get("message") or err_json.get("error") or f"HTTP {err.code}")
                attempts = err_json.get("remainingAttempts")
                if attempts is not None:
                    msg = f"{msg} (Còn {attempts} lần thử)"
                return False, mask_secrets(msg, secrets)[:MAX_ERROR_EXCERPT_CHARS]
        except Exception:
            LOGGER.debug("Ignored error in login_cagent", exc_info=True)
        return False, f"Đăng nhập thất bại (HTTP {err.code})."
    except URLError as err:
        reason = mask_secrets(str(getattr(err, "reason", err)), secrets)[:MAX_ERROR_EXCERPT_CHARS]
        return False, f"Không thể kết nối đến máy chủ C-Agent: {reason}"
    except (socket.timeout, TimeoutError):
        return False, "Hết thời gian chờ kết nối đến máy chủ C-Agent."
    except Exception as err:
        detail = mask_secrets(str(err), secrets)[:MAX_ERROR_EXCERPT_CHARS]
        return False, f"Lỗi đăng nhập C-Agent: {detail}"

    if not isinstance(res_data, dict):
        return False, "Phản hồi từ máy chủ C-Agent không hợp lệ."

    access_token, refresh_token = _extract_token_pair(res_data)
    if access_token:
        secrets.append(access_token)
    if refresh_token:
        secrets.append(refresh_token)
    if not access_token:
        msg = str(res_data.get("message") or "Không nhận được token xác thực từ máy chủ C-Agent.")
        return False, mask_secrets(msg, secrets)[:MAX_ERROR_EXCERPT_CHARS]

    claims = decode_jwt_payload(access_token)
    exp = effective_expires_at(access_token, 0.0) or (time.time() + 3600.0)
    claim_user = _read_str_field(claims, "username")
    extracted_user = claim_user or user
    tokens = CAgentAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        username=extracted_user,
        expires_at=exp,
    )
    try:
        save_session(tokens, session_file=session_file)
    except OSError as exc:
        detail = mask_secrets(str(exc), secrets)[:MAX_ERROR_EXCERPT_CHARS]
        LOGGER.warning("Failed to persist C-Agent session after login: %s", detail)
        return False, f"Xác thực thành công nhưng không thể lưu phiên đăng nhập: {detail}"

    return True, f"Đăng nhập thành công ({extracted_user})."


def refresh_cagent_token(
    base_url: str = "",
    timeout_seconds: float = 15.0,
    session_file: Path | str | None = None,
    *,
    force: bool = False,
    failed_access_token: str = "",
) -> tuple[bool, str]:
    """Refresh the stored access token, single-flight across threads and app windows."""
    lock_timeout = min(10.0, max(1.0, float(timeout_seconds)))
    entry_session = load_session(session_file=session_file)
    with _REFRESH_LOCK, _cross_process_refresh_lock(session_file, lock_timeout):
        start_generation = _get_session_generation(session_file)
        session = load_session(session_file=session_file)
        if not session:
            _set_refresh_error_kind(session_file, "no_session")
            return False, "Chưa có phiên đăng nhập C-Agent."
        if not session.refresh_token:
            _set_refresh_error_kind(session_file, "auth_rejected")
            return False, "Phiên C-Agent không có refresh token. Vui lòng đăng nhập lại."
        if _is_rejected_refresh_token(session_file, session.refresh_token):
            _set_refresh_error_kind(session_file, "auth_rejected")
            return False, "Phiên C-Agent đã hết hạn. Vui lòng đăng nhập lại."

        now = time.time()
        exp = effective_expires_at(session.access_token, session.expires_at)
        if not force and session.access_token and (exp == 0.0 or exp > (now + MARGIN_SECONDS_BEFORE_REFRESH)):
            _set_refresh_error_kind(session_file, "")
            return True, "Phiên đăng nhập vẫn còn hiệu lực."
        if (
            force
            and failed_access_token
            and session.access_token
            and session.access_token != failed_access_token
            and (exp == 0.0 or exp > now)
        ):
            _set_refresh_error_kind(session_file, "")
            return True, "Phiên đăng nhập đã được làm mới."
        if (
            entry_session is not None
            and session.refresh_token != entry_session.refresh_token
            and (exp == 0.0 or exp > (now + MARGIN_SECONDS_BEFORE_REFRESH))
        ):
            # Another window renewed the session while this call waited for the lock.
            _set_refresh_error_kind(session_file, "")
            return True, "Phiên đăng nhập đã được làm mới."

        root_url = extract_base_url(base_url)
        refresh_endpoint = f"{root_url}/api/v1/user/refresh-token"
        payload = json.dumps({"refreshToken": session.refresh_token}, ensure_ascii=False).encode("utf-8")
        secrets: list[str] = [session.access_token, session.refresh_token]
        eff_timeout = max(1.0, float(timeout_seconds))

        base_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers = dict(base_headers)
        if session.access_token and not (exp > 0.0 and exp <= now):
            headers["Authorization"] = f"Bearer {session.access_token}"

        def _post_refresh(req_headers: dict[str, str]) -> Any:
            req = Request(refresh_endpoint, data=payload, method="POST", headers=req_headers)
            with urlopen(req, timeout=eff_timeout) as response:
                raw_bytes = _read_bounded_bytes(response, MAX_AUTH_RESPONSE_BYTES)
                return json.loads(raw_bytes.decode("utf-8", errors="replace"))

        try:
            res_data = _post_refresh(headers)
        except HTTPError as err:
            if err.code == 401 and "Authorization" in headers:
                try:
                    res_data = _post_refresh(base_headers)
                except HTTPError as retry_err:
                    excerpt = _read_http_error_excerpt(retry_err, secrets=secrets)
                    err_kind = "auth_rejected" if retry_err.code in (401, 403) else "transient_error"
                    _set_refresh_error_kind(session_file, err_kind)
                    if err_kind == "auth_rejected":
                        _remember_rejected_refresh_token(session_file, session.refresh_token)
                    LOGGER.warning("C-Agent token refresh retry failed HTTP %s (%s)", retry_err.code, excerpt or "no_body")
                    return False, f"Không thể làm mới phiên (HTTP {retry_err.code}). Vui lòng đăng nhập lại."
                except Exception as retry_exc:
                    _set_refresh_error_kind(session_file, "transient_error")
                    masked = mask_secrets(str(retry_exc), secrets)[:MAX_ERROR_EXCERPT_CHARS]
                    LOGGER.warning("C-Agent token refresh retry error: %s", masked)
                    return False, f"Lỗi làm mới phiên C-Agent: {masked}"
            else:
                excerpt = _read_http_error_excerpt(err, secrets=secrets)
                err_kind = "auth_rejected" if err.code in (401, 403) else "transient_error"
                _set_refresh_error_kind(session_file, err_kind)
                if err_kind == "auth_rejected":
                    _remember_rejected_refresh_token(session_file, session.refresh_token)
                LOGGER.warning("C-Agent token refresh failed HTTP %s (%s)", err.code, excerpt or "no_body")
                return False, f"Không thể làm mới phiên (HTTP {err.code}). Vui lòng đăng nhập lại."
        except Exception as exc:
            _set_refresh_error_kind(session_file, "transient_error")
            masked = mask_secrets(str(exc), secrets)[:MAX_ERROR_EXCERPT_CHARS]
            LOGGER.warning("C-Agent token refresh error: %s", masked)
            return False, f"Lỗi làm mới phiên C-Agent: {masked}"

        if not isinstance(res_data, dict):
            _set_refresh_error_kind(session_file, "transient_error")
            return False, "Phản hồi làm mới phiên không hợp lệ."

        new_access, new_refresh = _extract_token_pair(res_data)
        if new_access:
            secrets.append(new_access)
        if new_refresh:
            secrets.append(new_refresh)
        if not new_access:
            _set_refresh_error_kind(session_file, "transient_error")
            return False, "Máy chủ C-Agent không trả về token mới."

        new_exp = effective_expires_at(new_access, 0.0) or (time.time() + 3600.0)
        updated = CAgentAuthTokens(
            access_token=new_access,
            refresh_token=new_refresh or session.refresh_token,
            username=session.username,
            expires_at=new_exp,
        )
        if _get_session_generation(session_file) != start_generation:
            return False, "Phiên đăng nhập C-Agent đã thay đổi trong lúc làm mới."
        try:
            save_session(updated, session_file=session_file)
        except OSError as exc:
            _set_refresh_error_kind(session_file, "transient_error")
            masked = mask_secrets(str(exc), secrets)[:MAX_ERROR_EXCERPT_CHARS]
            LOGGER.warning("Failed to persist refreshed C-Agent session: %s", masked)
            return False, f"Không thể lưu phiên C-Agent mới: {masked}"

        return True, "Làm mới phiên đăng nhập thành công."


def get_valid_access_token(
    base_url: str = "",
    session_file: Path | str | None = None,
    timeout_seconds: float = 15.0,
    margin_seconds: float = MARGIN_SECONDS_BEFORE_REFRESH,
) -> str:
    """Return a valid Bearer access token, refreshing proactively before expiry. Never anonymous."""
    session = load_session(session_file=session_file)
    if not session or not session.access_token:
        _set_refresh_error_kind(session_file, "no_session")
        return ""

    now = time.time()
    exp = effective_expires_at(session.access_token, session.expires_at)
    if exp == 0.0 or exp > (now + float(margin_seconds)):
        _set_refresh_error_kind(session_file, "")
        return session.access_token

    with _REFRESH_LOCK:
        latest = load_session(session_file=session_file)
        if not latest or not latest.access_token:
            _set_refresh_error_kind(session_file, "no_session")
            return ""
        now_locked = time.time()
        latest_exp = effective_expires_at(latest.access_token, latest.expires_at)
        if latest_exp == 0.0 or latest_exp > (now_locked + float(margin_seconds)):
            _set_refresh_error_kind(session_file, "")
            return latest.access_token

        if latest.refresh_token:
            ok, _ = refresh_cagent_token(
                base_url=base_url,
                timeout_seconds=timeout_seconds,
                session_file=session_file,
                force=True,
            )
            if ok:
                renewed = load_session(session_file=session_file)
                if renewed and renewed.access_token:
                    return renewed.access_token
            if _get_refresh_error_kind(session_file) == "transient_error" and latest_exp > now_locked:
                return latest.access_token
            return ""

        if latest_exp > now_locked:
            return latest.access_token
        _set_refresh_error_kind(session_file, "auth_rejected")
        return ""


def get_last_auth_state(session_file: Path | str | None = None) -> str:
    """Classify the reason no valid token was obtained."""
    kind = _get_refresh_error_kind(session_file)
    if kind == "transient_error":
        return "transient_error"
    if kind == "auth_rejected":
        return "session_expired"
    if kind == "no_session":
        return "auth_required"
    return "session_expired" if load_session(session_file=session_file) is not None else "auth_required"


def get_auth_status(session_file: Path | str | None = None) -> dict[str, Any]:
    """Return local-only C-Agent session metadata without making network requests."""
    session = load_session(session_file=session_file)
    if not session or not session.access_token:
        return {
            "logged_in": False,
            "state": "logged_out",
            "username": "",
            "expires_at": 0.0,
            "expires_in_seconds": 0.0,
            "has_refresh_token": False,
        }
    exp = effective_expires_at(session.access_token, session.expires_at)
    now = time.time()
    remaining = max(0.0, exp - now) if exp > 0.0 else None
    is_valid = exp == 0.0 or exp > now
    return {
        "logged_in": is_valid,
        "state": "connected" if is_valid else "expired",
        "username": session.username,
        "expires_at": exp,
        "expires_in_seconds": remaining,
        "has_refresh_token": bool(session.refresh_token),
    }


def probe_cagent_liveness(
    base_url: str = "",
    timeout_seconds: float = 2.5,
    *,
    force: bool = False,
    session_file: Path | str | None = None,
    cache_ttl_seconds: float = LIVENESS_CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """Probe ``GET /api/v1/ping`` (up to 2 tries) and verify/refresh the stored token."""
    root_url = extract_base_url(base_url)
    cache_key = (root_url, _session_key(session_file))
    mono_now = time.monotonic()
    if not force and cache_ttl_seconds > 0:
        with _STATE_LOCK:
            cached = _LIVENESS_CACHE.get(cache_key)
            if cached is not None and (mono_now - cached[0]) < cache_ttl_seconds:
                return dict(cached[1])

    now = time.time()
    start_generation = _get_session_generation(session_file)
    session = load_session(session_file=session_file)
    username = session.username if session else ""
    ping_url = f"{root_url}/api/v1/ping"
    eff_timeout = max(0.5, float(timeout_seconds))
    reachable = False
    for attempt in range(2):
        try:
            req = Request(ping_url, method="GET", headers={"Accept": "application/json"})
            with urlopen(req, timeout=eff_timeout) as resp:
                if int(getattr(resp, "status", 200) or 200) < 500:
                    reachable = True
                    break
        except HTTPError as err:
            if int(err.code) < 500:
                reachable = True
                break
        except (URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException):
            pass
        if attempt == 0:
            time.sleep(0.25)

    if not reachable:
        result = {
            "code": "unreachable",
            "dot": "🔴",
            "username": username,
            "expires_at": session.expires_at if session else 0.0,
            "checked_at": now,
        }
    else:
        eff_refresh_timeout = min(6.0, max(2.5, eff_timeout * 2.0))
        token = get_valid_access_token(
            base_url=root_url,
            session_file=session_file,
            timeout_seconds=eff_refresh_timeout,
        )
        latest = load_session(session_file=session_file)
        latest_user = latest.username if latest else username
        latest_exp = latest.expires_at if latest else 0.0
        if token:
            result = {
                "code": "connected",
                "dot": "🟢",
                "username": latest_user,
                "expires_at": latest_exp,
                "checked_at": now,
            }
        elif _get_refresh_error_kind(session_file) == "transient_error" and latest and latest.refresh_token:
            result = {
                "code": "unreachable",
                "dot": "🔴",
                "username": latest_user,
                "expires_at": latest_exp,
                "checked_at": now,
            }
        else:
            result = {
                "code": "expired",
                "dot": "🟡",
                "username": latest_user,
                "expires_at": latest_exp,
                "checked_at": now,
            }

    if _get_session_generation(session_file) == start_generation:
        with _STATE_LOCK:
            _LIVENESS_CACHE[cache_key] = (time.monotonic(), dict(result))
    return result


class CAgentSessionGateway:
    """Injectable wrapper exposing C-Agent authentication lifecycle operations."""

    def __init__(
        self,
        base_url: str = "",
        endpoint_url: str = "",
        session_file: Path | str | None = None,
    ) -> None:
        self.base_url = extract_base_url(base_url or endpoint_url)
        self.endpoint_url = str(endpoint_url or "").strip()
        self.session_file = _resolve_session_file(session_file) if session_file is not None else None

    def login(self, username: str, password: str, timeout_seconds: float = 15.0) -> tuple[bool, str]:
        return login_cagent(
            username=username,
            password=password,
            base_url=self.base_url,
            timeout_seconds=timeout_seconds,
            session_file=self.session_file,
        )

    def logout(self) -> bool:
        return clear_session(session_file=self.session_file)

    def refresh_token(self, timeout_seconds: float = 15.0, *, force: bool = True) -> tuple[bool, str]:
        return refresh_cagent_token(
            base_url=self.base_url,
            timeout_seconds=timeout_seconds,
            session_file=self.session_file,
            force=force,
        )

    def get_status(self) -> dict[str, Any]:
        return get_auth_status(session_file=self.session_file)

    def get_valid_token(self, timeout_seconds: float = 15.0) -> str:
        return get_valid_access_token(
            base_url=self.base_url,
            session_file=self.session_file,
            timeout_seconds=timeout_seconds,
        )

    def get_last_auth_state(self) -> str:
        return get_last_auth_state(session_file=self.session_file)

    def probe_liveness(self, timeout_seconds: float = 2.5, *, force: bool = False) -> dict[str, Any]:
        return probe_cagent_liveness(
            base_url=self.base_url,
            timeout_seconds=timeout_seconds,
            force=force,
            session_file=self.session_file,
        )
