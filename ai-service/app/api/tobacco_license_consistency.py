import base64
import logging
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api.auth import require_manual_review_user, require_oa_token, require_web_console_user
from app.core.config import settings
from app.integrations.mysql_client import MySqlFetchClient, mysql_settings_from_env
from app.integrations.oa_user_identity import (
    OaUserIdentityError,
    OaUserIdentityResolver,
    create_oa_user_identity_resolver,
)
from app.integrations.starrocks.tobacco_license_sources import (
    OA_MYSQL_TOBACCO_SOURCE_TABLES,
    SqlFetchClient,
    build_pending_stores_sql,
    fetch_latest_oa_review_submission,
    fetch_pending_stores,
    fetch_latest_tobacco_license_source_files,
    TobaccoLicenseSourceTaskError,
)
from app.models import (
    ReviewInput,
    ReviewInputContext,
    ReviewResult,
    ReviewStatus,
)
from app.models.rpa import normalize_screenshot_value
from app.repositories import build_review_result_repository_from_env
from app.repositories.review_result_repository import (
    ManualReviewAlreadyCompleted,
    ManualReviewMutation,
)
from app.services.review_service import ReviewService
from app.services.oa_callback_retry import OaCallbackRetryBudget, callback_retry_budget
from app.services.oa_auto_review_callback import (
    HttpOaAutoReviewCallbackClient,
    OaAutoReviewCallbackDelivery,
    OaAutoReviewCallbackClient,
    OaAutoReviewCallbackPayload,
)
from app.services.oa_workflow_action import HttpOaWorkflowActionClient
from app.services.oa_tobacco_auto_review import (
    OaAutoReviewCommand,
    OaAutoReviewOutcome,
    OaTobaccoAutoReviewService,
    _oa_source_snapshot,
    oa_auto_review_task_id,
)
from app.services.tobacco_consistency_extraction import (
    extract_consistency_document_results,
    extract_tobacco_candidates,
    resolved_consistency_fields,
)
from app.services.tobacco_consistency_presentation import (
    tobacco_consistency_action_text,
    tobacco_consistency_pass_reason_text,
    tobacco_consistency_public_message,
    tobacco_consistency_rule_suggestion,
    with_tobacco_consistency_suggestion,
)
from app.services.tobacco_license_files import (
    TobaccoLicenseFileStore,
    TobaccoLicenseFileStoreError,
)
from app.services.tobacco_rpa_verification import (
    execute_tobacco_rpa_verification,
    run_tobacco_rpa_precheck,
)
from app.services.tobacco_review_cache import save_tobacco_report
from app.use_cases.tobacco_license_consistency_review import (
    tobacco_license_consistency_review_use_case,
)
from app.workflows.tobacco_license_consistency_review.decision import (
    FIELD_MISMATCH_REJECTION_THRESHOLD,
    oa_field_differences,
    oa_review_decision,
)


router = APIRouter(
    prefix="/api/v1/tobacco-license-consistency",
    tags=["tobacco-license-consistency"],
)
logger = logging.getLogger(__name__)
REQUIRED_CONSISTENCY_DOCUMENT_ROLES = frozenset(
    {"business_license", "tobacco_license"}
)
_OA_RPA_SCREENSHOT_TIMEOUT_SECONDS = 10.0
_OA_RPA_SCREENSHOT_MAX_BYTES = 10 * 1024 * 1024


def _comparison_verdict(
    rules: list[Any], code_fragment: str, expected: Any, actual: Any
) -> str:
    failed = any(
        not getattr(rule, "passed", False) and code_fragment in str(getattr(rule, "rule_code", ""))
        for rule in rules
    )
    if failed:
        return "不匹配"
    if not str(expected or "").strip() or not str(actual or "").strip():
        return "待校验"
    return "匹配"


def _missing_required_document_roles(source_files: list[Any]) -> list[str]:
    available_roles = {
        source.document_role
        for source in source_files
        if source.document_role in REQUIRED_CONSISTENCY_DOCUMENT_ROLES
    }
    return sorted(REQUIRED_CONSISTENCY_DOCUMENT_ROLES - available_roles)


class CreateConsistencyReviewRequest(BaseModel):
    store_identifier: str
    review_mode: Literal["standard", "store_in_store"] = "standard"
    franchisee_name: str | None = None
    business_license_fields: dict[str, Any] = Field(default_factory=dict)
    franchisee_business_license_fields: dict[str, Any] = Field(default_factory=dict)
    tobacco_license_fields: dict[str, Any] = Field(default_factory=dict)
    store_in_store: dict[str, Any] = Field(default_factory=dict)
    selected_files: list[dict[str, Any]] = Field(default_factory=list)


class TobaccoManualReviewRequest(BaseModel):
    decision: Literal["APPROVE", "REJECT", "REQUEST_MORE_INFO"]
    comment: str = ""

    @model_validator(mode="after")
    def require_reason_for_negative_decisions(self):
        self.comment = self.comment.strip()
        if self.decision in {"REJECT", "REQUEST_MORE_INFO"} and not self.comment:
            raise ValueError("驳回或要求补件时必须填写处理说明")
        return self


class BatchConsistencyReviewRequest(BaseModel):
    store_identifiers: list[str] = Field(min_length=1, max_length=20)


class OaAutoReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requestid: int = Field(gt=0)
    store_code: str = Field(min_length=1, max_length=128)
    store_name: str | None = Field(default=None, max_length=256)
    franchisee_name: str | None = Field(default=None, max_length=256)
    workflow_id: int = Field(gt=0)
    submission_version: int | None = Field(default=None, gt=0)
    callback_url: str | None = None

    @field_validator("store_code")
    @classmethod
    def strip_store_code(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("store_code must not be blank")
        return value.strip()

    @field_validator("callback_url")
    @classmethod
    def allow_only_empty_legacy_callback(cls, value: str | None) -> None:
        if value is not None and value.strip():
            raise ValueError("callback_url is not supported")
        return None


def get_oa_source_sql_client() -> SqlFetchClient:
    return MySqlFetchClient(
        mysql_settings_from_env("OA_SOURCE_MYSQL"),
        source_tables=OA_MYSQL_TOBACCO_SOURCE_TABLES,
    )


# Backward-compatible dependency name; this now points to OA ecology MySQL.
get_starrocks_sql_client = get_oa_source_sql_client


def get_file_store() -> TobaccoLicenseFileStore:
    return TobaccoLicenseFileStore()


def get_review_repository():
    return build_review_result_repository_from_env()


def get_document_review_service(
    repository=Depends(get_review_repository),
) -> ReviewService:
    return ReviewService(repository=repository)


def get_oa_auto_review_callback_client() -> OaAutoReviewCallbackClient:
    configuration_error = _oa_callback_configuration_error()
    if configuration_error is not None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": configuration_error[0],
                "message": configuration_error[1],
            },
        )
    return HttpOaAutoReviewCallbackClient(
        settings.oa_auto_review_callback_url,
        callback_token=settings.oa_auto_review_callback_token,
    )


