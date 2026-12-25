from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from time import time

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.auth import SESSION_COOKIE_NAME, _sign_token, require_oa_token
from app.api.tobacco_license_consistency import (
    OaAutoReviewRequest,
    _oa_response,
    _oa_callback_response,
    _run_oa_auto_review_and_callback,
    create_oa_auto_review,
    get_consistency_oa_result,
    manual_review_consistency_result,
    retry_oa_review_callback,
    TobaccoManualReviewRequest,
    get_oa_manual_review_callback_client,
    get_review_repository,
)
from app.main import app
from app.integrations.oa_user_identity import OaUserIdentity
from app.workflows.tobacco_license_consistency_review.decision import (
    oa_review_decision as _oa_decision,
)
from app.core.config import settings
from app.integrations.starrocks.tobacco_license_sources import TobaccoLicenseSourceFile
from app.models import (
    ManualReview,
    ManualReviewStatus,
    ReviewResult,
    ReviewStatus,
    RiskLevel,
    RuleResult,
)
from app.services.tobacco_license_files import (
    TobaccoLicenseFileStoreError,
    TobaccoLicenseStoredDocument,
    TobaccoLicenseStoredFile,
)
from app.services.oa_auto_review_callback import (
    HttpOaAutoReviewCallbackClient,
    OaAutoReviewCallbackDelivery,
    OaAutoReviewCallbackPayload,
)
from app.services.oa_tobacco_auto_review import (
    OaAutoReviewCommand,
    OaAutoReviewError,
    OaAutoReviewOutcome,
    OaStoreModeError,
    resolve_oa_store_mode,
)


class ExistingResultRepository:
    def __init__(self, result):
        self.result = result
        self.reads = 0

    def get_by_task_id(self, task_id):
        self.reads += 1
        assert task_id == "tc-oa-614-584412"
        return self.result


class MustNotRun:
    def __getattr__(self, name):
        raise AssertionError(f"idempotent request unexpectedly used {name}")


class IdentityResolver:
    def resolve(self, user_id):
        return OaUserIdentity(oa_user_id=6272, oa_login_id=user_id)


class ManualReviewRepository:
    def __init__(self):
        self.call = None

    def save(self, result):
        self.get_by_task_id = lambda task_id: result if result.task_id == task_id else None

    def manual_review_qc_review(self, **kwargs):
        self.call = kwargs
        return {"task_id": kwargs["task_id"], "manual_review_decision": kwargs["decision"]}

    def get_by_task_id(self, task_id):
        if self.call is None:
            return _result()
        return _result().model_copy(
            update={
                "status": ReviewStatus.MANUAL_REVIEWED,
                "manual_review": ManualReview(
                    status=ManualReviewStatus.COMPLETED,
                    action=self.call["decision"],
                    comment=self.call["comment"],
                    reviewer=self.call["reviewer_id"],
                ),
            }
        )


class CapturingCallbackClient:
    def __init__(self):
        self.payloads = []

    def send_once(self, payload):
        self.payloads.append(payload)
        return OaAutoReviewCallbackDelivery(
            target="http://oa.example.test/api/bicallback/result",
            attempt_count=1,
            http_status=200,
            response_body={"code": 0, "message": "received"},
            business_accepted=True,
        )


class FailingCallbackClient:
    def send_once(self, payload):
        raise RuntimeError("callback unavailable")


class ClaimLostReviewService:
    def review(self, command):
        return OaAutoReviewOutcome(
            task_id="tc-oa-614-584412",
            error=OaAutoReviewError(
                code="REVIEW_CLAIM_LOST",
                message="自动审核任务占位已失效，结果未写入",
                retryable=False,
            ),
        )

    def update_callback_state(self, *args, **kwargs):
        raise AssertionError("claim-lost attempt unexpectedly updated callback state")


def test_claim_lost_background_attempt_does_not_send_callback():
    _run_oa_auto_review_and_callback(
        command=OaAutoReviewCommand(
            requestid=584412,
            store_code="00001",
            workflow_id=614,
        ),
        review_service=ClaimLostReviewService(),
        callback_client=MustNotRun(),
        repository=MustNotRun(),
    )


class NewResultRepository:
    def __init__(self):
        self.saved = []
        self.lock = Lock()

    def get_by_task_id(self, task_id):
        return self.saved[-1] if self.saved and self.saved[-1].task_id == task_id else None

    def save(self, result):
        with self.lock:
            self.saved[:] = [item for item in self.saved if item.task_id != result.task_id]
            self.saved.append(result)

    def claim(self, result):
        with self.lock:
            if any(item.task_id == result.task_id for item in self.saved):
                return False
            self.saved.append(result)
            return True

    def release_claim(self, result):
        with self.lock:
            self.saved[:] = [
                item
                for item in self.saved
                if not (item.task_id == result.task_id and item.status == ReviewStatus.RUNNING)
            ]

    def advance_claim(self, claim, result):
        return self.complete_claim(claim, result)

    def complete_claim(self, claim, result):
        with self.lock:
            for index, existing in enumerate(self.saved):
                if existing.model_dump_json() == claim.model_dump_json():
                    self.saved[index] = result
                    return True
            return False


def test_timeout_callback_can_be_retried_without_changing_review_decision():
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "risk_level": RiskLevel.HIGH,
        "needs_manual_review": True,
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            },
            "oa_error": {
                "code": "AUTO_REVIEW_TIMEOUT",
                "message": "自动审核超过处理时限",
                "retryable": True,
            },
        },
    })
    persisted_payload = OaAutoReviewCallbackPayload(
        workflow_id=614,
        requestid=584412,
        store_code="0001",
        result=_oa_callback_response(result),
    )
    result = result.model_copy(update={
        "skill_result": {
            **result.skill_result,
            "oa_callback_history": [{
                "status": "FAILED",
                "business_accepted": False,
                "request_payload": persisted_payload.model_dump(mode="json"),
            }],
        },
    })
    repository = NewResultRepository()
    repository.saved.append(result)
    callback_client = CapturingCallbackClient()

    response = retry_oa_review_callback(
        result.task_id,
        _current_user={"username": "reviewer"},
        repository=repository,
        callback_client=callback_client,
    )

    callback = callback_client.payloads[0]
    assert callback.workflow_id == 614
    assert callback.requestid == 584412
    assert callback.result["data"]["decision"] == "exception"
    assert callback.result["data"]["error"]["code"] == "AUTO_REVIEW_TIMEOUT"
    assert callback.result["data"]["error"]["retryable"] is True
    assert response["status"] == "SENT"
    assert response["task_id"] == result.task_id
    assert repository.saved[-1].skill_result["oa_callback"]["status"] == "SENT"
    audit = repository.saved[-1].skill_result["oa_callback_history"][-1]
    assert audit["trigger"] == "manual_retry"
    assert audit["target"] == "http://oa.example.test/api/bicallback/result"
    assert audit["request_payload"]["requestid"] == 584412
    assert audit["http_status"] == 200
    assert audit["response_body"] == {"code": 0, "message": "received"}
    assert audit["business_accepted"] is True


def test_manual_action_cannot_be_replayed_through_robot_callback_retry():
    result = _result().model_copy(update={
        "status": ReviewStatus.MANUAL_REVIEWED,
        "needs_manual_review": False,
        "manual_review": ManualReview(
            status=ManualReviewStatus.COMPLETED,
            action="approved",
            comment="原始说明",
            reviewer="original-user",
            operator_user_id="original-user",
            operator_name="原始操作人",
        ),
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            },
            "oa_callback_history": [{
                "status": "FAILED",
                "trigger": "manual_review",
                "request_payload": {
                    "workflow_id": 614,
                    "requestid": 584412,
                    "submission_version": 1,
                    "store_code": "0001",
                    "result": {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "decision": "pass",
                            "summary": "不可变的原始摘要",
                            "manual_review": {
                                "status": "COMPLETED",
                                "action": "approved",
                                "reviewed_at": None,
                                "operator_user_id": "original-user",
                                "operator_name": "原始操作人",
                                "comment": "原始说明",
                            },
                        },
                    },
                },
                "business_accepted": False,
            }],
        },
    })
    repository = NewResultRepository()
    repository.saved.append(result)
    callback_client = CapturingCallbackClient()

    with pytest.raises(HTTPException) as failure:
        retry_oa_review_callback(
            result.task_id,
            _current_user={"username": "retry-user"},
            repository=repository,
            callback_client=callback_client,
        )
    assert failure.value.status_code == 409
    assert failure.value.detail["code"] == "OA_MANUAL_ACTION_NOT_REPLAYABLE"
    assert callback_client.payloads == []
    assert repository.saved == [result]


def test_automatic_manual_review_callback_uses_exception_and_keeps_reasons():
    rule = _rule(
        "TOBACCO_LICENSE_EVIDENCE_FOR_CONSISTENCY",
        details={"missing_evidence_fields": ["license_no_evidence"]},
    )
    result = _result(rule).model_copy(update={
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            },
        },
    })
    result = _with_persisted_callback(result, status="FAILED", business_accepted=False)
    repository = NewResultRepository()
    repository.saved.append(result)
    callback_client = CapturingCallbackClient()

    response = retry_oa_review_callback(
        result.task_id,
        _current_user={"username": "reviewer"},
        repository=repository,
        callback_client=callback_client,
    )

    assert response["status"] == "SENT"
    data = callback_client.payloads[0].result["data"]
    assert data["decision"] == "exception"
    assert data["review_decision"] == "manual_review"
    assert data["next_node_review_required"] is True
    assert data["needs_manual_review"] is True
    assert data["error"] == {
        "code": "REVIEW_REQUIRES_MANUAL_REVIEW",
        "message": (
            "请重新上传清晰、完整的烟草证原件，确保企业名称、负责人、经营地址、"
            "许可证号、有效期及对应原文清晰可见。"
        ),
        "retryable": False,
    }
    assert data["manual_review_reason_text"] == (
        "请重新上传清晰、完整的烟草证原件，确保企业名称、负责人、经营地址、"
        "许可证号、有效期及对应原文清晰可见。"
    )
    assert data["manual_review_reasons"][0]["suggestion"]
    assert data["rule_results"][0]["rule_code"] == rule.rule_code
    assert data["rule_results"][0]["passed"] is False
    assert data["rule_results"][0]["suggestion"]
    assert repository.saved[-1].status == ReviewStatus.PENDING_MANUAL_REVIEW
    assert repository.saved[-1].needs_manual_review is True


