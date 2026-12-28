"""HTTP Client and Orchestrator for C-AGENT Operations Guidance (T031, T032, T033).

Implements internal contract specs/002-ai-operations-assistant/contracts/cagent-guidance-v1.md:
- Injected transport support for deterministic unit tests.
- Deployment-owned configuration policy.
- Bounded payload and response limits.
- Strict response validation and evidence-ID isolation.
- Fail-closed error sanitisation (never leaks URLs or tokens).
- Service orchestration requiring explicit caller invocation with zero provider fallback.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid

from src.services.cagent_session import (
    extract_base_url,
    get_last_auth_state,
    get_valid_access_token,
    is_transient_transport_error,
    load_session,
    mask_secrets,
    refresh_cagent_token,
)
from src.services.i18n import translate_for_language
from src.services.operations_ai_packet import build_cagent_guidance_packet
from src.services.operations_ai_provider import (
    MAX_ANSWER_LENGTH,
    MAX_LIMITATION_LENGTH,
    CagentGuidancePacket,
    CagentGuidanceResult,
    CagentProviderPolicy,
    CaseContext,
    SafeEvidenceItem,
)
from src.services.operations_case_service import OperationalCase

# Transport signature for testing: (url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, dict[str, str], bytes]
TransportFunc = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]

LOGGER = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 64 * 1024  # 64 KB max response size (Flow A cagent-guidance/v1)
MAX_CHAT_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB max response size (Flow B chat prediction)
# Same budget AIOS WorkLens measured for this endpoint. The server ignores a
# separate "history" field, so earlier turns are embedded in the question.
MAX_CHAT_HISTORY_TURNS = 12
MAX_CHAT_HISTORY_CHARS = 14_000


class CagentHttpClient:
    """Client gửi yêu cầu hướng dẫn tới dịch vụ nội bộ C-AGENT."""

    def __init__(
        self,
        policy: CagentProviderPolicy,
        transport: TransportFunc | None = None,
    ) -> None:
        if not isinstance(policy, CagentProviderPolicy):
            raise TypeError("policy phải là một đối tượng CagentProviderPolicy.")
        self.policy = policy
        self.transport = transport

    def send_guidance_request(
        self,
        packet: CagentGuidancePacket,
        language: str,
    ) -> CagentGuidanceResult:
        """Gửi gói tin CagentGuidancePacket tới endpoint C-AGENT và nhận kết quả tư vấn."""
        start_time = time.time()

        if not self.policy.enabled:
            return CagentGuidanceResult(
                status="unavailable",
                limitation=translate_for_language("operations_assistant_ai_unavailable", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Kiểm tra nếu không có bất kỳ bằng chứng hợp lệ nào trong gói tin -> Không gọi mạng
        if not packet.evidence_items:
            return CagentGuidanceResult(
                status="unavailable",
                limitation=translate_for_language("operations_assistant_ai_unavailable", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Chuẩn bị headers
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "MP2027-OperationsAssistant/1.0",
        }

        # Xác thực theo auth_mode
        if self.policy.auth_mode == "bearer_env":
            env_var = self.policy.bearer_token_env_var or "CAGENT_API_KEY"
            token = os.environ.get(env_var, "").strip()
            if not token:
                return CagentGuidanceResult(
                    status="unavailable",
                    limitation=translate_for_language("operations_assistant_ai_unavailable", language),
                    packet_id=packet.packet_id,
                    request_started_at=start_time,
                )
            headers["Authorization"] = f"Bearer {token}"

        # Đóng gói JSON
        payload_dict = packet.to_dict()
        try:
            payload_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        except Exception:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Kiểm tra giới hạn dung lượng tải yêu cầu (48 KB payload cap)
        from src.services.operations_ai_provider import MAX_REQUEST_PAYLOAD_BYTES
        if len(payload_bytes) > MAX_REQUEST_PAYLOAD_BYTES:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Thực thi gửi yêu cầu qua transport hoặc urllib
        status_code: int = 500
        resp_headers: dict[str, str] = {}
        resp_bytes: bytes = b""

        try:
            if self.transport is not None:
                status_code, resp_headers, resp_bytes = self.transport(
                    self.policy.endpoint_url,
                    headers,
                    payload_bytes,
                    float(self.policy.timeout_seconds),
                )
            else:
                req = urllib.request.Request(
                    self.policy.endpoint_url,
                    data=payload_bytes,
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=float(self.policy.timeout_seconds)) as resp:
                    status_code = resp.getcode()
                    resp_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
        except (socket.timeout, TimeoutError, urllib.error.URLError) as err:
            if isinstance(err, urllib.error.HTTPError):
                if err.code in (401, 403):
                    return CagentGuidanceResult(
                        status="unavailable",
                        limitation=translate_for_language("operations_assistant_ai_unavailable", language),
                        packet_id=packet.packet_id,
                        request_started_at=start_time,
                    )
                return CagentGuidanceResult(
                    status="failed",
                    limitation=translate_for_language("operations_assistant_ai_failed", language),
                    packet_id=packet.packet_id,
                    request_started_at=start_time,
                )
            return CagentGuidanceResult(
                status="timed_out",
                limitation=translate_for_language("operations_assistant_ai_timed_out", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )
        except Exception:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Kiểm tra mã phản hồi HTTP
        if status_code != 200:
            if status_code in (401, 403):
                return CagentGuidanceResult(
                    status="unavailable",
                    limitation=translate_for_language("operations_assistant_ai_unavailable", language),
                    packet_id=packet.packet_id,
                    request_started_at=start_time,
                )
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Kiểm tra kích thước phản hồi
        if len(resp_bytes) > MAX_RESPONSE_BYTES:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # Giải mã và kiểm tra cấu trúc JSON phản hồi (T032 Response Validation)
        return self._validate_and_parse_response(resp_bytes, packet, language, start_time)

    def _validate_and_parse_response(
        self,
        resp_bytes: bytes,
        packet: CagentGuidancePacket,
        language: str,
        start_time: float,
    ) -> CagentGuidanceResult:
        """Kiểm thực tính toàn vẹn và hợp lệ của phản hồi từ C-AGENT (T032)."""
        try:
            data = json.loads(resp_bytes.decode("utf-8", errors="replace"))
        except Exception:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        if not isinstance(data, dict):
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )

        # 1. Trích xuất answer
        answer = str(data.get("answer") or data.get("response") or data.get("guidance") or "").strip()
        if not answer:
            return CagentGuidanceResult(
                status="failed",
                limitation=translate_for_language("operations_assistant_ai_failed", language),
                packet_id=packet.packet_id,
                request_started_at=start_time,
            )
        if len(answer) > MAX_ANSWER_LENGTH:
            answer = answer[:MAX_ANSWER_LENGTH]

        # 2. Trích xuất và kiểm thực cited_evidence_ids (phải là tập con của packet.evidence_items)
        allowed_ids = {item.evidence_id for item in packet.evidence_items}
        raw_evidence_ids = data.get("evidence_ids") or data.get("cited_evidence_ids") or []
        cited_ids: list[str] = []
        if isinstance(raw_evidence_ids, (list, tuple)):
            for eid in raw_evidence_ids:
                eid_str = str(eid).strip()
                if not eid_str:
                    continue
                if eid_str not in allowed_ids:
                    # Bất kỳ evidence ID nào không thuộc gói tin đều khiến phản hồi bị từ chối/thất bại
                    return CagentGuidanceResult(
                        status="failed",
                        limitation=translate_for_language("operations_assistant_ai_failed", language),
                        packet_id=packet.packet_id,
                        request_started_at=start_time,
                    )
                if eid_str not in cited_ids:
                    cited_ids.append(eid_str)

        # 3. Trích xuất limitation
        default_limitation = translate_for_language("operations_assistant_ai_advisory_notice", language)
        limitation = str(data.get("limitations") or data.get("limitation") or default_limitation).strip()
        if not limitation:
            limitation = default_limitation
        if len(limitation) > MAX_LIMITATION_LENGTH:
            limitation = limitation[:MAX_LIMITATION_LENGTH]

        return CagentGuidanceResult(
            status="ready",
            provider_label="C-AGENT (company service)",
            answer=answer,
            cited_evidence_ids=tuple(cited_ids),
            limitation=limitation,
            packet_id=packet.packet_id,
            request_started_at=start_time,
        )


def request_cagent_guidance(
    case: OperationalCase,
    policy: CagentProviderPolicy | None = None,
    language: str = "vi",
    history_root: Path | str | None = None,
    *,
    transport: TransportFunc | None = None,
) -> CagentGuidanceResult:
    """Hàm điều phối cấp dịch vụ yêu cầu hướng dẫn từ C-AGENT (T033).

    Chỉ chạy khi có lệnh gọi trực tiếp. Không tự ý kích hoạt.
    Tuyệt đối không fallback sang Gemini hay bất kỳ provider nào khác.
    """
    if policy is None:
        policy = CagentProviderPolicy()

    if not policy.enabled:
        return CagentGuidanceResult(
            status="unavailable",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
        )

    packet = build_cagent_guidance_packet(case, language, history_root=history_root)
    if not packet.evidence_items:
        return CagentGuidanceResult(
            status="unavailable",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
            packet_id=packet.packet_id,
        )

    client = CagentHttpClient(policy, transport=transport)
    return client.send_guidance_request(packet, language)


def request_cagent_business_guidance(
    question: str,
    local_context: str,
    policy: CagentProviderPolicy | None = None,
    language: str = "vi",
    *,
    transport: TransportFunc | None = None,
) -> CagentGuidanceResult:
    """Ask C-AGENT a business question using a short local-document context."""
    normalized_question = str(question or "").strip()[:500]
    normalized_context = str(local_context or "").strip()[:1000]
    if not normalized_question or not normalized_context:
        return CagentGuidanceResult(
            status="unavailable",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
        )
    active_policy = policy or CagentProviderPolicy()
    packet = CagentGuidancePacket(
        packet_id=f"pkt-business-{uuid.uuid4().hex[:12]}",
        run_id="",
        language=language,
        question=normalized_question,
        case_context=CaseContext(
            fiscal_year="2027",
            cost_center_scope="ALL",
            status="SUCCEEDED",
            stage="business_guidance",
            classification="business_question",
            confidence="possible",
        ),
        local_guidance_summary=normalized_context,
        evidence_items=(
            SafeEvidenceItem(
                evidence_id="E1",
                type="catalog_row",
                summary="Internal MP2027 business guidance summary.",
                technical_excerpt="",
            ),
        ),
    )
    return CagentHttpClient(active_policy, transport=transport).send_guidance_request(packet, language)


DEFAULT_CAGENT_PREDICTION_URL = "https://kdtvn-ai.cmcts.vn/api/v1/prediction/1881aa32-c996-4e6f-9257-78246177ba9f"


def _clean_cagent_text(raw: str) -> str:
    """Clean and unwrap structured json/markdown from C-Agent prediction endpoint."""
    text = str(raw or "").strip()
    if not text:
        return ""

    def _extract_best_message(data: dict) -> str:
        # Ưu tiên lấy trường giải thích / nội dung đầy đủ nhất thay vì summary ngắn
        for key in ("explanation", "message", "answer", "response", "text", "content"):
            val = data.get(key)
            if val and isinstance(val, str) and val.strip():
                return val.strip()
        summary = data.get("summary")
        if summary and isinstance(summary, str) and summary.strip():
            return summary.strip()
        return ""

    # 1. Khối JSON code assistant ở đầu văn bản (ví dụ: {"summary": "...", "changes": [], "tests": [], "explanation": "..."}\n\nNội dung...)
    lead_json_match = re.match(r"^(\{[^{}]*?\})\s*\n*(.*)", text, re.DOTALL)
    if lead_json_match:
        json_str = lead_json_match.group(1).strip()
        remainder = lead_json_match.group(2).strip()
        try:
            data = json.loads(json_str)
            if isinstance(data, dict):
                if "changes" in data or "tests" in data or "summary" in data or "explanation" in data:
                    if remainder:
                        return remainder
                    extracted = _extract_best_message(data)
                    if extracted:
                        return extracted
        except Exception:
            LOGGER.debug("Ignored error in _clean_cagent_text", exc_info=True)

    # 2. Khối ```json { ... } ``` kèm văn bản hoặc bọc trọn gói
    json_block_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```\s*(.*)", text, re.DOTALL)
    if json_block_match:
        json_str = json_block_match.group(1).strip()
        remainder = json_block_match.group(2).strip()
        try:
            data = json.loads(json_str)
            if isinstance(data, dict):
                if remainder:
                    return remainder
                extracted = _extract_best_message(data)
                if extracted:
                    return extracted
        except Exception:
            LOGGER.debug("Ignored error in _clean_cagent_text", exc_info=True)

    # 3. Toàn bộ text là một JSON object
    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                extracted = _extract_best_message(data)
                if extracted:
                    return extracted
        except Exception:
            LOGGER.debug("Ignored error in _clean_cagent_text", exc_info=True)

    return text


def _format_chat_history(history: list[dict[str, str]] | None) -> str:
    """Render the newest turns, oldest first, within the shared turn and character budget."""
    lines: list[str] = []
    remaining = MAX_CHAT_HISTORY_CHARS
    for turn in reversed((history or [])[-MAX_CHAT_HISTORY_TURNS:]):
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        if len(content) > remaining:
            if lines:
                break
            content = content[:remaining]
        remaining -= len(content)
        role_label = "Người dùng" if turn.get("role") == "user" else "Trợ lý AI"
        lines.append(f"{role_label}: {content}")
    if not lines:
        return ""
    return "Lịch sử cuộc trò chuyện trước đó:\n" + "\n".join(reversed(lines))


def request_cagent_chat_guidance(
    question: str,
    local_context: str = "",
    language: str = "vi",
    *,
    chat_id: str | None = None,
    history: list[dict[str, str]] | None = None,
    endpoint_url: str | None = None,
    timeout: float = 60.0,
    transport: Any | None = None,
    session_file: Path | str | None = None,
    retry_backoff_seconds: float = 0.25,
) -> CagentGuidanceResult:
    """Send an authenticated question with context/history to the internal C-Agent Prediction API."""
    cleaned_question = str(question or "").strip()
    if not cleaned_question:
        return CagentGuidanceResult(
            status="unavailable",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
        )

    language_name = {"vi": "Tiếng Việt", "ja": "日本語", "en": "English"}.get(language, "Tiếng Việt")
    context_str = str(local_context or "").strip()

    history_context = _format_chat_history(history)

    prompt_parts = [
        "Định nghĩa hệ thống & thuật ngữ nghiệp vụ MP2027:\n"
        "- MP2027 là phần mềm Windows phục vụ lập kế hoạch ngân sách và phân bổ chi phí kế hoạch tổng thể.\n"
        "- 'MP' là viết tắt của 'Master Plan' (Kế hoạch tổng thể / Kế hoạch chi phí và ngân sách trung hạn), "
        "tuyệt đối KHÔNG PHẢI 'Man Power', 'Member of Parliament' hay 'Military Police'."
    ]
    if history_context:
        prompt_parts.append(history_context)
    if context_str:
        prompt_parts.append(f"Ngữ cảnh tài liệu nghiệp vụ nội bộ MP2027:\n{context_str}")
    prompt_parts.append(
        f"Dựa vào các thông tin và ngữ cảnh trên, hãy trả lời câu hỏi sau của người dùng bằng {language_name}:\n{cleaned_question}"
    )
    full_prompt = "\n\n".join(prompt_parts)

    target_url = str(endpoint_url or os.environ.get("CAGENT_API_URL", "").strip() or DEFAULT_CAGENT_PREDICTION_URL).strip()
    base_url = extract_base_url(target_url)
    eff_timeout = max(1.0, float(timeout))
    auth_timeout = min(15.0, eff_timeout)
    start_time = time.time()

    access_token = get_valid_access_token(
        base_url=base_url,
        session_file=session_file,
        timeout_seconds=auth_timeout,
    )
    if not access_token:
        auth_state = get_last_auth_state(session_file=session_file)
        return CagentGuidanceResult(
            status="unavailable",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
            request_started_at=start_time,
            auth_state=auth_state,
        )

    used_secrets: list[str] = [access_token]
    initial_session = load_session(session_file=session_file)
    if initial_session and initial_session.refresh_token:
        used_secrets.append(initial_session.refresh_token)

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "MP2027-OperationsAssistant/1.0",
        "Authorization": f"Bearer {access_token}",
    }
    payload_dict: dict[str, Any] = {"question": full_prompt}
    if chat_id:
        payload_dict["chatId"] = str(chat_id).strip()
    try:
        payload_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    except Exception:
        return CagentGuidanceResult(
            status="failed",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language("operations_assistant_ai_failed", language),
            request_started_at=start_time,
        )

    def _unavailable(state: str) -> CagentGuidanceResult:
        return CagentGuidanceResult(
            status="unavailable",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language("operations_assistant_ai_unavailable", language),
            request_started_at=start_time,
            auth_state=state,
        )

    def _failed(reason_key: str = "operations_assistant_ai_failed", **params: Any) -> CagentGuidanceResult:
        return CagentGuidanceResult(
            status="failed",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language(reason_key, language, **params),
            request_started_at=start_time,
        )

    def _timed_out() -> CagentGuidanceResult:
        return CagentGuidanceResult(
            status="timed_out",
            provider_label="C-Agent (KDTVN AI)",
            limitation=translate_for_language("cagent_error_timeout", language, seconds=int(eff_timeout)),
            request_started_at=start_time,
        )

    def _try_refresh_after_401() -> str | None:
        nonlocal access_token
        ok_ref, ref_msg = refresh_cagent_token(
            base_url=base_url,
            timeout_seconds=auth_timeout,
            session_file=session_file,
            force=True,
            failed_access_token=access_token,
        )
        if not ok_ref:
            LOGGER.warning("C-Agent 401 refresh rejected/failed: %s", mask_secrets(ref_msg, used_secrets))
            return None
        renewed = load_session(session_file=session_file)
        if not renewed or not renewed.access_token:
            return None
        access_token = renewed.access_token
        used_secrets.append(access_token)
        if renewed.refresh_token:
            used_secrets.append(renewed.refresh_token)
        return access_token

    def _send_once(req_headers: dict[str, str]) -> tuple[int, bytes]:
        if transport is not None:
            t_res = transport(target_url, dict(req_headers), payload_bytes, eff_timeout)
            if len(t_res) == 3:
                code, _, body = t_res
            else:
                code, body = t_res
            return int(code), bytes(body or b"")
        req = urllib.request.Request(
            target_url,
            data=payload_bytes,
            headers=req_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            return int(resp.getcode() or 0), resp.read(MAX_CHAT_RESPONSE_BYTES + 1)

    status_code = 500
    resp_bytes = b""
    did_auth_retry = False
    did_transport_retry = False
    backoff = min(0.5, max(0.0, float(retry_backoff_seconds)))

    while True:
        try:
            status_code, resp_bytes = _send_once(headers)
        except (socket.timeout, TimeoutError):
            return _timed_out()
        except urllib.error.HTTPError as err:
            code = int(getattr(err, "code", 0) or 0)
            if code == 401 and not did_auth_retry:
                did_auth_retry = True
                new_token = _try_refresh_after_401()
                if new_token:
                    headers["Authorization"] = f"Bearer {new_token}"
                    continue
                err_state = get_last_auth_state(session_file=session_file)
                return _unavailable("transient_error" if err_state == "transient_error" else "session_expired")
            if code in (401, 403):
                return _unavailable("session_expired")
            if code in (502, 503) and not did_transport_retry:
                did_transport_retry = True
                if backoff > 0:
                    time.sleep(backoff)
                continue
            LOGGER.warning("C-Agent chat prediction HTTP %s: %s", code, mask_secrets(str(err), used_secrets))
            return _failed("cagent_error_busy", code=code) if code >= 500 else _failed()
        except urllib.error.URLError as err:
            if isinstance(getattr(err, "reason", None), (socket.timeout, TimeoutError)):
                return _timed_out()
            if is_transient_transport_error(err) and not did_transport_retry:
                did_transport_retry = True
                if backoff > 0:
                    time.sleep(backoff)
                continue
            LOGGER.warning("C-Agent chat prediction URLError: %s", mask_secrets(str(err), used_secrets))
            return _failed("cagent_error_network")
        except (ConnectionResetError, http.client.RemoteDisconnected, BrokenPipeError, ConnectionAbortedError) as err:
            if not did_transport_retry:
                did_transport_retry = True
                if backoff > 0:
                    time.sleep(backoff)
                continue
            LOGGER.warning("C-Agent chat prediction connection error: %s", mask_secrets(str(err), used_secrets))
            return _failed("cagent_error_network")
        except Exception as err:
            LOGGER.warning("C-Agent chat prediction unexpected error: %s", mask_secrets(str(err), used_secrets))
            return _failed()

        if status_code == 401 and not did_auth_retry:
            did_auth_retry = True
            new_token = _try_refresh_after_401()
            if new_token:
                headers["Authorization"] = f"Bearer {new_token}"
                continue
            err_state = get_last_auth_state(session_file=session_file)
            return _unavailable("transient_error" if err_state == "transient_error" else "session_expired")
        if status_code in (401, 403):
            return _unavailable("session_expired")
        if status_code in (502, 503) and not did_transport_retry:
            did_transport_retry = True
            if backoff > 0:
                time.sleep(backoff)
            continue
        break

    if status_code >= 500:
        LOGGER.warning("C-Agent chat prediction HTTP %s", status_code)
        return _failed("cagent_error_busy", code=status_code)
    if status_code != 200 or not resp_bytes:
        return _failed()

    if len(resp_bytes) > MAX_CHAT_RESPONSE_BYTES:
        LOGGER.warning("C-Agent chat response exceeded %d bytes cap.", MAX_CHAT_RESPONSE_BYTES)
        return _failed()

    try:
        resp_json = json.loads(resp_bytes.decode("utf-8", errors="replace"))
    except Exception as err:
        LOGGER.warning("C-Agent chat returned invalid JSON: %s", mask_secrets(str(err), used_secrets))
        return _failed()

    raw_answer = ""
    if isinstance(resp_json, dict):
        raw_answer = resp_json.get("text") or resp_json.get("answer") or resp_json.get("response") or ""
    elif isinstance(resp_json, str):
        raw_answer = resp_json

    answer = _clean_cagent_text(str(raw_answer or "").strip())
    if not answer:
        return _failed()
    if len(answer) > MAX_ANSWER_LENGTH:
        answer = answer[:MAX_ANSWER_LENGTH]

    return CagentGuidanceResult(
        status="ready",
        provider_label="C-Agent (KDTVN AI)",
        answer=answer,
        limitation=translate_for_language("operations_assistant_ai_advisory_notice", language),
        request_started_at=start_time,
    )