def get_oa_manual_review_callback_client() -> OaAutoReviewCallbackClient | None:
    """Robot-result delivery, including explicit retries of automatic reviews."""
    if _oa_callback_configuration_error() is not None:
        return None
    return HttpOaAutoReviewCallbackClient(
        settings.oa_auto_review_callback_url,
        callback_token=settings.oa_auto_review_callback_token,
    )


@lru_cache(maxsize=4)
def _workflow_action_client(base_url: str, app_id: str, public_key: str, secret: str) -> HttpOaWorkflowActionClient:
    return HttpOaWorkflowActionClient(
        base_url,
        app_id=app_id,
        server_public_key=public_key,
        server_secret=secret,
    )


def get_oa_manual_workflow_client() -> OaAutoReviewCallbackClient | None:
    values = (
        settings.oa_base_url,
        settings.oa_appid,
        settings.oa_spk,
        settings.oa_secret,
    )
    if not all(value.strip() for value in values):
        return None
    try:
        return _workflow_action_client(*values)
    except ValueError:
        return None


def _oa_callback_configuration_error() -> tuple[str, str] | None:
    if not settings.oa_auto_review_callback_url.strip():
        return ("OA_CALLBACK_NOT_CONFIGURED", "OA 审核结果回调地址未配置")
    return None


@router.get("/pending-stores")
def list_pending_stores(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _current_user: dict[str, Any] = Depends(require_web_console_user),
    sql_client: SqlFetchClient = Depends(get_oa_source_sql_client),
) -> dict[str, Any]:
    """返回有待处理 OA 烟草证提交流程的门店列表"""
    try:
        rows = fetch_pending_stores(
            sql_client,
            sql=build_pending_stores_sql(page=page, page_size=page_size + 1),
        )
        stores = rows[:page_size]
    except TobaccoLicenseSourceTaskError as error:
        raise HTTPException(
            status_code=400,
            detail={
                "code": error.code,
                "message": str(error),
            },
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "OA_SOURCE_UNAVAILABLE",
                "message": f"OA ecology 来源库不可用，无法获取待处理列表: {error}",
            },
        ) from error

    return {
        "stores": stores,
        "page": page,
        "page_size": page_size,
        "has_more": len(rows) > page_size,
    }


