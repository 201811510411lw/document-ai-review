import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.models import (
    AuditEvent,
    ManualReview,
    ManualReviewStatus,
    ReviewInputContext,
    ReviewResult,
    ReviewStatus,
    RiskLevel,
)
from app.workflows.tobacco_license_consistency_review.license_number import (
    CandidateVerification,
    LicenseNumberReview,
)
from app.services.tobacco_consistency_extraction import resolved_consistency_fields
from app.services.rpa_verification import RpaVerificationService, build_yindao_client


logger = logging.getLogger(__name__)


def run_tobacco_rpa_precheck(
    *,
    input_context: ReviewInputContext,
    tobacco_result: ReviewResult | None,
    verify: Callable[..., dict | None],
    confirmed_fields: dict[str, Any] | None = None,
    review: LicenseNumberReview,
    save_progress: Callable[[], None] | None = None,
) -> ReviewResult | None:
    """先收集全部候选的验真证据，再交给领域规则决定是否继续。"""
    fields = resolved_consistency_fields(tobacco_result, confirmed_fields or {})
    candidates = review.candidates()
    if tobacco_result is None or not fields.get("license_no"):
        review.decide()
        return None
    now = datetime.now(timezone.utc)
    result = tobacco_result.model_copy(deep=True, update={
        "task_id": input_context.task_id,
        "use_case_name": input_context.use_case_name,
        "use_case_version": input_context.use_case_version,
        "skill_name": input_context.use_case_name,
        "skill_version": input_context.use_case_version,
        "ruleset_version": input_context.ruleset_version,
        "document_type": "business_tobacco_consistency",
        "capability_names": ["tobacco_license", "tobacco_license_consistency"],
        "rule_results": [],
        "created_at": now,
        "updated_at": now,
        "skill_result": {
            "tobacco_license_fields": fields,
            "extracted_fields": {"tobacco_license": fields},
            "comparison": {"review_mode": input_context.input.options.get("review_mode", "standard")},
            "source_evidence": {"source": input_context.input.source},
            "document_extraction": {
                "tobacco_license": {
                    "task_id": tobacco_result.task_id,
                    "status": tobacco_result.status.value,
                    "document_type": tobacco_result.document_type,
                    "payload": tobacco_result.model_dump(mode="json"),
                },
            },
        },
    })
    responses = {}
    for number in candidates:
        if responses and save_progress:
            save_progress()
        try:
            payload = verify(
                result=result, task_id=result.task_id, certificate_no=number,
                store_name=input_context.input.supplier_name,
                requestid=str(input_context.input.source.get("requestid") or ""),
            )
        except Exception as error:
            logger.warning("官网验真调用异常 type=%s", type(error).__name__)
            payload = {"status": "ERROR", "error_message": "官网验真调用异常"}
        if payload is None and not responses and not settings.rpa_verification_tobacco_enabled:
            review.decide(disabled=True)
            if review.decision == "disabled":
                return None
            break
        if not isinstance(payload, dict):
            payload = {"status": "ERROR", "error_message": "官网验真未返回有效结果"}
        status = str(payload.get("status") or "ERROR").strip().upper()
        responses[number] = {**payload, "status": status}
        review.rpa_attempts.append(CandidateVerification(
            candidate_license_no=number,
            task_id=payload.get("job_uuid"),
            status=status,
            verified_license_no=str(payload.get("verified_license_no") or "").strip() or None,
            verification_conflict=bool(payload.get("verification_conflict"))
            or payload.get("certificate_no", number) != number,
            evidence=payload.get("evidence") or payload.get("result_label") or status,
            screenshot_url=payload.get("screenshot_url"),
            error_message=payload.get("error_message"),
            verified_at=payload.get("verified_at"),
            dispatch_history=payload.get("dispatch_history") or [],
        ))

    review.decide()
    rule = review.rule()
    manual = review.decision == "manual_review"
    if review.selected_license_no:
        verification = responses[review.selected_license_no]
    elif len(responses) == 1 and not review.rpa_attempts[0].uncertain:
        verification = next(iter(responses.values()))
    elif responses:
        verification = {"status": "ERROR", "result_label": "需人工复核",
                        "error_message": rule.message}
    else:
        verification = None
    fields = review.resolved_fields(fields)
    result.skill_result.update({
        "tobacco_license_fields": fields,
        "extracted_fields": {"tobacco_license": fields},
        "license_no_review": review.model_dump(mode="json"),
        "rpa_verification": verification,
        "consistency_skipped": manual,
    })
    result.skill_result["comparison"]["consistency_skipped"] = manual
    result.status = ReviewStatus.PENDING_MANUAL_REVIEW if manual else ReviewStatus.REVIEWED
    result.risk_level = RiskLevel.HIGH if manual else RiskLevel.NONE
    result.needs_manual_review = manual
    result.summary = rule.message
    result.manual_review = ManualReview(
        status=ManualReviewStatus.PENDING if manual else ManualReviewStatus.NOT_REQUIRED,
        reasons=[rule.message] if manual else [],
    )
    result.rule_results = [rule]
    result.updated_at = datetime.now(timezone.utc)
    result.audit_events = [AuditEvent(
        event_type="tobacco_license.rpa_precheck.completed",
        message=rule.message, occurred_at=result.updated_at,
        details={**rule.details, "consistency_skipped": manual},
    )]
    return result


def execute_tobacco_rpa_verification(
    *,
    result: ReviewResult,
    task_id: str,
    certificate_no: str,
    store_name: str,
    requestid: str,
) -> dict | None:
    """执行可选 RPA 并只更新内存结果；持久化由应用服务统一完成。"""
    if not settings.rpa_verification_tobacco_enabled:
        return None

    try:
        client = build_yindao_client(retry_execution_errors=False)
        service = RpaVerificationService(client)
        verification = service.verify(
            task_id=task_id,
            certificate_no=certificate_no,
            store_name=store_name,
            requestid=requestid,
        )
        payload = service.to_skill_result_dict(
            verification,
            raw_yindao_response=(
                verification.raw_response if verification.raw_response else None
            ),
        )
    except Exception as error:
        logger.warning("RPA 验真异常: %s", type(error).__name__)
        payload = {
            "status": "ERROR",
            "error_message": "影刀调度异常，请核查任务记录",
        }

    if isinstance(result.skill_result, dict):
        result.skill_result["rpa_verification"] = payload
    return payload
