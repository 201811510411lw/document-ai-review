"""影刀 RPA 验真服务：通过影刀开放平台 OpenAPI 触发烟草证官网真伪核验。"""

import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.config import settings
from app.models.rpa import (
    DispatchAttempt,
    RpaVerificationResult,
    RpaVerificationStatus,
    YindaoCallbackPayload,
    YindaoJobStatus,
    masked_account,
)
from app.repositories.rpa_dispatch import DispatchStore
from app.services.rpa_dispatch import RpaDispatcher, StartRefused


# 影刀开放平台 API 路径（可按实际部署环境调整）
TOKEN_PATH = "/oapi/token/v2/token/create"
START_JOB_PATH = "/oapi/dispatch/v2/job/start"
LIST_CLIENTS_PATH = "/oapi/dispatch/v2/client/list"
STOP_JOB_PATH = "/oapi/dispatch/v2/job/stop"
QUERY_JOB_PATH = "/oapi/dispatch/v2/job/query"


def _http_timeout(deadline: float | None, limit: int = 10) -> float:
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(limit, remaining)


def _unwrap_yindao_response(
    payload: Any,
    operation: str,
    *, starting: bool = False,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError(f"{operation}响应格式错误: 预期 JSON 对象")

    if payload.get("success") is False:
        code = payload.get("code", "unknown")
        message = payload.get("message") or payload.get("msg") or "未知错误"
        request_id = payload.get("requestId")
        request_suffix = f" (requestId={request_id})" if request_id else ""
        error = StartRefused if starting and not payload.get("data") and not payload.get("jobUuid") else RuntimeError
        raise error(
            f"{operation}返回失败 (code={code}): {message}{request_suffix}"
        )

    if "data" not in payload:
        return payload

    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"{operation}响应格式错误: data 不是 JSON 对象")
    return data