@router.post("/reviews")
def create_consistency_review(
    request: CreateConsistencyReviewRequest,
    _current_user: dict[str, Any] = Depends(require_web_console_user),
    sql_client: SqlFetchClient = Depends(get_oa_source_sql_client),
    file_store: TobaccoLicenseFileStore = Depends(get_file_store),
    repository=Depends(get_review_repository),
    document_review_service: ReviewService = Depends(get_document_review_service),
) -> dict[str, Any]:
    """获取门店来源文件并触发营业执照与烟草证一致性比对"""
    store_identifier = request.store_identifier.strip()
    if not store_identifier:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "STORE_IDENTIFIER_EMPTY",
                "message": "门店标识不能为空",
            },
        )

    # 1. 查询 StarRocks 获取来源文件
    try:
        source_files = fetch_latest_tobacco_license_source_files(
            sql_client,
            store_identifier,
        )
    except TobaccoLicenseSourceTaskError as error:
        raise HTTPException(
            status_code=400,
            detail={
                "code": error.code,
                "message": str(error),
                "store_identifier": store_identifier,
            },
        ) from error

    if not source_files:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "SOURCE_RECORD_NOT_FOUND",
                "message": "未找到该门店的烟草证来源记录",
                "store_identifier": store_identifier,
            },
        )

    required_roles = REQUIRED_CONSISTENCY_DOCUMENT_ROLES
    missing_roles = _missing_required_document_roles(source_files)
    if missing_roles:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "REQUIRED_DOCUMENT_ATTACHMENT_MISSING",
                "message": "两证一致性审核必须同时提供营业执照和烟草证原件",
                "missing_roles": missing_roles,
                "store_identifier": store_identifier,
            },
        )

    # 2. 证照字段必须来自文件抽取或人工确认，不能用 OA 门店名称伪造。
    first = source_files[0]
    store_name = first.store_name or first.store_code or store_identifier
    business_fields = dict(request.business_license_fields)
    tobacco_fields = dict(request.tobacco_license_fields)

    # 3. 尝试存储来源文件（可能因为 NAS 不可用而失败，但不阻断流程）
    stored_documents = []
    try:
        stored_documents = file_store.store_source_files(source_files)
    except TobaccoLicenseFileStoreError as error:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "REQUIRED_DOCUMENT_ATTACHMENT_UNAVAILABLE",
                "message": "两证原件未能完整落盘，不能跳过附件继续审核",
                "source_path": error.source_path,
                "store_identifier": store_identifier,
            },
        ) from error

    stored_roles = {
        document.source.document_role
        for document in stored_documents
        if document.files and document.source.document_role in required_roles
    }
    missing_stored_roles = sorted(required_roles - stored_roles)
    if missing_stored_roles:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "REQUIRED_DOCUMENT_ATTACHMENT_UNAVAILABLE",
                "message": "两证原件未能完整落盘，不能跳过附件继续审核",
                "missing_roles": missing_stored_roles,
                "store_identifier": store_identifier,
            },
        )

    task_id = _generate_task_id(store_identifier)
    oa_source = _oa_source_snapshot(
        first, source_files=source_files, stored_documents=stored_documents,
        selected_files=request.selected_files,
    )
    precheck_context = ReviewInputContext(
        task_id=task_id,
        input=ReviewInput(
            supplier_name=store_name,
            supplier_credit_code="",
            declared_document_type="business_tobacco_consistency",
            source={"store_identifier": store_identifier, "requestid": first.requestid, "oa": oa_source},
            options={"review_mode": request.review_mode},
        ),
        use_case_name=tobacco_license_consistency_review_use_case.name,
        use_case_version=tobacco_license_consistency_review_use_case.version,
        ruleset_version=tobacco_license_consistency_review_use_case.ruleset_version,
    )
    document_results, extraction_errors, number_review = extract_tobacco_candidates(
        stored_documents, review_service=document_review_service,
        store_identifier=store_identifier, confirmed_fields=request.tobacco_license_fields,
    )
    rpa_result = None
    if not extraction_errors:
        rpa_result = run_tobacco_rpa_precheck(
            input_context=precheck_context,
            tobacco_result=document_results.get("tobacco_license"),
            verify=execute_tobacco_rpa_verification,
            confirmed_fields=request.tobacco_license_fields,
            review=number_review,
        )
    consistency_skipped = bool(rpa_result and rpa_result.skill_result["consistency_skipped"])
    if not consistency_skipped:
        document_results, business_errors = extract_consistency_document_results(
            [doc for doc in stored_documents if doc.source.document_role != "tobacco_license"],
            review_service=document_review_service,
            store_identifier=store_identifier,
            initial_results=document_results,
        )
        extraction_errors.update(business_errors)

    business_fields = resolved_consistency_fields(
        document_results.get("business_license"),
        request.business_license_fields,
    )
    tobacco_fields = resolved_consistency_fields(
        document_results.get("tobacco_license"),
        request.tobacco_license_fields,
    )
    tobacco_fields = number_review.resolved_fields(tobacco_fields)
    franchisee_business_fields = resolved_consistency_fields(
        document_results.get("franchisee_business_license"),
        request.franchisee_business_license_fields,
    )
    oa_source = _oa_source_snapshot(
        first,
        source_files=source_files,
        stored_documents=stored_documents,
        selected_files=request.selected_files,
    )
    oa_source["document_extraction"] = {
        role: {
            "task_id": result.task_id,
            "status": result.status.value,
            "document_type": result.document_type,
        }
        for role, result in document_results.items()
    }
    if extraction_errors:
        oa_source["document_extraction_errors"] = extraction_errors

    # 4. 构建输入并执行一致性比对
    review_input = ReviewInput(
        supplier_name=store_name,
        supplier_credit_code="",
        declared_document_type="business_tobacco_consistency",
        source={
            "store_identifier": store_identifier,
            "requestid": first.requestid,
            "oa": oa_source,
        },
        options={
            "review_mode": request.review_mode,
            "franchisee_name": request.franchisee_name,
            "business_license_fields": business_fields,
            "holder_business_license_fields": business_fields,
            "franchisee_business_license_fields": franchisee_business_fields,
            "tobacco_license_fields": tobacco_fields,
            "business_license_result": document_results.get("business_license"),
            "franchisee_business_license_result": document_results.get(
                "franchisee_business_license"
            ),
            "tobacco_license_result": document_results.get("tobacco_license"),
            "store_in_store": request.store_in_store,
            "selected_files": request.selected_files,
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
        result = (
            rpa_result if consistency_skipped
            else tobacco_license_consistency_review_use_case.review(input_context)
        )
        if rpa_result is not None and not consistency_skipped:
            result.skill_result["rpa_verification"] = rpa_result.skill_result["rpa_verification"]
            result.audit_events = [*rpa_result.audit_events, *result.audit_events]
        result.skill_result["license_no_review"] = number_review.model_dump(mode="json")
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "CONSISTENCY_REVIEW_FAILED",
                "message": f"一致性比对执行失败: {error}",
            },
        ) from error

    # 5. 从实际执行的规则中提取结论；前置验真短路时不伪造比对结果。
    decision = oa_review_decision(result)
    rule_results = result.rule_results or []
    unmatched = [r.rule_name for r in rule_results if not r.passed]
    has_validity_issue = any(not r.passed and "VALIDITY" in (r.rule_code or "") for r in rule_results)

    report = {
        "id": result.task_id,
        "company_name": store_name,
        "review_mode": request.review_mode,
        "overall_result": {"pass": "通过", "reject": "不通过", "manual_review": "待校验", "exception": "异常"}[decision],
        "compare_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "unmatched_fields": unmatched,
        "name_match": _comparison_verdict(
            rule_results,
            "SUBJECT_NAME",
            business_fields.get("subject_name"),
            tobacco_fields.get("subject_name"),
        ),
        "address_match": _comparison_verdict(
            rule_results,
            "ADDRESS",
            business_fields.get("business_address"),
            tobacco_fields.get("business_address"),
        ),
        "person_match": _comparison_verdict(
            rule_results,
            "PERSON",
            business_fields.get("legal_person"),
            tobacco_fields.get("legal_person"),
        ),
        "type_match": "未执行" if consistency_skipped else "正确",
        "validity_status": "未执行" if consistency_skipped else ("已过期" if has_validity_issue else "未过期"),
        "business_license_name": business_fields.get("subject_name"),
        "business_license_address": business_fields.get("business_address"),
        "business_license_person": business_fields.get("legal_person"),
        "franchisee_name": request.franchisee_name,
        "franchisee_business_license_name": franchisee_business_fields.get("subject_name"),
        "franchisee_business_license_address": franchisee_business_fields.get("business_address"),
        "tobacco_license_name": tobacco_fields.get("subject_name"),
        "tobacco_license_no": tobacco_fields.get("license_no"),
        "tobacco_license_address": tobacco_fields.get("business_address"),
        "tobacco_license_person": tobacco_fields.get("legal_person"),
        "comparison": dict(result.skill_result.get("comparison") or {}),
        "rule_results": [rule.model_dump(mode="json") for rule in rule_results],
        "needs_manual_review": result.needs_manual_review,
        "risk_level": result.risk_level.value,
        "source_request_id": first.requestid,
        "oa": oa_source,
        "license_no_review": result.skill_result.get("license_no_review"),
    }
    if consistency_skipped:
        for field in ("name_match", "address_match", "person_match"):
            report[field] = "未执行"
    report["consistency_skipped"] = consistency_skipped
    report["rpa_verification"] = result.skill_result.get("rpa_verification")
    # 6. 验真已在字段比对之前执行，这里只保存最终结果。
    try:
        repository.save(result)
    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail={"code": "RESULT_STORE_UNAVAILABLE", "message": "审核结果保存失败"},
        ) from error
    save_tobacco_report(report)
    return {
        "task_id": result.task_id,
        "summary": result.summary,
        "status": result.status.value,
        "risk_level": result.risk_level.value,
        "needs_manual_review": result.needs_manual_review,
        "report": report,
    }


def create_oa_auto_review(
    request: OaAutoReviewRequest,
    _oa_client: dict[str, str] = Depends(require_oa_token),
    sql_client: SqlFetchClient = Depends(get_oa_source_sql_client),
    file_store: TobaccoLicenseFileStore = Depends(get_file_store),
    repository=Depends(get_review_repository),
    document_review_service: ReviewService = Depends(get_document_review_service),
) -> dict[str, Any]:
    """按 OA 请求身份同步执行烟草证一致性自动审核。"""
    command = OaAutoReviewCommand(
        requestid=request.requestid,
        store_code=request.store_code,
        store_name=request.store_name,
        franchisee_name=request.franchisee_name,
        workflow_id=request.workflow_id,
        submission_version=request.submission_version or 1,
    )
    outcome = OaTobaccoAutoReviewService(
        sql_client=sql_client,
        file_store=file_store,
        repository=repository,
        document_review_service=document_review_service,
    ).review(
        command
    )
    return _oa_outcome_response(outcome)


@router.post("/oa-auto-review")
def submit_oa_auto_review(
    request: OaAutoReviewRequest,
    background_tasks: BackgroundTasks,
    _oa_client: dict[str, str] = Depends(require_oa_token),
    sql_client: SqlFetchClient = Depends(get_oa_source_sql_client),
    file_store: TobaccoLicenseFileStore = Depends(get_file_store),
    repository=Depends(get_review_repository),
    document_review_service: ReviewService = Depends(get_document_review_service),
    callback_client: OaAutoReviewCallbackClient = Depends(
        get_oa_auto_review_callback_client
    ),
) -> dict[str, Any]:
    """受理 OA 烟草证审核，并在后台完成后推送结果。"""
    command = _oa_auto_review_command(request, sql_client)
    task_id = oa_auto_review_task_id(
        command.workflow_id,
        command.requestid,
        command.submission_version,
    )
    background_tasks.add_task(
        _run_oa_auto_review_and_callback,
        command=command,
        review_service=OaTobaccoAutoReviewService(
            sql_client=sql_client,
            file_store=file_store,
            repository=repository,
            document_review_service=document_review_service,
        ),
        callback_client=callback_client,
        repository=repository,
    )
    return {
        "code": 0,
        "message": "accepted",
        "data": {
            "status": "processing",
            "task_id": task_id,
            "workflow_id": command.workflow_id,
            "submission_version": command.submission_version,
        },
    }


