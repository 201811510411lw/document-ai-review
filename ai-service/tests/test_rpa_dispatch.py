import time
from dataclasses import dataclass

import httpx
import pytest

from app.models.rpa import RpaVerificationStatus
from app.services.rpa_verification import YindaoRpaClient


BASE_URL = "https://yingdao.example.test"
TOKEN_PATH = "/oapi/token/v2/token/create"
CLIENT_LIST = "/oapi/dispatch/v2/client/list"
JOB_START = "/oapi/dispatch/v2/job/start"
JOB_QUERY = "/oapi/dispatch/v2/job/query"
JOB_STOP = "/oapi/dispatch/v2/job/stop"


@dataclass
class FakeClock:
    now: float = 1000

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


def _mock_yindao(monkeypatch, post):
    post_calls = 0

    def fake_get(url, **kwargs):
        assert url == f"{BASE_URL}{TOKEN_PATH}"
        return httpx.Response(
            200,
            json={"success": True, "data": {"accessToken": "token"}},
            request=httpx.Request("GET", url),
        )

    def fake_post(url, *, json, **kwargs):
        nonlocal post_calls
        post_calls += 1
        assert post_calls < 1000, "dispatch exceeded the expected number of HTTP calls"
        assert url.startswith(BASE_URL)
        return httpx.Response(
            200,
            json=post(url.removeprefix(BASE_URL), json),
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)


def _verify(accounts):
    client = YindaoRpaClient(
        api_base_url=BASE_URL,
        access_key_id="test-access-key-id",
        access_key_secret="test-access-key-secret",
        robot_uuid="robot-uuid",
        account_names=accounts,
        wait_timeout_seconds=60,
        poll_interval=3,
    )
    return client.verify(
        certificate_no="652328100481",
        store_name="测试门店",
        requestid="584412",
    )


def _clients(*accounts, pages=1):
    return {
        "success": True,
        "data": [
            {
                "robotClientName": name,
                "robotClientUuid": f"client-{name}",
                "status": status,
            }
            for name, status in accounts
        ],
        "page": {"pages": pages},
    }


def _job(job_uuid, **data):
    return {"success": True, "data": {"jobUuid": job_uuid, **data}}


def _finish(job_uuid, verify_status="AUTHENTIC"):
    return _job(
        job_uuid,
        status="finish",
        result=[{"name": "verify_status", "type": "String", "value": verify_status}],
    )


def test_dispatch_selects_only_allowlisted_idle_account(monkeypatch, clock):
    accounts = ("selection-busy", "selection-idle")
    events = []

    def post(path, body):
        events.append(path)
        if path == CLIENT_LIST:
            assert body["page"] == 1
            assert body["size"] > 0
            return _clients(
                ("selection-outsider", "idle"),
                (accounts[0], "running"),
                (accounts[1], "idle"),
            )
        if path == JOB_START:
            assert body["accountName"] == accounts[1]
            return _job("selected-job")
        if path == JOB_QUERY:
            assert body == {"jobUuid": "selected-job"}
            return _finish("selected-job")
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert events == [CLIENT_LIST, JOB_START, JOB_QUERY]
    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 1
    assert result.dispatch_history[0].account_name == accounts[1]
    assert result.dispatch_history[0].job_uuid == "selected-job"


def test_dispatch_reads_later_client_list_pages(monkeypatch, clock):
    accounts = ("pagination-busy", "pagination-idle")
    pages = []

    def post(path, body):
        if path == CLIENT_LIST:
            pages.append(body["page"])
            if body["page"] == 1:
                return _clients((accounts[0], "running"), pages=2)
            assert body["page"] == 2
            return _clients((accounts[1], "idle"), pages=2)
        if path == JOB_START:
            assert body["accountName"] == accounts[1]
            return _job("pagination-job")
        if path == JOB_QUERY:
            return _finish("pagination-job")
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert pages == [1, 2]
    assert result.status == RpaVerificationStatus.AUTHENTIC