def test_pass_callback_includes_standard_ocr_review_reason():
    result = _result().model_copy(
        update={
            "skill_result": {
                "oa_claim": {
                    "workflow_id": 614,
                    "requestid": 584412,
                    "store_code": "0001",
                },
                "comparison": {"review_mode": "standard"},
            }
        }
    )
    result = _with_persisted_callback(result, status="SENT", business_accepted=None)
    repository = NewResultRepository()
    repository.saved.append(result)
    callback_client = CapturingCallbackClient()

    retry_oa_review_callback(
        result.task_id,
        _current_user={"username": "reviewer"},
        repository=repository,
        callback_client=callback_client,
    )

    data = callback_client.payloads[0].result["data"]
    assert data["decision"] == "pass"
    assert data["pass_reason_text"] == (
        "OCR审核通过：已确认上传材料为有效的营业执照和烟草专卖零售许可证；"
        "烟草证许可证号已成功识别；《营业执照》与《烟草证》的主体名称、经营地址、"
        "法定代表人/负责人均对应一致；证照主体名称与OA加盟商名称一致；烟草证在有效期内。"
    )
    assert "field_checks" not in data


def test_oa_callback_puts_rpa_screenshot_base64_in_view_url(monkeypatch):
    def get(url, **kwargs):
        assert url == "https://files.example.test/rpa/verify.png"
        assert kwargs["follow_redirects"] is True
        return httpx.Response(
            200,
            content=b"image-bytes",
            headers={"Content-Type": "image/png"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(
        "app.api.tobacco_license_consistency.httpx.get",
        get,
    )
    result = _result().model_copy(
        update={
            "skill_result": {
                "comparison": {"review_mode": "standard"},
                "rpa_verification": {
                    "status": "AUTHENTIC",
                    "certificate_no": "510100000001",
                    "verified_at": "2026-10-27T10:00:00+00:00",
                    "result_label": "官网验真通过",
                    "screenshot_url": "https://files.example.test/rpa/verify.png",
                },
            }
        }
    )

    data = _oa_callback_response(result)["data"]

    assert data["rpa_verification"] == {
        "status": "AUTHENTIC",
        "certificate_no": "510100000001",
        "verified_at": "2026-10-27T10:00:00+00:00",
        "result_label": "官网验真通过",
        "screenshot_url": "https://files.example.test/rpa/verify.png",
    }
    assert data["view_url"] == "aW1hZ2UtYnl0ZXM="
    assert "官网验真截图" not in data["pass_reason_text"]


def test_oa_callback_puts_reject_rpa_screenshot_in_data_view_url(monkeypatch):
    monkeypatch.setattr(
        "app.api.tobacco_license_consistency.httpx.get",
        lambda url, **kwargs: httpx.Response(
            200,
            content=b"reject-image",
            request=httpx.Request("GET", url),
        ),
    )
    result = _result(
        _rule(
            "TOBACCO_LICENSE_NO_FOR_CONSISTENCY",
            details={"expected": "has license", "actual": None, "difference": "missing"},
        ),
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={"expected": "A", "actual": "B", "difference": "value_mismatch"},
        ),
        _rule(
            "BUSINESS_TOBACCO_ADDRESS_MATCH",
            details={"expected": "A", "actual": "B", "difference": "value_mismatch"},
        ),
        _rule(
            "BUSINESS_TOBACCO_PERSON_MATCH",
            details={"expected": "A", "actual": "B", "difference": "value_mismatch"},
        ),
    ).model_copy(update={
        "skill_result": {
            "rpa_verification": {
                "status": "FAILED",
                "screenshot_url": "https://files.example.test/rpa/reject.png",
            }
        }
    })

    data = _oa_callback_response(result)["data"]

    assert data["decision"] == "reject"
    assert data["view_url"] == "cmVqZWN0LWltYWdl"
    assert "error" not in data
    assert "官网验真截图" not in data["reject_reason_text"]


def test_oa_callback_puts_manual_review_rpa_screenshot_in_error_view_url(monkeypatch):
    monkeypatch.setattr(
        "app.api.tobacco_license_consistency.httpx.get",
        lambda url, **kwargs: httpx.Response(
            200,
            content=b"manual-image",
            request=httpx.Request("GET", url),
        ),
    )
    result = _result(
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={"expected": "A", "actual": "B", "difference": "value_mismatch"},
        )
    ).model_copy(update={
        "skill_result": {
            "rpa_verification": {
                "status": "AUTHENTIC",
                "screenshot_url": "https://files.example.test/rpa/manual.png",
            }
        }
    })

    data = _oa_callback_response(result)["data"]

    assert data["decision"] == "exception"
    assert data["review_decision"] == "manual_review"
    assert data["error"]["code"] == "REVIEW_REQUIRES_MANUAL_REVIEW"
    assert data["error"]["view_url"] == "bWFudWFsLWltYWdl"
    assert "view_url" not in data
    assert "官网验真截图" not in data["manual_review_reason_text"]


def test_oa_callback_puts_exception_rpa_screenshot_in_error_view_url():
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "needs_manual_review": True,
        "skill_result": {
            "rpa_verification": {
                "status": "ERROR",
                "screenshot_url": "data:image/png;base64,ZXhjZXB0aW9uLWltYWdl",
            }
        },
    })

    data = _oa_callback_response(result)["data"]

    assert data["decision"] == "exception"
    assert data["error"]["code"] == "RPA_VERIFICATION_FAILED"
    assert data["error"]["view_url"] == "ZXhjZXB0aW9uLWltYWdl"
    assert "view_url" not in data


def test_oa_callback_keeps_decision_when_rpa_screenshot_download_fails(monkeypatch):
    def get(url, **kwargs):
        raise RuntimeError("screenshot unavailable")

    monkeypatch.setattr(
        "app.api.tobacco_license_consistency.httpx.get",
        get,
    )
    result = _result().model_copy(update={
        "skill_result": {
            "rpa_verification": {
                "status": "AUTHENTIC",
                "screenshot_url": "https://files.example.test/rpa/unavailable.png",
            }
        }
    })

    data = _oa_callback_response(result)["data"]

    assert data["decision"] == "pass"
    assert "view_url" not in data
    assert "官网验真截图" not in data["pass_reason_text"]


def test_oa_callback_does_not_mutate_persisted_exception_error():
    persisted_error = {
        "code": "AUTO_REVIEW_FAILED",
        "message": "自动审核执行失败",
        "retryable": True,
    }
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "needs_manual_review": True,
        "skill_result": {
            "oa_error": persisted_error,
            "rpa_verification": {
                "status": "ERROR",
                "screenshot_url": "data:image/png;base64,cGVyc2lzdGVkLWltYWdl",
            },
        },
    })

    data = _oa_callback_response(result)["data"]

    assert data["error"]["view_url"] == "cGVyc2lzdGVkLWltYWdl"
    assert persisted_error == {
        "code": "AUTO_REVIEW_FAILED",
        "message": "自动审核执行失败",
        "retryable": True,
    }


def test_small_confirmed_mismatch_callback_uses_manual_review_exception():
    rule = _rule(
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        details={
            "expected": "甲公司",
            "actual": "乙公司",
            "difference": "value_mismatch",
        },
    )
    result = _result(rule).model_copy(
        update={
            "skill_result": {
                "oa_claim": {
                    "workflow_id": 614,
                    "requestid": 584412,
                    "store_code": "0001",
                },
            },
        }
    )
    result = _with_persisted_callback(result, status="SENT", business_accepted=None)
    repository = NewResultRepository()
    repository.saved.append(result)
    callback_client = CapturingCallbackClient()

    retry_oa_review_callback(
        result.task_id,
        _current_user={"username": "reviewer"},
        repository=repository,
        callback_client=callback_client,
    )

    data = callback_client.payloads[0].result["data"]
    assert data["decision"] == "exception"
    assert data["review_decision"] == "manual_review"
    assert data["next_node_review_required"] is True
    assert data["error"] == {
        "code": "REVIEW_REQUIRES_MANUAL_REVIEW",
        "message": (
            "主体名称：单店：《烟草证》+《营业执照》满足：三信息均对应一致"
            "（企业名称、负责人、经营地址均一致）。按照法律规定，《营业执照》与《烟草证》"
            "对应的三信息（企业名称、负责人、经营地址）必须一致。现企业名称不一致，"
            "需变更为一致，若未变更被执法机关查到，轻则限期整改，重则被罚款、取消烟草证等，"
            "同时会对我司品牌造成不良影响。建议：1、加盟商变更一致后经营；2、如无法变更，"
            "可能带来较大风险：包括被执法机关查到后轻则限期整改，重则被罚款、取消烟草证等"
            "后果，以及其他对我司品牌造成不良影响的风险。"
        ),
        "retryable": False,
    }
    assert data["manual_review_reason_text"] == data["error"]["message"]
    assert "经营地址：单店：" not in data["manual_review_reason_text"]
    assert "法定代表人/负责人：单店：" not in data["manual_review_reason_text"]
    assert data["mismatch_count"] == 1
    assert data["manual_review_reasons"][0]["rule_code"] == rule.rule_code


def test_manual_callback_retry_rejects_non_oa_task():
    repository = NewResultRepository()
    repository.saved.append(_result())

    with pytest.raises(HTTPException) as error:
        retry_oa_review_callback(
            "tc-oa-614-584412",
            _current_user={"username": "reviewer"},
            repository=repository,
            callback_client=CapturingCallbackClient(),
        )

    assert error.value.status_code == 422
    assert error.value.detail["code"] == "OA_IDENTITY_MISSING"


def test_manual_callback_retry_persists_delivery_failure():
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            }
        },
    })
    result = _with_persisted_callback(result, status="FAILED", business_accepted=False)
    repository = NewResultRepository()
    repository.saved.append(result)

    with pytest.raises(HTTPException) as error:
        retry_oa_review_callback(
            result.task_id,
            _current_user={"username": "reviewer"},
            repository=repository,
            callback_client=FailingCallbackClient(),
        )

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "OA_CALLBACK_FAILED"
    assert repository.saved[-1].skill_result["oa_callback"]["status"] == "FAILED"


class FailingSaveRepository(NewResultRepository):
    def advance_claim(self, claim, result):
        return NewResultRepository.complete_claim(self, claim, result)

    def complete_claim(self, claim, result):
        raise RuntimeError("database unavailable")


class StoredDocumentsFileStore:
    def __init__(self, documents):
        self.documents = documents

    def store_source_files(self, source_files):
        return self.documents


class FailingSourceFileStore:
    def store_source_files(self, source_files):
        raise TobaccoLicenseFileStoreError(
            "TOBACCO_LICENSE_FILE_NOT_FOUND",
            "本地 NAS 未找到 OA 附件文件",
            source_path="/data/oaec/internal/path/license.zip",
        )


class ChildReviewService:
    def review(self, review_input, use_case_name=None):
        fields = _business_fields() if use_case_name == "business_license" else _tobacco_fields()
        return _child_result(use_case_name, fields)