class YindaoRpaClient:
    """影刀 RPA 验真客户端。

    内部流程：
      1. 获取影刀 access_token
      2. 调用 Start Job API 触发 RPA 流程，得到 jobUuid
      3. 轮询 Query Job API 等待任务完成（finish / error）
      4. 将影刀结果映射为内部 RpaVerificationResult

    同步对外接口 verify() 封装了以上全过程。
    """

    def __init__(
        self,
        api_base_url: str,
        access_key_id: str,
        access_key_secret: str,
        robot_uuid: str,
        account_name: str = "",
        robot_client_group_uuid: str = "",
        run_timeout_seconds: int = 300,
        wait_timeout_seconds: int = 600,
        poll_interval: float = 3.0,
        account_names: tuple[str, ...] = (),
        store: DispatchStore | None = None,
    ) -> None:
        if run_timeout_seconds < 60:
            raise ValueError("影刀 RPA runTimeout 不能小于 60 秒")
        self._base_url = api_base_url.rstrip("/")
        self._access_key_id = access_key_id
        self._access_key_secret = access_key_secret
        self._robot_uuid = robot_uuid
        self._accounts = account_names
        self._store = store
        self._account_name = account_name
        self._group_uuid = robot_client_group_uuid
        self._run_timeout = run_timeout_seconds
        self._wait_timeout = 60 if account_names else wait_timeout_seconds
        self._poll_interval = poll_interval

    # ------------------------------------------------------------------
    # 公开方法
    # ------------------------------------------------------------------

    def verify(
        self, certificate_no: str, store_name: str, requestid: str = "", *, task_id: str = "",
        persist: Callable[[RpaVerificationResult], None] | None = None,
    ) -> RpaVerificationResult:
        dispatcher = RpaDispatcher(self, self._accounts, self._store, self._poll_interval)
        return dispatcher.verify(task_id, certificate_no, store_name, requestid, persist)

    def parse_callback(
        self,
        payload: YindaoCallbackPayload,
        certificate_no: str,
    ) -> RpaVerificationResult:
        """解析影刀回调结果 → 转为内部结果。"""
        yindao_status = YindaoJobStatus(payload.status) if payload.status else None
        mapped = self._map_yindao_status(yindao_status, payload)
        return RpaVerificationResult(
            task_id="",
            certificate_no=certificate_no,
            status=mapped,
            verified_at=_parse_iso_or_now(payload.endTime),
            raw_response=payload.model_dump(mode="json"),
            screenshot_url=payload.screenshot_url,
            error_message=self._result_error_message(payload, mapped),
            attempts=1,
        )

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _get_token(self, *, deadline: float | None = None) -> str:
        """获取影刀 access_token。"""
        url = f"{self._base_url}{TOKEN_PATH}"
        resp = httpx.get(
            url,
            params={
                "accessKeyId": self._access_key_id,
                "accessKeySecret": self._access_key_secret,
            },
            timeout=_http_timeout(deadline),
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("success"):
            raise RuntimeError("影刀 token 接口返回失败")
        token: str = body["data"]["accessToken"]
        return token

    def _start_job(
        self,
        token: str,
        certificate_no: str,
        store_name: str,
        requestid: str = "",
        *,
        attempt: DispatchAttempt | None = None,
        deadline: float | None = None,
    ) -> str:
        """触发影刀 RPA 流程，返回 jobUuid。"""
        url = f"{self._base_url}{START_JOB_PATH}"
        params: list[dict[str, str]] = [
            {"name": "certificate_no", "value": certificate_no, "type": "String"},
            {"name": "store_name", "value": store_name, "type": "String"},
        ]
        if requestid:
            params.append({"name": "requestid", "value": requestid, "type": "String"})

        body: dict[str, Any] = {
            "robotUuid": self._robot_uuid,
            "params": params,
            "waitTimeoutSeconds": self._wait_timeout,
            "runTimeout": self._run_timeout,
            "priority": "middle",
        }
        if attempt:
            body["idempotentUuid"] = attempt.idempotent_uuid
        if self._accounts and attempt:
            body["accountName"] = attempt.account_name
        elif self._account_name:
            body["accountName"] = self._account_name
        elif self._group_uuid:
            body["robotClientGroupUuid"] = self._group_uuid

        resp = httpx.post(
            url,
            json=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=_http_timeout(deadline, 15),
        )
        resp.raise_for_status()
        result = _unwrap_yindao_response(resp.json(), "影刀启动接口", starting=True)
        job_uuid = result.get("jobUuid")
        if not isinstance(job_uuid, str) or not job_uuid.strip():
            raise RuntimeError("影刀启动接口响应缺少 data.jobUuid")
        return job_uuid

    def _query_job(self, token: str, job_uuid: str, *, deadline: float | None = None) -> dict[str, Any]:
        """查询影刀任务状态。"""
        url = f"{self._base_url}{QUERY_JOB_PATH}"
        resp = httpx.post(
            url,
            json={"jobUuid": job_uuid},
            headers={"Authorization": f"Bearer {token}"},
            timeout=_http_timeout(deadline),
        )
        resp.raise_for_status()
        return _unwrap_yindao_response(resp.json(), "影刀查询接口")

    def _idle_accounts(self, token: str, deadline: float) -> set[str]:
        idle = set()
        page = 1
        while time.monotonic() < deadline:
            resp = httpx.post(
                self._base_url + LIST_CLIENTS_PATH,
                json={"page": page, "size": 50, "status": "idle"},
                headers={"Authorization": f"Bearer {token}"}, timeout=_http_timeout(deadline),
            )
            resp.raise_for_status()
            body = resp.json()
            if body.get("success") is not True or not isinstance(body.get("data"), list):
                raise RuntimeError("影刀机器人列表查询失败")
            idle.update(row["robotClientName"] for row in body["data"] if row.get("status") == "idle")
            if page >= int((body.get("page") or {}).get("pages", 1)):
                break
            page += 1
        return idle

    def _stop_job(self, token: str, job_uuid: str, *, deadline: float) -> None:
        resp = httpx.post(
            self._base_url + STOP_JOB_PATH,
            json={"jobUuid": job_uuid},
            headers={"Authorization": f"Bearer {token}"}, timeout=_http_timeout(deadline),
        )
        resp.raise_for_status()
        if resp.json().get("success") is not True:
            raise RuntimeError("影刀停止请求未确认")

    def _map_result(
        self,
        certificate_no: str,
        job_uuid: str,
        raw: dict[str, Any],
    ) -> RpaVerificationResult:
        """将影刀查询结果映射为内部结果。"""
        if raw.get("robotClientName"):
            raw = {**raw, "robotClientName": masked_account(raw["robotClientName"])}
        status_str = raw.get("status", "")
        yindao_status = YindaoJobStatus(status_str) if status_str else None

        result_items = raw.get("result")
        robot_params = raw.get("robotParams")
        robot_outputs = (
            robot_params.get("outputs", [])
            if isinstance(robot_params, dict)
            else []
        )
        if not isinstance(result_items, list):
            result_items = robot_outputs
        elif robot_outputs:
            result_names = {
                item.get("name")
                for item in result_items
                if isinstance(item, dict)
            }
            result_items = [
                *result_items,
                *[
                    item
                    for item in robot_outputs
                    if isinstance(item, dict) and item.get("name") not in result_names
                ],
            ]

        # 如果影刀的 result 数组里有验真结果，构造成 callback 模型来解析
        callback = YindaoCallbackPayload(
            jobUuid=job_uuid,
            status=status_str,
            msg=raw.get("remark") or raw.get("msg") or "",
            startTime=raw.get("startTime"),
            endTime=raw.get("endTime"),
            screenshotUrl=raw.get("screenshotUrl"),
            result=result_items,
        )

        mapped = self._map_yindao_status(yindao_status, callback)
        return RpaVerificationResult(
            task_id="",
            certificate_no=certificate_no,
            status=mapped,
            verified_at=_parse_iso_or_now(callback.endTime),
            raw_response=raw,
            screenshot_url=callback.screenshot_url,
            error_message=self._result_error_message(callback, mapped),
            attempts=1,
        )

    @staticmethod
    def _map_yindao_status(
        yindao_status: YindaoJobStatus | None,
        callback: YindaoCallbackPayload,
    ) -> RpaVerificationStatus:
        """影刀 job status → 我方验真状态。"""
        if yindao_status is None:
            return RpaVerificationStatus.ERROR
        if yindao_status == YindaoJobStatus.ERROR:
            return RpaVerificationStatus.ERROR
        if yindao_status == YindaoJobStatus.STOPPED:
            return RpaVerificationStatus.ERROR
        if yindao_status == YindaoJobStatus.FINISH:
            # 从 RPA 输出中读取 verify_status
            vs = callback.verify_status
            if vs == "AUTHENTIC":
                return RpaVerificationStatus.AUTHENTIC
            if vs == "FAILED":
                if callback.parameter_result is False and not callback.response_id:
                    return RpaVerificationStatus.ERROR
                return RpaVerificationStatus.FAILED
            if vs == "SUSPECTED":
                return RpaVerificationStatus.SUSPECTED
            if vs == "NOT_FOUND":
                return RpaVerificationStatus.NOT_FOUND
            if callback.parameter_result is True:
                return RpaVerificationStatus.AUTHENTIC
            if callback.parameter_result is False:
                return (
                    RpaVerificationStatus.FAILED
                    if callback.response_id
                    else RpaVerificationStatus.ERROR
                )
            # RPA 完成了但没有有效验真结论
            return RpaVerificationStatus.ERROR
        # waiting / running 不应在终态出现
        return RpaVerificationStatus.ERROR

    @staticmethod
    def _result_error_message(
        callback: YindaoCallbackPayload,
        status: RpaVerificationStatus,
    ) -> str | None:
        if callback.error_message:
            return callback.error_message
        if status == RpaVerificationStatus.FAILED:
            return "官网验真未通过，影刀未返回具体原因"
        if status == RpaVerificationStatus.ERROR and callback.parameter_result is False:
            return "验真未完成：影刀未返回官网请求 ID"
        return None

    @staticmethod
    def _error_result(
        certificate_no: str,
        message: str,
        raw_response: dict[str, Any] | None = None,
    ) -> RpaVerificationResult:
        return RpaVerificationResult(
            task_id="",
            certificate_no=certificate_no,
            status=RpaVerificationStatus.ERROR,
            verified_at=datetime.now(tz=timezone.utc),
            raw_response=raw_response or {},
            error_message=message,
        )


# -----------------------------------------------------------------------
# 编排服务
# -----------------------------------------------------------------------

class RpaVerificationService:
    """RPA 验真编排服务。"""

    def __init__(self, client: YindaoRpaClient) -> None:
        self._client = client

    def verify(
        self,
        task_id: str,
        certificate_no: str,
        store_name: str,
        requestid: str = "",
        persist: Callable[[RpaVerificationResult], None] | None = None,
    ) -> RpaVerificationResult:
        """执行验真并返回带 task_id 的结果。"""
        return self._client.verify(
            task_id=task_id,
            certificate_no=certificate_no,
            store_name=store_name,
            requestid=requestid,
            persist=persist,
        )

    @staticmethod
    def to_skill_result_dict(
        result: RpaVerificationResult,
        raw_yindao_response: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """将验真结果转为可存入 skill_result 的 dict。"""
        d: dict[str, Any] = {
            "status": result.status.value,
            "certificate_no": result.certificate_no,
            "verified_at": result.verified_at.isoformat() if result.verified_at else None,
            "screenshot_url": result.screenshot_url,
            "result_label": result.result_label,
            "error_message": result.error_message,
            "attempts": result.attempts,
            "dispatch_history": [item.model_dump(mode="json") for item in result.dispatch_history],
        }
        if raw_yindao_response:
            d["raw_yindao_response"] = raw_yindao_response
        return d


def _parse_iso_or_now(s: str | None) -> datetime:
    if s:
        try:
            return datetime.fromisoformat(s)
        except (ValueError, TypeError):
            pass
    return datetime.now(tz=timezone.utc)


def build_dispatch_store() -> DispatchStore:
    from app.repositories import build_review_result_repository_from_env
    return build_review_result_repository_from_env().dispatch_store()


def build_yindao_client() -> YindaoRpaClient:
    return YindaoRpaClient(
        api_base_url=settings.rpa_verification_yindao_base_url,
        access_key_id=settings.rpa_verification_yindao_access_key_id,
        access_key_secret=os.environ.get("RPA_YINDAO_ACCESS_KEY_SECRET", ""),
        robot_uuid=settings.rpa_verification_yindao_robot_uuid,
        account_name=settings.rpa_verification_yindao_account_name,
        account_names=settings.rpa_verification_yindao_account_names,
        run_timeout_seconds=settings.rpa_verification_yindao_run_timeout_seconds,
        wait_timeout_seconds=settings.rpa_verification_yindao_wait_timeout_seconds,
        poll_interval=settings.rpa_verification_yindao_poll_interval,
        store=build_dispatch_store(),
    )
