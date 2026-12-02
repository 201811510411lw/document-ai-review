from datetime import datetime, timezone

from app.integrations.starrocks.tobacco_license_sources import TobaccoLicenseSourceFile
from app.models import ManualReview, ManualReviewStatus, ReviewResult, ReviewStatus, RiskLevel
from app.services.oa_review_recovery import OaReviewRecoveryScheduler
from app.services.oa_auto_review_callback import OaAutoReviewCallbackPayload
from app.services.tobacco_license_files import TobaccoLicenseStoredDocument, TobaccoLicenseStoredFile


class RecordingRepository:
    def __init__(self, result: ReviewResult) -> None:
        self.result = result
        self.saved: list[ReviewResult] = []

    def list_review_results(self) -> list[ReviewResult]:
        return [self.saved[-1] if self.saved else self.result]

    def save(self, result: ReviewResult) -> None:
        self.saved.append(result)

    def get_by_task_id(self, task_id: str) -> ReviewResult | None:
        result = self.saved[-1] if self.saved else self.result
        return result if result.task_id == task_id else None


class CapturingCallbackClient:
    def __init__(self) -> None:
        self.payloads = []

    def send_once(self, payload):
        self.payloads.append(payload)


class RecordingFileStore:
    def __init__(self, stored: list[TobaccoLicenseStoredDocument]) -> None:
        self.stored = stored
        self.calls = 0

    def store_source_files(self, source_files):
        self.calls += 1
        return self.stored


def test_recovery_does_not_backfill_fresh_running_claim(monkeypatch):
    source, stored = _source_and_stored_document()
    source_queries = []
    monkeypatch.setattr(
        "app.services.oa_review_recovery.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_queries.append((args, kwargs)) or [source],
    )
    repository = RecordingRepository(_running_result())
    file_store = RecordingFileStore([stored])
    scheduler = OaReviewRecoveryScheduler(
        repository=repository,
        callback_client=object(),
        source_client=object(),
        file_store=file_store,
    )

    scheduler.run_once()

    assert source_queries == []
    assert file_store.calls == 0
    assert repository.saved == []


def test_recovery_still_backfills_terminal_result(monkeypatch):
    source, stored = _source_and_stored_document()
    source_queries = []
    monkeypatch.setattr(
        "app.services.oa_review_recovery.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_queries.append((args, kwargs)) or [source],
    )
    result = _result(ReviewStatus.FAILED)
    skill_result = dict(result.skill_result or {})
    skill_result["oa_callback"] = {"status": "SENT", "business_accepted": True}
    history = list(skill_result.get("oa_callback_history") or [])
    history[-1] = {**history[-1], "business_accepted": True}
    skill_result["oa_callback_history"] = history
    repository = RecordingRepository(result.model_copy(update={"skill_result": skill_result}))
    file_store = RecordingFileStore([stored])
    scheduler = OaReviewRecoveryScheduler(
        repository=repository,
        callback_client=object(),
        source_client=object(),
        file_store=file_store,
    )

    scheduler.run_once()

    assert len(source_queries) == 1
    assert file_store.calls == 1
    assert len(repository.saved) == 1
    source_evidence = repository.saved[0].skill_result["source_evidence"]["source"]
    assert source_evidence["requestid"] == 584412
    assert source_evidence["workflow_id"] == 614


def test_recovery_skips_terminal_source_file_preparation_failure(monkeypatch):
    source_queries = []
    monkeypatch.setattr(
        "app.services.oa_review_recovery.fetch_tobacco_license_source_files_by_request",
        lambda *args, **kwargs: source_queries.append((args, kwargs)),
    )
    result = _result(ReviewStatus.FAILED)
    skill_result = dict(result.skill_result or {})
    skill_result["oa_error"] = {
        "code": "SOURCE_FILE_PREPARATION_FAILED",
        "message": "OA 附件准备失败，未进入官网验真",
        "retryable": True,
    }
    skill_result["oa_callback"] = {"status": "SENT", "business_accepted": True}
    history = list(skill_result.get("oa_callback_history") or [])
    history[-1] = {**history[-1], "business_accepted": True}
    skill_result["oa_callback_history"] = history
    repository = RecordingRepository(result.model_copy(update={"skill_result": skill_result}))
    file_store = RecordingFileStore([])
    scheduler = OaReviewRecoveryScheduler(
        repository=repository,
        callback_client=object(),
        source_client=object(),
        file_store=file_store,
    )

    scheduler.run_once()

    assert source_queries == []
    assert file_store.calls == 0
    assert repository.saved == []