def _oa_auto_review_command(
    request: OaAutoReviewRequest,
    sql_client: SqlFetchClient,
) -> OaAutoReviewCommand:
    submission_version = request.submission_version
    submission_log_id = None
    if submission_version is None:
        try:
            submission = fetch_latest_oa_review_submission(
                sql_client,
                request.requestid,
                workflow_id=request.workflow_id,
            )
        except Exception as error:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "OA_SUBMISSION_IDENTITY_UNAVAILABLE",
                    "message": "OA 提交记录查询失败，请稍后重试",
                },
            ) from error
        if submission is None:
            submission_version = 1
        else:
            submission_version = submission.submission_version
            submission_log_id = submission.submission_log_id

    return OaAutoReviewCommand(
        requestid=request.requestid,
        store_code=request.store_code,
        store_name=request.store_name,
        franchisee_name=request.franchisee_name,
        workflow_id=request.workflow_id,
        submission_version=submission_version,
        submission_log_id=submission_log_id,
    )


def _run_oa_auto_review_and_callback(
    *,
    command: OaAutoReviewCommand,
    review_service: OaTobaccoAutoReviewService,
    callback_client: OaAutoReviewCallbackClient,
    repository,
) -> None:
    task_id = oa_auto_review_task_id(
        command.workflow_id,
        command.requestid,
        command.submission_version,
    )
    try:
        outcome = review_service.review(command)
        if outcome.error is not None and outcome.error.code in {
            "REVIEW_IN_PROGRESS",
            "REVIEW_CLAIM_LOST",
        }:
            logger.info(
                "OA 自动审核任务已由其他执行者处理: task_id=%s code=%s",
                task_id,
                outcome.error.code,
            )
            return
        result = _oa_callback_outcome_response(outcome)
    except Exception:
        logger.exception("OA 自动审核后台执行失败: task_id=%s", task_id)
        result = _oa_exception_response(
            task_id,
            "AUTO_REVIEW_FAILED",
            "自动审核执行失败",
            retryable=True,
        )

    payload = OaAutoReviewCallbackPayload(
        workflow_id=command.workflow_id,
        requestid=command.requestid,
        submission_version=command.submission_version,
        store_code=command.store_code,
        result=result,
    )
    persisted = repository.get_by_task_id(task_id)
    if persisted is None:
        logger.error("OA 回调未发送，审核结果尚未持久化: task_id=%s", task_id)
        return
    _, callback_error = _deliver_and_record_oa_callback(
        repository=repository,
        result=persisted,
        callback_client=callback_client,
        callback_payload=payload,
        trigger="auto_review",
    )
    if callback_error is not None:
        logger.error("OA 审核结果回调失败: task_id=%s error=%s", task_id, callback_error)


@router.post("/reviews/batch")
def create_consistency_reviews_batch(
    request: BatchConsistencyReviewRequest,
    current_user: dict[str, Any] = Depends(require_web_console_user),
    sql_client: SqlFetchClient = Depends(get_oa_source_sql_client),
    file_store: TobaccoLicenseFileStore = Depends(get_file_store),
    repository=Depends(get_review_repository),
) -> dict[str, Any]:
    """Submit selected OA stores as one batch and return each review outcome."""
    store_identifiers = list(dict.fromkeys(
        identifier.strip()
        for identifier in request.store_identifiers
        if identifier and identifier.strip()
    ))
    if not store_identifiers:
        raise HTTPException(status_code=400, detail={"code": "STORE_IDENTIFIERS_EMPTY", "message": "请至少选择一条待处理申请"})

    items: list[dict[str, Any]] = []
    for store_identifier in store_identifiers:
        payload = {"store_identifier": store_identifier}
        try:
            result = create_consistency_review(
                request=CreateConsistencyReviewRequest(**payload),
                _current_user=current_user,
                sql_client=sql_client,
                file_store=file_store,
                repository=repository,
                document_review_service=ReviewService(repository=repository),
            )
            items.append({
                "store_identifier": store_identifier,
                "status": "completed",
                "task_id": result["task_id"],
                "report": result["report"],
            })
        except HTTPException as error:
            items.append({
                "store_identifier": store_identifier,
                "status": "failed",
                "error": error.detail,
            })
        except Exception as error:
            items.append({
                "store_identifier": store_identifier,
                "status": "failed",
                "error": {"code": "BATCH_REVIEW_FAILED", "message": str(error)},
            })
    return {
        "total": len(items),
        "completed": sum(item["status"] == "completed" for item in items),
        "failed": sum(item["status"] == "failed" for item in items),
        "items": items,
    }