@pytest.mark.parametrize(
    ("queue_status", "terminal_status"),
    [("created", "cancel"), ("waiting", "stopped")],
)
def test_dispatch_switches_after_query_confirms_queued_job_stopped(
    monkeypatch, clock, queue_status, terminal_status,
):
    accounts = (f"{queue_status}-first", f"{queue_status}-second")
    first_start_at = clock.now
    start_bodies = []
    events = []
    post_stop_statuses = iter(("stopping", terminal_status))

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            events.append("start")
            start_bodies.append(body)
            assert body["accountName"] == accounts[len(start_bodies) - 1]
            return _job(f"job-{len(start_bodies)}")
        if path == JOB_QUERY:
            if body["jobUuid"] == "job-2":
                return _finish("job-2")
            assert body == {"jobUuid": "job-1"}
            if "stop" in events:
                status = next(post_stop_statuses)
                events.append(status)
                return _job("job-1", status=status)
            return _job("job-1", status=queue_status)
        if path == JOB_STOP:
            assert body == {"jobUuid": "job-1"}
            assert 30 <= clock.now - first_start_at <= 33
            events.append("stop")
            return {"success": True, "data": {}}
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert events == ["start", "stop", "stopping", terminal_status, "start"]
    assert start_bodies[0]["idempotentUuid"]
    assert start_bodies[0]["idempotentUuid"] != start_bodies[1]["idempotentUuid"]
    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 2
    assert [attempt.job_uuid for attempt in result.dispatch_history] == ["job-1", "job-2"]
    assert result.dispatch_history[0].stop_requested_at is not None
    assert result.raw_response["jobUuid"] == "job-2"


@pytest.mark.parametrize(
    ("stop_times_out", "post_stop_status", "post_stop_start_time"),
    [
        (False, "unknown", None),
        (True, "waiting", None),
        (False, "stopped", "2026-12-18T10:00:00+08:00"),
    ],
)
def test_dispatch_keeps_uncertain_stop_from_triggering_new_job(
    monkeypatch, clock, stop_times_out, post_stop_status, post_stop_start_time,
):
    accounts = (
        f"uncertain-{stop_times_out}-{post_stop_status}-first",
        f"uncertain-{stop_times_out}-{post_stop_status}-second",
    )
    started_accounts = []
    stop_calls = []
    query_after_stop = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            started_accounts.append(body["accountName"])
            return _job("uncertain-job")
        if path == JOB_QUERY:
            assert body == {"jobUuid": "uncertain-job"}
            if stop_calls:
                query_after_stop.append(clock.now)
                return _job("uncertain-job", status=post_stop_status, startTime=post_stop_start_time)
            return _job("uncertain-job", status="waiting")
        if path == JOB_STOP:
            assert body == {"jobUuid": "uncertain-job"}
            stop_calls.append(clock.now)
            if stop_times_out:
                raise httpx.ReadTimeout("stop response lost")
            return {"success": True, "data": {}}
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert started_accounts == [accounts[0]]
    assert stop_calls
    assert query_after_stop
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == len(result.dispatch_history) == 1


def test_dispatch_uses_original_result_if_job_finishes_after_stop_request(monkeypatch, clock):
    accounts = ("stop-race-first", "stop-race-second")
    stop_sent = False

    def post(path, body):
        nonlocal stop_sent
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            assert body["accountName"] == accounts[0]
            return _job("finish-race-job")
        if path == JOB_QUERY:
            assert body == {"jobUuid": "finish-race-job"}
            if stop_sent:
                return _finish("finish-race-job")
            return _job("finish-race-job", status="created")
        if path == JOB_STOP:
            assert body == {"jobUuid": "finish-race-job"}
            stop_sent = True
            return {"success": True, "data": {}}
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert stop_sent
    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 1
    assert result.raw_response["jobUuid"] == "finish-race-job"


@pytest.mark.parametrize(
    ("status", "start_time"),
    [("running", None), ("waiting", "2026-12-18T10:00:00+08:00")],
)
def test_dispatch_does_not_stop_running_or_already_started_job(
    monkeypatch, clock, status, start_time,
):
    accounts = (f"started-{status}-first", f"started-{status}-second")
    first_query_at = clock.now

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            assert body["accountName"] == accounts[0]
            return _job("started-job")
        if path == JOB_QUERY:
            assert body == {"jobUuid": "started-job"}
            if clock.now - first_query_at >= 36:
                return _finish("started-job")
            return _job("started-job", status=status, startTime=start_time)
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 1