def test_recovery_callback_preserves_submission_version():
    result = _result(ReviewStatus.PENDING_MANUAL_REVIEW).model_copy(
        update={
            "task_id": "tc-oa-614-584412-s2",
            "skill_result": {
                "oa_claim": {
                    "workflow_id": 614,
                    "requestid": 584412,
                    "submission_version": 2,
                    "store_code": "00001",
                },
                "oa_callback": {"status": "PENDING"},
            },
        }
    )
    result = _with_persisted_callback(result)
    repository = RecordingRepository(result)
    callback_client = CapturingCallbackClient()
    scheduler = OaReviewRecoveryScheduler(
        repository=repository,
        callback_client=callback_client,
    )

    scheduler.run_once()

    assert callback_client.payloads[0].submission_version == 2
    assert callback_client.payloads[0].result["data"]["task_id"] == result.task_id


def _source_and_stored_document():
    source = TobaccoLicenseSourceFile(
        requestid=584412,
        workflow_id=614,
        store_code="00001",
        document_role="business_license",
        file_real_path="/data/license.zip",
        docid=1001,
        imagefile_id=2001,
    )
    stored = TobaccoLicenseStoredDocument(
        source=source,
        output_dir="/document-ai-review/tobacco_license/00001/584412_1001_2001",
        files=[
            TobaccoLicenseStoredFile(
                file_name="business-license.jpg",
                relative_path="00001/584412_1001_2001/business-license.jpg",
                local_path="/document-ai-review/tobacco_license/00001/584412_1001_2001/business-license.jpg",
                content_type="image/jpeg",
                file_size=1024,
            )
        ],
    )
    return source, stored


def _running_result() -> ReviewResult:
    return _result(ReviewStatus.RUNNING)


def _result(status: ReviewStatus) -> ReviewResult:
    now = datetime.now(timezone.utc)
    skill_result = {
        "oa_claim": {
            "workflow_id": 614,
            "requestid": 584412,
            "store_code": "00001",
        }
    }
    if status != ReviewStatus.RUNNING:
        skill_result["oa_callback"] = {"status": "SENT"}
    result = ReviewResult(
        task_id="tc-oa-614-584412",
        use_case_name="tobacco_license_consistency_review",
        use_case_version="v1",
        skill_name="tobacco_license_consistency_review",
        skill_version="v1",
        ruleset_version="v1",
        document_type="business_tobacco_consistency",
        status=status,
        risk_level=RiskLevel.NONE,
        needs_manual_review=False,
        rule_results=[],
        summary="OA 自动审核执行中",
        manual_review=ManualReview(status=ManualReviewStatus.NOT_REQUIRED),
        created_at=now,
        updated_at=now,
        skill_result=skill_result,
    )
    if status != ReviewStatus.RUNNING:
        payload = OaAutoReviewCallbackPayload(
            workflow_id=614,
            requestid=584412,
            store_code="00001",
            result={"code": 0, "message": "success", "data": {"task_id": result.task_id}},
        )
        result = result.model_copy(update={
            "skill_result": {
                **skill_result,
                "oa_callback_history": [{
                    "status": "SENT",
                    "business_accepted": None,
                    "request_payload": payload.model_dump(mode="json"),
                }],
            },
        })
    return result


