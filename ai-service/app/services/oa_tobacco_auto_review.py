import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, Field

from app.integrations.starrocks.tobacco_license_sources import (
    SqlFetchClient,
    TobaccoLicenseSourceFile,
    fetch_tobacco_license_source_files_by_request,
)
from app.models import (
    AuditEvent,
    ManualReview,
    ManualReviewStatus,
    ReviewInput,
    ReviewInputContext,
    ReviewResult,
    ReviewStatus,
    RiskLevel,
)
from app.services.tobacco_consistency_extraction import (
    DocumentReviewService,
    extract_consistency_document_results,
    extract_tobacco_candidates,
    resolved_consistency_fields,
)
from app.services.tobacco_license_files import (
    TobaccoLicenseFileStore,
    TobaccoLicenseFileStoreError,
)
from app.services.tobacco_rpa_verification import (
    execute_tobacco_rpa_verification,
    run_tobacco_rpa_precheck,
)
from app.use_cases.tobacco_license_consistency_review import (
    tobacco_license_consistency_review_use_case,
)


logger = logging.getLogger(__name__)
OA_CLAIM_TIMEOUT = timedelta(minutes=15)


class ReviewRepository(Protocol):
    def get_by_task_id(self, task_id: str) -> ReviewResult | None:
        ...

    def save(self, result: ReviewResult) -> None:
        ...

    def claim(self, result: ReviewResult) -> bool:
        ...

    def release_claim(self, result: ReviewResult) -> None:
        ...

    def advance_claim(self, claim: ReviewResult, result: ReviewResult) -> bool:
        ...

    def complete_claim(self, claim: ReviewResult, result: ReviewResult) -> bool:
        ...

    def list_review_results(self) -> list[ReviewResult]:
        ...


class OaAutoReviewCommand(BaseModel):
    requestid: int = Field(gt=0)
    store_code: str
    store_name: str | None = None
    franchisee_name: str | None = None
    workflow_id: int = Field(gt=0)
    submission_version: int = Field(default=1, gt=0)
    submission_log_id: int | None = Field(default=None, gt=0)


class OaAutoReviewError(BaseModel):
    code: str
    message: str
    retryable: bool
    details: Any = None


class OaAutoReviewOutcome(BaseModel):
    task_id: str
    result: ReviewResult | None = None
    error: OaAutoReviewError | None = None


class OaReviewClaimLostError(RuntimeError):
    pass


class OaStoreModeError(ValueError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any]):
        self.code = code
        self.details = details
        super().__init__(message)