@router.post("/reviews/{task_id}/manual-review")
def manual_review_consistency_result(
    task_id: str,
    request: TobaccoManualReviewRequest,
    _current_user: dict[str, Any] = Depends(require_manual_review_user),
    repository=Depends(get_review_repository),
    callback_client: OaAutoReviewCallbackClient | None = Depends(
        get_oa_manual_workflow_client
    ),
    identity_resolver: OaUserIdentityResolver = Depends(create_oa_user_identity_resolver),
) -> dict[str, Any]:
    decision = {
        "APPROVE": "approved",
        "REJECT": "rejected",
        "REQUEST_MORE_INFO": "request_more_info",
    }[request.decision]
    reviewer_id = str(
        _current_user.get("external_id") or _current_user.get("username") or "web-reviewer"
    )
    reviewer_name = str(
        _current_user.get("display_name") or _current_user.get("username") or ""
    )
    existing = repository.get_by_task_id(task_id)
    if existing is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "REVIEW_NOT_FOUND", "message": "比对报告不存在"},
        )
    identity_fields: dict[str, int] = {}
    if (
        isinstance((existing.skill_result or {}).get("oa_claim"), dict)
        and existing.manual_review.status.value != "COMPLETED"
    ):
        claim = existing.skill_result["oa_claim"]
        try:
            valid_claim = (
                int(claim.get("workflow_id") or 0) > 0
                and int(claim.get("requestid") or 0) > 0
                and int(claim.get("submission_version") or 1) > 0
                and bool(str(claim.get("store_code") or "").strip())
            )
        except (TypeError, ValueError):
            valid_claim = False
        if not valid_claim:
            raise HTTPException(
                status_code=422,
                detail={"code": "OA_IDENTITY_MISSING", "message": "OA 流程标识不完整，请到 OA 处理"},
            )
        if callback_client is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "OA_WORKFLOW_AUTH_NOT_CONFIGURED",
                    "message": "OA 人工流程认证未配置，请到 OA 处理",
                },
            )
        if _current_user.get("provider") != "wecom" or not _current_user.get("external_id"):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "OA_WECOM_IDENTITY_REQUIRED",
                    "message": "请使用企业微信登录后处理 OA 审核任务",
                },
            )
        identity_fields["oa_user_id"] = _resolve_oa_user_id(identity_resolver, reviewer_id)
    try:
        mutation = repository.manual_review_qc_review(
            task_id=task_id,
            decision=decision,
            comment=request.comment.strip(),
            reviewer_id=reviewer_id,
            reviewer_username=reviewer_name,
            reviewed_at=datetime.now().astimezone(),
            **identity_fields,
        )
    except ManualReviewAlreadyCompleted as error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MANUAL_REVIEW_ALREADY_COMPLETED",
                "message": "该任务已经完成人工处置，不能修改原结论",
                "current_decision": error.current_decision,
            },
        ) from error
    if mutation is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "REVIEW_NOT_FOUND", "message": "比对报告不存在"},
        )
    idempotent = isinstance(mutation, ManualReviewMutation) and mutation.idempotent
    detail = mutation if not isinstance(mutation, ManualReviewMutation) else None
    payload = repository.get_by_task_id(task_id)
    callback_state = None
    if idempotent and payload is not None:
        stored_skill_result = payload.skill_result if isinstance(payload.skill_result, dict) else {}
        callback_state = dict(stored_skill_result.get("oa_callback") or {}) or None
        if callback_state is None:
            history = list(stored_skill_result.get("oa_callback_history") or [])
            if history and isinstance(history[-1], dict):
                callback_state = dict(history[-1])
    if payload is not None and not idempotent:
        callback_payload = _manual_oa_callback_payload(payload)
        if callback_payload is not None:
            if callback_client is None:
                callback_state = _record_oa_callback_configuration_failure(
                    repository=repository,
                    result=payload,
                    callback_payload=callback_payload,
                    trigger="manual_review",
                )
            else:
                callback_state, callback_error = _deliver_and_record_oa_callback(
                    repository=repository,
                    result=payload,
                    callback_client=callback_client,
                    callback_payload=callback_payload,
                    trigger="manual_review",
                )
                if callback_error is not None:
                    logger.error(
                        "OA 人工审核结果回调失败: task_id=%s error=%s",
                        task_id,
                        callback_error,
                    )
    return {
        "report": detail or repository.get_qc_review_detail(task_id),
        "payload": payload.model_dump(mode="json") if payload is not None else None,
        "oa_callback": callback_state,
        "idempotent": idempotent,
    }


@router.post("/reviews/{task_id}/oa-callback")
def retry_oa_review_callback(
    task_id: str,
    _current_user: dict[str, Any] = Depends(require_manual_review_user),
    repository=Depends(get_review_repository),
    callback_client: OaAutoReviewCallbackClient | None = Depends(
        get_oa_manual_review_callback_client
    ),
) -> dict[str, Any]:
    payload = repository.get_by_task_id(task_id)
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "REVIEW_NOT_FOUND", "message": "比对结果不存在"},
        )
    if payload.manual_review.status.value == "COMPLETED":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OA_MANUAL_ACTION_NOT_REPLAYABLE",
                "message": "人工审批或退回不能作为机器人回调重试，请到 OA 核对并处理",
            },
        )
    skill_result = payload.skill_result if isinstance(payload.skill_result, dict) else {}
    if not isinstance(skill_result.get("oa_claim"), dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "OA_IDENTITY_MISSING", "message": "该任务不是可回调的 OA 审核任务"},
        )
    callback_payload, _ = _stored_oa_callback_payload(payload)
    if callback_payload is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OA_CALLBACK_PAYLOAD_MISSING",
                "message": "没有可安全重试的已持久化 OA 回调载荷",
            },
        )
    callback_state = dict(skill_result.get("oa_callback") or {})
    if not callback_state:
        history = list(skill_result.get("oa_callback_history") or [])
        if history and isinstance(history[-1], dict):
            callback_state = dict(history[-1])
    if callback_state.get("business_accepted") is True:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OA_CALLBACK_ALREADY_ACCEPTED",
                "message": "OA 已接受该回调，不能重复重试",
            },
        )
    if not _callback_retryable(callback_state):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OA_CALLBACK_NOT_RETRYABLE",
                "message": "当前 OA 回调状态不允许手动重试",
            },
        )
    if callback_client is None:
        callback_state = _record_oa_callback_configuration_failure(
            repository=repository,
            result=payload,
            callback_payload=callback_payload,
            trigger="manual_retry",
            retry_operator={
                "user_id": str(
                    _current_user.get("external_id") or _current_user.get("username") or ""
                ),
                "name": str(
                    _current_user.get("display_name") or _current_user.get("username") or ""
                ),
            },
        )
        configuration_error = _oa_callback_configuration_error()
        raise HTTPException(
            status_code=503,
            detail={
                "code": configuration_error[0] if configuration_error else "OA_CALLBACK_NOT_CONFIGURED",
                "message": configuration_error[1] if configuration_error else "OA 回调配置不可用",
            },
        )
    callback_state, callback_error = _deliver_and_record_oa_callback(
        repository=repository,
        result=payload,
        callback_client=callback_client,
        callback_payload=callback_payload,
        trigger="manual_retry",
        retry_operator={
            "user_id": str(
                _current_user.get("external_id") or _current_user.get("username") or ""
            ),
            "name": str(
                _current_user.get("display_name") or _current_user.get("username") or ""
            ),
        },
    )
    if callback_error is not None:
        logger.error(
            "OA 审核结果手动回调失败: task_id=%s error=%s",
            task_id,
            callback_error,
        )
        raise HTTPException(
            status_code=502,
            detail={"code": "OA_CALLBACK_FAILED", "message": "OA 回调发送失败，请稍后重试"},
        ) from callback_error
    return {"status": "SENT", "task_id": task_id, "oa_callback": callback_state}


def _resolve_oa_user_id(resolver: OaUserIdentityResolver, wecom_user_id: str) -> int:
    try:
        return resolver.resolve(wecom_user_id).oa_user_id
    except OaUserIdentityError as error:
        messages = {
            "missing": "未找到当前审核人对应的 OA 账号，请核对企微账号与 OA 登录名",
            "ambiguous": "当前审核人匹配到多个 OA 账号，请先修正账号映射",
            "unavailable": "OA 账号查询暂不可用，请稍后重试",
        }
        raise HTTPException(
            status_code=503 if error.code == "unavailable" else 409,
            detail={
                "code": f"OA_USER_IDENTITY_{error.code.upper()}",
                "message": messages.get(error.code, messages["unavailable"]),
            },
        ) from error


def _manual_oa_callback_payload(payload: ReviewResult) -> OaAutoReviewCallbackPayload | None:
    """Build a final OA callback only for tasks claimed through the OA flow."""
    skill_result = payload.skill_result if isinstance(payload.skill_result, dict) else {}
    claim = skill_result.get("oa_claim")
    if not isinstance(claim, dict):
        return None
    try:
        workflow_id = int(claim.get("workflow_id") or 0)
        requestid = int(claim.get("requestid") or 0)
    except (TypeError, ValueError):
        return None
    store_code = str(claim.get("store_code") or "").strip()
    if workflow_id <= 0 or requestid <= 0 or not store_code:
        return None
    return OaAutoReviewCallbackPayload(
        workflow_id=workflow_id,
        requestid=requestid,
        submission_version=int(claim.get("submission_version") or 1),
        store_code=store_code,
        result=_oa_callback_response(payload),
    )