def _with_persisted_callback(result: ReviewResult) -> ReviewResult:
    skill_result = dict(result.skill_result or {})
    claim = dict(skill_result.get("oa_claim") or {})
    payload = OaAutoReviewCallbackPayload(
        workflow_id=int(claim.get("workflow_id") or 614),
        requestid=int(claim.get("requestid") or 584412),
        submission_version=int(claim.get("submission_version") or 1),
        store_code=str(claim.get("store_code") or "00001"),
        result={"code": 0, "message": "success", "data": {"task_id": result.task_id}},
    )
    skill_result["oa_callback_history"] = [{
        "status": "SENT",
        "business_accepted": None,
        "request_payload": payload.model_dump(mode="json"),
    }]
    return result.model_copy(update={"skill_result": skill_result})


def _failed_callback_result(*, attempts=1, code=None, trigger="auto_review"):
    from app.api.tobacco_license_consistency import _oa_callback_state
    from app.services.oa_auto_review_callback import OaAutoReviewCallbackDelivery

    result = _result(ReviewStatus.FAILED)
    payload = OaAutoReviewCallbackPayload.model_validate(result.skill_result["oa_callback_history"][-1]["request_payload"])
    state = _oa_callback_state(
        "FAILED", trigger=trigger, request_payload=payload,
        delivery=OaAutoReviewCallbackDelivery(
            target="https://oa.example.test/callback", attempt_count=attempts,
            http_status=200 if code else 503,
            response_body={"code": code} if code else None,
            business_accepted=False if code else None,
        ),
    )
    return result.model_copy(update={"skill_result": {
        **result.skill_result, "oa_callback": state, "oa_callback_history": [state],
    }})


def test_recovery_uses_remaining_real_attempt_budget_and_survives_restart(monkeypatch):
    import httpx
    from app.services.oa_auto_review_callback import HttpOaAutoReviewCallbackClient

    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return httpx.Response(503, request=httpx.Request("POST", url))
    monkeypatch.setattr("app.services.oa_auto_review_callback.httpx.post", post)
    repository = RecordingRepository(_failed_callback_result(attempts=3))
    for _ in range(6):
        OaReviewRecoveryScheduler(repository, HttpOaAutoReviewCallbackClient(
            "https://oa.example.test/callback", sleep=lambda _: None,
        )).run_once()
    assert len(calls) == 1
    state = repository.list_review_results()[0].skill_result["oa_callback"]
    assert state["retry"]["attempts_used"] == 4
    assert state["retry"]["exhausted"] is True
    assert state["retry"]["stop_reason"] == "自动重试次数已用尽，请到 OA 处理"


def test_permission_denied_gets_only_one_recovery_attempt(monkeypatch):
    import httpx
    from app.services.oa_auto_review_callback import HttpOaAutoReviewCallbackClient

    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return httpx.Response(200, json={"code": "NO_PERMISSION"}, request=httpx.Request("POST", url))
    monkeypatch.setattr("app.services.oa_auto_review_callback.httpx.post", post)
    repository = RecordingRepository(_failed_callback_result(code="NO_PERMISSION"))
    for _ in range(6):
        OaReviewRecoveryScheduler(repository, HttpOaAutoReviewCallbackClient(
            "https://oa.example.test/callback", sleep=lambda _: None,
        )).run_once()
    assert len(calls) == 1
    state = repository.list_review_results()[0].skill_result["oa_callback"]
    assert state["retry"]["attempts_used"] == state["retry"]["max_attempts"] == 2
    assert state["retry"]["exhausted"] is True


def test_legacy_sent_no_permission_history_already_exhausted_is_not_retried():
    result = _failed_callback_result(code="NO_PERMISSION")
    state = {key: value for key, value in result.skill_result["oa_callback"].items() if key != "retry"}
    state.update(status="SENT", business_accepted=None)
    previous = dict(state)
    state["trigger"] = "recovery"
    result.skill_result.update(oa_callback=state, oa_callback_history=[previous, state])
    repository = RecordingRepository(result)
    client = CapturingCallbackClient()
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert client.payloads == []
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["exhausted"] is True


