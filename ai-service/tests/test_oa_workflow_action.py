import base64
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.services.oa_auto_review_callback import (
    OaAutoReviewCallbackError,
    OaAutoReviewCallbackPayload,
)
from app.services.oa_workflow_action import HttpOaWorkflowActionClient


@pytest.fixture
def key_pair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private, public_pem


def _payload(action="approved", oa_user_id=6272, comment="人工确认"):
    return OaAutoReviewCallbackPayload(
        workflow_id=614,
        requestid=584412,
        store_code="0001",
        result={"data": {"manual_review": {
            "status": "COMPLETED",
            "action": action,
            "oa_user_id": oa_user_id,
            "operator_user_id": "LSYM006063",
            "comment": comment,
        }}},
    )


def _response(url, body, status=200):
    return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def _client(key_pair, post, clock=lambda: 0):
    return HttpOaWorkflowActionClient(
        "https://oa.example.test",
        app_id="test-app",
        server_public_key=key_pair[1],
        server_secret="server-secret",
        post=post,
        clock=clock,
    )


def _decrypt(private_key, ciphertext):
    return private_key.decrypt(base64.b64decode(ciphertext), padding.PKCS1v15()).decode()


@pytest.mark.parametrize("action,path", [
    ("approved", "/api/workflow/paService/submitRequest"),
    ("rejected", "/api/workflow/paService/rejectRequest"),
    ("request_more_info", "/api/workflow/paService/rejectRequest"),
])
def test_action_uses_standard_form_and_encrypted_original_operator(key_pair, action, path):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return _response(url, {"status": True, "code": 0, "token": "token-secret"}) if url.endswith("applytoken") else _response(url, {"code": "SUCCESS"})

    delivery = _client(key_pair, post).send_once(_payload(action=action))

    assert len(calls) == 2
    auth_url, auth = calls[0]
    action_url, request = calls[1]
    assert auth_url.endswith("/api/ec/dev/auth/applytoken")
    assert _decrypt(key_pair[0], auth["headers"]["secret"]) == "server-secret"
    assert auth["headers"]["appid"] == "test-app"
    assert auth["headers"]["time"] == "1800"
    assert auth["content"] == b""
    assert action_url.endswith(path)
    assert "/bicallback/" not in action_url
    assert request["data"] == {"requestId": "584412", "remark": "人工确认"}
    assert request["headers"]["Content-Type"].startswith("application/x-www-form-urlencoded")
    assert request["headers"]["token"] == "token-secret"
    assert _decrypt(key_pair[0], request["headers"]["userid"]) == "6272"
    assert all("cookies" not in kwargs and "Cookie" not in kwargs["headers"] for _, kwargs in calls)
    assert delivery.target == action_url
    assert delivery.attempt_count == 1
    assert delivery.business_accepted is True
    assert delivery.request_body == request["data"]
    assert delivery.request_content_type == request["headers"]["Content-Type"]
    assert "token-secret" not in str(delivery.model_dump(mode="json"))


def test_token_is_reused_and_userid_is_encrypted_per_request(key_pair):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return _response(url, {"status": True, "code": 0, "token": "token-secret"}) if url.endswith("applytoken") else _response(url, {"code": "SUCCESS"})

    client = _client(key_pair, post)
    client.send_once(_payload(oa_user_id=6272))
    client.send_once(_payload(oa_user_id=6273))

    assert sum(url.endswith("applytoken") for url, _ in calls) == 1
    encrypted = [kwargs["headers"]["userid"] for url, kwargs in calls if not url.endswith("applytoken")]
    assert [_decrypt(key_pair[0], value) for value in encrypted] == ["6272", "6273"]
    assert encrypted[0] != encrypted[1]


def test_concurrent_requests_share_one_token_refresh(key_pair):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return _response(url, {"status": True, "code": 0, "token": "token-secret"}) if url.endswith("applytoken") else _response(url, {"code": "SUCCESS"})

    client = _client(key_pair, post)
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(client.send_once, [_payload() for _ in range(4)]))

    assert len(results) == 4
    assert sum(url.endswith("applytoken") for url, _ in calls) == 1
    assert sum(url.endswith("submitRequest") for url, _ in calls) == 4


def test_expired_token_is_refreshed_before_next_action(key_pair):
    now = [0]
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return _response(url, {"status": True, "code": 0, "token": "token-secret"}) if url.endswith("applytoken") else _response(url, {"code": "SUCCESS"})

    client = _client(key_pair, post, clock=lambda: now[0])
    client.send_once(_payload())
    now[0] = 1740
    client.send_once(_payload())

    assert sum(url.endswith("applytoken") for url in calls) == 2


@pytest.mark.parametrize("manual", [
    None,
    {"status": "PENDING", "action": "approved", "oa_user_id": 6272},
    {"status": "COMPLETED", "action": "approved"},
    {"status": "COMPLETED", "action": "approved", "oa_user_id": 0},
    {"status": "COMPLETED", "action": "approved", "oa_user_id": True},
])
def test_invalid_manual_payload_causes_zero_http_requests(key_pair, manual):
    calls = []
    client = _client(key_pair, lambda *args, **kwargs: calls.append((args, kwargs)))
    payload = _payload().model_copy(update={"result": {"data": {"manual_review": manual}}})

    with pytest.raises(OaAutoReviewCallbackError):
        client.send_once(payload)

    assert calls == []