class DualModelReviewService(ChildReviewService):
    def __init__(
        self,
        *,
        main_license_no: str | None = None,
        review_license_no: str | None = None,
    ):
        self.calls = []
        self.main_license_no = main_license_no
        self.review_license_no = review_license_no

    def review(self, review_input, use_case_name=None):
        model = review_input.options.get("tobacco_license_ocr_model")
        if use_case_name == "tobacco_license":
            self.calls.append(model)
            fields = _tobacco_fields()
            if model == "qwen4-max" and self.main_license_no:
                fields["license_no"] = self.main_license_no
                fields["license_no_evidence"] = f"许可证号：{self.main_license_no}"
            if model == "qwen3.5-ocr" and self.review_license_no:
                fields["license_no"] = self.review_license_no
                fields["license_no_evidence"] = f"许可证号：{self.review_license_no}"
            result = _child_result(use_case_name, fields)
            result.skill_result["extraction_metadata"] = {"llm_file_extractor": {"model": model}}
            return result
        return super().review(review_input, use_case_name)


class StoreInStoreChildReviewService(ChildReviewService):
    def review(self, review_input, use_case_name=None):
        if (
            use_case_name == "business_license"
            and review_input.source["attachment_ref_id"].split(":")[2] == "1002"
        ):
            fields = {
                **_business_fields(),
                "subject_name": "零食有鸣加盟店",
                "legal_person": "李四",
            }
            return _child_result(use_case_name, fields)
        return super().review(review_input, use_case_name)


class ConflictingChildReviewService(ChildReviewService):
    def review(self, review_input, use_case_name=None):
        fields = _business_fields() if use_case_name == "business_license" else _tobacco_fields()
        if use_case_name == "tobacco_license":
            fields["license_no"] = review_input.source["record_id"]
        return _child_result(use_case_name, fields)


class MismatchingChildReviewService(ChildReviewService):
    def review(self, review_input, use_case_name=None):
        fields = _business_fields() if use_case_name == "business_license" else _tobacco_fields()
        if use_case_name == "tobacco_license":
            fields["subject_name"] = "另一主体"
        return _child_result(use_case_name, fields)


class RejectingChildReviewService(ChildReviewService):
    def review(self, review_input, use_case_name=None):
        fields = (
            _business_fields()
            if use_case_name == "business_license"
            else _tobacco_fields()
        )
        if use_case_name == "tobacco_license":
            fields.update(
                {
                    "document_type": "other_document",
                    "subject_name": "另一主体",
                    "business_address": "成都市另一地址",
                    "legal_person": "李四",
                }
            )
        return _child_result(use_case_name, fields)


class UnreliableRejectingChildReviewService(RejectingChildReviewService):
    def review(self, review_input, use_case_name=None):
        result = super().review(review_input, use_case_name)
        fields = dict(result.skill_result["normalized_fields"])
        for field in (
            "subject_name_evidence",
            "business_address_evidence",
            "legal_person_evidence",
            "license_no_evidence",
            "valid_to_evidence",
        ):
            fields.pop(field, None)
        updates = {"skill_result": {"normalized_fields": fields}}
        if use_case_name == "business_license":
            updates.update(
                {
                    "status": ReviewStatus.PENDING_MANUAL_REVIEW,
                    "needs_manual_review": True,
                    "manual_review": ManualReview(status=ManualReviewStatus.PENDING),
                }
            )
        return result.model_copy(update=updates)


class EmptyFieldsChildReviewService(ChildReviewService):
    def review(self, review_input, use_case_name=None):
        return _child_result(use_case_name, {})


def test_oa_token_is_required_and_compared_against_dedicated_secret(monkeypatch):
    monkeypatch.setattr(settings, "oa_auto_review_token", "oa-secret")

    assert require_oa_token("oa-secret") == {"client": "oa"}
    with pytest.raises(HTTPException) as error:
        require_oa_token("wrong")
    assert error.value.status_code == 401
    assert error.value.detail["code"] == "OA_UNAUTHORIZED"


def test_empty_legacy_callback_url_is_ignored_but_non_empty_url_is_rejected():
    request = OaAutoReviewRequest(
        requestid=584412,
        store_code="00001",
        workflow_id=614,
        callback_url="",
    )

    assert request.callback_url is None
    with pytest.raises(ValueError):
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            workflow_id=614,
            callback_url="https://oa.example/callback",
        )


def test_workflow_id_is_required_and_accepts_positive_custom_value():
    with pytest.raises(ValidationError):
        OaAutoReviewRequest(requestid=584412, store_code="00001")

    request = OaAutoReviewRequest(
        requestid=584412,
        store_code="00001",
        workflow_id=123,
    )
    assert request.workflow_id == 123
    assert request.submission_version is None

    with pytest.raises(ValidationError):
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            workflow_id=0,
        )

    with pytest.raises(ValidationError):
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            workflow_id=123,
            submission_version=0,
        )


def test_repeated_oa_request_returns_saved_result_without_reprocessing():
    repository = ExistingResultRepository(_result())

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=MustNotRun(),
        file_store=MustNotRun(),
        repository=repository,
        document_review_service=MustNotRun(),
    )

    assert response["data"]["decision"] == "pass"
    assert response["data"]["task_id"] == "tc-oa-614-584412"
    assert repository.reads == 1


def test_new_submission_version_reprocesses_and_is_idempotent_within_version(
    monkeypatch,
    tmp_path,
):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    repository.saved.append(_result())
    source_calls = 0

    def fetch_source_files(sql_client, requestid, workflow_id):
        nonlocal source_calls
        source_calls += 1
        return source_files

    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        fetch_source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)
    request = OaAutoReviewRequest(
        requestid=584412,
        store_code="00001",
        franchisee_name="示例商行",
        workflow_id=614,
        submission_version=2,
    )

    first = create_oa_auto_review(
        request,
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=ChildReviewService(),
    )
    second = create_oa_auto_review(
        request,
        _oa_client={"client": "oa"},
        sql_client=MustNotRun(),
        file_store=MustNotRun(),
        repository=repository,
        document_review_service=MustNotRun(),
    )

    assert first["data"]["task_id"] == "tc-oa-614-584412-s2"
    assert second["data"]["task_id"] == "tc-oa-614-584412-s2"
    assert source_calls == 1
    assert {result.task_id for result in repository.saved} == {
        "tc-oa-614-584412",
        "tc-oa-614-584412-s2",
    }
    assert repository.saved[-1].skill_result["oa_claim"]["submission_version"] == 2


def test_oa_auto_review_executes_current_project_review_chain(monkeypatch, tmp_path):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    # OA form values are source context, not evidence extracted from certificates.
    source_files[0] = source_files[0].model_copy(update={
        "business_license_legal_person": "OA 填写法人",
        "store_address": "OA 填写门店地址",
        "valid_from": "2020-01-01",
        "valid_to": "2020-12-31",
    })
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()

    def fetch_source_files(sql_client, requestid, workflow_id):
        assert requestid == 584412
        assert workflow_id == 123
        return source_files

    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        fetch_source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=123,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=ChildReviewService(),
    )

    assert response["data"]["decision"] == "pass"
    assert response["data"]["task_id"] == "tc-oa-123-584412"
    assert response["data"]["mismatch_count"] == 0
    assert response["data"]["field_differences"] == []
    assert response["data"]["pass_reason_text"] == (
        "OCR审核通过：已确认上传材料为有效的营业执照和烟草专卖零售许可证；"
        "烟草证许可证号已成功识别；《营业执照》与《烟草证》的主体名称、经营地址、"
        "法定代表人/负责人均对应一致；证照主体名称与OA加盟商名称一致；烟草证在有效期内。"
    )
    comparison = repository.saved[-1].skill_result["comparison"]
    assert comparison["review_mode"] == "standard"
    oa_source = repository.saved[-1].skill_result["source_evidence"]["source"]["oa"]
    assert oa_source["mdms"] == 0
    assert oa_source["mdms1"] is None
    assert oa_source["review_mode"] == "standard"
    assert oa_source["review_mode_source"] == "oa_mysql_fields"
    assert oa_source["business_license_legal_person"] == "OA 填写法人"
    assert oa_source["store_address"] == "OA 填写门店地址"
    assert oa_source["valid_from"] == "2020-01-01"
    assert oa_source["valid_to"] == "2020-12-31"
    rules_by_code = {
        rule["rule_code"]: rule for rule in response["data"]["rule_results"]
    }
    for rule_code, field in (
        ("BUSINESS_TOBACCO_SUBJECT_NAME_MATCH", "subject_name"),
        ("BUSINESS_TOBACCO_ADDRESS_MATCH", "business_address"),
        ("BUSINESS_TOBACCO_PERSON_MATCH", "legal_person"),
    ):
        rule = rules_by_code[rule_code]
        assert rule["passed"] is True
        assert rule["message"].endswith("通过")
        assert rule["details"] == {
            "field": field,
            "expected": _business_fields()[field],
            "actual": _tobacco_fields()[field],
            "difference": None,
            "evidence": {
                "expected_source": "business_license",
                "actual_source": "tobacco_license",
            },
        }
    validity_rule = rules_by_code["BUSINESS_TOBACCO_TOBACCO_VALIDITY"]
    assert validity_rule["passed"] is True
    assert validity_rule["message"] == "烟草证在有效期内"
    assert validity_rule["details"]["actual"] == "2099-12-31"
    assert validity_rule["details"]["difference"] is None
    assert validity_rule["details"]["evidence"] == {
        "actual_source": "tobacco_license"
    }
    assert repository.saved[-1].task_id == "tc-oa-123-584412"


def test_oa_auto_review_preserves_safe_source_file_failure_reason(monkeypatch):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_files,
    )

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            workflow_id=123,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=FailingSourceFileStore(),
        repository=repository,
        document_review_service=MustNotRun(),
    )

    error = response["data"]["error"]
    assert error == {
        "code": "SOURCE_FILE_PREPARATION_FAILED",
        "message": "OA 附件准备失败，未进入官网验真",
        "retryable": True,
        "details": {
            "source_error_code": "TOBACCO_LICENSE_FILE_NOT_FOUND",
            "reason": "本地 NAS 未找到 OA 附件文件",
        },
    }
    persisted_error = repository.saved[-1].skill_result["oa_error"]
    assert persisted_error == error
    assert "/data/oaec/internal/path/license.zip" not in str(persisted_error)

    from app.api.wecom_frontend import _frontend_tobacco_report
    from app.repositories.review_result_repository import (
        _qc_tobacco_consistency_detail_from_result,
        _review_summary_index_row_for_review,
    )

    detail = _qc_tobacco_consistency_detail_from_result(repository.saved[-1])
    report = _frontend_tobacco_report(detail, detail=True)
    assert report["oa_error"] == error
    assert report["type_match"] == "未执行"
    assert report["validity_status"] == "未执行"

    summary = _review_summary_index_row_for_review(repository.saved[-1])
    summary_report = _frontend_tobacco_report(summary)
    assert summary["normalized_fields"]["consistency_skipped"] is True
    assert summary_report["type_match"] == "未执行"
    assert summary_report["validity_status"] == "未执行"


