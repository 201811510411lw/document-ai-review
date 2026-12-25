"""烟草证许可证号复核。模型提供证据，选用号码由官网验真结果决定。"""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models import RiskLevel, RuleResult
from app.models.rpa import TOBACCO_LICENSE_NO_PATTERN


class LicenseReading(BaseModel):
    license_no: str | None
    license_no_evidence: str | None
    metadata: dict[str, Any]
    extraction_failed: bool = False


class CandidateVerification(BaseModel):
    candidate_license_no: str
    task_id: str | None = None  # 影刀 jobUuid，未成功派发时为空
    status: str
    verified_license_no: str | None = None
    verification_conflict: bool = False
    evidence: str | None = None
    screenshot_url: str | None = None
    error_message: str | None = None
    verified_at: str | None = None
    dispatch_history: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def uncertain(self) -> bool:
        if self.verification_conflict:
            return True
        if self.verified_license_no and self.verified_license_no != self.candidate_license_no:
            return True
        if self.status == "AUTHENTIC":
            return bool(self.error_message)
        return self.status not in {"NOT_FOUND", "SUSPECTED", "FAILED"}


class LicenseNumberReview(BaseModel):
    main_model: str
    review_model: str
    main: LicenseReading
    reviewer: LicenseReading
    confirmed_license_no: str | None = None
    candidates_same: bool | None = None
    disagreement_reason: str | None = None
    selected_license_no: str | None = None
    decision: Literal["pending", "single_candidate", "dual_candidate", "manual_review", "disabled"] = "pending"
    manual_review_reason: str | None = None
    rpa_attempts: list[CandidateVerification] = Field(default_factory=list)

    def model_post_init(self, __context: Any) -> None:
        primary, secondary = self.main.license_no, self.reviewer.license_no
        if self.main.extraction_failed or self.reviewer.extraction_failed:
            self.disagreement_reason = "烟草证识别失败或同一模型存在多个冲突的附件结果"
        elif not primary or not secondary:
            self.disagreement_reason = "未取得两个模型的许可证号"
        elif not self.main_model or not self.review_model or self.main_model == self.review_model:
            self.disagreement_reason = "未配置两个独立的识别模型"
        else:
            self.candidates_same = primary == secondary
            if not self.candidates_same:
                self.disagreement_reason = "主模型与复核模型识别的许可证号不同"

    def candidates(self) -> list[str]:
        # 控制台明确确认时只核验人工号码，保留两份原始读数。
        numbers: list[str | None]
        if self.confirmed_license_no:
            numbers = [self.confirmed_license_no]
        elif self.candidates_same is None:
            return []
        else:
            numbers = [self.main.license_no]
            if not self.candidates_same:
                numbers.append(self.reviewer.license_no)
        return [number for number in numbers if number and re.fullmatch(TOBACCO_LICENSE_NO_PATTERN, number)]

    def decide(self, *, disabled: bool = False) -> None:
        attempts = self.rpa_attempts
        successes = [item for item in attempts if item.status == "AUTHENTIC"]
        candidates = self.candidates()
        if disabled and candidates and (self.candidates_same or self.confirmed_license_no):
            self.decision = "disabled"
            return
        if not candidates and (self.confirmed_license_no or self.candidates_same is not None):
            reason = "烟草证许可证号应为 12 位数字，请核对证照原件"
        elif not attempts:
            reason = self.disagreement_reason or "未取得可核验的许可证号"
        elif (
            [item.candidate_license_no for item in attempts] != candidates
            or any(item.uncertain for item in attempts)
            or (len(attempts) > 1 and any(not item.verified_license_no for item in successes))
        ):
            reason = "官网验真未可靠完成，或官网返回号无法与候选号对应"
        elif len(successes) > 1:
            reason = "两个不同的许可证号均通过官网验真，无法唯一确定证面号码"
        elif not successes:
            reason = (
                "官网未查询到对应的烟草证"
                if all(item.status == "NOT_FOUND" for item in attempts)
                else "没有许可证号通过官网验真"
            )
        else:
            self.selected_license_no = successes[0].candidate_license_no
            self.decision = "single_candidate" if len(attempts) == 1 else "dual_candidate"
            return
        self.decision = "manual_review"
        self.manual_review_reason = f"{reason}，需人工复核"

    def resolved_fields(self, fields: dict[str, Any]) -> dict[str, Any]:
        if not self.selected_license_no:
            return fields
        number = self.selected_license_no
        reading = next((r for r in (self.main, self.reviewer) if r.license_no == number), None)
        return {
            **fields,
            "license_no": number,
            "license_no_evidence": reading.license_no_evidence if reading else None,
        }

    def rule(self) -> RuleResult:
        return RuleResult(
            rule_code="TOBACCO_LICENSE_RPA_VERIFICATION",
            rule_name="烟草证许可证号复核",
            passed=self.selected_license_no is not None,
            risk_level_on_failure=RiskLevel.HIGH,
            message=self.manual_review_reason or "烟草证官网验真通过，继续证照一致性审核",
            details={
                "decision": self.decision,
                "manual_review_reason": self.manual_review_reason,
                "certificate_no": self.selected_license_no,
                "statuses": [attempt.status for attempt in self.rpa_attempts],
            },
        )
