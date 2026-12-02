"""Persisted retry budget shared by callback delivery and recovery."""

from typing import Any

from pydantic import BaseModel, Field


class OaCallbackRetryBudget(BaseModel):
    attempts_used: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=4, ge=1, le=4)
    exhausted: bool = False
    stop_reason: str | None = None

    def after_attempt(
        self, state: dict[str, Any], *, reserved: bool = False
    ) -> "OaCallbackRetryBudget":
        used = self.attempts_used + (0 if reserved else _attempt_count(state))
        limit = min(self.max_attempts, 2) if _permission_denied(state) else self.max_attempts
        exhausted = used >= limit and state.get("business_accepted") is not True
        return self.model_copy(update={
            "attempts_used": used,
            "max_attempts": limit,
            "exhausted": exhausted,
            "stop_reason": "自动重试次数已用尽，请到 OA 处理" if exhausted else None,
        })


def _permission_denied(state: dict[str, Any]) -> bool:
    body = state.get("response_body")
    code = body.get("code") if isinstance(body, dict) else None
    return str(code or "").strip().upper() == "NO_PERMISSION" or "NO_PERMISSION" in str(state.get("error") or body or "").upper()


def _attempt_count(state: dict[str, Any]) -> int:
    try:
        return max(1, int(state.get("attempt_count") or 1))
    except (TypeError, ValueError):
        return 1


def callback_retry_budget(callback: dict[str, Any], history: list) -> OaCallbackRetryBudget:
    """Read current metadata, or conservatively reconstruct a legacy delivery cycle."""
    if isinstance(callback.get("retry"), dict):
        return OaCallbackRetryBudget.model_validate(callback["retry"])
    entries = [entry for entry in history if isinstance(entry, dict)]
    # An explicit manual retry or a new review decision starts its own budget.
    start = 0
    for index, entry in enumerate(entries):
        if entry.get("trigger") in {"auto_review", "manual_review", "manual_retry"}:
            start = index
        elif index and entry.get("request_payload") != entries[index - 1].get("request_payload"):
            start = index
    budget = OaCallbackRetryBudget()
    for entry in entries[start:]:
        if isinstance(entry.get("retry"), dict):
            budget = OaCallbackRetryBudget.model_validate(entry["retry"])
        elif entry.get("status") != "PENDING":
            budget = budget.after_attempt(entry)
    if not entries and callback.get("status") not in {None, "PENDING"}:
        budget = budget.after_attempt(callback)
    return budget
