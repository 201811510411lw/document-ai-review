import pytest
from fastapi import HTTPException

from app.api import wecom_frontend
from app.repositories.review_result_repository import _qc_review_summary_index_row


class StubRepository:
    def __init__(self, items=None, error=None):
        self.items = items or []
        self.error = error

    def list_qc_reviews(self, **_kwargs):
        if self.error is not None:
            raise self.error
        return {"items": self.items, "total": len(self.items)}


def test_historical_rpa_error_list_matches_detail_and_preserves_store_code(monkeypatch):
    monkeypatch.setattr(wecom_frontend, "list_tobacco_reports", lambda: [])
    # Existing summary rows lack comparison.consistency_skipped, unlike details.
    row = _qc_review_summary_index_row({
        "task_id": "tc-oa-614-2854608",
        "document_type": "business_tobacco_consistency",
        "review_status": "FAILED",
        "risk_level": "HIGH",
        "needs_manual_review": True,
        "source_evidence_json": '{"source":{"oa":{"store_code":"X000001"}}}',
        "created_at": "2026-09-20T01:57:33.123995+00:00",
    })
    response = wecom_frontend.tobacco_reports(
        _current_user={"username": "reviewer"}, repository=StubRepository(items=[row]),
    )
    detail = wecom_frontend._frontend_tobacco_report(
        {**row, "comparison": {"consistency_skipped": True}}, detail=True,
    )
    report = response["records"][0]
    assert report["overall_result"] == detail["overall_result"] == "异常"
    assert report["store_code"] == detail["store_code"] == "X000001"
    assert report["type_match"] == detail["type_match"] == "未执行"
    assert report["validity_status"] == detail["validity_status"] == "未执行"
    assert response["stats"] == {"total": 1, "passed": 0, "failed": 0, "pending": 1}


@pytest.mark.parametrize("source", [
    {"store_identifier": "X000001"},
    {"store_code": "X000001"},
    {"oa": {"store_code": "X000001"}},
])
def test_tobacco_report_returns_store_code_from_saved_source(source):
    report = wecom_frontend._frontend_tobacco_report({"source_evidence": {"source": source}})
    assert report["store_code"] == "X000001"


@pytest.mark.parametrize("status,risk,decision,expected", [
    ("FAILED", "HIGH", None, "异常"),
    ("REVIEWED", "HIGH", None, "不通过"),
    ("REVIEWED", "NONE", None, "通过"),
    ("MANUAL_REVIEWED", "HIGH", "approved", "通过"),
    ("MANUAL_REVIEWED", "HIGH", "rejected", "不通过"),
])
def test_tobacco_failure_display_preserves_business_and_manual_decisions(status, risk, decision, expected):
    report = wecom_frontend._frontend_tobacco_report({
        "review_status": status, "risk_level": risk,
        "manual_review_decision": decision, "comparison": {"consistency_skipped": True},
    })
    assert report["overall_result"] == expected


def test_tobacco_reports_maps_repository_items(monkeypatch):
    monkeypatch.setattr(wecom_frontend, "list_tobacco_reports", lambda: [])
    repository = StubRepository(
        items=[
            {
                "task_id": "prod-review-1",
                "document_type": "business_tobacco_consistency",
                "supplier_name": "生产门店",
                "review_status": "REVIEWED",
                "risk_level": "NONE",
                "needs_manual_review": False,
            }
        ]
    )

    result = wecom_frontend.tobacco_reports(
        _current_user={"username": "reviewer"},
        repository=repository,
    )

    assert [record["id"] for record in result["records"]] == ["prod-review-1"]
    assert result["stats"] == {"total": 1, "passed": 1, "failed": 0, "pending": 0}


def test_tobacco_reports_does_not_treat_running_parent_as_pass(monkeypatch):
    monkeypatch.setattr(wecom_frontend, "list_tobacco_reports", lambda: [])
    result = wecom_frontend.tobacco_reports(
        _current_user={"username": "reviewer"},
        repository=StubRepository(
            items=[
                {
                    "task_id": "tc-oa-running",
                    "document_type": "business_tobacco_consistency",
                    "review_status": "RUNNING",
                    "risk_level": "NONE",
                    "needs_manual_review": False,
                }
            ]
        ),
    )

    assert result["records"][0]["overall_result"] == "待校验"
    assert result["stats"] == {"total": 1, "passed": 0, "failed": 0, "pending": 1}


def test_tobacco_report_does_not_mark_empty_comparison_fields_as_matching():
    report = wecom_frontend._frontend_tobacco_report(
        {
            "task_id": "tc-oa-empty-fields",
            "document_type": "business_tobacco_consistency",
            "review_status": "PENDING_MANUAL_REVIEW",
            "risk_level": "MEDIUM",
            "needs_manual_review": True,
            "business_license_fields": {
                "subject_name": None,
                "business_address": None,
                "legal_person": None,
            },
            "tobacco_license_fields": {
                "subject_name": None,
                "business_address": None,
                "legal_person": None,
            },
            "rule_results": [],
        },
        detail=True,
    )

    assert report["name_match"] == "待校验"
    assert report["address_match"] == "待校验"
    assert report["person_match"] == "待校验"