@pytest.mark.parametrize("auth_response", [
    {"status": False, "code": 0, "token": "bad"},
    {"status": True, "code": 1, "token": "bad"},
    {"status": True, "code": 0},
])
def test_auth_failure_never_calls_workflow_action(key_pair, auth_response):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return _response(url, auth_response)

    with pytest.raises(OaAutoReviewCallbackError) as error:
        _client(key_pair, post).send_once(_payload())

    assert len(calls) == 1
    assert calls[0].endswith("applytoken")
    assert error.value.delivery.target == calls[0]
    assert error.value.delivery.attempt_count == 1
    assert error.value.delivery.http_status == 200
    assert error.value.delivery.request_body is None
    assert error.value.delivery.request_content_type is None
    assert error.value.delivery.response_body["code"] == auth_response["code"]
    assert error.value.delivery.response_body["status"] == auth_response["status"]
    if "token" in auth_response:
        assert error.value.delivery.response_body["token"] == "[REDACTED]"


def test_token_error_preserves_sanitized_oa_reason_and_ciphertext(key_pair):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        encrypted_secret = kwargs["headers"]["secret"]
        return _response(url, {
            "status": False,
            "code": "PARAM_ERROR",
            "message": "secret rejected: " + encrypted_secret,
            "secret": "server-secret",
            "token": "token-secret",
        })

    with pytest.raises(OaAutoReviewCallbackError) as error:
        _client(key_pair, post).send_once(_payload())

    assert len(calls) == 1
    delivery = error.value.delivery
    assert delivery.target.endswith("applytoken")
    assert delivery.business_accepted is False
    assert delivery.response_body["code"] == "PARAM_ERROR"
    assert "server-secret" not in str(delivery.response_body)
    assert "token-secret" not in str(delivery.response_body)
    assert calls[0][1]["headers"]["secret"] not in str(delivery.response_body)


def test_token_network_error_has_one_attempt_and_no_business_call(key_pair):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        raise httpx.ConnectError("server-secret", request=httpx.Request("POST", url))

    with pytest.raises(OaAutoReviewCallbackError) as error:
        _client(key_pair, post).send_once(_payload())

    assert len(calls) == 1
    assert error.value.delivery.target.endswith("applytoken")
    assert error.value.delivery.http_status is None
    assert error.value.delivery.request_body is None
    assert "server-secret" not in str(error.value)


def test_invalid_public_key_reports_safe_configuration_error():
    with pytest.raises(ValueError) as error:
        HttpOaWorkflowActionClient(
            "https://oa.example.test",
            app_id="test-app",
            server_public_key="private-key-material",
            server_secret="server-secret",
        )

    assert str(error.value) == "OA server public key is invalid"
    assert "private-key-material" not in str(error.value)


@pytest.mark.parametrize("base_url", [
    "https://user:password@oa.example.test",
    "https://oa.example.test/secret-path",
    "https://oa.example.test?token=private",
    "https://oa.example.test#private",
])
def test_base_url_rejects_credentials_and_unexpected_components(key_pair, base_url):
    with pytest.raises(ValueError) as error:
        HttpOaWorkflowActionClient(
            base_url, app_id="test-app", server_public_key=key_pair[1],
            server_secret="server-secret",
        )

    assert "password" not in str(error.value)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("fail_on,expected_target", [
    ("server-secret", "applytoken"),
    ("6272", "submitRequest"),
])
def test_encryption_failure_is_sanitized_without_workflow_request(key_pair, fail_on, expected_target):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return _response(url, {"status": True, "code": 0, "token": "token-secret"})

    client = _client(key_pair, post)

    def fail_encrypt(text):
        if text == fail_on:
            raise RuntimeError("server-secret private material")
        return "ciphertext"

    client._encrypt = fail_encrypt
    with pytest.raises(OaAutoReviewCallbackError) as error:
        client.send_once(_payload())

    assert error.value.delivery.target.endswith(expected_target)
    assert "server-secret" not in str(error.value)
    assert "private material" not in str(error.value)
    assert not any(url.endswith("submitRequest") for url in calls)


@pytest.mark.parametrize("body,accepted", [
    ({"code": "NO_PERMISSION", "secret": "server-secret", "token": "token-secret"}, False),
    ({"code": "PARAM_ERROR"}, False),
    ({"code": "SYSTEM_INNER_ERROR"}, False),
    ({"code": "USER_EXCEPTION"}, False),
    ({"code": "UNRECOGNIZED", "message": "token-secret"}, None),
    ({"code": 0}, None),
])
def test_business_failure_preserves_sanitized_delivery(key_pair, body, accepted):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return _response(url, {"status": True, "code": 0, "token": "token-secret"}) if url.endswith("applytoken") else _response(url, body)

    with pytest.raises(OaAutoReviewCallbackError) as error:
        _client(key_pair, post).send_once(_payload())

    assert len(calls) == 2
    assert error.value.delivery.business_accepted is accepted
    assert error.value.delivery.http_status == 200
    assert "token-secret" not in str(error.value.delivery.response_body)
    assert "server-secret" not in str(error.value.delivery.response_body)
    assert "token-secret" not in str(error.value)


def test_network_error_does_not_repeat_workflow_action(key_pair):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if url.endswith("applytoken"):
            return _response(url, {"status": True, "code": 0, "token": "token-secret"})
        raise httpx.ConnectError("network failed", request=httpx.Request("POST", url))

    with pytest.raises(OaAutoReviewCallbackError) as error:
        _client(key_pair, post).send_once(_payload())

    assert len(calls) == 2
    assert error.value.delivery.attempt_count == 1
    assert error.value.delivery.target.endswith("submitRequest")
    assert error.value.delivery.request_body == {"requestId": "584412", "remark": "人工确认"}
    assert error.value.delivery.request_content_type.startswith("application/x-www-form-urlencoded")