def test_oa_auto_review_uses_oa_store_in_store_mode(
    monkeypatch,
    tmp_path,
):
    source_files = [
        _source("business_license", 1001, mdms=None, mdms1=0),
        _source("business_license", 1002, mdms=None, mdms1=0),
        _source("tobacco_license", 1003, mdms=None, mdms1=0),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    response = create_oa_auto_review(
        OaAutoReviewRequest(requestid=584412, store_code="00001", workflow_id=614),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=StoreInStoreChildReviewService(),
    )

    assert response["data"]["decision"] == "pass"
    assert response["data"]["pass_reason_text"] == (
        "OCR审核通过：已确认上传材料包含2个有效的《营业执照》和1个有效的《烟草证》；"
        "烟草证许可证号已成功识别；烟草持证主体《营业执照》与《烟草证》的主体名称、"
        "经营地址、法定代表人/负责人均对应一致；加盟店《营业执照》的经营地址与烟草证"
        "售烟地址一致；烟草证在有效期内。"
    )
    comparison = repository.saved[-1].skill_result["comparison"]
    assert comparison["review_mode"] == "store_in_store"
    oa_source = repository.saved[-1].skill_result["source_evidence"]["source"]["oa"]
    assert oa_source["mdms"] is None
    assert oa_source["mdms1"] == 0
    assert oa_source["review_mode"] == "store_in_store"
    assert oa_source["review_mode_source"] == "oa_mysql_fields"
    assert comparison["holder_business_license"]["subject_name"] == "示例商行"
    assert (
        comparison["franchisee_business_license"]["subject_name"]
        == "零食有鸣加盟店"
    )


@pytest.mark.parametrize(
    ("mdms", "mdms1", "error_code"),
    [
        (None, None, "OA_STORE_MODE_MISSING"),
        (0, 1, "OA_STORE_MODE_CONFLICT"),
    ],
)
def test_oa_store_mode_rejects_invalid_source_values(mdms, mdms1, error_code):
    source = _source("tobacco_license", 1001, mdms=mdms, mdms1=mdms1)

    with pytest.raises(OaStoreModeError) as error:
        resolve_oa_store_mode([source])

    assert error.value.code == error_code
    assert error.value.details["mdms"] == mdms
    assert error.value.details["mdms1"] == mdms1


def test_oa_store_mode_ignores_non_empty_cashier_values():
    sources = [
        _source("business_license", 1001, mdms=0, mdms1=None),
        _source("tobacco_license", 1002, mdms=2, mdms1=None),
    ]

    assert resolve_oa_store_mode(sources) == "standard"


def test_oa_store_mode_rejects_inconsistent_attachment_rows():
    sources = [
        _source("business_license", 1001, mdms=0, mdms1=None),
        _source("tobacco_license", 1002, mdms=None, mdms1=0),
    ]

    with pytest.raises(OaStoreModeError) as error:
        resolve_oa_store_mode(sources)

    assert error.value.code == "OA_STORE_MODE_INCONSISTENT"


def test_oa_auto_review_stops_before_file_preparation_when_store_mode_is_missing(
    monkeypatch,
):
    source_files = [
        _source("business_license", 1001, mdms=None, mdms1=None),
        _source("tobacco_license", 1002, mdms=None, mdms1=None),
    ]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )

    response = create_oa_auto_review(
        OaAutoReviewRequest(requestid=584412, store_code="00001", workflow_id=614),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=MustNotRun(),
        repository=repository,
        document_review_service=MustNotRun(),
    )

    assert response["data"]["decision"] == "exception"
    assert response["data"]["error"] == {
        "code": "OA_STORE_MODE_MISSING",
        "message": "OA 来源记录未填写单店或店中店模式，无法自动审核",
        "retryable": False,
        "details": {"mdms": None, "mdms1": None},
    }
    assert repository.saved[-1].skill_result["oa_error"]["code"] == (
        "OA_STORE_MODE_MISSING"
    )


def test_concurrent_repeated_request_executes_source_chain_once(monkeypatch, tmp_path):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    calls = {"source": 0}
    source_lock = Lock()
    first_fetch_started = Event()
    duplicate_fetch_started = Event()
    release_fetch = Event()

    def fetch_once(sql_client, requestid, workflow_id):
        with source_lock:
            calls["source"] += 1
            call_number = calls["source"]
        if call_number == 1:
            first_fetch_started.set()
        else:
            duplicate_fetch_started.set()
        assert release_fetch.wait(timeout=5)
        return source_files

    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        fetch_once,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    def invoke():
        return create_oa_auto_review(
            OaAutoReviewRequest(
                requestid=584412,
                store_code="00001",
                franchisee_name="示例商行",
                workflow_id=614,
            ),
            _oa_client={"client": "oa"},
            sql_client=object(),
            file_store=StoredDocumentsFileStore(documents),
            repository=repository,
            document_review_service=ChildReviewService(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke)
        assert first_fetch_started.wait(timeout=5)
        second = pool.submit(invoke)
        duplicate_source_fetch = duplicate_fetch_started.wait(timeout=1)
        release_fetch.set()
        responses = [first.result(), second.result()]

    assert duplicate_source_fetch is False
    assert sorted(item["data"]["decision"] for item in responses) == ["exception", "pass"]
    in_progress = next(item for item in responses if item["data"]["decision"] == "exception")
    assert in_progress["data"]["error"]["code"] == "REVIEW_IN_PROGRESS"
    assert calls["source"] == 1


def test_conflicting_candidates_are_persisted_for_manual_review(monkeypatch, tmp_path):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
        _source("tobacco_license", 1003),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=ConflictingChildReviewService(),
    )
    assert response["data"]["decision"] == "manual_review"
    assert response["data"]["needs_manual_review"] is True
    assert response["data"]["mismatch_count"] >= 3
    assert response["data"]["manual_review_reasons"]
    assert "reject_reasons" not in response["data"]
    assert repository.saved[-1].needs_manual_review is True


def test_empty_child_fields_complete_parent_as_manual_review(monkeypatch, tmp_path):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=EmptyFieldsChildReviewService(),
    )

    assert response["data"]["decision"] == "manual_review"
    assert response["data"]["needs_manual_review"] is True
    assert response["data"]["manual_review_reasons"]
    assert "reject_reasons" not in response["data"]
    assert response["data"]["mismatch_count"] >= 3
    assert repository.saved[-1].status == ReviewStatus.PENDING_MANUAL_REVIEW
    assert repository.saved[-1].needs_manual_review is True


def test_result_save_failure_returns_exception_not_in_memory_pass(monkeypatch, tmp_path):
    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    documents = [_stored(tmp_path, source) for source in source_files]
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", False)

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=FailingSaveRepository(),
        document_review_service=ChildReviewService(),
    )

    assert response["data"]["decision"] == "exception"
    assert response["data"]["error"]["code"] == "RESULT_STORE_UNAVAILABLE"
    assert response["data"]["error"]["retryable"] is True
    assert "database unavailable" not in response["data"]["error"]["message"]


def test_small_field_mismatch_requires_next_node_review_after_rpa(monkeypatch, tmp_path):
    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    rpa_calls = []
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification",
        lambda **kwargs: (
            rpa_calls.append(kwargs["certificate_no"])
            or {"status": "AUTHENTIC"}
        ),
    )

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=MismatchingChildReviewService(),
    )

    assert response["data"]["decision"] == "manual_review"
    assert response["data"]["mismatch_count"] == 1
    assert response["data"]["next_node_review_required"] is True
    assert response["data"]["needs_manual_review"] is True
    assert response["data"]["field_differences"] == [
        {
            "field": "subject_name",
            "field_label": "主体名称",
            "expected": "示例商行",
            "actual": "另一主体",
            "difference": "value_mismatch",
            "rule_code": "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            "rule_name": "主体名称一致",
            "message": "营业执照主体名称与烟草证主体名称不一致",
        }
    ]
    assert rpa_calls == [_tobacco_fields()["license_no"]]
    assert repository.saved[-1].skill_result["rpa_verification"]["status"] == "AUTHENTIC"


def test_rejected_consistency_result_runs_after_rpa_and_preserves_reject_reasons(
    monkeypatch,
    tmp_path,
):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )

    def authentic_rpa(**kwargs):
        return {"status": "AUTHENTIC"}

    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification",
        authentic_rpa,
    )

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=RejectingChildReviewService(),
    )

    assert response["data"]["decision"] == "reject"
    assert response["data"]["summary"] == "一致性核对未通过，共 4 项问题"
    assert response["data"]["mismatch_count"] == 4
    assert [reason["rule_code"] for reason in response["data"]["reject_reasons"]] == [
        "TOBACCO_LICENSE_TYPE_FOR_CONSISTENCY",
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        "BUSINESS_TOBACCO_ADDRESS_MATCH",
        "BUSINESS_TOBACCO_PERSON_MATCH",
    ]


def test_unreliable_child_reviews_do_not_automatically_reject_oa_request(
    monkeypatch,
    tmp_path,
):
    source_files = [
        _source("business_license", 1001),
        _source("tobacco_license", 1002),
    ]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )

    response = create_oa_auto_review(
        OaAutoReviewRequest(
            requestid=584412,
            store_code="00001",
            franchisee_name="示例商行",
            workflow_id=614,
        ),
        _oa_client={"client": "oa"},
        sql_client=object(),
        file_store=StoredDocumentsFileStore(documents),
        repository=repository,
        document_review_service=UnreliableRejectingChildReviewService(),
    )

    assert response["data"]["decision"] == "manual_review"
    assert response["data"]["needs_manual_review"] is True
    assert response["data"]["mismatch_count"] == 4
    assert "reject_reasons" not in response["data"]
    assert [
        reason["rule_code"] for reason in response["data"]["manual_review_reasons"]
    ] == [
        "TOBACCO_LICENSE_TYPE_FOR_CONSISTENCY",
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        "BUSINESS_TOBACCO_ADDRESS_MATCH",
        "BUSINESS_TOBACCO_PERSON_MATCH",
    ]
    assert [
        reason["message"] for reason in response["data"]["manual_review_reasons"]
    ] == [
        "烟草证类型不匹配",
        "营业执照主体名称与烟草证主体名称不一致",
        "营业执照经营地址与烟草证经营地址不一致",
        "营业执照法定代表人/负责人与烟草证法定代表人/负责人不一致",
    ]
    assert "现企业名称不一致" in response["data"]["manual_review_reason_text"]
    assert "现经营地址不一致" in response["data"]["manual_review_reason_text"]
    assert "现企业负责人/法定代表人不一致" in response["data"]["manual_review_reason_text"]
    assert "重新上传清晰" not in response["data"]["manual_review_reason_text"]
    assert "子审核" not in response["data"]["manual_review_reason_text"]
    assert "证据完整不足" not in response["data"]["manual_review_reason_text"]
    assert all(
        reason["suggestion"]
        for reason in response["data"]["manual_review_reasons"]
    )


