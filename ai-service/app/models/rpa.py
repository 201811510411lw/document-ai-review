"""RPA 验真相关模型（含通用 + 影刀 RPA）。"""

from collections.abc import Iterator
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_serializer


TOBACCO_LICENSE_NO_PATTERN = r"^[0-9]{12}$"


class RpaVerificationStatus(StrEnum):
    PENDING = "PENDING"          # 待验真
    IN_PROGRESS = "IN_PROGRESS"  # 验真中
    AUTHENTIC = "AUTHENTIC"      # 验真通过（真实有效）
    FAILED = "FAILED"            # 官网请求完成但验真未通过
    SUSPECTED = "SUSPECTED"      # 疑似伪造（信息不符）
    NOT_FOUND = "NOT_FOUND"      # 未查询到该证照
    ERROR = "ERROR"              # 验真过程出错


_STATUS_LABELS = {
    RpaVerificationStatus.PENDING: "待验真",
    RpaVerificationStatus.IN_PROGRESS: "验真中...",
    RpaVerificationStatus.AUTHENTIC: "官网验真通过",
    RpaVerificationStatus.FAILED: "官网验真未通过",
    RpaVerificationStatus.SUSPECTED: "疑似伪造",
    RpaVerificationStatus.NOT_FOUND: "未查到该证照",
    RpaVerificationStatus.ERROR: "验真异常",
}


def normalize_screenshot_value(value: Any) -> str | None:
    """将影刀返回的 URL 或裸图片 Base64 统一成浏览器可用的 src。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.startswith(("data:", "http://", "https://", "blob:")):
        return text
    mime_by_prefix = {
        "iVBOR": "image/png",
        "/9j/": "image/jpeg",
        "R0lGOD": "image/gif",
        "UklGR": "image/webp",
    }
    for prefix, mime_type in mime_by_prefix.items():
        if text.startswith(prefix):
            return f"data:{mime_type};base64,{text}"
    return text


def rpa_status_label(status: RpaVerificationStatus | str | None) -> str:
    if status is None:
        return "未验真"
    if isinstance(status, str):
        try:
            status = RpaVerificationStatus(status)
        except ValueError:
            return str(status)
    return _STATUS_LABELS.get(status, str(status))


def masked_account(value: str) -> str:
    return value.split("@", 1)[0] + "@***" if "@" in value else value


class DispatchAttempt(BaseModel):
    account_name: str
    idempotent_uuid: str
    submitted_at: datetime
    job_uuid: str | None = None
    status: str = "submitting"
    start_time: str | None = None
    stop_requested_at: datetime | None = None
    completed_at: datetime | None = None
    error_message: str | None = None

    @field_serializer("account_name")
    def serialize_account(self, value: str) -> str:
        return masked_account(value)


class RpaVerificationResult(BaseModel):
    task_id: str
    certificate_no: str
    status: RpaVerificationStatus
    job_uuid: str | None = None
    verified_at: datetime | None = None
    raw_response: dict[str, Any] = {}
    screenshot_url: str | None = None
    error_message: str | None = None
    attempts: int = 0
    dispatch_history: list[DispatchAttempt] = Field(default_factory=list)

    @property
    def result_label(self) -> str:
        return rpa_status_label(self.status)


# ---------------------------------------------------------------------------
# 影刀 RPA 专用模型
# ---------------------------------------------------------------------------

class YindaoJobStatus(StrEnum):
    """影刀 job 状态枚举"""
    CREATED = "created"
    WAITING = "waiting"
    RUNNING = "running"
    FINISH = "finish"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"
    CANCEL = "cancel"
    SKIPPED = "skipped"

    @property
    def is_terminal(self) -> bool:
        return self in (self.FINISH, self.STOPPED, self.ERROR, self.CANCEL, self.SKIPPED)


class YindaoCallbackPayload(BaseModel):
    """影刀回调请求体"""
    jobUuid: str
    dataType: str = "job"
    status: str = ""
    msg: str = ""
    startTime: str | None = None
    endTime: str | None = None
    robotClientName: str | None = None
    robotName: str | None = None
    # 影刀查询接口可能把任务截图放在顶层 camelCase 字段，而不是 result 输出项。
    screenshotUrl: str | None = None
    result: list[dict[str, Any]] = []
    robotParams: dict[str, Any] | None = None

    def _output_items(self) -> Iterator[dict[str, Any]]:
        """保留两处同名输出，普通取值优先 result，查无记录需检查冲突。"""
        yield from self.result
        outputs = (self.robotParams or {}).get("outputs")
        if isinstance(outputs, list):
            yield from (item for item in outputs if isinstance(item, dict))

    def get_param(self, name: str) -> str | None:
        for item in self._output_items():
            if item.get("name") == name:
                value = item.get("value")
                return str(value) if value is not None else None
        return None

    @property
    def requestid(self) -> str | None:
        return self.get_param("requestid")

    @property
    def verify_status(self) -> str | None:
        return self.get_param("verify_status")

    @property
    def has_official_no_match(self) -> bool:
        """影刀可将官网查无记录弹窗同时写入 result 和 exception。"""
        if self.msg.strip():
            return False
        found = False
        for item in self._output_items():
            name = item.get("name")
            value = item.get("value")
            text = str(value).strip() if value is not None else ""
            if not text:
                continue
            if name in ("error_message", "verify_status"):
                return False
            if name == "parameter" and text.lower() not in ("false", "0"):
                return False
            if name in ("result", "exception"):
                if text.rstrip("！!") != "未找到符合条件结果":
                    return False
                found = True
        return found

    @property
    def parameter_result(self) -> bool | None:
        value = self.get_param("parameter")
        if value is None:
            return None
        normalized = value.strip().lower()
        if normalized in ("true", "1"):
            return True
        if normalized in ("false", "0"):
            return False
        return None

    @property
    def response_id(self) -> str | None:
        value = self.get_param("responseId")
        if value is None:
            return None
        return value.strip() or None

    @property
    def screenshot_url(self) -> str | None:
        return normalize_screenshot_value(
            self.get_param("screenshot_url")
            or self.get_param("screenshotUrl")
            or self.screenshotUrl
        )

    @property
    def error_message(self) -> str | None:
        return self.get_param("error_message") or (self.msg if self.msg else None)


class RpaJobRecord(BaseModel):
    """RPA 任务记录 — 存入 review_result.skill_result.rpa_job_record"""
    job_uuid: str
    certificate_no: str
    store_name: str
    requestid: str = ""
    yindao_status: str = ""
    verification_status: str | None = None
    result_label: str = "验真中..."
    screenshot_url: str | None = None
    error_message: str | None = None
    triggered_at: str = ""
    completed_at: str | None = None