def test_dispatch_retries_start_with_same_idempotent_uuid_after_timeout(monkeypatch, clock):
    accounts = ("idempotency-first", "idempotency-second")
    start_bodies = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            start_bodies.append(body)
            assert body["accountName"] == accounts[0]
            if len(start_bodies) == 1:
                raise httpx.ReadTimeout("start response lost")
            return _job("recovered-job", idempotentFlag=True)
        if path == JOB_QUERY:
            assert body == {"jobUuid": "recovered-job"}
            return _finish("recovered-job")
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert len(start_bodies) == 2
    assert start_bodies[0]["idempotentUuid"]
    assert start_bodies[0] == start_bodies[1]
    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 1
    assert result.dispatch_history[0].idempotent_uuid == start_bodies[0]["idempotentUuid"]


def test_dispatch_retries_technical_error_on_another_account(monkeypatch, clock):
    accounts = ("technical-error-first", "technical-error-second")
    started_accounts = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            started_accounts.append(body["accountName"])
            return _job(f"technical-job-{len(started_accounts)}")
        if path == JOB_QUERY:
            job_uuid = body["jobUuid"]
            if job_uuid == "technical-job-1":
                return _job(job_uuid, status="error", msg="robot execution failed")
            assert job_uuid == "technical-job-2"
            return _finish(job_uuid)
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert started_accounts == list(accounts)
    assert result.status == RpaVerificationStatus.AUTHENTIC
    assert result.attempts == len(result.dispatch_history) == 2


@pytest.mark.parametrize("business_status", ["FAILED", "SUSPECTED", "NOT_FOUND"])
def test_dispatch_keeps_business_rejection_without_retry(monkeypatch, clock, business_status):
    accounts = (f"rejection-{business_status}-first", f"rejection-{business_status}-second")
    started_accounts = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            started_accounts.append(body["accountName"])
            return _job("business-job")
        if path == JOB_QUERY:
            if business_status == "FAILED":
                return _job(
                    "business-job",
                    status="finish",
                    result=[
                        {"name": "parameter", "type": "String", "value": "false"},
                        {"name": "responseId", "type": "String", "value": "official-response"},
                    ],
                )
            return _finish("business-job", business_status)
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert started_accounts == [accounts[0]]
    assert result.status == RpaVerificationStatus(business_status)
    assert result.attempts == len(result.dispatch_history) == 1


def test_official_no_match_finishes_without_waiting_for_another_robot(monkeypatch, clock):
    accounts = ("available", "busy")
    events = []

    def post(path, body):
        events.append(path)
        if path == CLIENT_LIST:
            return _clients((accounts[0], "idle"), (accounts[1], "running"))
        if path == JOB_START:
            return _job("no-match")
        if path == JOB_QUERY:
            return _job(
                "no-match", status="finish",
                robotParams={"outputs": [
                    {"name": "parameter", "value": "false"},
                    {"name": "response_id", "value": ""},
                    {"name": "result", "value": "未找到符合条件结果！"},
                    {"name": "exception", "value": "未找到符合条件结果！"},
                ]},
            )
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert result.status == RpaVerificationStatus.NOT_FOUND
    assert result.result_label == "未查到该证照"
    assert result.error_message is None
    assert result.attempts == 1
    assert events == [CLIENT_LIST, JOB_START, JOB_QUERY]


@pytest.mark.parametrize("conflict", [
    {"remark": "验证码错误"},
    {"msg": "网络异常"},
    {"remark": " ", "msg": "网络异常"},
    {"robotParams": {"outputs": [{"name": "result", "value": "验证码错误"}]}},
    {"robotParams": {"outputs": [{"name": "error_message", "value": "网络异常"}]}},
    {"robotParams": {"outputs": [{"name": "parameter", "value": "true"}]}},
])
def test_official_no_match_does_not_override_conflicting_job_outputs(monkeypatch, clock, conflict):
    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("available", "idle"))
        if path == JOB_START:
            return _job("conflict")
        if path == JOB_QUERY:
            return _job(
                "conflict", status="finish",
                result=[
                    {"name": "parameter", "value": "false"},
                    {"name": "result", "value": "未找到符合条件结果！"},
                    {"name": "error_message", "value": ""},
                ],
                **conflict,
            )
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    assert _verify(("available",)).status == RpaVerificationStatus.ERROR