@pytest.mark.parametrize("rpa_status", ["AUTHENTIC", "FAILED", "ERROR"])
def test_rpa_is_not_repeated_when_final_persistence_fails(monkeypatch, tmp_path, rpa_status):
    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = FailingSaveRepository()
    rpa_calls = []
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda sql_client, requestid, workflow_id: source_files,
    )
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification",
        lambda **kwargs: rpa_calls.append(kwargs["task_id"]) or {"status": rpa_status},
    )

    def invoke():
        return create_oa_auto_review(
            OaAutoReviewRequest(
                requestid=584412,
                store_code="00001",
                franchisee_name="示例商行",
                workflow_id=614,
            ),
            _oa_client={"client": "oa"},
            sql_client=object(),
            file_store=StoredDocumentsFileStore(documents),
            repository=repository,
            document_review_service=ChildReviewService(),
        )

    first = invoke()
    second = invoke()

    assert first["data"]["error"]["code"] == "RESULT_STORE_UNAVAILABLE"
    assert first["data"]["error"]["retryable"] is False
    assert second["data"]["error"]["code"] == "REVIEW_IN_PROGRESS"
    assert rpa_calls == ["tc-oa-614-584412"]


def test_incomplete_evidence_requires_manual_review():
    rule = _rule(
        "TOBACCO_LICENSE_EVIDENCE_FOR_CONSISTENCY",
        details={"missing_evidence_fields": ["license_no_evidence"]},
    )

    assert _oa_decision(_result(rule)) == "manual_review"


def test_one_field_mismatch_requires_manual_review():
    rule = _rule(
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        details={"expected": "甲公司", "actual": "乙公司", "difference": "value_mismatch"},
    )

    assert _oa_decision(_result(rule)) == "manual_review"


def test_two_field_mismatches_require_manual_review_with_structured_differences():
    result = _result(
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={
                "field": "subject_name",
                "expected": "甲公司",
                "actual": "乙公司",
                "difference": "value_mismatch",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_PERSON_MATCH",
            details={
                "field": "legal_person",
                "expected": "张三",
                "actual": "李四",
                "difference": "value_mismatch",
            },
        ),
    )

    response = _oa_response(result)["data"]

    assert response["decision"] == "manual_review"
    assert response["mismatch_count"] == 2
    assert response["mismatch_rejection_threshold"] == 4
    assert response["next_node_review_required"] is True
    assert response["needs_manual_review"] is True
    assert [item["rule_code"] for item in response["manual_review_reasons"]] == [
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        "BUSINESS_TOBACCO_PERSON_MATCH",
    ]
    assert [item["field"] for item in response["field_differences"]] == [
        "subject_name",
        "legal_person",
    ]
    assert "主体名称：单店：" in response["manual_review_reason_text"]
    assert "法定代表人/负责人：单店：" in response["manual_review_reason_text"]
    assert "经营地址：单店：" not in response["manual_review_reason_text"]


def test_store_in_store_response_uses_only_failed_field_content():
    result = _result(
        _rule(
            "STORE_IN_STORE_FRANCHISEE_ADDRESS_MATCH",
            details={
                "field": "franchisee_business_address",
                "expected": "甲地址",
                "actual": "乙地址",
                "difference": "value_mismatch",
            },
        )
    )

    response = _oa_response(result)["data"]

    assert response["decision"] == "manual_review"
    assert "经营地址：店中店：具备2个《营业执照》+《烟草证》" in response[
        "manual_review_reason_text"
    ]
    assert "主体名称：店中店：" not in response["manual_review_reason_text"]
    assert "法定代表人/负责人：店中店：" not in response[
        "manual_review_reason_text"
    ]


def test_expired_tobacco_license_is_rejected_with_detailed_reasons():
    result = _result(
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={
                "field": "subject_name",
                "expected": "甲便利店有限公司",
                "actual": "乙便利店有限公司",
                "difference": "value_mismatch",
            },
        ),
        RuleResult(
            rule_code="BUSINESS_TOBACCO_TOBACCO_VALIDITY",
            rule_name="烟草证有效期",
            passed=False,
            risk_level_on_failure=RiskLevel.HIGH,
            message="烟草证已过期",
            details={
                "field": "valid_to",
                "expected": "not_expired",
                "actual": "2026-06-30",
                "difference": "expired",
                "days_until_expiry": -63,
                "evidence": {"actual_source": "tobacco_license"},
            },
        ),
    )

    response = _oa_response(result)["data"]

    assert response["decision"] == "reject"
    assert response["summary"] == "一致性核对未通过，共 2 项问题"
    assert response["mismatch_count"] == 2
    assert response["next_node_review_required"] is False
    assert response["needs_manual_review"] is False
    assert [reason["rule_code"] for reason in response["reject_reasons"]] == [
        "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
        "BUSINESS_TOBACCO_TOBACCO_VALIDITY",
    ]
    assert response["reject_reasons"][0]["details"]["expected"] == "甲便利店有限公司"
    assert response["reject_reasons"][0]["details"]["actual"] == "乙便利店有限公司"
    assert response["reject_reasons"][1]["details"]["actual"] == "2026-06-30"
    assert response["reject_reasons"][1]["details"]["difference"] == "expired"
    assert "按照法律规定" in response["reject_reason_text"]
    assert "请前往当地烟草专卖局办理续期" in response["reject_reason_text"]
    assert response["reject_reason_text"] != "烟草证已过期"


def test_expired_tobacco_license_remains_hard_reject_when_other_evidence_is_missing():
    result = _result(
        _rule(
            "TOBACCO_LICENSE_EVIDENCE_FOR_CONSISTENCY",
            details={"missing_evidence_fields": ["subject_name_evidence"]},
        ),
        RuleResult(
            rule_code="BUSINESS_TOBACCO_TOBACCO_VALIDITY",
            rule_name="烟草证有效期",
            passed=False,
            risk_level_on_failure=RiskLevel.HIGH,
            message="烟草证已过期",
            details={
                "field": "valid_to",
                "actual": "2026-06-30",
                "difference": "expired",
                "evidence": {"actual_source": "tobacco_license"},
            },
        ),
    )

    assert _oa_decision(result) == "reject"


