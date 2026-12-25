import re
import unicodedata
from collections.abc import Iterable
from typing import Any, Protocol

from app.core.config import DEFAULT_OA_TOBACCO_LICENSE_OCR_MODEL, settings
from app.models import ReviewDocumentInput, ReviewInput, ReviewResult, ReviewStatus
from app.services.tobacco_license_files import TobaccoLicenseStoredDocument
from app.workflows.tobacco_license_consistency_review.license_number import (
    LicenseNumberReview,
    LicenseReading,
)


class DocumentReviewService(Protocol):
    def review(
        self,
        review_input: ReviewInput,
        use_case_name: str | None = None,
    ) -> ReviewResult:
        ...


_DOCUMENT_TYPES_BY_ROLE = {
    "business_license": "business_license",
    "tobacco_license": "tobacco_license",
}

_MANUAL_OVERRIDE_FIELDS = {
    "subject_name",
    "business_address",
    "legal_person",
    "license_no",
    "valid_from",
    "valid_to",
}


def extract_tobacco_candidates(
    documents: Iterable[TobaccoLicenseStoredDocument],
    *,
    review_service: DocumentReviewService,
    store_identifier: str,
    confirmed_fields: dict[str, Any] | None = None,
) -> tuple[dict[str, ReviewResult], dict[str, str], LicenseNumberReview]:
    tobacco = [doc for doc in documents if doc.source.document_role == "tobacco_license"]
    primary = (
        settings.oa_auto_review_tobacco_license_qwen_ocr_model.strip()
        or DEFAULT_OA_TOBACCO_LICENSE_OCR_MODEL
    )
    secondary = settings.oa_auto_review_tobacco_license_qwen_review_model.strip() or "qwen3.5-ocr"
    results, errors = extract_consistency_document_results(
        tobacco, review_service=review_service, store_identifier=store_identifier,
        tobacco_license_ocr_model=primary,
    )
    checks, check_errors = extract_consistency_document_results(
        tobacco, review_service=review_service, store_identifier=store_identifier,
        tobacco_license_ocr_model=secondary, number_review=True,
    )
    review = LicenseNumberReview(
        main_model=primary, review_model=secondary,
        main=_reading(results.get("tobacco_license"), errors),
        reviewer=_reading(checks.get("tobacco_license"), check_errors),
        confirmed_license_no=str((confirmed_fields or {}).get("license_no") or "").strip() or None,
    )
    if errors or not results.get("tobacco_license") or not (review.main.license_no or review.confirmed_license_no):
        review.decide()
    return results, errors, review


def _reading(result: ReviewResult | None, errors: dict[str, str]) -> LicenseReading:
    fields = _review_result_fields(result)
    payload = _review_payload(result)
    return LicenseReading(
        license_no=str(fields.get("license_no") or "").strip() or None,
        license_no_evidence=fields.get("license_no_evidence"),
        metadata=payload.get("extraction_metadata") or {},
        extraction_failed=(
            bool(errors) or result is None or result.status == ReviewStatus.FAILED
            or result.document_type != "tobacco_license"
        ),
    )


def extract_consistency_document_results(
    stored_documents: Iterable[TobaccoLicenseStoredDocument],
    *,
    review_service: DocumentReviewService,
    store_identifier: str,
    initial_results: dict[str, ReviewResult] | None = None,
    tobacco_license_ocr_model: str | None = None,
    number_review: bool = False,
) -> tuple[dict[str, ReviewResult], dict[str, str]]:
    """Review the current OA attachments using their document-specific workflow."""
    candidates: dict[str, list[ReviewResult]] = {
        role: [result] for role, result in (initial_results or {}).items()
    }
    errors: dict[str, str] = {}
    for document in stored_documents:
        role = document.source.document_role
        document_type = _DOCUMENT_TYPES_BY_ROLE.get(role)
        if document_type is None or not document.files:
            continue

        for stored_file in document.files:
            review_input = _review_input_for_document(
                document,
                stored_file=stored_file,
                store_identifier=store_identifier,
                document_type=document_type,
                tobacco_license_ocr_model=tobacco_license_ocr_model,
            )
            if number_review:
                # ReviewService 用 record_id 生成持久化任务 ID，复核不能覆盖主模型结果。
                review_input.source["record_id"] += "-number-review"
            try:
                result = review_service.review(
                    review_input,
                    use_case_name=document_type,
                )
                candidates.setdefault(role, []).append(result)
            except Exception as error:
                errors[f"{role}:{stored_file.file_name}"] = (
                    f"{type(error).__name__}: {error}"
                )

    distinct_candidates = {
        role: _distinct_review_results(role_candidates)
        for role, role_candidates in candidates.items()
    }
    results: dict[str, ReviewResult] = {}
    tobacco_candidates = distinct_candidates.get("tobacco_license", [])
    if len(tobacco_candidates) == 1:
        results["tobacco_license"] = tobacco_candidates[0]
    elif len(tobacco_candidates) > 1:
        errors["tobacco_license"] = "MULTIPLE_CONFLICTING_CANDIDATES"

    business_candidates = distinct_candidates.get("business_license", [])
    if len(business_candidates) == 1:
        results["business_license"] = business_candidates[0]
    elif len(business_candidates) == 2 and len(tobacco_candidates) == 1:
        holder_candidates = [
            candidate
            for candidate in business_candidates
            if _holder_identity_matches(candidate, tobacco_candidates[0])
        ]
        if len(holder_candidates) == 1:
            holder = holder_candidates[0]
            results["business_license"] = holder
            results["franchisee_business_license"] = next(
                candidate for candidate in business_candidates if candidate is not holder
            )
        else:
            errors["business_license"] = "MULTIPLE_CONFLICTING_CANDIDATES"
    elif len(business_candidates) > 1:
        errors["business_license"] = "MULTIPLE_CONFLICTING_CANDIDATES"
    return results, errors