def _stored_oa_callback_payload(
    payload: ReviewResult,
) -> tuple[OaAutoReviewCallbackPayload | None, bool]:
    skill_result = payload.skill_result if isinstance(payload.skill_result, dict) else {}
    history = list(skill_result.get("oa_callback_history") or [])
    if not history:
        return None, False
    latest = history[-1]
    raw = latest.get("request_payload") if isinstance(latest, dict) else None
    if not isinstance(raw, dict):
        return None, False
    try:
        return OaAutoReviewCallbackPayload.model_validate(raw), False
    except Exception:
        return None, False


def _callback_retryable(state: dict[str, Any]) -> bool:
    return state.get("status") == "FAILED" or (
        state.get("status") == "SENT" and state.get("business_accepted") is not True
    )


def _record_oa_callback_configuration_failure(
    *,
    repository,
    result: ReviewResult,
    callback_payload: OaAutoReviewCallbackPayload,
    trigger: str,
    retry_operator: dict[str, str] | None = None,
) -> dict[str, Any]:
    configuration_error = _oa_callback_configuration_error()
    state = _oa_callback_state(
        "FAILED",
        error=(configuration_error[0] if configuration_error else "OA_CALLBACK_NOT_CONFIGURED"),
        trigger=trigger,
        request_payload=callback_payload,
        retry_operator=retry_operator,
    )
    _save_oa_callback_state(repository, result, state)
    return state


def _save_oa_callback_state(
    repository,
    payload: ReviewResult,
    callback_state: dict[str, Any],
    *,
    expected_callback: dict[str, Any] | None = None,
) -> bool:
    """Persist before sending; never turn a failed write into permission to send."""
    expected_manual_review = payload.manual_review.model_dump(mode="json")
    record_state = getattr(repository, "record_oa_callback_state", None)
    if callable(record_state):
        return record_state(
            payload.task_id, callback_state,
            expected_callback=expected_callback,
            expected_manual_review=expected_manual_review,
        ) is not None
    current = repository.get_by_task_id(payload.task_id)
    if current is None or current.manual_review.model_dump(mode="json") != expected_manual_review:
        return False
    skill_result = dict(current.skill_result or {})
    if expected_callback is not None and dict(skill_result.get("oa_callback") or {}) != expected_callback:
        return False
    history = list(skill_result.get("oa_callback_history") or [])
    history.append(callback_state)
    repository.save(current.model_copy(update={"skill_result": {
        **skill_result, "oa_callback": callback_state, "oa_callback_history": history[-50:],
    }}))
    return True


def _callback_matches_manual_review(result: ReviewResult, payload: OaAutoReviewCallbackPayload) -> bool:
    if result.manual_review.status.value != "COMPLETED":
        return True
    stored_manual = (payload.result.get("data") or {}).get("manual_review") or {}
    current_manual = result.manual_review.model_dump(mode="json")
    return all(stored_manual.get(key) == current_manual.get(key) for key in (
        "status", "action", "reviewed_at", "operator_user_id", "oa_user_id",
    ))


def _deliver_and_record_oa_callback(
    *,
    repository,
    result: ReviewResult,
    callback_client: OaAutoReviewCallbackClient,
    callback_payload: OaAutoReviewCallbackPayload,
    trigger: str,
    retry_operator: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Exception | None]:
    skill_result = dict(result.skill_result or {})
    expected = dict(skill_result.get("oa_callback") or {})
    if not _callback_matches_manual_review(result, callback_payload):
        return expected, RuntimeError("OA callback payload predates the current manual review")
    if trigger == "auto_review" and expected:
        return expected, RuntimeError("OA callback already has a persisted delivery cycle")
    if trigger == "manual_retry" and expected.get("status") == "PENDING":
        return expected, RuntimeError("OA callback delivery is already pending")
    budget = (
        callback_retry_budget(expected, list(skill_result.get("oa_callback_history") or []))
        if trigger == "recovery" else OaCallbackRetryBudget()
    )
    if budget.attempts_used >= budget.max_attempts:
        return expected, RuntimeError("OA callback automatic retry budget exhausted")
    reserved = budget.model_copy(update={"attempts_used": budget.attempts_used + 1})
    pending = _oa_callback_state(
        "PENDING", trigger=trigger, request_payload=callback_payload, retry_operator=retry_operator,
    )
    pending["retry"] = reserved.model_dump(mode="json")
    try:
        if not _save_oa_callback_state(repository, result, pending, expected_callback=expected):
            return expected, RuntimeError("OA callback state changed before delivery")
    except Exception as error:
        logger.exception("OA 回调预占保存失败，未发送: task_id=%s", result.task_id)
        return {**pending, "status": "FAILED", "error": "OA_CALLBACK_STATE_PERSIST_FAILED"}, error
    delivery = None
    callback_error = None
    try:
        delivery = callback_client.send_once(callback_payload)
    except Exception as error:
        callback_error = error
        delivery = getattr(error, "delivery", None)
    state = _oa_callback_state(
        "FAILED" if callback_error is not None else "SENT",
        error=str(callback_error) if callback_error is not None else None,
        trigger=trigger,
        request_payload=callback_payload,
        delivery=delivery,
        retry_operator=retry_operator,
    )
    state["retry"] = reserved.after_attempt(state, reserved=True).model_dump(mode="json")
    try:
        if not _save_oa_callback_state(repository, result, state, expected_callback=pending):
            current = repository.get_by_task_id(result.task_id)
            latest = dict((current.skill_result or {}).get("oa_callback") or {}) if current else pending
            return latest, RuntimeError("OA callback completion superseded by a newer state")
    except Exception as error:
        logger.exception("OA 回调结果保存失败，保留预占预算: task_id=%s", result.task_id)
        return pending, error
    return state, callback_error


def _oa_callback_state(
    status: str,
    *,
    error: str | None = None,
    trigger: str | None = None,
    request_payload: OaAutoReviewCallbackPayload | None = None,
    delivery: OaAutoReviewCallbackDelivery | None = None,
    retry_operator: dict[str, str] | None = None,
) -> dict[str, Any]:
    state = {
        "status": status,
        "error": error,
        "updated_at": datetime.now().astimezone().isoformat(),
    }
    if trigger is not None:
        state["trigger"] = trigger
    if request_payload is not None:
        state["request_payload"] = request_payload.model_dump(mode="json")
        manual = (request_payload.result.get("data") or {}).get("manual_review") or {}
        if manual.get("status") == "COMPLETED":
            state["delivery_kind"] = "workflow_action"
            state["automatic_retry_allowed"] = False
    if delivery is not None:
        state.update(delivery.model_dump(mode="json"))
    if trigger != "recovery":
        state["retry"] = OaCallbackRetryBudget().after_attempt(state).model_dump(mode="json")
    if retry_operator:
        state["retry_operator_user_id"] = retry_operator.get("user_id")
        state["retry_operator_name"] = retry_operator.get("name")
    return state


