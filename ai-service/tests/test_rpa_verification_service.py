from datetime import datetime, timezone

import httpx
import pytest

from app.core.config import settings
from app.models import (
    ManualReview,
    ManualReviewStatus,
    ReviewResult,
    ReviewStatus,
    RiskLevel,
)
from app.models.rpa import RpaVerificationStatus, YindaoCallbackPayload
from app.services.rpa_verification import RpaVerificationService, YindaoRpaClient
from app.services.tobacco_rpa_verification import execute_tobacco_rpa_verification


def _client() -> YindaoRpaClient:
    return YindaoRpaClient(
        api_base_url="https://api.yingdao.com",
        access_key_id="access-key-id",
        access_key_secret="access-key-secret",
        robot_uuid="robot-uuid",
    )


def _response(payload: dict) -> httpx.Response:
    return httpx.Response(
        status_code=200,
        json=payload,
        request=httpx.Request("POST", "https://api.yingdao.com/test"),
    )


def test_verification_service_blocks_invalid_number_before_dispatch(monkeypatch):
    client = _client()
    monkeypatch.setattr(client, "verify", lambda **kwargs: pytest.fail("异常号码不应派发给影刀"))
    result = RpaVerificationService(client).verify(
        task_id="invalid-number", certificate_no="5101001111170", store_name="测试门店",
    )
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == 0 and "12 位" in result.error_message


def test_start_job_reads_job_uuid_from_response_data(monkeypatch):
    monkeypatch.setattr(
        "app.services.rpa_verification.httpx.post",
        lambda *args, **kwargs: _response(
            {
                "success": True,
                "code": 200,
                "data": {
                    "jobUuid": "job-123",
                    "idempotentFlag": False,
                },
            }
        ),
    )

    job_uuid = _client()._start_job(
        token="token",
        certificate_no="652328100481",
        store_name="测试门店",
    )

    assert job_uuid == "job-123"


def test_start_job_surfaces_yindao_business_error(monkeypatch):
    monkeypatch.setattr(
        "app.services.rpa_verification.httpx.post",
        lambda *args, **kwargs: _response(
            {
                "success": False,
                "code": 40001,
                "message": "机器人账号不存在",
                "requestId": "request-123",
            }
        ),
    )

    with pytest.raises(
        RuntimeError,
        match=r"影刀启动接口返回失败.*40001.*机器人账号不存在.*request-123",
    ):
        _client()._start_job(
            token="token",
            certificate_no="652328100481",
            store_name="测试门店",
        )


def test_oa_rpa_verification_sends_configured_run_timeout(monkeypatch):
    captured_start_body = {}
    account_name = "oa-run-timeout-account"

    monkeypatch.setattr(settings, "rpa_verification_tobacco_enabled", True)
    monkeypatch.setattr(settings, "rpa_verification_yindao_account_names", (account_name,))
    monkeypatch.setattr(settings, "rpa_verification_yindao_run_timeout_seconds", 300)
    monkeypatch.setattr(settings, "rpa_verification_yindao_poll_interval", 0)
    monkeypatch.setattr("app.services.rpa_verification.build_dispatch_store", lambda: None)
    monkeypatch.setattr(
        "app.services.rpa_verification.httpx.get",
        lambda *args, **kwargs: _response(
            {"success": True, "data": {"accessToken": "token"}}
        ),
    )

    def fake_post(url, **kwargs):
        if url.endswith("/client/list"):
            return _response(
                {
                    "success": True,
                    "data": [
                        {
                            "robotClientName": account_name,
                            "robotClientUuid": "oa-run-timeout-client",
                            "status": "idle",
                        }
                    ],
                    "page": {"pages": 1},
                }
            )
        if url.endswith("/job/start"):
            captured_start_body.update(kwargs["json"])
            return _response(
                {"success": True, "data": {"jobUuid": "job-123"}}
            )
        if url.endswith("/job/query"):
            return _response(
                {
                    "success": True,
                    "data": {
                        "jobUuid": "job-123",
                        "status": "finish",
                        "result": [
                            {
                                "name": "verify_status",
                                "type": "String",
                                "value": "AUTHENTIC",
                            }
                        ],
                    },
                }
            )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr("app.services.rpa_verification.httpx.post", fake_post)
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    review_result = ReviewResult(
        task_id="tc-oa-614-584412",
        use_case_name="tobacco_license_consistency_review",
        use_case_version="v1",
        skill_name="tobacco_license_consistency_review",
        skill_version="v1",
        ruleset_version="v1",
        document_type="business_tobacco_consistency",
        status=ReviewStatus.REVIEWED,
        risk_level=RiskLevel.NONE,
        needs_manual_review=False,
        summary="审核完成",
        manual_review=ManualReview(status=ManualReviewStatus.NOT_REQUIRED),
        created_at=now,
        updated_at=now,
        skill_result={},
    )

    result = execute_tobacco_rpa_verification(
        result=review_result,
        task_id=review_result.task_id,
        certificate_no="510100000001",
        store_name="测试门店",
        requestid="584412",
    )

    assert captured_start_body["runTimeout"] == 300
    assert captured_start_body["accountName"] == account_name
    assert result["status"] == "AUTHENTIC"


