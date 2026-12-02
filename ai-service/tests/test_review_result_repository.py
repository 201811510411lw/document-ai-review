from datetime import datetime, timezone
from json import loads

import pymysql
import pytest

from app.models import (
    ManualReview,
    ManualReviewStatus,
    ReviewInput,
    ReviewResult,
    ReviewStatus,
    RiskLevel,
)
from app.integrations.mysql_client import MySqlSettings
from app.repositories import (
    MySQLReviewResultRepository,
    build_review_result_repository_from_env,
    reset_review_result_repository_cache,
)
from app.repositories.review_result_repository import (
    ManualReviewAlreadyCompleted,
    ManualReviewMutation,
    _manual_review_payload,
    _try_create_index,
)
from app.services.review_service import ReviewService
from app.workflows.runtime import ReviewGraphDefinition, ReviewRuntimeEntry
from tests.mysql_repository_stub import install_mysql_repository_stub


class IndexPermissionDeniedCursor:
    def execute(self, _ddl):
        raise pymysql.err.OperationalError(
            1142,
            "INDEX command denied to user for table 'review_summary_index'",
        )


def test_optional_index_creation_does_not_block_read_write_database_user():
    _try_create_index(
        IndexPermissionDeniedCursor(),
        "CREATE INDEX idx_review_summary_frontend_type_created "
        "ON review_summary_index (frontend_status, document_type, created_at)",
    )
    _try_create_index(
        IndexPermissionDeniedCursor(),
        "CREATE INDEX idx_review_summary_created_task "
        "ON review_summary_index (created_at, task_id)",
    )


def build_review_result(task_id: str = "review-task-mysql") -> ReviewResult:
    now = datetime(2026, 6, 8, 14, 30, tzinfo=timezone.utc)
    return ReviewResult(
        task_id=task_id,
        use_case_name="food_license",
        use_case_version="v1",
        skill_name="food_license",
        skill_version="v1",
        ruleset_version="food-license-rules-v1",
        document_type="food_license",
        status=ReviewStatus.REVIEWED,
        risk_level=RiskLevel.NONE,
        needs_manual_review=False,
        rule_results=[],
        summary="Skill 规则审核通过。",
        manual_review=ManualReview(status=ManualReviewStatus.NOT_REQUIRED),
        audit_events=[],
        created_at=now,
        updated_at=now,
        skill_result={
            "extracted_fields": {
                "license_no": "JY15101000000000",
            }
        },
    )


def build_tobacco_consistency_result(task_id: str) -> ReviewResult:
    result = build_review_result(task_id)
    return result.model_copy(
        update={
            "use_case_name": "tobacco_license_consistency_review",
            "skill_name": "tobacco-license-review",
            "ruleset_version": "tobacco-consistency-rules-v1",
            "document_type": "business_tobacco_consistency",
            "skill_result": {
                "business_license_fields": {"subject_name": "成都示例烟草商行"},
                "tobacco_license_fields": {"license_no": "510101000000"},
                "comparison": {"differences": []},
                "source_evidence": {"source": {"requestid": "OA-001"}},
            },
        }
    )