@router.get("/reviews/{task_id}/oa-result")
def get_consistency_oa_result(
    task_id: str,
    _oa_client: dict[str, str] = Depends(require_oa_token),
    repository=Depends(get_review_repository),
) -> dict[str, Any]:
    """提供给 OA 适配器的回传载荷。

    从 review_results 表直接读取一致性比对 + RPA 验真结果，
    不再依赖内存缓存，确保数据始终与库表一致。
    """
    # 1. 从 review_results 表读取完整 payload
    payload = repository.get_by_task_id(task_id)
    if payload is not None and payload.manual_review.status.value == "COMPLETED":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OA_MANUAL_ACTION_NOT_REPLAYABLE",
                "message": "人工决定通过独立流程接口处理，不能作为机器人审核结果消费",
            },
        )
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "REVIEW_NOT_FOUND", "message": "比对结果不存在"},
        )

    decision = oa_review_decision(payload)
    field_differences = oa_field_differences(payload)
    manual_review_completed = bool(
        payload.manual_review and payload.manual_review.status.value == "COMPLETED"
    )
    status_label = {
        "pass": "通过",
        "reject": "不通过",
        "manual_review": "待校验",
        "exception": "异常",
    }[decision]
    source_raw = {}
    if isinstance(payload.skill_result, dict):
        source_raw = dict(payload.skill_result.get("source_evidence", {}) or {}).get("source", {})
    requestid = source_raw.get("requestid")
    rpa_info = (
        payload.skill_result.get("rpa_verification")
        if isinstance(payload.skill_result, dict)
        else None
    )
    oa_rpa_info = _oa_rpa_view(rpa_info)
    progress_error = (
        {
            "code": "REVIEW_IN_PROGRESS",
            "message": "自动审核正在执行，请稍后轮询",
            "retryable": True,
        }
        if payload.status == ReviewStatus.RUNNING
        else None
    )

    return {
        "code": 0,
        "message": "success",
        "data": {
            "callback": {
                "requestid": requestid,
                "review_task_id": payload.task_id,
                "review_mode": source_raw.get("oa", {}).get("review_mode"),
                "decision": decision,
                "mismatch_count": len(field_differences),
                "mismatch_rejection_threshold": FIELD_MISMATCH_REJECTION_THRESHOLD,
                "field_differences": field_differences,
                "next_node_review_required": (
                    decision == "manual_review"
                    and not manual_review_completed
                ),
                "review_status": status_label,
                "risk_level": payload.risk_level.value,
                "needs_manual_review": decision in {"manual_review", "exception"},
                "summary": (
                    "系统无法自动完成核对，需人工处理"
                    if decision == "exception"
                    else payload.summary
                ),
                "rule_results": [
                    rule.model_dump(mode="json") for rule in payload.rule_results
                ],
                "manual_review": (
                    payload.manual_review.model_dump(mode="json")
                    if payload.manual_review
                    else None
                ),
                "completed_at": payload.updated_at or payload.created_at,
                "rpa_verification": oa_rpa_info,
                "error": progress_error,
            },
        }
    }


def _generate_task_id(store_identifier: str) -> str:
    import hashlib
    import time

    raw = f"tobacco-consistency-{store_identifier}-{time.time_ns()}"
    return f"tc-{hashlib.md5(raw.encode()).hexdigest()[:16]}"


def _oa_response(result: ReviewResult) -> dict[str, Any]:
    decision = oa_review_decision(result)
    field_differences = oa_field_differences(result)
    failed = [rule for rule in result.rule_results if not rule.passed]
    skill_result = result.skill_result if isinstance(result.skill_result, dict) else {}
    comparison = skill_result.get("comparison")
    review_mode = (
        str(comparison.get("review_mode") or "").strip() or None
        if isinstance(comparison, dict)
        else None
    )
    rpa_info = (
        skill_result.get("rpa_verification")
    )
    manual_action = (
        result.manual_review.action
        if result.manual_review and result.manual_review.status.value == "COMPLETED"
        else None
    )
    manual_comment = str(result.manual_review.comment or "").strip()
    summary = result.summary
    if manual_action == "approved":
        summary = f"人工复核通过：{manual_comment}" if manual_comment else "人工复核通过"
    elif manual_action == "rejected":
        summary = f"人工复核驳回：{manual_comment}" if manual_comment else "人工复核驳回"
    elif manual_action == "request_more_info":
        summary = f"要求补件：{manual_comment}"
    elif decision == "manual_review" and field_differences:
        summary = f"自动校验发现 {len(field_differences)} 项字段不匹配，需人工复核"
    data: dict[str, Any] = {
        "decision": decision,
        "task_id": result.task_id,
        "summary": "系统无法自动完成核对，需人工处理" if decision == "exception" else summary,
        "mismatch_count": len(field_differences),
        "mismatch_rejection_threshold": FIELD_MISMATCH_REJECTION_THRESHOLD,
        "field_differences": field_differences,
        "next_node_review_required": (
            decision == "manual_review" and manual_action is None
        ),
        "rule_results": [
            with_tobacco_consistency_suggestion(rule.model_dump(mode="json"))
            for rule in result.rule_results
        ],
        "needs_manual_review": decision in {"manual_review", "exception"},
        "manual_review": result.manual_review.model_dump(mode="json"),
        # Keep the RPA evidence available to OA adapters.  The raw provider
        # response remains internal; this view only exposes stable fields.
        "rpa_verification": _oa_rpa_view(rpa_info),
    }
    if decision == "pass":
        data["pass_reason_text"] = (
            summary
            if manual_action == "approved"
            else tobacco_consistency_pass_reason_text(review_mode)
        )
    if decision == "manual_review":
        field_difference_rule_codes = {
            str(item.get("rule_code") or "")
            for item in field_differences
            if item.get("rule_code")
        }
        field_difference_rules = [
            rule
            for rule in failed
            if rule.rule_code in field_difference_rule_codes
        ]
        unreliable_rules = [
            rule
            for rule in failed
            if (
                (
                    rule.rule_code.endswith("_CHILD_REVIEW_READY")
                    and rule.details.get("needs_manual_review")
                )
                or rule.rule_code.endswith("_EVIDENCE_FOR_CONSISTENCY")
            )
        ]
        manual_review_reasons = [
            {
                "rule_code": rule.rule_code,
                "rule_name": rule.rule_name,
                "message": tobacco_consistency_public_message(
                    rule.rule_code,
                    rule.message,
                ),
                "details": rule.details,
                "suggestion": tobacco_consistency_rule_suggestion(
                    rule.rule_code,
                    rule.details,
                ),
            }
            for rule in (field_difference_rules or unreliable_rules or failed)
        ]
        if manual_action == "request_more_info":
            manual_review_reasons.append(
                {
                    "rule_code": "MANUAL_REVIEW_MORE_INFO_REQUIRED",
                    "rule_name": "人工复核补件要求",
                    "message": manual_comment,
                    "suggestion": "请按补件要求完善材料后重新提交",
                }
            )
        data["manual_review_reasons"] = manual_review_reasons
        data["manual_review_reason_text"] = (
            manual_comment
            if manual_action == "request_more_info"
            else tobacco_consistency_action_text(manual_review_reasons)
        )
    if decision == "reject":
        reject_reasons = [
            {
                "rule_code": rule.rule_code,
                "rule_name": rule.rule_name,
                "message": rule.message,
                "details": rule.details,
            }
            for rule in failed
        ]
        if (isinstance(rpa_info, dict) and rpa_info.get("status") in {
            "FAILED", "SUSPECTED", "NOT_FOUND",
        } and not any(rule.rule_code == "TOBACCO_LICENSE_RPA_VERIFICATION" for rule in failed)):
            reject_reasons.append(
                {
                    "rule_code": "TOBACCO_LICENSE_RPA_VERIFICATION",
                    "rule_name": "烟草证官网验真",
                    "message": "烟草证官网验真未通过",
                }
            )
        if manual_action == "rejected":
            reject_reasons.append(
                {
                    "rule_code": "MANUAL_REVIEW_REJECTED",
                    "rule_name": "人工复核结论",
                    "message": manual_comment or "人工复核确认不合规",
                }
            )
        for reason in reject_reasons:
            reason["suggestion"] = tobacco_consistency_rule_suggestion(
                str(reason.get("rule_code") or ""),
                reason.get("details")
                if isinstance(reason.get("details"), dict)
                else {},
            )
        if manual_action is None:
            data["summary"] = (
                result.summary if skill_result.get("consistency_skipped")
                else f"一致性核对未通过，共 {len(reject_reasons)} 项问题"
            )
        data["reject_reasons"] = reject_reasons
        data["reject_reason_text"] = (
            manual_comment
            if manual_action == "rejected"
            else tobacco_consistency_action_text(reject_reasons)
        )
    if decision == "exception" and isinstance(rpa_info, dict):
        data["error"] = {
            "code": "RPA_VERIFICATION_FAILED",
            "message": "烟草证官网验真未可靠完成",
            "retryable": True,
        }
    if decision == "exception":
        persisted_error = skill_result.get("oa_error")
        if isinstance(persisted_error, dict):
            data["error"] = dict(persisted_error)

    return {"code": 0, "message": "success", "data": data}