def test_query_job_returns_nested_response_data(monkeypatch):
    def fake_post(url, **kwargs):
        assert url == "https://api.yingdao.com/oapi/dispatch/v2/job/query"
        assert kwargs["json"] == {"jobUuid": "job-123"}
        assert "params" not in kwargs
        return _response(
            {
                "success": True,
                "code": 200,
                "data": {
                    "jobUuid": "job-123",
                    "status": "finish",
                    "result": [],
                },
            }
        )

    monkeypatch.setattr(
        "app.services.rpa_verification.httpx.post",
        fake_post,
    )

    result = _client()._query_job(token="token", job_uuid="job-123")

    assert result == {
        "jobUuid": "job-123",
        "status": "finish",
        "result": [],
    }


def test_map_result_reads_outputs_from_query_robot_params():
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "robotParams": {
                "inputs": [],
                "outputs": [
                    {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
                    {"name": "screenshot_url", "type": "str", "value": "https://example.test/result.png"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.screenshot_url == "https://example.test/result.png"


def _mapped_skill_result(result_outputs, robot_outputs=(), robot_inputs=(), *, status="finish", **raw):
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "status": status,
            "result": [{"name": name, "value": value} for name, value in result_outputs],
            "robotParams": {
                "inputs": [{"name": name, "value": value} for name, value in robot_inputs],
                "outputs": [{"name": name, "value": value} for name, value in robot_outputs],
            },
            **raw,
        },
    )
    return RpaVerificationService.to_skill_result_dict(result)


@pytest.mark.parametrize(
    "result_outputs,robot_outputs",
    [
        ([("verified_license_no", "510100000001")], []),
        ([], [("official_license_no", "510100000001")]),
        ([], [("licenseNumber", "510100000001")]),
        ([("official_certificate_no", " 510100000001 ")], [("license_no", "510100000001")]),
        ([("result", {"许可证号": "510100000001"})], []),
        ([], [("result", '{"license_no":"510100000001"}')]),
    ],
)
def test_skill_result_exposes_only_official_license_number(result_outputs, robot_outputs):
    payload = _mapped_skill_result([("parameter", True), *result_outputs], robot_outputs)

    assert payload["status"] == "AUTHENTIC"
    assert payload["certificate_no"] == "652328100481"
    assert payload["verified_license_no"] == "510100000001"
    assert payload["verification_conflict"] is False
    assert payload["job_uuid"] == "job-123"
    assert payload["evidence"] == "官网返回许可证号"


@pytest.mark.parametrize("number_outputs", [[], [("licenseNumber", "")], [("licenseNumber", None)]])
def test_skill_result_leaves_verified_license_number_empty_for_input_echoes(number_outputs):
    payload = _mapped_skill_result(
        [
            ("parameter", True),
            ("certificate_no", "652328100481"),
            ("result", {"certificate_no": "652328100481", "inputs": {"license_no": "652328100481"}}),
        ],
        robot_outputs=number_outputs,
        robot_inputs=[("official_license_no", "652328100481"), ("licenseNumber", "652328100481")],
    )

    assert payload["status"] == "AUTHENTIC"
    assert payload["verified_license_no"] is None
    assert payload["verification_conflict"] is False
    assert payload["evidence"] == "官网未返回许可证号"


@pytest.mark.parametrize(
    "result_outputs,robot_outputs,raw",
    [
        ([("license_no", "510100000001"), ("license_no", "510100000002")], [], {}),
        ([("license_no", "510100000001")], [("official_license_no", "510100000002")], {}),
        ([("license_no", "510100000001")], [("licenseNumber", "510100000002")], {}),
        ([("license_no", "510100000001")], [("parameter", False)], {}),
        ([("license_no", "510100000001")], [("verify_status", "ERROR")], {}),
        ([("license_no", "510100000001")], [("exception", "网络异常 detail")], {}),
        ([("license_no", "510100000001")], [("result", "未找到符合条件结果！")], {}),
        ([("license_no", "510100000001")], [], {"remark": "网络异常 detail"}),
        ([("license_no", "510100000001"), ("official_license_no", {"invalid": True})], [], {}),
        ([("license_no", "510100000001"), ("parameter", "unknown")], [], {}),
        ([("license_no", "510100000001"), ("official_license_no", "")], [], {}),
        ([("result", {"license_no": "510100000001", "exception": "网络异常"})], [], {}),
        ([("result", '{"license_no":"510100000001","license_no":"510100000002"}')], [], {}),
    ],
)
def test_skill_result_marks_contradictory_official_outputs(result_outputs, robot_outputs, raw):
    payload = _mapped_skill_result([("verify_status", "AUTHENTIC"), *result_outputs], robot_outputs, **raw)

    assert payload["status"] == "AUTHENTIC"
    assert payload["verification_conflict"] is True
    assert payload["evidence"].startswith("官网验真输出存在冲突或无法确认")
    if any(value == "510100000002" for _, value in [*result_outputs, *robot_outputs]):
        assert payload["verified_license_no"] is None
        assert "510100000001、510100000002" in payload["evidence"]
    elif ("license_no", "510100000001") in result_outputs:
        assert payload["verified_license_no"] == "510100000001"


def test_structured_license_number_conflicts_with_no_match_message():
    result = _client()._map_result(
        certificate_no="510100000001",
        job_uuid="job-123",
        raw={
            "status": "finish",
            "result": {"licenseNumber": "510100000002"},
            "robotParams": {"outputs": [
                {"name": "parameter", "value": "false"},
                {"name": "exception", "value": "未找到符合条件结果！"},
            ]},
        },
    )
    assert result.status == RpaVerificationStatus.ERROR
    payload = RpaVerificationService.to_skill_result_dict(result)
    assert payload["verified_license_no"] == "510100000002"
    assert payload["verification_conflict"] is True


@pytest.mark.parametrize("number_outputs", [[], [("licenseNumber", "")]])
def test_skill_result_preserves_unambiguous_official_no_match(number_outputs):
    payload = _mapped_skill_result(
        [("parameter", False), ("result", "未找到符合条件结果！")],
        [("exception", "未找到符合条件结果！"), *number_outputs],
    )

    assert payload["status"] == "NOT_FOUND"
    assert payload["verified_license_no"] is None
    assert payload["verification_conflict"] is False


@pytest.mark.parametrize(
    "status,extra_outputs,returned_number",
    [
        ("NOT_FOUND", [("exception", "网络异常")], None),
        ("NOT_FOUND", [("licenseNumber", "510100000001")], "510100000001"),
        ("FAILED", [("parameter", True)], None),
        ("SUSPECTED", [("parameter", True)], None),
    ],
)
def test_skill_result_flags_inconsistent_non_authentic_status(status, extra_outputs, returned_number):
    payload = _mapped_skill_result([("verify_status", status), *extra_outputs])

    assert payload["status"] == status
    assert payload["verified_license_no"] == returned_number
    assert payload["verification_conflict"] is True


def test_map_result_reads_top_level_screenshot_url_from_yindao_query():
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "screenshotUrl": "https://example.test/result.png",
            "robotParams": {
                "outputs": [
                    {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.screenshot_url == "https://example.test/result.png"


def test_map_result_normalizes_raw_png_base64_screenshot_output():
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "robotParams": {
                "outputs": [
                    {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
                    {"name": "screenshot_url", "type": "str", "value": "iVBORw0KGgoAAA"},
                ],
            },
        },
    )

    assert result.screenshot_url == "data:image/png;base64,iVBORw0KGgoAAA"


def test_map_result_falls_back_to_robot_params_when_result_is_empty():
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "result": [],
            "robotParams": {
                "outputs": [
                    {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
                    {"name": "screenshot_url", "type": "str", "value": "https://example.test/result.png"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.screenshot_url == "https://example.test/result.png"


def test_map_result_merges_robot_params_outputs_not_present_in_result():
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "result": [
                {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
            ],
            "robotParams": {
                "outputs": [
                    {"name": "screenshot_url", "type": "str", "value": "https://example.test/result.png"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.screenshot_url == "https://example.test/result.png"


def test_parse_callback_reads_screenshot_from_robot_params_outputs():
    result = _client().parse_callback(
        YindaoCallbackPayload(
            jobUuid="job-123",
            status="finish",
            result=[
                {"name": "verify_status", "type": "str", "value": "AUTHENTIC"},
            ],
            robotParams={
                "outputs": [
                    {"name": "screenshot_url", "type": "str", "value": "https://example.test/result.png"},
                ],
            },
        ),
        certificate_no="652328100481",
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.screenshot_url == "https://example.test/result.png"


@pytest.mark.parametrize(
    "job_status,outputs,expected",
    [
        ("finish", {"result": " 未找到符合条件结果! "}, RpaVerificationStatus.NOT_FOUND),
        ("finish", {"exception": "未找到符合条件结果！"}, RpaVerificationStatus.NOT_FOUND),
        ("finish", {"result": "未找到符合条件结果！", "licenseNumber": ""}, RpaVerificationStatus.NOT_FOUND),
        ("finish", {"result": "未找到符合条件结果！", "licenseNumber": "510100000001"}, RpaVerificationStatus.ERROR),
        ("error", {"result": "未找到符合条件结果！"}, RpaVerificationStatus.ERROR),
        ("finish", {"exception": "页面异常：未找到符合条件结果！"}, RpaVerificationStatus.ERROR),
        ("finish", {"result": "未找到符合条件结果！", "exception": "验证码错误"}, RpaVerificationStatus.ERROR),
        ("finish", {"result": "未找到符合条件结果！", "error_message": "网络异常"}, RpaVerificationStatus.ERROR),
        ("finish", {"result": "未找到符合条件结果！", "verify_status": "ERROR"}, RpaVerificationStatus.ERROR),
    ],
)
def test_no_match_requires_a_completed_job_and_unambiguous_official_message(job_status, outputs, expected):
    callback = YindaoCallbackPayload(
        jobUuid="job-123",
        status=job_status,
        result=[{"name": "parameter", "value": False}],
        robotParams={"outputs": [{"name": key, "value": value} for key, value in outputs.items()]},
    )

    assert _client().parse_callback(callback, certificate_no="example").status == expected


@pytest.mark.parametrize("parameter", [True, "true"])
def test_map_result_treats_true_parameter_as_authentic(parameter):
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "robotParams": {
                "outputs": [
                    {"name": "parameter", "type": "str", "value": parameter},
                    {"name": "responseId", "type": "str", "value": "response-123"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.error_message is None


@pytest.mark.parametrize("parameter", [False, "false"])
def test_map_result_treats_false_parameter_with_response_id_as_failure(parameter):
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "robotParams": {
                "outputs": [
                    {"name": "parameter", "type": "str", "value": parameter},
                    {"name": "responseId", "type": "str", "value": "response-123"},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.FAILED
    assert result.result_label == "官网验真未通过"
    assert result.error_message == "官网验真未通过，影刀未返回具体原因"


@pytest.mark.parametrize("parameter", [False, "false"])
def test_map_result_treats_false_parameter_without_response_id_as_error(parameter):
    result = _client()._map_result(
        certificate_no="652328100481",
        job_uuid="job-123",
        raw={
            "jobUuid": "job-123",
            "status": "finish",
            "robotParams": {
                "outputs": [
                    {"name": "parameter", "type": "str", "value": parameter},
                    {"name": "responseId", "type": "str", "value": ""},
                ],
            },
        },
    )

    assert result.status == RpaVerificationStatus.ERROR
    assert result.result_label == "验真异常"
    assert result.error_message == "验真未完成：影刀未返回官网请求 ID"


@pytest.mark.parametrize("verify_status", ["ERROR", "UNKNOWN"])
@pytest.mark.parametrize("parameter", [False, True])
def test_unknown_explicit_status_cannot_fall_back_to_parameter(verify_status, parameter):
    payload = _mapped_skill_result([
        ("verify_status", verify_status), ("parameter", parameter), ("responseId", "request-id")
    ])
    assert payload["status"] == "ERROR"
