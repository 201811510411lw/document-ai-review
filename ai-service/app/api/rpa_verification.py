"""RPA 验真相关 API。

提供手动触发/查询验真接口，以及影刀 RPA 回调接收接口。
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.auth import require_web_console_user
from app.core.config import settings
from app.models import ReviewStatus
from app.models.rpa import (
    TOBACCO_LICENSE_NO_PATTERN,
    YindaoCallbackPayload,
    YindaoJobStatus,
    normalize_screenshot_value,
)
from app.repositories import build_review_result_repository_from_env
from app.repositories.rpa_dispatch import DispatchConflict
from app.services.rpa_verification import (
    RpaVerificationService,
    build_yindao_client,
)

router = APIRouter(
    prefix="/api/v1/tobacco-license",
    tags=["tobacco-license-rpa"],
)


class RpaVerifyRequest(BaseModel):
    task_id: str = Field(min_length=1, max_length=128)
    certificate_no: str = Field(pattern=TOBACCO_LICENSE_NO_PATTERN)
    store_name: str = Field(default="", max_length=256)
    requestid: str = Field(default="", max_length=64)


def _build_rpa_service() -> RpaVerificationService:
    return RpaVerificationService(build_yindao_client())


def _update_review_result(
    task_id: str,
    service: RpaVerificationService,
    result: Any,
    raw_yindao: dict[str, Any] | None = None,
) -> None:
    """将验真结果写入 review_result 的 skill_result。"""
    repository = build_review_result_repository_from_env()
    payload = repository.get_by_task_id(task_id)
    if payload is not None:
        skill_result = dict(payload.skill_result or {})
        skill_result["rpa_verification"] = service.to_skill_result_dict(
            result, raw_yindao_response=raw_yindao,
        )
        updated = payload.model_copy(update={"skill_result": skill_result})
        repository.save(updated)


def _stored_rpa_error_message(rpa_info: dict[str, Any]) -> str | None:
    error_message = rpa_info.get("error_message")
    if rpa_info.get("status") != "ERROR":
        return error_message

    raw = rpa_info.get("raw_yindao_response")
    robot_params = raw.get("robotParams") if isinstance(raw, dict) else None
    outputs = robot_params.get("outputs") if isinstance(robot_params, dict) else None
    if not isinstance(outputs, list):
        return error_message

    values = {
        str(item.get("name")): item.get("value")
        for item in outputs
        if isinstance(item, dict) and item.get("name")
    }
    parameter = str(values.get("parameter", "")).strip().lower()
    response_id = str(values.get("responseId", "")).strip()
    if parameter in ("false", "0") and not response_id:
        return "验真未完成：影刀未返回官网请求 ID"
    return error_message


# ------------------------------------------------------------------
# 手动触发验真（同步轮询）
# ------------------------------------------------------------------

@router.get("/rpa-verify-capability")
def get_rpa_verification_capability(
    _current_user: dict[str, Any] = Depends(require_web_console_user),
) -> dict[str, Any]:
    enabled = settings.rpa_verification_tobacco_enabled
    return {
        "enabled": enabled,
        "disabled_reason": None if enabled else "RPA 验真功能未启用",
    }


@router.post("/rpa-verify")
def trigger_rpa_verification(
    request: RpaVerifyRequest,
    _current_user: dict[str, Any] = Depends(require_web_console_user),
) -> dict[str, Any]:
    """手动触发烟草证 RPA 官网验真（同步等待影刀执行完毕）。"""
    if not settings.rpa_verification_tobacco_enabled:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "RPA_VERIFICATION_DISABLED",
                "message": "RPA 验真功能未启用",
            },
        )

    existing = build_review_result_repository_from_env().get_by_task_id(request.task_id)
    if existing and existing.status == ReviewStatus.RUNNING:
        raise HTTPException(status_code=409, detail={"code": "REVIEW_IN_PROGRESS"})
    service = _build_rpa_service()
    try:
        result = service.verify(
            task_id=request.task_id,
            certificate_no=request.certificate_no,
            store_name=request.store_name,
            requestid=request.requestid,
            persist=lambda r: _update_review_result(request.task_id, service, r, r.raw_response or None),
        )
    except DispatchConflict as exc:
        raise HTTPException(status_code=409, detail={"code": "RPA_DISPATCH_PENDING"}) from exc

    return {
        "task_id": result.task_id,
        "status": result.status.value,
        "result_label": result.result_label,
        "verified_at": result.verified_at.isoformat() if result.verified_at else None,
        "screenshot_url": result.screenshot_url,
        "error_message": result.error_message,
        "requestid": request.requestid,
    }


# ------------------------------------------------------------------
# 影刀回调接口（兜底）
# ------------------------------------------------------------------

@router.post("/rpa-verify-callback")
def receive_yindao_callback(
    payload: YindaoCallbackPayload,
) -> dict[str, Any]:
    """记录影刀终态回调。旧任务不能覆盖重新派发后的验真结论。"""
    try:
        status = YindaoJobStatus(payload.status)
    except ValueError:
        return {"code": 200, "message": "received, unknown status"}
    if not status.is_terminal or not payload.jobUuid or not payload.get_param("certificate_no"):
        return {"code": 200, "message": "received, incomplete callback"}
    store = build_review_result_repository_from_env().dispatch_store()
    recorded = store.record_callback(payload.jobUuid, status.value)
    return {"code": 200, "message": "processed" if recorded else "received, no pending callback"}


# ------------------------------------------------------------------
# 查询验真状态
# ------------------------------------------------------------------

@router.get("/rpa-verify/{task_id}")
def get_rpa_verification_status(
    task_id: str,
    _current_user: dict[str, Any] = Depends(require_web_console_user),
) -> dict[str, Any]:
    """查询指定审核任务的 RPA 验真状态（从 review_result 中读取）。"""
    repository = build_review_result_repository_from_env()
    payload = repository.get_by_task_id(task_id)
    if payload is None or not isinstance(payload.skill_result, dict):
        return {"task_id": task_id, "status": None, "result_label": "未验真"}

    rpa_info = payload.skill_result.get("rpa_verification")
    if not rpa_info:
        return {"task_id": task_id, "status": None, "result_label": "未验真"}

    from app.models.rpa import rpa_status_label

    status = rpa_info.get("status")
    return {
        "task_id": task_id,
        "status": status,
        "certificate_no": rpa_info.get("certificate_no"),
        "verified_at": rpa_info.get("verified_at"),
        "screenshot_url": normalize_screenshot_value(rpa_info.get("screenshot_url")),
        "result_label": rpa_status_label(status),
        "error_message": _stored_rpa_error_message(rpa_info),
        "attempts": rpa_info.get("attempts", 0),
        "dispatch_history": rpa_info.get("dispatch_history", []),
        "raw_yindao_response": rpa_info.get("raw_yindao_response"),
    }