def resolved_consistency_fields(
    review_result: ReviewResult | None,
    manual_fields: dict[str, Any],
) -> dict[str, Any]:
    """Use document-extracted values first; apply only non-empty manual corrections."""
    fields = _review_result_fields(review_result)
    for field, value in manual_fields.items():
        if field not in _MANUAL_OVERRIDE_FIELDS or not _has_text(value):
            continue
        fields[field] = value.strip() if isinstance(value, str) else value
    return fields


def _review_result_fields(review_result: ReviewResult | None) -> dict[str, Any]:
    payload = _review_payload(review_result)
    fields = payload.get("normalized_fields") or payload.get("extracted_fields") or {}
    return dict(fields) if isinstance(fields, dict) else {}


def _review_payload(review_result: ReviewResult | None) -> dict[str, Any]:
    if review_result is None:
        return {}
    skill_result = review_result.skill_result
    return (
        skill_result
        if isinstance(skill_result, dict)
        else skill_result.model_dump(mode="json")
    )


def _distinct_review_results(
    candidates: list[ReviewResult],
) -> list[ReviewResult]:
    distinct: list[ReviewResult] = []
    seen: list[dict[str, Any]] = []
    for candidate in candidates:
        fields = _review_result_fields(candidate)
        if fields in seen:
            continue
        seen.append(fields)
        distinct.append(candidate)
    return distinct


def _holder_identity_matches(
    business_result: ReviewResult,
    tobacco_result: ReviewResult,
) -> bool:
    business = _review_result_fields(business_result)
    tobacco = _review_result_fields(tobacco_result)
    return all(
        _normalized_identity_value(business.get(field))
        and _normalized_identity_value(business.get(field))
        == _normalized_identity_value(tobacco.get(field))
        for field in ("subject_name", "legal_person")
    )


def _normalized_identity_value(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "".join(str(value or "").split()))
    return re.sub(r"[（(]个体工商户[）)]$|个体工商户$", "", text)


def _review_input_for_document(
    document: TobaccoLicenseStoredDocument,
    *,
    stored_file: Any,
    store_identifier: str,
    document_type: str,
    tobacco_license_ocr_model: str | None = None,
) -> ReviewInput:
    role = document.source.document_role
    requestid = document.source.requestid
    docid = document.source.docid
    imagefile_id = document.source.imagefile_id
    return ReviewInput(
        # Do not seed OCR with OA fields. The document is the only evidence source.
        supplier_name="",
        supplier_credit_code="",
        declared_document_type=document_type,
        file=ReviewDocumentInput(
            local_path=stored_file.local_path,
            file_name=stored_file.file_name,
            mime_type=stored_file.content_type,
            file_uri=(
                "/api/v1/tobacco-license/source-files/local/"
                f"{stored_file.relative_path}"
            ),
        ),
        source={
            "source_system": "oa_starrocks",
            "record_id": f"{store_identifier}-{requestid}-{docid}-{imagefile_id}-{role}",
            "attachment_ref_id": f"oa:{requestid}:{docid}:{imagefile_id}",
            "store_identifier": store_identifier,
            "requestid": requestid,
            "document_role": role,
            "relative_path": stored_file.relative_path,
        },
        options=(
            {
                "skip_rpa_verification": True,
                **(
                    {"tobacco_license_ocr_model": tobacco_license_ocr_model}
                    if tobacco_license_ocr_model
                    else {}
                ),
            }
            if document_type == "tobacco_license"
            else {}
        ),
    )


def _has_text(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))