def test_dispatch_rechecks_busy_accounts_after_ten_seconds(monkeypatch, clock):
    accounts = ("busy-first", "busy-second")
    observed_at = []
    started_at = []

    def post(path, body):
        if path == CLIENT_LIST:
            observed_at.append(clock.now)
            status = "running" if len(observed_at) == 1 else "idle"
            return _clients((accounts[0], status), (accounts[1], "running"))
        if path == JOB_START:
            started_at.append(clock.now)
            assert body["accountName"] == accounts[0]
            return _job("busy-job")
        if path == JOB_QUERY:
            return _finish("busy-job")
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    discovery_started, discovery_retried = observed_at
    assert discovery_retried - discovery_started == 10
    assert started_at == [discovery_retried]
    assert result.status == RpaVerificationStatus.AUTHENTIC


def test_dispatch_caps_job_attempts_at_six(monkeypatch, clock):
    accounts = tuple(f"max-attempts-{index}" for index in range(7))
    started_accounts = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(*[(name, "idle") for name in accounts])
        if path == JOB_START:
            started_accounts.append(body["accountName"])
            return _job(f"max-attempts-job-{len(started_accounts)}")
        if path == JOB_QUERY:
            return _job(body["jobUuid"], status="error", msg="robot execution failed")
        pytest.fail(f"unexpected endpoint: {path}")

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert len(started_accounts) == len(set(started_accounts)) == 6
    assert set(started_accounts) <= set(accounts)
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == len(result.dispatch_history) == 6


def test_dispatch_caps_busy_account_wait_at_six_hundred_seconds(monkeypatch, clock):
    accounts = ("deadline-first", "deadline-second")
    started_at = clock.now
    observed_at = []

    def post(path, body):
        assert path == CLIENT_LIST
        observed_at.append(clock.now)
        return _clients(*[(name, "running") for name in accounts])

    _mock_yindao(monkeypatch, post)
    result = _verify(accounts)

    assert observed_at
    assert observed_at[-1] < started_at + 600
    assert clock.now - started_at == 600
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == len(result.dispatch_history) == 0


def test_no_idle_for_three_intervals_does_not_spend_attempts(monkeypatch, clock):
    polls = []
    starts = []

    def post(path, body):
        if path == CLIENT_LIST:
            polls.append(clock.now)
            return _clients(("a", "offline"), ("b", "idle" if len(polls) == 4 else "allocated"))
        if path == JOB_START:
            starts.append(body["accountName"])
            return _job("only-job")
        if path == JOB_QUERY:
            return _finish("only-job")
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a", "b"))
    assert polls == [1000, 1010, 1020, 1030]
    assert result.attempts == 1
    assert starts == ["b"]


def test_failed_start_replay_never_uses_another_robot(monkeypatch, clock):
    bodies = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("a", "idle"), ("b", "idle"))
        if path == JOB_START:
            bodies.append(body)
            raise httpx.ReadTimeout("no receipt")
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a", "b"))
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == 1
    assert result.dispatch_history[0].idempotent_uuid == bodies[0]["idempotentUuid"]


def test_confirmed_start_refusal_releases_account_and_switches(monkeypatch, clock):
    starts = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("a", "idle"), ("b", "idle"))
        if path == JOB_START:
            starts.append(body["accountName"])
            if len(starts) == 1:
                return {"success": False, "msg": "机器人未连接"}
            return _job("second")
        if path == JOB_QUERY:
            return _finish("second")
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a", "b"))
    assert starts == ["a", "b"]
    assert result.status == RpaVerificationStatus.AUTHENTIC