def test_tobacco_report_detail_exposes_callback_audit():
    history = [
        {
            "status": "SENT",
            "target": "https://oa.lsym.cn:8080/api/bicallback/result",
            "request_payload": {"requestid": 584412},
            "http_status": 200,
            "response_body": {"code": 0},
            "business_accepted": True,
        }
    ]

    report = wecom_frontend._frontend_tobacco_report(
        {
            "task_id": "tc-oa-callback",
            "document_type": "business_tobacco_consistency",
            "review_status": "FAILED",
            "risk_level": "HIGH",
            "needs_manual_review": True,
            "oa_callback": history[0],
            "oa_callback_history": history,
        },
        detail=True,
    )

    assert report["oa_callback"] == history[0]
    assert report["oa_callback_history"] == history


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("oa", [
    None,
    {"requestid": 584412},
    {
        "requestid": 584412,
        "business_license_legal_person": "OA 填写法人",
        "store_address": "OA 门店地址",
        "valid_from": "2020-01-01",
        "valid_to": "2020-12-31",
    },
])
def test_tobacco_detail_keeps_oa_form_fields_separate_from_ocr(monkeypatch, cached, oa):
    row = {
        "task_id": "tc-oa-form-fields",
        "document_type": "business_tobacco_consistency",
        "source_evidence": {"source": {"oa": oa}},
        "business_license_fields": {"legal_person": "OCR 法人姓名"},
        "tobacco_license_fields": {"business_address": "OCR 经营地址", "valid_to": "2099-12-31"},
    }

    class DetailRepository:
        def get_qc_review_detail(self, task_id):
            assert task_id == row["task_id"]
            return None if cached else row

    monkeypatch.setattr(
        wecom_frontend, "get_tobacco_report",
        lambda _task_id: wecom_frontend._frontend_tobacco_report(row, detail=True),
    )
    report = wecom_frontend.tobacco_report_detail(
        row["task_id"], _current_user={}, repository=DetailRepository(),
    )["report"]

    for field in ("business_license_legal_person", "store_address", "valid_from", "valid_to"):
        assert report["oa"][field] == (oa or {}).get(field)
    assert report["business_license_person"] == "OCR 法人姓名"
    assert report["tobacco_license_address"] == "OCR 经营地址"
    assert row["source_evidence"]["source"]["oa"] == oa


def test_tobacco_report_detail_exposes_oa_error_and_rpa_result():
    oa_error = {
        "code": "SOURCE_FILE_PREPARATION_FAILED",
        "message": "OA 附件准备失败，未进入官网验真",
        "retryable": True,
    }
    rpa_verification = {"status": "ERROR", "error_message": "验真服务超时"}

    report = wecom_frontend._frontend_tobacco_report(
        {
            "task_id": "tc-oa-source-error",
            "review_status": "FAILED",
            "risk_level": "HIGH",
            "needs_manual_review": True,
            "oa_error": oa_error,
            "rpa_verification": rpa_verification,
        },
        detail=True,
    )

    assert report["oa_error"] == oa_error
    assert report["rpa_verification"] == rpa_verification
    assert report["type_match"] == "未执行"
    assert report["validity_status"] == "未执行"


def test_tobacco_report_detail_exposes_backend_rule_suggestion():
    report = wecom_frontend._frontend_tobacco_report(
        {
            "task_id": "tc-oa-evidence",
            "document_type": "business_tobacco_consistency",
            "review_status": "PENDING_MANUAL_REVIEW",
            "risk_level": "MEDIUM",
            "needs_manual_review": True,
            "rule_results": [
                {
                    "rule_code": "TOBACCO_LICENSE_EVIDENCE_FOR_CONSISTENCY",
                    "rule_name": "烟草证关键字段证据完整",
                    "passed": False,
                    "message": "烟草证关键字段证据完整不足",
                    "details": {},
                }
            ],
        },
        detail=True,
    )

    assert report["rule_results"][0]["suggestion"] == (
        "请重新上传清晰、完整的烟草证原件，确保企业名称、负责人、经营地址、"
        "许可证号、有效期及对应原文清晰可见。"
    )


def test_tobacco_reports_returns_empty_records_for_empty_repository(monkeypatch):
    monkeypatch.setattr(wecom_frontend, "list_tobacco_reports", lambda: [])

    result = wecom_frontend.tobacco_reports(
        _current_user={"username": "reviewer"},
        repository=StubRepository(),
    )

    assert result["records"] == []
    assert result["stats"] == {"total": 0, "passed": 0, "failed": 0, "pending": 0}


def test_tobacco_reports_exposes_database_failure(monkeypatch):
    monkeypatch.setattr(wecom_frontend, "list_tobacco_reports", lambda: [])

    with pytest.raises(HTTPException) as exc_info:
        wecom_frontend.tobacco_reports(
            _current_user={"username": "reviewer"},
            repository=StubRepository(error=RuntimeError("database unavailable")),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "REVIEW_DATABASE_UNAVAILABLE"