def test_old_auto_acceptance_does_not_block_new_manual_failure():
    result = _failed_callback_result(code="NO_PERMISSION", trigger="manual_review")
    old = {**result.skill_result["oa_callback"], "trigger": "auto_review", "business_accepted": True}
    result.skill_result["oa_callback_history"].insert(0, old)
    client = CapturingCallbackClient()
    repository = RecordingRepository(result)
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert len(client.payloads) == 1
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["attempts_used"] == 2


def test_recovery_reserves_before_send_and_keeps_budget_after_process_loss():
    import pytest

    repository = RecordingRepository(_failed_callback_result(attempts=3))
    class InterruptedClient:
        def send_once(self, payload):
            assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["attempts_used"] == 4
            raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        OaReviewRecoveryScheduler(repository, InterruptedClient()).run_once()
    repository.saved[-1].skill_result["oa_callback"]["updated_at"] = "2020-01-01T00:00:00+00:00"
    client = CapturingCallbackClient()
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert client.payloads == []
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["exhausted"] is True


def test_explicit_manual_retry_starts_new_budget():
    from app.api.tobacco_license_consistency import _oa_callback_state
    from app.services.oa_callback_retry import callback_retry_budget

    previous = _failed_callback_result(attempts=4).skill_result["oa_callback"]
    current = _oa_callback_state("FAILED", trigger="manual_retry")
    budget = callback_retry_budget(current, [previous, current])
    assert budget.attempts_used == 1
    assert budget.max_attempts == 4
    assert budget.exhausted is False


def test_generic_business_rejection_stops_after_three_extra_attempts(monkeypatch):
    import httpx
    from app.services.oa_auto_review_callback import HttpOaAutoReviewCallbackClient

    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return httpx.Response(200, json={"success": False}, request=httpx.Request("POST", url))
    monkeypatch.setattr("app.services.oa_auto_review_callback.httpx.post", post)
    repository = RecordingRepository(_failed_callback_result())
    for _ in range(7):
        OaReviewRecoveryScheduler(repository, HttpOaAutoReviewCallbackClient(
            "https://oa.example.test/callback", sleep=lambda _: None,
        )).run_once()
    assert len(calls) == 3
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["exhausted"] is True


def test_network_failure_on_permission_retry_cannot_expand_permission_budget(monkeypatch):
    import httpx
    from app.services.oa_auto_review_callback import HttpOaAutoReviewCallbackClient

    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        raise httpx.ConnectError("connection failed")
    monkeypatch.setattr("app.services.oa_auto_review_callback.httpx.post", post)
    repository = RecordingRepository(_failed_callback_result(code="NO_PERMISSION"))
    for _ in range(4):
        OaReviewRecoveryScheduler(repository, HttpOaAutoReviewCallbackClient(
            "https://oa.example.test/callback", sleep=lambda _: None,
        )).run_once()
    assert len(calls) == 1
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["max_attempts"] == 2


def test_recovery_does_not_send_again_while_another_worker_has_reserved():
    import pytest

    repository = RecordingRepository(_failed_callback_result())
    class InterruptedClient:
        def send_once(self, payload):
            raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        OaReviewRecoveryScheduler(repository, InterruptedClient()).run_once()
    client = CapturingCallbackClient()
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert client.payloads == []
    assert repository.list_review_results()[0].skill_result["oa_callback"]["retry"]["attempts_used"] == 2


def test_permission_budget_is_not_restored_when_history_is_truncated():
    result = _failed_callback_result(code="NO_PERMISSION")
    state = result.skill_result["oa_callback"]
    state["retry"].update(attempts_used=2, exhausted=True)
    result.skill_result["oa_callback_history"] = [state]
    repository = RecordingRepository(result)
    client = CapturingCallbackClient()
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert client.payloads == []


def test_recovery_skips_old_auto_payload_after_manual_decision_commits():
    result = _failed_callback_result()
    result.manual_review = ManualReview(
        status=ManualReviewStatus.COMPLETED, action="rejected", reviewed_at=datetime.now(timezone.utc),
    )
    repository = RecordingRepository(result)
    client = CapturingCallbackClient()
    OaReviewRecoveryScheduler(repository, client).run_once()
    assert client.payloads == []
    assert repository.saved == []