def test_mysql_repository_saves_and_gets_review_result_by_task_id(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_review_result()

    repository.save(result)
    loaded = repository.get_by_task_id(result.task_id)

    assert isinstance(loaded, ReviewResult)
    assert loaded.model_dump(mode="json") == result.model_dump(mode="json")
    assert loaded.skill_result["extracted_fields"]["license_no"] == "JY15101000000000"


def test_mysql_repository_summary_index_serializes_datetime_source_evidence(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    source_created_at = datetime(2026, 8, 10, 9, 30, tzinfo=timezone.utc)
    result = build_review_result("review-summary-datetime").model_copy(
        update={
            "skill_result": {
                "extracted_fields": {"license_no": "JY15101000000000"},
                "source_evidence": {
                    "source": {
                        "source_payload": {"created": source_created_at},
                    },
                },
            },
        }
    )

    repository.save(result)

    summary_row = storage["review_summary_index"][result.task_id]
    source_evidence = loads(summary_row["source_evidence_json"])
    assert source_evidence["source"]["source_payload"]["created"] == source_created_at.isoformat()


def test_mysql_repository_returns_none_for_missing_task(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()

    assert repository.get_by_task_id("missing-task") is None


def test_tobacco_manual_review_is_idempotent_and_persisted(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_tobacco_consistency_result("tobacco-manual-atomic")
    repository.save(result)
    reviewed_at = datetime(2026, 6, 8, 15, 0, tzinfo=timezone.utc)

    first = repository.manual_review_qc_review(
        task_id=result.task_id,
        decision="approved",
        comment="已核验原件",
        reviewer_id="wecom-user-1",
        reviewer_username="张三",
        reviewed_at=reviewed_at,
        oa_user_id=3746,
    )
    assert isinstance(first, ManualReviewMutation)
    loaded = repository.get_by_task_id(result.task_id)
    assert loaded.manual_review.operator_user_id == "wecom-user-1"
    assert loaded.manual_review.oa_user_id == 3746
    assert loaded.manual_review.operator_name == "张三"
    assert loaded.manual_review.action == "approved"
    assert loaded.audit_events[-1].details["oa_user_id"] == 3746
    assert repository.get_qc_review_detail(result.task_id)["manual_review"]["oa_user_id"] == 3746

    replay = repository.manual_review_qc_review(
        task_id=result.task_id,
        decision="approved",
        comment="已核验原件",
        reviewer_id="wecom-user-1",
        reviewer_username="张三",
        reviewed_at=datetime(2026, 6, 8, 15, 1, tzinfo=timezone.utc),
        oa_user_id=9999,
    )
    assert replay.idempotent is True
    replayed = repository.get_by_task_id(result.task_id)
    assert replayed.manual_review.oa_user_id == 3746
    assert len(replayed.audit_events) == 1
    assert replayed.audit_events[-1].details["oa_user_id"] == 3746

    with pytest.raises(ManualReviewAlreadyCompleted):
        repository.manual_review_qc_review(
            task_id=result.task_id,
            decision="rejected",
            comment="改成驳回",
            reviewer_id="wecom-user-2",
            reviewer_username="李四",
            reviewed_at=reviewed_at,
        )


def test_mysql_repository_reads_frontend_review_page_from_summary_projection(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    repository.save(build_review_result("frontend-page-1"))
    repository.save(build_review_result("frontend-page-2"))

    payload = repository.list_frontend_reviews(
        document_type="food_license",
        review_status="confirmed",
        keyword="规则审核",
        limit=1,
        offset=1,
    )

    assert payload["stats"] == {"total": 2, "pending": 0, "confirmed": 2, "flagged": 0}
    assert payload["filtered_total"] == 2
    assert len(payload["items"]) == 1
    assert payload["items"][0]["frontend_status"] == "confirmed"
    assert sum("SELECT * FROM review_summary_index" in sql for sql in storage["executed_sql"]) == 1

    label_payload = repository.list_frontend_reviews(
        document_type="food_license",
        review_status="confirmed",
        keyword="食品经营许可证",
        limit=20,
        offset=0,
    )

    assert label_payload["filtered_total"] == 2


def test_mysql_repository_backfills_summary_index_in_bounded_batches(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    results = [build_review_result(f"summary-backfill-{index}") for index in range(101)]
    storage["review_results"] = {
        result.task_id: {
            "task_id": result.task_id,
            "payload_json": result.model_dump_json(),
            "created_at": result.created_at.isoformat(),
        }
        for result in results
    }

    payload = repository.list_frontend_reviews(
        document_type="food_license",
        limit=1000,
        offset=0,
    )

    assert payload["stats"]["total"] == 101
    assert payload["filtered_total"] == 101
    assert len(storage["review_summary_index"]) == 101
    assert storage["summary_backfill_queries"] == 3
    backfill_sql = [
        " ".join(sql.lower().split())
        for sql in storage["executed_sql"]
        if "left join review_summary_index" in sql.lower()
    ]
    assert backfill_sql
    assert all("order by results.task_id asc" in sql for sql in backfill_sql)
    assert all("limit %s" in sql for sql in backfill_sql)
    assert all("order by results.created_at" not in sql for sql in backfill_sql)

    repository.list_frontend_reviews(document_type="food_license", limit=1, offset=0)

    assert storage["summary_backfill_queries"] == 3


def test_mysql_repository_rechecks_backfill_after_new_claim(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    seed = build_review_result("summary-seed")
    repository.save(seed)

    repository.list_frontend_reviews(document_type="food_license", limit=1, offset=0)
    assert storage["summary_backfill_queries"] == 1

    claimed = build_review_result("summary-new-claim").model_copy(
        update={"status": ReviewStatus.RUNNING}
    )
    assert repository.claim(claimed) is True
    assert claimed.task_id not in storage["review_summary_index"]

    repository.list_frontend_reviews(document_type="food_license", limit=1, offset=0)

    assert claimed.task_id in storage["review_summary_index"]
    assert storage["summary_backfill_queries"] == 3


def test_mysql_repository_claim_is_atomic_and_releasable(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    claim = build_review_result("tc-oa-614-584412").model_copy(
        update={"status": ReviewStatus.RUNNING}
    )

    assert repository.claim(claim) is True
    assert repository.claim(claim) is False

    repository.release_claim(claim)

    assert repository.claim(claim) is True


def test_mysql_repository_old_claim_cannot_overwrite_new_owner(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    first_claim = build_review_result("tc-oa-614-584412").model_copy(
        update={"status": ReviewStatus.RUNNING, "skill_result": {"claim": "first"}}
    )
    second_claim = first_claim.model_copy(update={"skill_result": {"claim": "second"}})
    final_result = build_review_result("tc-oa-614-584412")

    assert repository.claim(first_claim) is True
    repository.release_claim(first_claim)
    assert repository.claim(second_claim) is True

    second_stage = second_claim.model_copy(
        update={"skill_result": {"claim": "second", "stage": "extracting"}}
    )
    assert repository.advance_claim(first_claim, second_stage) is False
    assert repository.complete_claim(first_claim, final_result) is False
    assert repository.get_by_task_id(final_result.task_id).skill_result == {
        "claim": "second"
    }
    assert repository.complete_claim(second_claim, final_result) is True
    assert repository.get_by_task_id(final_result.task_id).status == ReviewStatus.REVIEWED


def test_mysql_repository_claim_fencing_casts_bound_payload_as_json(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    claim = build_review_result("tc-oa-614-json-fencing").model_copy(
        update={"status": ReviewStatus.RUNNING, "skill_result": {"stage": "claimed"}}
    )
    stage = claim.model_copy(update={"skill_result": {"stage": "extracting"}})
    final_result = build_review_result(claim.task_id)

    assert repository.claim(claim) is True
    assert repository.advance_claim(claim, stage) is True
    assert repository.complete_claim(stage, final_result) is True

    release_claim = claim.model_copy(update={"task_id": "tc-oa-614-json-release"})
    assert repository.claim(release_claim) is True
    repository.release_claim(release_claim)

    fencing_sql = [
        " ".join(sql.lower().split())
        for sql in storage["executed_sql"]
        if "payload_json" in sql
        and (
            "update review_results" in sql.lower()
            or "delete from review_results" in sql.lower()
        )
    ]
    assert len(fencing_sql) == 3
    assert all("payload_json = cast(%s as json)" in sql for sql in fencing_sql)


def test_mysql_repository_save_persists_tobacco_consistency_detail_projection(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_tobacco_consistency_result("tobacco-consistency-save")

    repository.save(result)

    assert repository.get_by_task_id(result.task_id) is not None
    detail = repository.get_tobacco_consistency_snapshot(result.task_id)
    assert detail is not None
    assert detail["document_type"] == "business_tobacco_consistency"


def test_tobacco_consistency_detail_includes_callback_audit_from_result(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_tobacco_consistency_result("tobacco-consistency-callback").model_copy(
        update={
            "skill_result": {
                **build_tobacco_consistency_result("unused").skill_result,
                "oa_callback": {
                    "status": "SENT",
                    "business_accepted": True,
                    "updated_at": "2026-08-26T15:00:00+08:00",
                },
                "oa_callback_history": [
                    {
                        "status": "SENT",
                        "trigger": "manual_review",
                        "target": "https://oa.lsym.cn:8080/api/bicallback/result",
                        "request_payload": {"requestid": 584412},
                        "http_status": 200,
                        "response_body": {"code": 0},
                        "business_accepted": True,
                        "updated_at": "2026-08-26T15:00:00+08:00",
                    }
                ],
            }
        }
    )

    repository.save(result)
    detail = repository.get_qc_review_detail(result.task_id)

    assert detail["oa_callback"]["status"] == "SENT"
    assert detail["oa_callback_history"][0]["request_payload"]["requestid"] == 584412
    assert detail["oa_callback_history"][0]["response_body"] == {"code": 0}


def test_mysql_repository_complete_claim_persists_tobacco_consistency_detail_projection(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_tobacco_consistency_result("tobacco-consistency-claim")
    claim = result.model_copy(update={"status": ReviewStatus.RUNNING})

    assert repository.claim(claim) is True
    assert repository.complete_claim(claim, result) is True

    assert repository.get_by_task_id(result.task_id) is not None
    detail = repository.get_tobacco_consistency_snapshot(result.task_id)
    assert detail is not None
    assert detail["document_type"] == "business_tobacco_consistency"


def test_review_service_can_save_result_with_injected_mysql_repository(monkeypatch):
    install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_review_result("review-task-000001")

    class StubRegistry:
        def get_entry(self, graph_name):
            def invoke(input_context):
                return result.model_copy(update={"task_id": input_context.task_id})

            return ReviewRuntimeEntry(
                definition=ReviewGraphDefinition(
                    name="food_license",
                    version="v1",
                    ruleset_version="food-license-rules-v1",
                    supported_document_types=("food_license",),
                    capability_names=("food_license",),
                ),
                invoke=invoke,
            )

    from app.services import review_service as review_service_module

    monkeypatch.setattr(review_service_module, "review_graph_registry", StubRegistry())

    saved = ReviewService(repository=repository).review_food_license(
        ReviewInput(
            ocr_text="食品经营许可证",
            supplier_name="成都示例食品有限公司",
            supplier_credit_code="91510100MA00000000",
        )
    )

    loaded = repository.get_by_task_id(saved.task_id)
    assert loaded is not None
    assert loaded.model_dump(mode="json") == saved.model_dump(mode="json")


def test_review_service_without_repository_keeps_existing_no_persistence_behavior():
    service = ReviewService()

    assert service.repository is None


def test_request_more_info_completes_current_review_task():
    reviewed_at = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)

    updated = _manual_review_payload(
        payload_json=build_review_result().model_dump_json(),
        decision="request_more_info",
        comment="请补充清晰证照",
        reviewer_id="reviewer-1",
        reviewer_username="reviewer",
        reviewed_at=reviewed_at,
    )

    assert updated.status == ReviewStatus.MANUAL_REVIEWED
    assert updated.needs_manual_review is False
    assert updated.manual_review.action == "request_more_info"
    assert updated.manual_review.oa_user_id is None
    assert "oa_user_id" not in updated.audit_events[-1].details


def test_manual_review_oa_user_id_model_accepts_legacy_json_and_rejects_invalid_values():
    legacy = build_review_result().model_dump(mode="json")
    assert "oa_user_id" not in legacy["manual_review"] or legacy["manual_review"]["oa_user_id"] is None
    legacy["manual_review"].pop("oa_user_id", None)
    loaded = ReviewResult.model_validate(legacy)
    assert loaded.manual_review.oa_user_id is None
    for invalid in (0, -1):
        with pytest.raises(ValueError):
            ManualReview(status=ManualReviewStatus.COMPLETED, oa_user_id=invalid)


def test_mysql_repository_reuses_connection_between_queries(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_review_result("review-task-reuse")

    repository.save(result)
    repository.get_by_task_id(result.task_id)
    repository.get_by_task_id(result.task_id)

    assert len(storage["connections"]) == 1


def test_review_result_repository_builder_reuses_cached_repository(monkeypatch):
    install_mysql_repository_stub(monkeypatch)

    first = build_review_result_repository_from_env()
    second = build_review_result_repository_from_env()

    assert first is second

    reset_review_result_repository_cache()
    third = build_review_result_repository_from_env()

    assert third is not first


def _repository() -> MySQLReviewResultRepository:
    return MySQLReviewResultRepository(
        MySqlSettings(
            host="127.0.0.1",
            port=3306,
            user="review",
            password="secret",
            database="document_ai_review",
        )
    )


def test_callback_retry_reservation_rejects_stale_state_under_row_lock(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_review_result()
    repository.save(result)
    pending = {"status": "PENDING", "retry": {"attempts_used": 1, "max_attempts": 4}}
    reserved = repository.record_oa_callback_state(result.task_id, pending, expected_callback={})
    assert reserved is not None
    stale = repository.record_oa_callback_state(result.task_id, pending, expected_callback={})
    assert stale is None
    assert sum(connection.rollbacks for connection in storage["connections"]) == 1
    latest = repository.get_by_task_id(result.task_id)
    assert len(latest.skill_result["oa_callback_history"]) == 1
    assert any("FOR UPDATE" in sql for sql in storage["executed_sql"])
    manual = {"status": "FAILED", "trigger": "manual_review"}
    repository.record_oa_callback_state(result.task_id, manual)
    stale_completion = repository.record_oa_callback_state(
        result.task_id, {"status": "SENT"}, expected_callback=pending,
    )
    assert stale_completion is None
    assert repository.get_by_task_id(result.task_id).skill_result["oa_callback"] == manual


def test_callback_reservation_detects_new_manual_decision_even_if_callback_unchanged(monkeypatch):
    storage = install_mysql_repository_stub(monkeypatch)
    repository = _repository()
    result = build_review_result()
    original_manual = result.manual_review.model_dump(mode="json")
    result.manual_review = ManualReview(status=ManualReviewStatus.COMPLETED, action="rejected")
    repository.save(result)
    reserved = repository.record_oa_callback_state(
        result.task_id, {"status": "PENDING"}, expected_callback={}, expected_manual_review=original_manual,
    )
    assert reserved is None
    assert "oa_callback" not in repository.get_by_task_id(result.task_id).skill_result
    assert sum(connection.rollbacks for connection in storage["connections"]) == 1
