"""One synchronous verification. Never replace a job whose outcome is unknown."""

import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx

from app.models.rpa import DispatchAttempt, RpaVerificationResult, RpaVerificationStatus, YindaoJobStatus
from app.repositories.rpa_dispatch import DispatchConflict, DispatchStore

if TYPE_CHECKING:
    from app.services.rpa_verification import YindaoRpaClient


logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 6
TOTAL_SECONDS = 600
IDLE_POLL_SECONDS = 10
QUEUE_SECONDS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


class StartRefused(RuntimeError):
    """An explicit start rejection with no job, distinct from a lost receipt."""


class RpaDispatcher:
    def __init__(
        self, client: "YindaoRpaClient", accounts: tuple[str, ...],
        store: DispatchStore | None, poll_interval: float,
    ):
        self.client = client
        self.accounts = accounts
        self.store = store
        self.interval = max(0.1, poll_interval)
        self.history: list[DispatchAttempt] = []
        self.owner = str(uuid4())
        self.pending = False
        self.deadline = time.monotonic() + TOTAL_SECONDS

    def verify(
        self, task_id: str, certificate: str, name: str, requestid: str,
        persist: Callable[[RpaVerificationResult], None] | None = None,
    ) -> RpaVerificationResult:
        if self.store:
            self.store.claim(task_id, self.owner)
        try:
            result = self._run(task_id, certificate, name, requestid)
        except DispatchConflict:
            raise
        except Exception as exc:
            # Token URLs and third-party exception bodies may contain secrets.
            logger.warning("影刀验真未完成 task_id=%s type=%s", task_id, type(exc).__name__)
            last = self.history[-1] if self.history else None
            message = "影刀调度失败，未获得可靠验真结果"
            if last and not last.completed_at:
                message = "影刀任务状态未确认，已停止派发"
                last.error_message = message
                self._record(last)
            result = self.client._error_result(
                certificate, message, {"jobUuid": last.job_uuid} if last and last.job_uuid else {},
            )
        result.task_id = task_id
        result.dispatch_history = self.history
        result.attempts = len(self.history)
        if persist:
            persist(result)
        if self.store and not self.pending:
            self.store.release(task_id, self.owner)
        return result

    def _record(self, attempt: DispatchAttempt, *, cooldown: bool = False) -> None:
        if self.store:
            self.store.record(attempt, cooldown=cooldown)
        if attempt.completed_at:
            self.pending = False

    def _sleep(self, seconds: float) -> None:
        time.sleep(max(0, min(seconds, self.deadline - time.monotonic())))

    def _reserve(self, token: str, task_id: str) -> DispatchAttempt | None:
        tried = {item.account_name for item in self.history}
        # No pool configured: keep existing single-account deployments working.
        candidates = [a for a in self.accounts if a not in tried] if self.accounts else [self.client._account_name]
        while candidates and time.monotonic() < self.deadline:
            try:
                idle = self.client._idle_accounts(token, self.deadline) if self.accounts else candidates
            except httpx.TransportError:
                self._sleep(IDLE_POLL_SECONDS)
                continue
            for account in candidates:
                if account not in idle or time.monotonic() >= self.deadline:
                    continue
                attempt = DispatchAttempt(
                    account_name=account, idempotent_uuid=str(uuid4()), submitted_at=_now(),
                )
                if self.store and not self.store.reserve(task_id, self.owner, attempt):
                    continue
                if time.monotonic() >= self.deadline:
                    if self.store:
                        self.store.discard_unsent(attempt)
                    return None
                self.history.append(attempt)
                self.pending = True
                return attempt
            self._sleep(IDLE_POLL_SECONDS)
        return None

    def _run(self, task_id: str, certificate: str, name: str, requestid: str) -> RpaVerificationResult:
        token = self.client._get_token(deadline=self.deadline)
        for _ in range(min(MAX_ATTEMPTS, len(self.accounts) or 1)):
            attempt = self._reserve(token, task_id)
            if not attempt:
                return self.client._error_result(certificate, "影刀等待空闲机器人超时")
            queue_deadline = time.monotonic() + QUEUE_SECONDS
            try:
                self._submit(token, attempt, certificate, name, requestid)
            except StartRefused as exc:
                retry = any(reason in str(exc) for reason in ("机器人未连接", "机器人离线", "机器人忙", "机器人账号不存在"))
                attempt.status = "refused"
                attempt.error_message = "机器人不可用" if retry else "影刀拒绝启动任务"
                attempt.completed_at = _now()
                self._record(attempt, cooldown=retry)
                result = self.client._error_result(certificate, attempt.error_message)
                if retry:
                    continue
                break
            raw = self._poll(token, attempt, queue_deadline)
            result = self.client._map_result(certificate, attempt.job_uuid, raw)
            if result.status == RpaVerificationStatus.ERROR and not result.error_message:
                result.error_message = (
                    "排队超过 30 秒，已确认停止且未开始执行"
                    if attempt.stop_requested_at and not attempt.start_time and attempt.status in ("cancel", "stopped")
                    else f"影刀任务未产生有效验真结论（{attempt.status}）"
                )
            attempt.error_message = result.error_message
            attempt.completed_at = _now()
            retry = self._retryable(attempt, result)
            self._record(attempt, cooldown=retry)
            if not retry:
                break
        return result

    def _retryable(self, attempt: DispatchAttempt, result: RpaVerificationResult) -> bool:
        if result.status != RpaVerificationStatus.ERROR:
            return False
        if attempt.status in ("cancel", "stopped", "skipped"):
            return not attempt.start_time
        # A stop can race with start. Don't repeat an interrupted execution.
        if attempt.stop_requested_at and attempt.start_time:
            return False
        # 双模型前置验真每个号码最多执行一次，不能用后一次执行覆盖技术异常。
        return self.client.retry_execution_errors and attempt.status in ("error", "finish")

    def _submit(self, token: str, attempt: DispatchAttempt, certificate: str, name: str, requestid: str):
        for retry in (False, True):
            if time.monotonic() >= self.deadline:
                raise TimeoutError
            try:
                attempt.job_uuid = self.client._start_job(
                    token, certificate, name, requestid, attempt=attempt, deadline=self.deadline,
                )
                break
            except StartRefused as exc:
                if retry:
                    raise RuntimeError("重放请求被拒绝，首次提交状态未知") from exc
                raise
            except httpx.TransportError:
                if retry:
                    raise
                # Same account, body and UUID: a lost response may hide a successful create.
        attempt.status = "submitted"
        self._record(attempt)

    def _poll(self, token: str, attempt: DispatchAttempt, queue_deadline: float) -> dict:
        job = attempt.job_uuid
        while time.monotonic() < self.deadline:
            try:
                raw = self.client._query_job(token, job, deadline=self.deadline)
                if time.monotonic() >= self.deadline:
                    raise TimeoutError
                if raw.get("jobUuid") != job:
                    raise ValueError("影刀返回了其他任务")
                status = YindaoJobStatus(raw.get("status"))
            except (httpx.HTTPError, ValueError, RuntimeError):
                self._sleep(self.interval)
                continue

            changed = attempt.status != status.value
            attempt.status = status.value
            if not attempt.start_time and (raw.get("startTime") or status == YindaoJobStatus.RUNNING):
                attempt.start_time = raw.get("startTime") or _now().isoformat()
                changed = True
            if status.is_terminal:
                return raw
            if (
                self.accounts and status in (YindaoJobStatus.CREATED, YindaoJobStatus.WAITING)
                and not attempt.start_time and not attempt.stop_requested_at
                and time.monotonic() >= queue_deadline
            ):
                attempt.stop_requested_at = _now()
                self._record(attempt)
                try:
                    self.client._stop_job(token, job, deadline=self.deadline)
                except (httpx.HTTPError, RuntimeError, ValueError):
                    logger.warning("影刀停止请求未确认，继续查询原任务 job=%s", job)
                # Only a subsequent terminal read can authorize another attempt.
            elif changed:
                self._record(attempt)
            self._sleep(self.interval)
        raise TimeoutError