def test_three_field_mismatches_require_manual_review():
    result = _result(
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={
                "field": "subject_name",
                "expected": "甲公司",
                "actual": "乙公司",
                "difference": "value_mismatch",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_ADDRESS_MATCH",
            details={
                "field": "business_address",
                "expected": "甲地址",
                "actual": "乙地址",
                "difference": "value_mismatch",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_PERSON_MATCH",
            details={
                "field": "legal_person",
                "expected": "张三",
                "actual": "李四",
                "difference": "value_mismatch",
            },
        ),
    )

    response = _oa_response(result)["data"]

    assert response["decision"] == "manual_review"
    assert response["mismatch_count"] == 3
    assert response["mismatch_rejection_threshold"] == 4
    assert response["next_node_review_required"] is True
    assert len(response["field_differences"]) == 3


def test_four_field_mismatches_are_rejected():
    result = _result(
        _rule(
            "TOBACCO_LICENSE_NO_FOR_CONSISTENCY",
            details={
                "field": "license_no",
                "expected": "许可证号完整",
                "actual": None,
                "difference": "missing",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={
                "field": "subject_name",
                "expected": "甲公司",
                "actual": "乙公司",
                "difference": "value_mismatch",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_ADDRESS_MATCH",
            details={
                "field": "business_address",
                "expected": "甲地址",
                "actual": "乙地址",
                "difference": "value_mismatch",
            },
        ),
        _rule(
            "BUSINESS_TOBACCO_PERSON_MATCH",
            details={
                "field": "legal_person",
                "expected": "张三",
                "actual": "李四",
                "difference": "value_mismatch",
            },
        ),
    )

    response = _oa_response(result)["data"]

    assert response["decision"] == "reject"
    assert response["mismatch_count"] == 4
    assert response["mismatch_rejection_threshold"] == 4
    assert response["next_node_review_required"] is False
    assert len(response["field_differences"]) == 4


def test_rpa_technical_error_is_exception():
    result = _result().model_copy(
        update={"skill_result": {"rpa_verification": {"status": "ERROR"}}}
    )

    assert _oa_decision(result) == "exception"


def test_request_more_info_remains_manual_review_even_without_failed_rules():
    result = _result().model_copy(
        update={
            "status": ReviewStatus.PENDING_MANUAL_REVIEW,
            "needs_manual_review": True,
            "manual_review": ManualReview(
                status=ManualReviewStatus.COMPLETED,
                action="request_more_info",
            ),
        }
    )

    assert _oa_decision(result) == "manual_review"


def test_oa_polling_cannot_replay_manual_approval():
    result = _result(
        _rule(
            "BUSINESS_TOBACCO_SUBJECT_NAME_MATCH",
            details={"expected": "甲公司", "actual": "乙公司"},
        )
    ).model_copy(
        update={
            "status": ReviewStatus.MANUAL_REVIEWED,
            "manual_review": ManualReview(
                status=ManualReviewStatus.COMPLETED,
                action="approved",
            ),
        }
    )
    repository = ExistingResultRepository(result)

    with pytest.raises(HTTPException) as exc_info:
        get_consistency_oa_result(
            result.task_id,
            _oa_client={"client": "oa"},
            repository=repository,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "OA_MANUAL_ACTION_NOT_REPLAYABLE"


def test_oa_polling_redacts_internal_rpa_error_text():
    result = _result().model_copy(
        update={
            "skill_result": {
                "rpa_verification": {
                    "status": "ERROR",
                    "error_message": "POST https://internal-rpa.local failed",
                    "raw_yindao_response": {"internal": "secret"},
                }
            }
        }
    )
    repository = ExistingResultRepository(result)

    response = get_consistency_oa_result(
        result.task_id,
        _oa_client={"client": "oa"},
        repository=repository,
    )

    rpa = response["data"]["callback"]["rpa_verification"]
    assert rpa == {
        "status": "ERROR",
        "error_message": "烟草证官网验真未可靠完成",
    }


def test_oa_polling_exposes_rpa_screenshot_url_without_raw_response():
    result = _result().model_copy(
        update={
            "skill_result": {
                "rpa_verification": {
                    "status": "AUTHENTIC",
                    "certificate_no": "510100000001",
                    "verified_at": "2026-10-27T10:00:00+00:00",
                    "result_label": "官网验真通过",
                    "screenshot_url": "https://files.example.test/rpa/verify.png",
                    "raw_yindao_response": {"secret": "internal"},
                }
            }
        }
    )
    repository = ExistingResultRepository(result)

    response = get_consistency_oa_result(
        result.task_id,
        _oa_client={"client": "oa"},
        repository=repository,
    )

    assert response["data"]["callback"]["rpa_verification"] == {
        "status": "AUTHENTIC",
        "certificate_no": "510100000001",
        "verified_at": "2026-10-27T10:00:00+00:00",
        "result_label": "官网验真通过",
        "screenshot_url": "https://files.example.test/rpa/verify.png",
    }


def test_oa_polling_never_passes_a_running_claim():
    result = _result().model_copy(update={"status": ReviewStatus.RUNNING})
    repository = ExistingResultRepository(result)

    response = get_consistency_oa_result(
        result.task_id,
        _oa_client={"client": "oa"},
        repository=repository,
    )

    callback = response["data"]["callback"]
    assert callback["decision"] == "exception"
    assert callback["review_status"] == "异常"
    assert callback["needs_manual_review"] is True
    assert callback["error"] == {
        "code": "REVIEW_IN_PROGRESS",
        "message": "自动审核正在执行，请稍后轮询",
        "retryable": True,
    }


def test_manual_review_is_persisted_through_repository():
    repository = ManualReviewRepository()
    callback_client = CapturingCallbackClient()

    response = manual_review_consistency_result(
        "tc-oa-614-584412",
        TobaccoManualReviewRequest(decision="APPROVE", comment="证据已人工确认"),
        _current_user={"username": "reviewer", "external_id": "wx-reviewer"},
        repository=repository,
        identity_resolver=IdentityResolver(),
        callback_client=callback_client,
    )

    assert repository.call["decision"] == "approved"
    assert repository.call["reviewer_id"] == "wx-reviewer"
    assert response["payload"]["manual_review"]["action"] == "approved"
    assert callback_client.payloads == []


@pytest.mark.parametrize(
    "decision,action,callback_decision",
    [("APPROVE", "approved", "pass"), ("REJECT", "rejected", "reject")],
)
@pytest.mark.parametrize("oa_code,callback_status,accepted", [
    ("NO_PERMISSION", "FAILED", False),
    ("SUCCESS", "SENT", True),
])
def test_manual_review_preserves_decision_and_exposes_oa_response(
    monkeypatch, decision, action, callback_decision, oa_code, callback_status, accepted
):
    class Repository:
        def __init__(self):
            self.result = _result().model_copy(update={
                "skill_result": {
                    "oa_claim": {
                        "workflow_id": 614,
                        "requestid": 584412,
                        "store_code": "0001",
                    },
                },
            })

        def manual_review_qc_review(self, **kwargs):
            self.result = self.result.model_copy(update={
                "status": ReviewStatus.MANUAL_REVIEWED,
                "needs_manual_review": False,
                "manual_review": ManualReview(
                    status=ManualReviewStatus.COMPLETED,
                    action=kwargs["decision"],
                    comment=kwargs["comment"],
                    reviewer=kwargs["reviewer_id"],
                    operator_user_id=kwargs["reviewer_id"],
                    operator_name=kwargs["reviewer_username"],
                    oa_user_id=kwargs.get("oa_user_id"),
                ),
            })
            return {"task_id": kwargs["task_id"], "manual_review_decision": kwargs["decision"]}

        def get_by_task_id(self, task_id):
            assert task_id == self.result.task_id
            return self.result

        def save(self, result):
            self.result = result

    callback_url = "https://oa.example.test/api/bicallback/result"
    oa_body = {
        "code": oa_code,
        "errMsg": {"token": "private-token"},
        "reqFailMsg": {"msgInfo": {}, "otherParams": {}, "keyParameters": {}},
    }
    captured_payloads = []

    def post(url, **kwargs):
        assert url == callback_url
        captured_payloads.append(kwargs["json"])
        return httpx.Response(200, json=oa_body, request=httpx.Request("POST", url))

    monkeypatch.setattr("app.services.oa_auto_review_callback.httpx.post", post)
    repository = Repository()
    response = manual_review_consistency_result(
        repository.result.task_id,
        TobaccoManualReviewRequest(decision=decision, comment="已人工核对"),
        _current_user={"username": "wx-reviewer", "external_id": "wx-reviewer", "provider": "wecom", "display_name": "企微审核员"},
        repository=repository,
        identity_resolver=IdentityResolver(),
        callback_client=HttpOaAutoReviewCallbackClient(callback_url, sleep=lambda _: None),
    )

    assert repository.result.manual_review.action == action
    assert response["payload"]["manual_review"]["action"] == action
    assert captured_payloads[0]["result"]["data"]["decision"] == callback_decision
    callback = response["oa_callback"]
    assert callback["status"] == callback_status
    assert callback["http_status"] == 200
    assert callback["business_accepted"] is accepted
    if oa_code == "NO_PERMISSION":
        assert callback["error"] == "OA callback business response rejected payload: NO_PERMISSION"
    else:
        assert callback["error"] is None
    assert callback["response_body"] == {
        **oa_body,
        "errMsg": {"token": "[REDACTED]"},
    }
    assert repository.result.skill_result["oa_callback_history"][-1] == callback


def test_manual_review_callback_carries_operator_identity():
    repository = ManualReviewRepository()
    callback_client = CapturingCallbackClient()
    result = _result().model_copy(update={
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            }
        }
    })
    repository.get_by_task_id = lambda task_id: result.model_copy(update={
        "status": ReviewStatus.MANUAL_REVIEWED,
        "needs_manual_review": False,
        "manual_review": ManualReview(
            status=ManualReviewStatus.COMPLETED,
            action="approved",
            comment="证据已人工确认",
            reviewer="zhangsan",
            operator_user_id="zhangsan",
            operator_name="张三",
            reviewed_at=datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc),
        ),
    })

    response = manual_review_consistency_result(
        result.task_id,
        TobaccoManualReviewRequest(decision="APPROVE", comment="证据已人工确认"),
        _current_user={
            "username": "zhangsan",
            "display_name": "张三",
            "external_id": "zhangsan",
            "provider": "wecom",
        },
        repository=repository,
        identity_resolver=IdentityResolver(),
        callback_client=callback_client,
    )

    manual_review = response["payload"]["manual_review"]
    assert manual_review["operator_user_id"] == "zhangsan"
    assert manual_review["operator_name"] == "张三"
    callback_manual_review = callback_client.payloads[0].result["data"]["manual_review"]
    assert callback_manual_review["action"] == "approved"
    assert callback_manual_review["operator_user_id"] == "zhangsan"
    assert callback_manual_review["operator_name"] == "张三"
    assert callback_manual_review["reviewed_at"] is not None


def test_manual_review_of_oa_timeout_callbacks_final_decision():
    repository = ManualReviewRepository()
    callback_client = CapturingCallbackClient()
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "risk_level": RiskLevel.HIGH,
        "needs_manual_review": True,
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            }
        },
    })

    repository.get_by_task_id = lambda task_id: result.model_copy(update={
        "status": ReviewStatus.MANUAL_REVIEWED,
        "needs_manual_review": False,
        "manual_review": ManualReview(
            status=ManualReviewStatus.COMPLETED,
            action=repository.call["decision"] if repository.call else "approved",
            comment=repository.call["comment"] if repository.call else "",
        ),
    })
    response = manual_review_consistency_result(
        result.task_id,
        TobaccoManualReviewRequest(decision="REJECT", comment="确认不合规"),
        _current_user={"username": "reviewer", "external_id": "wx-reviewer"},
        repository=repository,
        identity_resolver=IdentityResolver(),
        callback_client=callback_client,
    )

    assert response["oa_callback"]["status"] == "SENT"
    assert response["oa_callback"]["error"] is None
    assert callback_client.payloads[0].workflow_id == 614
    assert callback_client.payloads[0].requestid == 584412
    callback_data = callback_client.payloads[0].result["data"]
    assert callback_data["decision"] == "reject"
    assert callback_data["summary"] == "人工复核驳回：确认不合规"
    assert callback_data["reject_reason_text"] == "确认不合规"
    assert callback_data["rule_results"] == []
    assert callback_data["reject_reasons"] == [
        {
            "rule_code": "MANUAL_REVIEW_REJECTED",
            "rule_name": "人工复核结论",
            "message": "确认不合规",
            "suggestion": "请根据人工复核意见处理后重新提交",
        }
    ]


def test_manual_review_requires_comment_for_reject_and_more_info():
    for decision in ("REJECT", "REQUEST_MORE_INFO"):
        with pytest.raises(ValidationError):
            TobaccoManualReviewRequest(decision=decision, comment="  ")


def test_request_more_info_uses_three_state_callback_with_reason():
    repository = ManualReviewRepository()
    callback_client = CapturingCallbackClient()
    result = _result().model_copy(update={
        "status": ReviewStatus.FAILED,
        "risk_level": RiskLevel.HIGH,
        "needs_manual_review": True,
        "skill_result": {
            "oa_claim": {
                "workflow_id": 614,
                "requestid": 584412,
                "store_code": "0001",
            }
        },
    })
    repository.get_by_task_id = lambda task_id: result.model_copy(update={
        "status": ReviewStatus.PENDING_MANUAL_REVIEW,
        "needs_manual_review": True,
        "manual_review": ManualReview(
            status=ManualReviewStatus.COMPLETED,
            action="request_more_info",
            comment="请补充清晰的烟草证原件",
        ),
    })

    manual_review_consistency_result(
        result.task_id,
        TobaccoManualReviewRequest(
            decision="REQUEST_MORE_INFO",
            comment="请补充清晰的烟草证原件",
        ),
        _current_user={"username": "reviewer"},
        repository=repository,
        identity_resolver=IdentityResolver(),
        callback_client=callback_client,
    )

    data = callback_client.payloads[0].result["data"]
    assert data["decision"] == "exception"
    assert data["summary"] == "系统无法自动完成核对，需人工处理"
    assert data["needs_manual_review"] is True
    assert data["manual_review_reason_text"] == "请补充清晰的烟草证原件"
    assert data["manual_review_reasons"][-1]["suggestion"]
    assert data["error"] == {
        "code": "REVIEW_REQUIRES_MANUAL_REVIEW",
        "message": "请补充清晰的烟草证原件",
        "retryable": False,
    }


def _rule(code, *, details):
    return RuleResult(
        rule_code=code,
        rule_name="测试规则",
        passed=False,
        risk_level_on_failure=RiskLevel.MEDIUM,
        message="未通过",
        details=details,
    )


def _result(*rules):
    now = datetime(2026, 8, 4, tzinfo=timezone.utc)
    return ReviewResult(
        task_id="tc-oa-614-584412",
        use_case_name="tobacco_license_consistency_review",
        use_case_version="v1",
        skill_name="tobacco_license_consistency_review",
        skill_version="v1",
        ruleset_version="v1",
        document_type="business_tobacco_consistency",
        status=(ReviewStatus.PENDING_MANUAL_REVIEW if rules else ReviewStatus.REVIEWED),
        risk_level=(RiskLevel.MEDIUM if rules else RiskLevel.NONE),
        needs_manual_review=bool(rules),
        rule_results=list(rules),
        summary="审核完成",
        manual_review=ManualReview(
            status=(ManualReviewStatus.PENDING if rules else ManualReviewStatus.NOT_REQUIRED)
        ),
        created_at=now,
        updated_at=now,
        skill_result={},
    )