def test_no_replace_after_running_then_sparsely_reported_cancellation(monkeypatch, clock):
    statuses = iter(["running"] + ["waiting"] * 12 + ["cancel"])
    actions = []

    def post(path, body):
        actions.append(path)
        if path == CLIENT_LIST:
            return _clients(("a", "idle"), ("b", "idle"))
        if path == JOB_START:
            return _job("running")
        if path == JOB_QUERY:
            return _job("running", status=next(statuses))
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a", "b"))
    assert result.status == RpaVerificationStatus.ERROR
    assert JOB_STOP not in actions and actions.count(JOB_START) == 1


def test_wrong_job_receipt_cannot_confirm_stop(monkeypatch, clock):
    actions = []

    def post(path, body):
        actions.append(path)
        if path == CLIENT_LIST:
            return _clients(("a", "idle"), ("b", "idle"))
        if path == JOB_START:
            return _job("pending")
        if path == JOB_STOP:
            return {"success": True}
        if path == JOB_QUERY:
            if JOB_STOP in actions:
                return _job("another", status="cancel")
            return _job("pending", status="waiting")
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a", "b"))
    assert result.status == RpaVerificationStatus.ERROR
    assert actions.count(JOB_START) == actions.count(JOB_STOP) == 1
    assert not result.dispatch_history[-1].completed_at


def test_start_receipt_delay_counts_towards_queue_budget(monkeypatch, clock):
    submitted = clock.now
    stopped = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("a", "idle"))
        if path == JOB_START:
            clock.sleep(12)
            return _job("delayed")
        if path == JOB_QUERY:
            return _job("delayed", status="cancel" if stopped else "created")
        if path == JOB_STOP:
            stopped.append(clock.now)
            return {"success": True}
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    _verify(("a",))
    assert stopped == [submitted + 30]


def test_delayed_success_after_deadline_does_not_authorize_pass(monkeypatch, clock):
    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("a", "idle"))
        if path == JOB_START:
            return _job("delayed")
        if path == JOB_QUERY:
            clock.sleep(601)
            return _finish("delayed")
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    result = _verify(("a",))
    assert result.status == RpaVerificationStatus.ERROR
    assert result.attempts == 1 and not result.dispatch_history[0].completed_at


def test_negative_parameter_without_receipt_is_technical(monkeypatch, clock):
    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("a", "idle"))
        if path == JOB_START:
            return _job("no-receipt")
        if path == JOB_QUERY:
            return _job("no-receipt", status="finish", result=[
                {"name": "verify_status", "value": "FAILED"},
                {"name": "parameter", "value": False},
            ])
        pytest.fail(path)

    _mock_yindao(monkeypatch, post)
    assert _verify(("a",)).status == RpaVerificationStatus.ERROR


@pytest.mark.parametrize("terminal", ["finish", "error"])
def test_license_number_precheck_never_replaces_an_execution_error(monkeypatch, clock, terminal):
    from types import SimpleNamespace

    from app.services import tobacco_rpa_verification as precheck

    started = []

    def post(path, body):
        if path == CLIENT_LIST:
            return _clients(("first", "idle"), ("second", "idle"))
        if path == JOB_START:
            started.append(body)
            return _job("job-149")
        if path == JOB_QUERY:
            return _job("job-149", status=terminal, startTime="2026-01-01T12:00:00",
                        result=[{"name": "verify_status", "value": "ERROR"}])
        raise AssertionError(path)

    _mock_yindao(monkeypatch, post)
    monkeypatch.setattr(precheck.settings, "rpa_verification_tobacco_enabled", True)
    monkeypatch.setattr(precheck, "build_yindao_client", lambda **options: YindaoRpaClient(
        api_base_url=BASE_URL, access_key_id="test-key", access_key_secret="test-secret",
        robot_uuid="robot", account_names=("first", "second"), **options,
    ))
    payload = precheck.execute_tobacco_rpa_verification(
        result=SimpleNamespace(skill_result={}), task_id="review-149", certificate_no="440307139280",
        store_name="测试门店", requestid="149",
    )
    assert len(started) == 1
    assert payload["job_uuid"] == "job-149"
    assert payload["status"] == "ERROR"