def _oa_callback_response(result: ReviewResult) -> dict[str, Any]:
    """Map internal evidence-review state to the backward-compatible OA contract."""
    response = _oa_response(result)
    data = response["data"]
    decision = str(data.get("decision") or "")
    if decision == "manual_review":
        reason_text = str(
            data.get("manual_review_reason_text")
            or data.get("summary")
            or result.summary
            or "审核证据不足，需要人工处理"
        ).strip()
        data["review_decision"] = "manual_review"
        data["decision"] = "exception"
        data["summary"] = "系统无法自动完成核对，需人工处理"
        data["error"] = {
            "code": "REVIEW_REQUIRES_MANUAL_REVIEW",
            "message": reason_text,
            "retryable": False,
        }
        manual_action = (
            result.manual_review.action
            if result.manual_review and result.manual_review.status.value == "COMPLETED"
            else None
        )
        if manual_action == "request_more_info":
            data["next_node_review_required"] = False
    _attach_oa_rpa_view_url(data)
    return response


def _oa_outcome_response(outcome: OaAutoReviewOutcome) -> dict[str, Any]:
    if outcome.result is not None:
        return _oa_response(outcome.result)
    assert outcome.error is not None
    return _oa_exception_response(
        outcome.task_id,
        outcome.error.code,
        outcome.error.message,
        retryable=outcome.error.retryable,
        details=outcome.error.details,
    )


def _oa_callback_outcome_response(outcome: OaAutoReviewOutcome) -> dict[str, Any]:
    if outcome.result is not None:
        return _oa_callback_response(outcome.result)
    assert outcome.error is not None
    return _oa_exception_response(
        outcome.task_id,
        outcome.error.code,
        outcome.error.message,
        retryable=outcome.error.retryable,
        details=outcome.error.details,
    )


def _oa_exception_response(
    task_id: str,
    code: str,
    message: str,
    *,
    retryable: bool,
    details: Any = None,
) -> dict[str, Any]:
    error = {"code": code, "message": message, "retryable": retryable}
    if details is not None:
        error["details"] = details
    return {
        "code": 0,
        "message": "success",
        "data": {
            "decision": "exception",
            "task_id": task_id,
            "summary": "系统无法自动完成核对，需人工处理",
            "needs_manual_review": True,
            "error": error,
        },
    }


def _oa_rpa_view(rpa_info: Any) -> dict[str, Any] | None:
    if not isinstance(rpa_info, dict):
        return None
    status = str(rpa_info.get("status") or "")
    payload = {
        key: rpa_info.get(key)
        for key in (
            "status",
            "certificate_no",
            "verified_at",
            "screenshot_url",
            "result_label",
            "attempts",
        )
        if key in rpa_info
    }
    if "screenshot_url" in payload:
        payload["screenshot_url"] = normalize_screenshot_value(payload["screenshot_url"])
    if status == "ERROR":
        payload["error_message"] = "烟草证官网验真未可靠完成"
    return payload


def _attach_oa_rpa_view_url(data: dict[str, Any]) -> None:
    """Put the RPA screenshot Base64 in the OA field for the final transport state."""
    rpa_info = data.get("rpa_verification")
    if not isinstance(rpa_info, dict):
        return
    view_url = _oa_rpa_screenshot_base64(rpa_info.get("screenshot_url"))
    if not view_url:
        return

    if data.get("decision") in {"pass", "reject"}:
        data["view_url"] = view_url
        return

    error = data.get("error")
    if isinstance(error, dict):
        error["view_url"] = view_url


def _oa_rpa_screenshot_base64(value: Any) -> str | None:
    """Resolve an RPA screenshot URL/Data URL to the raw Base64 image value."""
    normalized = normalize_screenshot_value(value)
    if not normalized:
        return None

    if normalized.startswith("data:"):
        try:
            header, encoded = normalized.split(",", 1)
        except ValueError:
            return None
        if ";base64" not in header.lower():
            return None
        encoded = "".join(encoded.split())
        return encoded or None

    if normalized.startswith(("http://", "https://")):
        try:
            response = httpx.get(
                normalized,
                timeout=_OA_RPA_SCREENSHOT_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
            response.raise_for_status()
            content = response.content
            if not content or len(content) > _OA_RPA_SCREENSHOT_MAX_BYTES:
                logger.warning(
                    "OA 回调 RPA 截图不可用: empty_or_too_large size=%s",
                    len(content),
                )
                return None
            return base64.b64encode(content).decode("ascii")
        except Exception as error:
            logger.warning(
                "OA 回调 RPA 截图转 Base64 失败: error_type=%s",
                type(error).__name__,
            )
            return None

    if normalized.startswith("blob:"):
        return None
    return "".join(normalized.split())
