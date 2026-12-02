from datetime import datetime, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException

from app.api.tobacco_license_consistency import (
    TobaccoManualReviewRequest,
    get_consistency_oa_result,
    manual_review_consistency_result,
    retry_oa_review_callback,
)
from app.integrations.mysql_client import MySqlSettings
from app.integrations.oa_user_identity import OaUserIdentity, OaUserIdentityError
from app.models import ManualReview, ManualReviewStatus, ReviewResult, ReviewStatus, RiskLevel
from app.repositories import MySQLReviewResultRepository
from app.services.oa_workflow_action import HttpOaWorkflowActionClient
from app.services.oa_review_recovery import OaReviewRecoveryScheduler
from tests.mysql_repository_stub import install_mysql_repository_stub


TASK_ID = "tc-oa-614-584412"
REVIEWER = {
    "username": "LSYM006063", "external_id": "LSYM006063",
    "display_name": "审核员", "provider": "wecom",
}


class IdentityResolver:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def resolve(self, user_id):
        self.calls.append(user_id)
        if self.error:
            raise self.error
        return OaUserIdentity(oa_user_id=6272, oa_login_id=user_id)


class NoSend:
    def send_once(self, payload):
        raise AssertionError("unexpected OA request")


def _repository(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = MySQLReviewResultRepository(MySqlSettings(
        host="127.0.0.1", port=3306, user="review", password="secret",
        database="document_ai_review",
    ))
    return repository, storage


def _result(*, oa=True):
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    return ReviewResult(
        task_id=TASK_ID,
        use_case_name="tobacco_license_consistency_review",
        use_case_version="v1",
        skill_name="tobacco_license_consistency_review",
        skill_version="v1",
        ruleset_version="v1",
        document_type="business_tobacco_consistency",
        status=ReviewStatus.PENDING_MANUAL_REVIEW,
        risk_level=RiskLevel.NONE,
        needs_manual_review=True,
        summary="待人工审核",
        manual_review=ManualReview(status=ManualReviewStatus.PENDING),
        created_at=now,
        updated_at=now,
        skill_result={"oa_claim": {
            "workflow_id": 614, "requestid": 584412, "store_code": "0001",
        }} if oa else {},
    )


def _manual(repository, resolver, client, *, user=REVIEWER):
    return manual_review_consistency_result(
        TASK_ID,
        TobaccoManualReviewRequest(decision="APPROVE", comment="人工核对"),
        _current_user=user,
        repository=repository,
        callback_client=client,
        identity_resolver=resolver,
    )


def _workflow_client(calls, *, action_body=None):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")

    def post(url, **kwargs):
        calls.append((url, kwargs))
        body = (
            {"status": True, "code": 0, "token": "test-token"}
            if url.endswith("applytoken") else (action_body or {"code": "SUCCESS"})
        )
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    return HttpOaWorkflowActionClient(
        "https://oa.example.test", app_id="test-app",
        server_public_key=public_key, server_secret="test-secret", post=post,
    ), private_key


def test_first_oa_manual_action_persists_id_and_posts_standard_workflow(monkeypatch):
    repository, _ = _repository(monkeypatch)
    repository.save(_result())
    resolver = IdentityResolver()
    calls = []
    client, private_key = _workflow_client(calls)

    response = _manual(repository, resolver, client)

    persisted = repository.get_by_task_id(TASK_ID)
    assert resolver.calls == ["LSYM006063"]
    assert persisted.manual_review.oa_user_id == 6272
    assert response["payload"]["manual_review"]["oa_user_id"] == 6272
    assert response["oa_callback"]["business_accepted"] is True
    assert response["oa_callback"]["delivery_kind"] == "workflow_action"
    assert response["oa_callback"]["automatic_retry_allowed"] is False
    assert response["oa_callback"]["request_body"] == {
        "requestId": "584412", "remark": "人工核对",
    }
    assert response["oa_callback"]["request_content_type"].startswith(
        "application/x-www-form-urlencoded"
    )
    assert "test-token" not in str(response["oa_callback"]["request_body"])
    assert len(calls) == 2
    assert calls[1][0].endswith("/api/workflow/paService/submitRequest")
    assert "/bicallback/" not in calls[1][0]
    assert calls[1][1]["data"] == {"requestId": "584412", "remark": "人工核对"}
    import base64
    encrypted_id = base64.b64decode(calls[1][1]["headers"]["userid"])
    assert private_key.decrypt(encrypted_id, padding.PKCS1v15()) == b"6272"
    assert persisted.skill_result["oa_callback_history"][-1]["request_payload"]["result"]["data"]["manual_review"]["oa_user_id"] == 6272


@pytest.mark.parametrize("code,status", [("missing", 409), ("ambiguous", 409), ("unavailable", 503)])
def test_failed_oa_lookup_has_no_mutation_or_http(monkeypatch, code, status):
    repository, storage = _repository(monkeypatch)
    repository.save(_result())
    before = repository.get_by_task_id(TASK_ID).model_dump(mode="json")
    before_sql = len(storage["executed_sql"])
    resolver = IdentityResolver(OaUserIdentityError(code, "private database detail"))

    with pytest.raises(HTTPException) as error:
        _manual(repository, resolver, NoSend())

    assert error.value.status_code == status
    assert error.value.detail["code"] == f"OA_USER_IDENTITY_{code.upper()}"
    assert repository.get_by_task_id(TASK_ID).model_dump(mode="json") == before
    assert not any("UPDATE review_results" in sql for sql in storage["executed_sql"][before_sql:])


def test_non_oa_review_skips_identity_lookup(monkeypatch):
    repository, _ = _repository(monkeypatch)
    repository.save(_result(oa=False))
    resolver = IdentityResolver(OaUserIdentityError("unavailable", "must not look up"))

    response = _manual(repository, resolver, NoSend(), user={"username": "web-reviewer"})

    assert resolver.calls == []
    assert response["payload"]["manual_review"]["oa_user_id"] is None
    assert repository.get_by_task_id(TASK_ID).manual_review.status == ManualReviewStatus.COMPLETED


def test_idempotent_manual_action_skips_lookup_and_http(monkeypatch):
    repository, _ = _repository(monkeypatch)
    repository.save(_result())
    calls = []
    client, _ = _workflow_client(calls)
    _manual(repository, IdentityResolver(), client)
    resolver = IdentityResolver(OaUserIdentityError("unavailable", "must not look up"))

    response = _manual(repository, resolver, NoSend())

    assert response["idempotent"] is True
    assert resolver.calls == []
    assert len(calls) == 2
    assert repository.get_by_task_id(TASK_ID).manual_review.oa_user_id == 6272


def test_missing_workflow_configuration_has_no_mutation(monkeypatch):
    repository, _ = _repository(monkeypatch)
    repository.save(_result())
    resolver = IdentityResolver()
    before = repository.get_by_task_id(TASK_ID).model_dump(mode="json")

    with pytest.raises(HTTPException) as error:
        _manual(repository, resolver, None)

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "OA_WORKFLOW_AUTH_NOT_CONFIGURED"
    assert resolver.calls == []
    assert repository.get_by_task_id(TASK_ID).model_dump(mode="json") == before


def test_completed_manual_action_cannot_retry_through_robot_callback(monkeypatch):
    repository, _ = _repository(monkeypatch)
    repository.save(_result())
    calls = []
    client, _ = _workflow_client(calls)
    _manual(repository, IdentityResolver(), client)

    with pytest.raises(HTTPException) as error:
        retry_oa_review_callback(
            TASK_ID, _current_user=REVIEWER, repository=repository,
            callback_client=NoSend(),
        )

    assert error.value.status_code == 409
    assert error.value.detail["code"] == "OA_MANUAL_ACTION_NOT_REPLAYABLE"
    assert len(calls) == 2


@pytest.mark.parametrize("action_body,expected_status", [
    ({"code": "SUCCESS"}, "SENT"),
    ({"code": "NO_PERMISSION"}, "FAILED"),
])
def test_manual_action_cannot_be_polled_or_recovered_as_robot_result(
    monkeypatch, action_body, expected_status
):
    repository, _ = _repository(monkeypatch)
    repository.save(_result())
    calls = []
    client, _ = _workflow_client(calls, action_body=action_body)

    response = _manual(repository, IdentityResolver(), client)

    assert response["oa_callback"]["status"] == expected_status
    assert repository.get_by_task_id(TASK_ID).manual_review.status == ManualReviewStatus.COMPLETED
    with pytest.raises(HTTPException) as error:
        get_consistency_oa_result(TASK_ID, _oa_client={"client": "oa"}, repository=repository)
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "OA_MANUAL_ACTION_NOT_REPLAYABLE"

    monkeypatch.setattr(
        "app.services.oa_review_recovery.OaTobaccoAutoReviewService.recover_stale_claims",
        lambda self: 0,
    )
    OaReviewRecoveryScheduler(repository=repository, callback_client=NoSend()).run_once()
    assert len(calls) == 2
    assert repository.get_by_task_id(TASK_ID).skill_result["oa_callback"]["status"] == expected_status