class OaTobaccoAutoReviewService:
    def __init__(
        self,
        *,
        sql_client: SqlFetchClient,
        file_store: TobaccoLicenseFileStore,
        repository: ReviewRepository,
        document_review_service: DocumentReviewService,
    ) -> None:
        self._sql_client = sql_client
        self._file_store = file_store
        self._repository = repository
        self._document_review_service = document_review_service

    def review(self, command: OaAutoReviewCommand) -> OaAutoReviewOutcome:
        task_id = oa_auto_review_task_id(
            command.workflow_id,
            command.requestid,
            command.submission_version,
        )
        return self._review_once(task_id, command)

    def update_callback_state(
        self,
        task_id: str,
        *,
        status: str,
        error: str | None = None,
        callback_state: dict[str, Any] | None = None,
    ) -> None:
        record_state = getattr(self._repository, "record_oa_callback_state", None)
        if callback_state is not None and callable(record_state):
            record_state(task_id, callback_state)
            return
        result = self._repository.get_by_task_id(task_id)
        if result is None:
            return
        skill_result = dict(result.skill_result or {})
        state = callback_state or {
            "status": status,
            "error": error,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        skill_result["oa_callback"] = state
        if callback_state is not None:
            history = list(skill_result.get("oa_callback_history") or [])
            history.append(state)
            skill_result["oa_callback_history"] = history[-50:]
        self._repository.save(result.model_copy(update={"skill_result": skill_result}))

    def recover_stale_claims(self) -> int:
        recovered = 0
        for result in self._repository.list_review_results():
            if result.document_type != "business_tobacco_consistency" or result.status != ReviewStatus.RUNNING:
                continue
            updated_at = result.updated_at
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - updated_at <= OA_CLAIM_TIMEOUT:
                continue
            outcome = self._error_after_release(
                result,
                result.task_id,
                "AUTO_REVIEW_TIMEOUT",
                "自动审核超过处理时限，已转为失败并允许重试",
                retryable=True,
            )
            recovered += int(outcome.error is not None)
        return recovered

    def _review_once(
        self,
        task_id: str,
        command: OaAutoReviewCommand,
    ) -> OaAutoReviewOutcome:
        try:
            existing = self._repository.get_by_task_id(task_id)
        except Exception:
            return _error(
                task_id,
                "RESULT_STORE_UNAVAILABLE",
                "审核结果存储不可用",
                retryable=True,
            )
        if existing is not None:
            existing_outcome = self._existing_outcome(task_id, existing)
            if existing_outcome is not None:
                return existing_outcome

        claim = _claim_result(task_id, command)
        try:
            claimed = self._repository.claim(claim)
        except Exception:
            return _error(
                task_id,
                "RESULT_STORE_UNAVAILABLE",
                "审核结果存储不可用",
                retryable=True,
            )
        if not claimed:
            existing = self._repository.get_by_task_id(task_id)
            if existing is not None:
                return self._existing_outcome(task_id, existing) or _error(
                    task_id,
                    "REVIEW_IN_PROGRESS",
                    "自动审核正在执行，请稍后轮询",
                    retryable=True,
                )
            return _error(
                task_id,
                "REVIEW_IN_PROGRESS",
                "自动审核正在执行，请稍后轮询",
                retryable=True,
            )

        try:
            logger.info(
                "[OA自动审核][来源查询开始] task_id=%s requestid=%s workflow_id=%s",
                task_id,
                command.requestid,
                command.workflow_id,
            )
            source_files = fetch_tobacco_license_source_files_by_request(
                self._sql_client,
                command.requestid,
                workflow_id=command.workflow_id,
            )
            logger.info(
                "[OA自动审核][来源查询完成] task_id=%s requestid=%s 附件数量=%s",
                task_id,
                command.requestid,
                len(source_files),
            )
        except Exception:
            logger.exception(
                "[OA自动审核][来源查询失败] task_id=%s requestid=%s",
                task_id,
                command.requestid,
            )
            return self._error_after_release(
                claim,
                task_id,
                "SOURCE_QUERY_FAILED",
                "OA 来源查询失败",
                retryable=True,
            )
        if not source_files:
            return self._error_after_release(
                claim,
                task_id,
                "SOURCE_RECORD_NOT_READY",
                "未找到该 OA 请求的证照附件，请稍后重试",
                retryable=True,
            )
        if any(
            (source.store_code or "").strip() != command.store_code
            for source in source_files
        ):
            return self._error_after_release(
                claim,
                task_id,
                "SOURCE_IDENTITY_MISMATCH",
                "OA 请求中的门店编码与来源记录不一致",
                retryable=False,
            )

        try:
            review_mode = resolve_oa_store_mode(source_files)
        except OaStoreModeError as error:
            return self._error_after_release(
                claim,
                task_id,
                error.code,
                str(error),
                retryable=False,
                details=error.details,
            )

        try:
            logger.info(
                "[OA自动审核][NAS文件准备开始] task_id=%s requestid=%s 附件数量=%s",
                task_id,
                command.requestid,
                len(source_files),
            )
            stored_documents = self._file_store.store_source_files(source_files)
            logger.info(
                "[OA自动审核][NAS文件准备完成] task_id=%s requestid=%s 文件数量=%s",
                task_id,
                command.requestid,
                sum(len(document.files) for document in stored_documents),
            )
            oa_source = _oa_source_snapshot(
                source_files[0],
                source_files=source_files,
                stored_documents=stored_documents,
                selected_files=[],
                review_mode=review_mode,
            )
            claim = self._persist_running_stage(
                claim,
                summary="OA 附件已落盘，正在执行证照抽取",
                skill_result={
                    "source_evidence": {
                        "source": {
                            "requestid": source_files[0].requestid,
                            "workflow_id": source_files[0].workflow_id,
                            "oa": oa_source,
                        }
                    }
                },
            )
        except OaReviewClaimLostError:
            return _claim_lost(task_id)
        except TobaccoLicenseFileStoreError as error:
            logger.exception(
                "[OA自动审核][NAS文件准备失败] task_id=%s requestid=%s source_error_code=%s",
                task_id,
                command.requestid,
                error.code,
            )
            return self._error_after_release(
                claim,
                task_id,
                "SOURCE_FILE_PREPARATION_FAILED",
                "OA 附件准备失败，未进入官网验真",
                retryable=True,
                details={
                    "source_error_code": error.code,
                    "reason": str(error),
                },
            )
        except Exception:
            logger.exception(
                "[OA自动审核][NAS文件准备失败] task_id=%s requestid=%s",
                task_id,
                command.requestid,
            )
            return self._error_after_release(
                claim,
                task_id,
                "SOURCE_FILE_PREPARATION_FAILED",
                "OA 附件准备失败，未进入官网验真",
                retryable=True,
            )

        logger.info(
            "[OA自动审核][OCR解析开始] task_id=%s requestid=%s",
            task_id,
            command.requestid,
        )
        # 许可证号必须来自烟草证；验真前不识别营业执照。
        document_results, extraction_errors, number_review = extract_tobacco_candidates(
            stored_documents, review_service=self._document_review_service,
            store_identifier=command.store_code,
        )
        rpa_result = None
        rpa_started = False
        tobacco_fields = resolved_consistency_fields(document_results.get("tobacco_license"), {})
        if not extraction_errors and tobacco_fields.get("license_no"):
            try:
                claim = self._persist_running_stage(
                    claim,
                    summary="烟草证许可证号已识别，正在进行官网验真",
                    skill_result={
                        "tobacco_license_fields": tobacco_fields,
                        "license_no_review": number_review.model_dump(mode="json"),
                    },
                )
                precheck_context = ReviewInputContext(
                    task_id=task_id,
                    input=ReviewInput(
                        supplier_name=source_files[0].store_name or command.store_name or command.store_code,
                        supplier_credit_code="",
                        declared_document_type="business_tobacco_consistency",
                        source={
                            "store_identifier": command.store_code,
                            "requestid": command.requestid,
                            "workflow_id": command.workflow_id,
                            "oa": oa_source,
                        },
                        options={"review_mode": review_mode},
                    ),
                    use_case_name=tobacco_license_consistency_review_use_case.name,
                    use_case_version=tobacco_license_consistency_review_use_case.version,
                    ruleset_version=tobacco_license_consistency_review_use_case.ruleset_version,
                )
                logger.info("[OA自动审核][RPA前置验真开始] task_id=%s", task_id)

                def save_candidate_progress() -> None:
                    nonlocal claim, rpa_started
                    rpa_started = True
                    claim = self._persist_running_stage(
                        claim, summary="首个候选已验真，正在核验第二个许可证号",
                        skill_result={"license_no_review": number_review.model_dump(mode="json")},
                    )

                rpa_result = run_tobacco_rpa_precheck(
                    input_context=precheck_context,
                    tobacco_result=document_results.get("tobacco_license"),
                    review=number_review,
                    save_progress=save_candidate_progress,
                    verify=execute_tobacco_rpa_verification,
                )
                rpa_started = bool(number_review.rpa_attempts)
                logger.info(
                    "[OA自动审核][RPA前置验真完成] task_id=%s status=%s",
                    task_id,
                    number_review.decision,
                )
                if rpa_result is not None:
                    rpa_result.skill_result["oa_claim"] = claim.skill_result.get("oa_claim", {})
                    if rpa_result.skill_result["consistency_skipped"]:
                        if not self._repository.complete_claim(claim, rpa_result):
                            return _claim_lost(task_id)
                        return OaAutoReviewOutcome(task_id=task_id, result=rpa_result)
                claim = self._persist_running_stage(
                    claim,
                    summary=("官网验真通过，正在识别营业执照" if rpa_started else "官网验真未启用，正在识别营业执照"),
                    skill_result={
                        "rpa_verification": rpa_result.skill_result["rpa_verification"] if rpa_result else None,
                        "license_no_review": number_review.model_dump(mode="json"),
                        "tobacco_license_fields": number_review.resolved_fields(tobacco_fields),
                    },
                )
            except OaReviewClaimLostError:
                return _claim_lost(task_id)
            except Exception:
                logger.exception("[OA自动审核][前置验真或保存失败] task_id=%s", task_id)
                if rpa_started:
                    return _error(task_id, "RESULT_STORE_UNAVAILABLE", "官网验真已执行，但结果保存失败，需人工处理", retryable=False)
                return self._error_after_release(
                    claim, task_id, "AUTO_REVIEW_FAILED", "前置验真执行或保存失败", retryable=True,
                )

        document_results, business_errors = extract_consistency_document_results(
            [doc for doc in stored_documents if doc.source.document_role != "tobacco_license"],
            review_service=self._document_review_service,
            store_identifier=command.store_code,
            initial_results=document_results,
        )
        extraction_errors.update(business_errors)
        logger.info(
            "[OA自动审核][OCR解析完成] task_id=%s requestid=%s 证照角色=%s 抽取错误=%s",
            task_id,
            command.requestid,
            sorted(document_results),
            sorted(extraction_errors),
        )
        conflicting_roles = {
            key
            for key, value in extraction_errors.items()
            if value == "MULTIPLE_CONFLICTING_CANDIDATES"
        }
        technical_errors = {
            key: value
            for key, value in extraction_errors.items()
            if value != "MULTIPLE_CONFLICTING_CANDIDATES"
        }
        if technical_errors:
            return self._error_after_release(
                claim,
                task_id,
                "DOCUMENT_EXTRACTION_FAILED",
                "部分证照附件抽取失败",
                retryable=False,
                details={"attachments": sorted(technical_errors)},
            )
        missing_roles = {
            role
            for role in ("business_license", "tobacco_license")
            if role not in document_results
        }
        if missing_roles - conflicting_roles:
            return self._error_after_release(
                claim,
                task_id,
                "REQUIRED_DOCUMENT_MISSING",
                "OA 请求缺少必需证照附件",
                retryable=False,
                details={"missing_roles": sorted(missing_roles)},
            )

        extraction_snapshot = {
            "document_extraction": {
                role: {
                    "task_id": result.task_id,
                    "status": result.status.value,
                    "document_type": result.document_type,
                    "payload": result.model_dump(mode="json"),
                }
                for role, result in document_results.items()
            },
            "document_extraction_errors": extraction_errors,
        }
        try:
            claim = self._persist_running_stage(
                claim,
                summary="证照抽取完成，正在执行一致性规则",
                skill_result=extraction_snapshot,
            )
        except OaReviewClaimLostError:
            return _claim_lost(task_id)
        except Exception:
            logger.exception("[OA自动审核][阶段保存失败] task_id=%s stage=extraction", task_id)
            return self._error_after_release(
                claim,
                task_id,
                "RESULT_STORE_UNAVAILABLE",
                "证照抽取阶段结果保存失败",
                retryable=True,
            )

        first = source_files[0]
        store_name = first.store_name or command.store_name or command.store_code
        oa_source = _oa_source_snapshot(
            first,
            source_files=source_files,
            stored_documents=stored_documents,
            selected_files=[],
            review_mode=review_mode,
        )
        if conflicting_roles:
            oa_source["document_extraction_errors"] = {
                role: "MULTIPLE_CONFLICTING_CANDIDATES"
                for role in sorted(conflicting_roles)
            }
        review_input = ReviewInput(
            supplier_name=store_name,
            supplier_credit_code="",
            declared_document_type="business_tobacco_consistency",
            source={
                "store_identifier": command.store_code,
                "requestid": command.requestid,
                "workflow_id": command.workflow_id,
                "oa": oa_source,
            },
            options={
                "review_mode": review_mode,
                "franchisee_name": command.franchisee_name,
                "business_license_result": document_results.get("business_license"),
                "franchisee_business_license_result": document_results.get(
                    "franchisee_business_license"
                ),
                "tobacco_license_result": document_results.get("tobacco_license"),
                "tobacco_license_fields": number_review.resolved_fields(tobacco_fields),
            },
        )
        input_context = ReviewInputContext(
            task_id=task_id,
            input=review_input,
            use_case_name=tobacco_license_consistency_review_use_case.name,
            use_case_version=tobacco_license_consistency_review_use_case.version,
            ruleset_version=tobacco_license_consistency_review_use_case.ruleset_version,
        )
        try:
            logger.info(
                "[OA自动审核][规则校验开始] task_id=%s requestid=%s",
                task_id,
                command.requestid,
            )
            result = tobacco_license_consistency_review_use_case.review(input_context)
            logger.info(
                "[OA自动审核][规则校验完成] task_id=%s requestid=%s status=%s",
                task_id,
                command.requestid,
                result.status.value,
            )
            claim = self._persist_running_stage(
                claim,
                summary="一致性规则完成，正在保存最终审核结果",
                skill_result={
                    "business_license_fields": result.skill_result.get("business_license_fields", {}),
                    "holder_business_license_fields": result.skill_result.get("holder_business_license_fields", {}),
                    "franchisee_business_license_fields": result.skill_result.get("franchisee_business_license_fields", {}),
                    "tobacco_license_fields": result.skill_result.get("tobacco_license_fields", {}),
                    "comparison": result.skill_result.get("comparison", {}),
                    "source_evidence": result.skill_result.get("source_evidence", {}),
                    "extracted_fields": result.skill_result.get("extracted_fields", {}),
                    "normalized_fields": result.skill_result.get("normalized_fields", {}),
                    "rule_results": [rule.model_dump(mode="json") for rule in result.rule_results],
                },
            )
            if rpa_result is not None:
                result.skill_result["rpa_verification"] = rpa_result.skill_result["rpa_verification"]
                result.audit_events = [*rpa_result.audit_events, *result.audit_events]
            result.skill_result["license_no_review"] = number_review.model_dump(mode="json")
            result = result.model_copy(
                update={
                    "skill_result": {
                        **(result.skill_result or {}),
                        "oa_claim": (claim.skill_result or {}).get("oa_claim", {}),
                    }
                }
            )
            if not self._repository.complete_claim(claim, result):
                return _claim_lost(task_id)
            logger.info(
                "[OA自动审核][结果保存完成] task_id=%s requestid=%s",
                task_id,
                command.requestid,
            )
        except OaReviewClaimLostError:
            return _claim_lost(task_id)
        except Exception:
            logger.exception(
                "[OA自动审核][审核执行失败] task_id=%s requestid=%s",
                task_id,
                command.requestid,
            )
            if rpa_started:
                return _error(
                    task_id,
                    "RESULT_STORE_UNAVAILABLE",
                    "官网验真已执行，但最终结果保存失败，需人工处理",
                    retryable=False,
                )
            return self._error_after_release(
                claim,
                task_id,
                "AUTO_REVIEW_FAILED",
                "自动审核执行或保存失败",
                retryable=True,
            )
        return OaAutoReviewOutcome(task_id=task_id, result=result)

    def _existing_outcome(
        self,
        task_id: str,
        existing: ReviewResult,
    ) -> OaAutoReviewOutcome | None:
        if existing.status != ReviewStatus.RUNNING:
            return OaAutoReviewOutcome(task_id=task_id, result=existing)
        updated_at = existing.updated_at
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - updated_at > OA_CLAIM_TIMEOUT:
            return self._error_after_release(
                existing,
                task_id,
                "AUTO_REVIEW_TIMEOUT",
                "自动审核超过处理时限，已转为失败并允许重试",
                retryable=True,
            )
        return _error(
            task_id,
            "REVIEW_IN_PROGRESS",
            "自动审核正在执行，请稍后轮询",
            retryable=True,
        )

    def _error_after_release(
        self,
        claim: ReviewResult,
        task_id: str,
        code: str,
        message: str,
        *,
        retryable: bool,
        details: Any = None,
    ) -> OaAutoReviewOutcome:
        failure = claim.model_copy(
            update={
                "status": ReviewStatus.FAILED,
                "risk_level": RiskLevel.HIGH,
                "needs_manual_review": True,
                "summary": message,
                "manual_review": ManualReview(
                    status=ManualReviewStatus.PENDING,
                    reasons=[message],
                ),
                "audit_events": [
                    *claim.audit_events,
                    AuditEvent(
                        event_type="tobacco_license.oa.failed",
                        message=message,
                        occurred_at=datetime.now(timezone.utc),
                        details={"code": code, "retryable": retryable, "details": details},
                    ),
                ],
                "updated_at": datetime.now(timezone.utc),
                "skill_result": {
                    **(claim.skill_result if isinstance(claim.skill_result, dict) else {}),
                    "oa_error": {
                        "code": code,
                        "message": message,
                        "retryable": retryable,
                        "details": details,
                    },
                },
            }
        )
        try:
            completed = self._repository.complete_claim(claim, failure)
        except Exception:
            if isinstance(claim.skill_result, dict) and claim.skill_result.get("rpa_verification"):
                return _error(
                    task_id,
                    "RESULT_STORE_UNAVAILABLE",
                    "官网验真已执行，但审核异常结果保存失败，需人工处理",
                    retryable=False,
                )
            try:
                self._repository.release_claim(claim)
            except Exception:
                pass
            return _error(
                task_id,
                "RESULT_STORE_UNAVAILABLE",
                "审核结果存储不可用",
                retryable=True,
            )
        if not completed:
            return _claim_lost(task_id)
        return _error(
            task_id,
            code,
            message,
            retryable=retryable,
            details=details,
        )

    def _persist_running_stage(
        self,
        claim: ReviewResult,
        *,
        summary: str,
        skill_result: dict[str, Any],
    ) -> ReviewResult:
        stage = claim.model_copy(
            update={
                "summary": summary,
                "updated_at": datetime.now(timezone.utc),
                "skill_result": {
                    **(claim.skill_result if isinstance(claim.skill_result, dict) else {}),
                    **skill_result,
                },
            }
        )
        if not self._repository.advance_claim(claim, stage):
            raise OaReviewClaimLostError(claim.task_id)
        return stage


def oa_auto_review_task_id(
    workflow_id: int,
    requestid: int,
    submission_version: int = 1,
) -> str:
    base_task_id = f"tc-oa-{workflow_id}-{requestid}"
    if submission_version == 1:
        return base_task_id
    return f"{base_task_id}-s{submission_version}"


def resolve_oa_store_mode(source_files: list[TobaccoLicenseSourceFile]) -> str:
    values = {(source.mdms, source.mdms1) for source in source_files}
    presence_patterns = {
        (source.mdms is not None, source.mdms1 is not None)
        for source in source_files
    }
    if len(presence_patterns) != 1:
        raise OaStoreModeError(
            "OA_STORE_MODE_INCONSISTENT",
            "OA 来源记录中的门店模式字段不一致，无法自动审核",
            details={
                "field_names": ["mdms", "mdms1"],
                "values": [
                    {"mdms": mdms, "mdms1": mdms1}
                    for mdms, mdms1 in sorted(
                        values,
                        key=lambda item: (str(item[0]), str(item[1])),
                    )
                ],
            },
        )

    mdms_present, mdms1_present = next(iter(presence_patterns))
    mdms = source_files[0].mdms
    mdms1 = source_files[0].mdms1
    details = {"mdms": mdms, "mdms1": mdms1}
    if not mdms_present and not mdms1_present:
        raise OaStoreModeError(
            "OA_STORE_MODE_MISSING",
            "OA 来源记录未填写单店或店中店模式，无法自动审核",
            details=details,
        )
    if mdms_present and mdms1_present:
        raise OaStoreModeError(
            "OA_STORE_MODE_CONFLICT",
            "OA 来源记录同时填写了单店和店中店模式，无法自动审核",
            details=details,
        )

    return "standard" if mdms_present else "store_in_store"


def _claim_lost(task_id: str) -> OaAutoReviewOutcome:
    return _error(
        task_id,
        "REVIEW_CLAIM_LOST",
        "自动审核任务占位已失效，结果未写入",
        retryable=False,
    )


def _claim_result(task_id: str, command: OaAutoReviewCommand) -> ReviewResult:
    now = datetime.now(timezone.utc)
    return ReviewResult(
        task_id=task_id,
        use_case_name="tobacco_license_consistency_review",
        use_case_version="v1",
        skill_name="tobacco_license_consistency_review",
        skill_version="v1",
        ruleset_version="tobacco-license-consistency-rules-v1",
        document_type="business_tobacco_consistency",
        status=ReviewStatus.RUNNING,
        risk_level=RiskLevel.NONE,
        needs_manual_review=False,
        summary="OA 自动审核执行中",
        manual_review=ManualReview(status=ManualReviewStatus.NOT_REQUIRED),
        created_at=now,
        updated_at=now,
        skill_result={
            "oa_claim": {
                "claim_token": uuid4().hex,
                "requestid": command.requestid,
                "workflow_id": command.workflow_id,
                "submission_version": command.submission_version,
                "submission_log_id": command.submission_log_id,
                "store_code": command.store_code,
            }
        },
    )


def _error(
    task_id: str,
    code: str,
    message: str,
    *,
    retryable: bool,
    details: Any = None,
) -> OaAutoReviewOutcome:
    return OaAutoReviewOutcome(
        task_id=task_id,
        error=OaAutoReviewError(
            code=code,
            message=message,
            retryable=retryable,
            details=details,
        ),
    )


def _oa_source_snapshot(
    first,
    *,
    source_files: list,
    stored_documents: list,
    selected_files: list[dict[str, Any]],
    review_mode: str | None = None,
) -> dict[str, Any]:
    attachments = []
    stored_docids = set()
    for document in stored_documents:
        stored_docids.add(document.source.docid)
        for stored_file in document.files:
            attachments.append(
                {
                    "document_role": document.source.document_role,
                    "docid": document.source.docid,
                    "doc_subject": document.source.doc_subject,
                    "file_name": stored_file.file_name,
                    "relative_path": stored_file.relative_path,
                }
            )
    for source_file in source_files:
        if source_file.docid in stored_docids:
            continue
        attachments.append(
            {
                "document_role": source_file.document_role,
                "docid": source_file.docid,
                "doc_subject": source_file.doc_subject,
                "file_name": source_file.real_filename or source_file.docimage_filename,
                "relative_path": None,
            }
        )
    attachments.extend(
        {
            "document_role": "selected_attachment",
            "file_name": item.get("file_name"),
            "relative_path": item.get("relative_path"),
        }
        for item in selected_files
        if item.get("relative_path")
    )
    deduplicated = []
    seen = set()
    for attachment in attachments:
        key = (
            attachment.get("docid"),
            attachment.get("file_name"),
            attachment.get("relative_path"),
        )
        if key not in seen:
            seen.add(key)
            deduplicated.append(attachment)
    return {
        "requestid": first.requestid,
        "workflow_id": first.workflow_id,
        "store_code": first.store_code,
        "request_name": first.request_name,
        "business_license_legal_person": first.business_license_legal_person,
        "store_address": first.store_address,
        "valid_from": first.valid_from,
        "valid_to": first.valid_to,
        "summary_title": first.summary_title,
        "content_summary": first.content_summary,
        "created_date": first.created_date,
        "created_time": first.created_time,
        "request_status": first.request_status,
        "mdms": first.mdms,
        "mdms1": first.mdms1,
        "review_mode": review_mode,
        "review_mode_source": "oa_mysql_fields" if review_mode else None,
        "attachments": deduplicated,
    }