def _with_persisted_callback(
    result: ReviewResult,
    *,
    status: str,
    business_accepted: bool | None,
) -> ReviewResult:
    claim = dict(result.skill_result or {})
    oa_claim = dict(claim.get("oa_claim") or {})
    payload = OaAutoReviewCallbackPayload(
        workflow_id=int(oa_claim.get("workflow_id") or 614),
        requestid=int(oa_claim.get("requestid") or 584412),
        submission_version=int(oa_claim.get("submission_version") or 1),
        store_code=str(oa_claim.get("store_code") or "0001"),
        result=_oa_callback_response(result),
    )
    claim["oa_callback_history"] = [{
        "status": status,
        "business_accepted": business_accepted,
        "request_payload": payload.model_dump(mode="json"),
    }]
    return result.model_copy(update={"skill_result": claim})


def _child_result(document_type, fields):
    return _result().model_copy(
        update={
            "task_id": f"child-{document_type}",
            "use_case_name": document_type,
            "skill_name": document_type,
            "document_type": document_type,
            "skill_result": {"normalized_fields": fields},
        }
    )


def _business_fields():
    return {
        "document_type": "business_license",
        "subject_name": "示例商行",
        "business_address": "成都市示例路1号",
        "legal_person": "张三",
        "subject_name_evidence": "名称：示例商行",
        "business_address_evidence": "地址：成都市示例路1号",
        "legal_person_evidence": "经营者：张三",
    }


def _tobacco_fields():
    return {
        "document_type": "tobacco_license",
        "subject_name": "示例商行",
        "business_address": "成都市示例路1号",
        "legal_person": "张三",
        "license_no": "510100000001",
        "valid_to": "2099-12-31",
        "subject_name_evidence": "企业名称：示例商行",
        "business_address_evidence": "经营场所：成都市示例路1号",
        "legal_person_evidence": "负责人：张三",
        "license_no_evidence": "许可证号：510100000001",
        "valid_to_evidence": "有效期至：2099-12-31",
    }


def _source(role, docid, *, mdms=0, mdms1=None):
    return TobaccoLicenseSourceFile(
        requestid=584412,
        workflow_id=614,
        store_code="00001",
        store_name="示例门店",
        mdms=mdms,
        mdms1=mdms1,
        document_role=role,
        docid=docid,
        imagefile_id=docid + 1,
        file_real_path=f"/nas/{role}.jpg",
    )


def _stored(tmp_path, source):
    path = tmp_path / f"{source.document_role}.jpg"
    path.write_bytes(b"image")
    return TobaccoLicenseStoredDocument(
        source=source,
        output_dir=str(tmp_path),
        files=[
            TobaccoLicenseStoredFile(
                file_name=path.name,
                relative_path=path.name,
                local_path=str(path),
                content_type="image/jpeg",
                file_size=path.stat().st_size,
            )
        ],
    )


@pytest.mark.parametrize("entrypoint", ["oa", "console"])
@pytest.mark.parametrize(
    "rpa_status,expected_decision",
    [("FAILED", "manual_review"), ("SUSPECTED", "manual_review"), ("NOT_FOUND", "manual_review"),
     ("ERROR", "manual_review"), ("RUNNING", "manual_review"), ("AUTHENTIC", "pass")],
)
def test_rpa_precedes_business_ocr_and_short_circuits_review(
    monkeypatch, tmp_path, entrypoint, rpa_status, expected_decision,
):
    from app.api import tobacco_license_consistency as api
    from app.api.wecom_frontend import _frontend_tobacco_report
    from app.repositories.review_result_repository import _qc_tobacco_consistency_detail_from_result

    events = []
    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_files,
    )
    monkeypatch.setattr(api, "fetch_latest_tobacco_license_source_files", lambda *args: source_files)

    class OrderedReviewService(ChildReviewService):
        def review(self, review_input, use_case_name=None):
            events.append(use_case_name)
            if use_case_name == "tobacco_license":
                assert review_input.options.get("skip_rpa_verification") is True
            return super().review(review_input, use_case_name)

    original_review = api.tobacco_license_consistency_review_use_case.review

    def consistency_review(context):
        events.append("consistency")
        return original_review(context)

    monkeypatch.setattr(api.tobacco_license_consistency_review_use_case, "review", consistency_review)

    def verify(**kwargs):
        events.append("rpa")
        assert kwargs["certificate_no"] == _tobacco_fields()["license_no"]
        if entrypoint == "oa":
            assert repository.saved[-1].status == ReviewStatus.RUNNING
            assert "正在进行官网验真" in repository.saved[-1].summary
        return {"status": rpa_status}

    monkeypatch.setattr("app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification", verify)
    monkeypatch.setattr(api, "execute_tobacco_rpa_verification", verify)

    def invoke():
        shared = dict(
            sql_client=object(), file_store=StoredDocumentsFileStore(documents),
            repository=repository, document_review_service=OrderedReviewService(),
        )
        if entrypoint == "oa":
            return api.create_oa_auto_review(
                OaAutoReviewRequest(requestid=584412, store_code="00001", franchisee_name="示例商行", workflow_id=614),
                _oa_client={"client": "oa"}, **shared,
            )
        return api.create_consistency_review(
            api.CreateConsistencyReviewRequest(store_identifier="00001", franchisee_name="示例商行"),
            _current_user={"username": "reviewer"}, **shared,
        )

    response = invoke()
    result = repository.saved[-1]
    assert _oa_decision(result) == expected_decision
    audit = result.skill_result["license_no_review"]
    assert audit["candidates_same"] is True
    assert len(audit["rpa_attempts"]) == 1
    assert audit["rpa_attempts"][0]["verified_license_no"] is None
    if expected_decision == "pass":
        assert events == ["tobacco_license", "tobacco_license", "rpa", "business_license", "consistency"]
        assert result.skill_result["rpa_verification"]["status"] == "AUTHENTIC"
        return

    assert events == ["tobacco_license", "tobacco_license", "rpa"]
    assert result.skill_result["consistency_skipped"] is True
    assert [rule.rule_code for rule in result.rule_results] == ["TOBACCO_LICENSE_RPA_VERIFICATION"]
    payload = _oa_response(result)["data"]
    assert payload["field_differences"] == []
    assert payload["mismatch_count"] == 0
    assert payload["decision"] == "manual_review"
    assert payload["needs_manual_review"] is True
    assert payload["manual_review_reason_text"]
    assert result.needs_manual_review is True
    report = _frontend_tobacco_report(_qc_tobacco_consistency_detail_from_result(result), detail=True)
    expected_rpa_status = "ERROR" if rpa_status == "RUNNING" else rpa_status
    assert report["rpa_verification"]["status"] == expected_rpa_status
    if rpa_status == "NOT_FOUND":
        assert "官网未查询到" in payload["manual_review_reason_text"]
        report_rule = report["rule_results"][0]
        assert "人工复核" in report_rule["message"]
    for field in ("name_match", "address_match", "person_match", "type_match", "validity_status"):
        assert report[field] == "未执行"
        if entrypoint == "console":
            assert response["report"][field] == "未执行"
    assert report["overall_result"] == "待校验"
    if entrypoint == "oa":
        invoke()
        assert events == ["tobacco_license", "tobacco_license", "rpa"]


@pytest.mark.parametrize("entrypoint", ["oa", "console"])
@pytest.mark.parametrize(
    "first,second,selected",
    [
        ({"status": "NOT_FOUND"}, {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, "440307139280"),
        ({"status": "AUTHENTIC", "verified_license_no": "443037139280"}, {"status": "NOT_FOUND"}, "443037139280"),
        ({"status": "NOT_FOUND"}, {"status": "AUTHENTIC"}, None),
        ({"status": "NOT_FOUND"}, {"status": "AUTHENTIC", "verified_license_no": "OTHER"}, None),
        ({"status": "AUTHENTIC", "verified_license_no": "443037139280"},
         {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, None),
        ({"status": "FAILED"}, {"status": "SUSPECTED"}, None),
        ({"status": "NOT_FOUND"}, {"status": "NOT_FOUND"}, None),
        ({"status": "ERROR"}, {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, None),
        ({"status": "AUTHENTIC", "verified_license_no": "443037139280"}, TimeoutError(), None),
        ({"status": "UNKNOWN"}, {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, None),
        ({"status": "NOT_FOUND", "verification_conflict": True},
         {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, None),
        ({"status": "AUTHENTIC", "verified_license_no": "440307139280"},
         {"status": "AUTHENTIC", "verified_license_no": "440307139280"}, None),
    ],
)
@pytest.mark.usefixtures("default_tobacco_models")
def test_l05020144_dual_license_number_review(
    monkeypatch, tmp_path, entrypoint, first, second, selected
):
    from app.api import tobacco_license_consistency as api
    from app.api.wecom_frontend import _frontend_tobacco_report
    from app.repositories.review_result_repository import _qc_tobacco_consistency_detail_from_result

    sources = [
        _source(role, index).model_copy(update={"store_code": "L05020144"})
        for index, role in enumerate(("business_license", "tobacco_license"), 1001)
    ]
    repository = NewResultRepository()
    service = DualModelReviewService(main_license_no="443037139280", review_license_no="440307139280")
    calls = []

    def verify(**kwargs):
        number = kwargs["certificate_no"]
        calls.append(number)
        output = first if number == "443037139280" else second
        if isinstance(output, Exception):
            raise output
        return {
            "certificate_no": number, "job_uuid": f"job-{len(calls)}",
            "evidence": "官网查询记录", "raw_yindao_response": {"internal": "hidden"},
            **output,
        }

    shared = dict(
        sql_client=object(), repository=repository, document_review_service=service,
        file_store=StoredDocumentsFileStore([_stored(tmp_path, source) for source in sources]),
    )
    if entrypoint == "oa":
        monkeypatch.setattr("app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
                            lambda *args, **kwargs: sources)
        monkeypatch.setattr("app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification", verify)
        request = OaAutoReviewRequest(requestid=584412, store_code="L05020144",
                                      franchisee_name="示例商行", workflow_id=614)
        for _ in range(2):
            response = create_oa_auto_review(request, _oa_client={"client": "oa"}, **shared)
        assert response["data"]["decision"] == ("pass" if selected else "manual_review")
    else:
        monkeypatch.setattr(api, "fetch_latest_tobacco_license_source_files", lambda *args: sources)
        monkeypatch.setattr(api, "execute_tobacco_rpa_verification", verify)
        response = api.create_consistency_review(
            api.CreateConsistencyReviewRequest(store_identifier="L05020144", franchisee_name="示例商行"),
            _current_user={"username": "reviewer"}, **shared,
        )
        assert response["report"]["overall_result"] == ("通过" if selected else "待校验")
        if selected:
            assert response["report"]["tobacco_license_no"] == selected

    result = repository.saved[-1]
    audit = result.skill_result["license_no_review"]
    report = _frontend_tobacco_report(_qc_tobacco_consistency_detail_from_result(result), detail=True)
    assert report["license_no_review"] == audit
    assert service.calls == ["qwen4-max", "qwen3.5-ocr"]
    assert calls == ["443037139280", "440307139280"]
    assert audit["candidates_same"] is False and audit["disagreement_reason"]
    assert audit["main"]["license_no"] == "443037139280"
    assert audit["reviewer"]["license_no_evidence"] == "许可证号：440307139280"
    assert audit["reviewer"]["metadata"]["llm_file_extractor"]["model"] == "qwen3.5-ocr"
    attempts = audit["rpa_attempts"]
    assert len(attempts) == 2
    assert attempts[0]["task_id"] == "job-1" and attempts[0]["evidence"] == "官网查询记录"
    assert attempts[0]["verified_license_no"] == first.get("verified_license_no")
    assert audit["selected_license_no"] == selected
    callback = _oa_callback_response(result)["data"]
    assert "raw_yindao_response" not in str(callback)
    if selected:
        fields = result.skill_result["comparison"]["tobacco_license"]
        assert fields["license_no"] == report["tobacco_license_no"] == selected
        assert fields["license_no_evidence"] == f"许可证号：{selected}"
    else:
        assert result.status == ReviewStatus.PENDING_MANUAL_REVIEW
        assert result.needs_manual_review and audit["manual_review_reason"]
        assert callback["decision"] == "exception" and callback["review_decision"] == "manual_review"
        assert callback["error"]["retryable"] is False and callback["next_node_review_required"]
        assert "reject_reasons" not in callback and report["consistency_skipped"]


@pytest.mark.parametrize(
    "main,reviewer,expected",
    [
        ("5101001111170", "510100111170", "510100111170"),
        ("510100111170", "51010011117", "510100111170"),
        ("5101001111170", "5101001111170", None),
        ("51010011117A", "５１０１００１１１１７０", None),
    ],
)
@pytest.mark.usefixtures("default_tobacco_models")
def test_oa_only_verifies_twelve_digit_candidates(monkeypatch, tmp_path, main, reviewer, expected):
    sources = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    repository = NewResultRepository()
    calls = []
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: sources,
    )
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification",
        lambda **kwargs: calls.append(kwargs["certificate_no"]) or {"status": "AUTHENTIC"},
    )
    response = create_oa_auto_review(
        OaAutoReviewRequest(requestid=584412, store_code="00001", franchisee_name="示例商行", workflow_id=614),
        _oa_client={"client": "oa"}, sql_client=object(), repository=repository,
        file_store=StoredDocumentsFileStore([_stored(tmp_path, source) for source in sources]),
        document_review_service=DualModelReviewService(main_license_no=main, review_license_no=reviewer),
    )
    skill = repository.saved[-1].skill_result
    audit = skill["license_no_review"]
    assert calls == ([expected] if expected else [])
    assert (audit["main"]["license_no"], audit["reviewer"]["license_no"]) == (main, reviewer)
    assert audit["selected_license_no"] == expected
    if expected:
        assert audit["decision"] == "single_candidate"
        assert response["data"]["decision"] == "pass"
        fields = skill["comparison"]["tobacco_license"]
        assert fields["license_no"] == expected
        assert fields["license_no_evidence"] == f"许可证号：{expected}"
    else:
        assert response["data"]["decision"] == "manual_review"
        assert skill["consistency_skipped"] and not audit["rpa_attempts"]
        assert "12 位" in audit["manual_review_reason"]


@pytest.mark.parametrize("problem", ["missing_number", "conflicting_candidates", "reviewer_timeout", "missing_review_number"])
@pytest.mark.usefixtures("default_tobacco_models")
def test_precheck_does_not_guess_license_number(monkeypatch, tmp_path, problem):
    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    if problem == "conflicting_candidates":
        source_files.append(_source("tobacco_license", 1003))
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    calls = []

    class MissingNumberReviewService(ChildReviewService):
        def review(self, review_input, use_case_name=None):
            result = super().review(review_input, use_case_name)
            if use_case_name == "tobacco_license":
                reviewer = review_input.options.get("tobacco_license_ocr_model") == "qwen3.5-ocr"
                if reviewer and problem == "reviewer_timeout":
                    raise TimeoutError("reviewer timeout")
                if reviewer or problem == "missing_number":
                    result.skill_result["normalized_fields"]["license_no"] = None
            return result

    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_files,
    )
    monkeypatch.setattr(
        "app.services.oa_tobacco_auto_review.execute_tobacco_rpa_verification",
        lambda **kwargs: calls.append(kwargs) or {"status": "AUTHENTIC"},
    )
    response = create_oa_auto_review(
        OaAutoReviewRequest(requestid=584412, store_code="00001", franchisee_name="示例商行", workflow_id=614),
        _oa_client={"client": "oa"}, sql_client=object(),
        file_store=StoredDocumentsFileStore(documents), repository=repository,
        document_review_service=(ConflictingChildReviewService() if problem == "conflicting_candidates"
                                 else MissingNumberReviewService()),
    )
    assert calls == []
    assert response["data"]["decision"] == "manual_review"
    assert repository.saved[-1].skill_result["license_no_review"]["decision"] == "manual_review"


@pytest.mark.parametrize("confirmed,expected", [("510100000002", ["510100000002"]), ("CORRECTED-001", [])])
def test_console_precheck_verifies_confirmed_license_number(monkeypatch, tmp_path, confirmed, expected):
    from app.api import tobacco_license_consistency as api

    source_files = [_source("business_license", 1001), _source("tobacco_license", 1002)]
    documents = [_stored(tmp_path, source) for source in source_files]
    repository = NewResultRepository()
    numbers = []
    monkeypatch.setattr(api, "fetch_latest_tobacco_license_source_files", lambda *args: source_files)
    monkeypatch.setattr(api, "execute_tobacco_rpa_verification", lambda **kwargs: numbers.append(kwargs["certificate_no"]) or {"status": "FAILED", "certificate_no": kwargs["certificate_no"]})
    response = api.create_consistency_review(
        api.CreateConsistencyReviewRequest(
            store_identifier="00001", franchisee_name="示例商行",
            tobacco_license_fields={"license_no": confirmed},
        ),
        _current_user={"username": "reviewer"}, sql_client=object(),
        file_store=StoredDocumentsFileStore(documents), repository=repository,
        document_review_service=ChildReviewService(),
    )
    assert numbers == expected
    audit = response["report"]["license_no_review"]
    assert audit["main"]["license_no"] == "510100000001"
    assert audit["confirmed_license_no"] == confirmed
    assert response["report"]["tobacco_license_no"] == confirmed
    assert repository.saved[-1].skill_result["tobacco_license_fields"]["license_no"] == confirmed
    if not expected:
        assert audit["decision"] == "manual_review" and "12 位" in audit["manual_review_reason"]


@pytest.mark.parametrize(
    "decision,expected",
    [("APPROVE", "approved"), ("REJECT", "rejected"),
     ("REQUEST_MORE_INFO", "request_more_info")],
)
@pytest.mark.parametrize("reviewer_ids,admin_ids", [("", ""), ("reviewer-1", "admin-1")])
def test_signed_wecom_user_outside_role_lists_can_decide_oa_review(
    monkeypatch, decision, expected, reviewer_ids, admin_ids
):
    monkeypatch.setattr(settings, "wecom_reviewer_user_ids", reviewer_ids)
    monkeypatch.setattr(settings, "wecom_admin_user_ids", admin_ids)
    repository = ManualReviewRepository()
    app.dependency_overrides[get_review_repository] = lambda: repository
    app.dependency_overrides[get_oa_manual_review_callback_client] = lambda: None
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_NAME, _sign_token({
        "username": "other-user", "display_name": "企微操作人",
        "provider": "wecom", "external_id": "other-user",
        "expires_at": int(time()) + 3600,
    }))
    try:
        response = client.post(
            "/api/v1/tobacco-license-consistency/reviews/tc-oa-614-584412/manual-review",
            json={"decision": decision, "comment": "已核对材料"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert repository.call["decision"] == expected
    assert repository.call["reviewer_id"] == "other-user"
    assert repository.call["reviewer_username"] == "企微操作人"


def test_signed_wecom_user_outside_role_lists_can_retry_oa_callback(monkeypatch):
    monkeypatch.setattr(settings, "wecom_reviewer_user_ids", "reviewer-1")
    monkeypatch.setattr(settings, "wecom_admin_user_ids", "admin-1")
    result = _result().model_copy(update={"skill_result": {
        "oa_claim": {"workflow_id": 614, "requestid": 584412, "store_code": "0001"},
    }})
    repository = NewResultRepository()
    repository.saved.append(_with_persisted_callback(
        result, status="FAILED", business_accepted=False,
    ))
    callback_client = CapturingCallbackClient()
    app.dependency_overrides[get_review_repository] = lambda: repository
    app.dependency_overrides[get_oa_manual_review_callback_client] = lambda: callback_client
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_NAME, _sign_token({
        "username": "other-user", "display_name": "企微重试人",
        "provider": "wecom", "external_id": "other-user",
        "expires_at": int(time()) + 3600,
    }))
    try:
        response = client.post(
            "/api/v1/tobacco-license-consistency/reviews/tc-oa-614-584412/oa-callback"
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert len(callback_client.payloads) == 1
    audit = repository.saved[-1].skill_result["oa_callback_history"][-1]
    assert audit["trigger"] == "manual_retry"
    assert audit["retry_operator_user_id"] == "other-user"
    assert audit["retry_operator_name"] == "企微重试人"


@pytest.mark.parametrize("endpoint,body", [
    ("manual-review", {"decision": "APPROVE", "comment": "已核对材料"}),
    ("oa-callback", None),
])
@pytest.mark.parametrize("cookie", [None, "invalid-session"])
def test_oa_manual_mutations_require_valid_session(endpoint, body, cookie):
    class NoWritesRepository:
        def __getattr__(self, name):
            raise AssertionError(f"unauthenticated request reached repository.{name}")

    app.dependency_overrides[get_review_repository] = lambda: NoWritesRepository()
    app.dependency_overrides[get_oa_manual_review_callback_client] = lambda: None
    client = TestClient(app)
    if cookie:
        client.cookies.set(SESSION_COOKIE_NAME, cookie)
    try:
        response = client.post(
            f"/api/v1/tobacco-license-consistency/reviews/task-1/{endpoint}",
            json=body,
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
