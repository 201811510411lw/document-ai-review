import base64
import binascii
from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import BaseModel, Field, StrictInt, ValidationError

from app.services.oa_auto_review_callback import (
    OaAutoReviewCallbackDelivery,
    OaAutoReviewCallbackError,
    OaAutoReviewCallbackPayload,
    _response_body,
    _safe_response_body,
)


_TOKEN_PATH = "/api/ec/dev/auth/applytoken"
_SUBMIT_PATH = "/api/workflow/paService/submitRequest"
_REJECT_PATH = "/api/workflow/paService/rejectRequest"
_TOKEN_SECONDS = 1800
_TOKEN_REFRESH_MARGIN_SECONDS = 60


class OaWorkflowActionDelivery(OaAutoReviewCallbackDelivery):
    request_body: dict[str, str] | None = None
    request_content_type: str | None = None


class _CompletedManualReview(BaseModel):
    status: Literal["COMPLETED"]
    action: Literal["approved", "rejected", "request_more_info"]
    oa_user_id: StrictInt = Field(gt=0)
    comment: str | None = None


class HttpOaWorkflowActionClient:
    def __init__(
        self,
        base_url: str,
        *,
        app_id: str,
        server_public_key: str,
        server_secret: str,
        timeout_seconds: float = 10.0,
        post: Callable[..., httpx.Response] = httpx.post,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        parsed = urlparse(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("OA base URL must be an absolute HTTP(S) URL")
        if not app_id or not server_secret:
            raise ValueError("OA app ID and server secret are required")
        try:
            key_bytes = server_public_key.strip().encode("ascii")
            if key_bytes.startswith(b"-----BEGIN"):
                public_key = serialization.load_pem_public_key(key_bytes)
            else:
                public_key = serialization.load_der_public_key(
                    base64.b64decode(key_bytes, validate=True)
                )
        except (ValueError, TypeError, UnicodeError, binascii.Error) as error:
            raise ValueError("OA server public key is invalid") from error
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise ValueError("OA server public key must be RSA")

        self._base_url = base_url.rstrip("/")
        self._app_id = app_id
        self._public_key = public_key
        self._server_secret = server_secret
        self._timeout_seconds = timeout_seconds
        self._post = post
        self._clock = clock
        self._token_lock = Lock()
        self._token: str | None = None
        self._token_expires_at = 0.0

    def send_once(self, payload: OaAutoReviewCallbackPayload) -> OaWorkflowActionDelivery:
        manual = _completed_manual_review(payload)
        path = _SUBMIT_PATH if manual.action == "approved" else _REJECT_PATH
        target = self._base_url + path
        form = {"requestId": str(payload.requestid)}
        if manual.comment:
            form["remark"] = manual.comment
        content_type = "application/x-www-form-urlencoded; charset=utf-8"
        delivery = OaWorkflowActionDelivery(
            target=target,
            attempt_count=1,
            request_body=form,
            request_content_type=content_type,
        )

        token = self._get_token()
        try:
            encrypted_user_id = self._encrypt(str(manual.oa_user_id))
        except Exception as error:
            raise OaAutoReviewCallbackError(
                "OA workflow user encryption failed", delivery=delivery
            ) from error
        headers = {
            "appid": self._app_id,
            "token": token,
            "userid": encrypted_user_id,
            "Content-Type": content_type,
        }
        try:
            response = self._post(
                target,
                headers=headers,
                data=form,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            )
        except httpx.RequestError as error:
            raise OaAutoReviewCallbackError(
                "OA workflow action network request failed", delivery=delivery
            ) from error

        body = _response_body(response)
        accepted = _workflow_business_accepted(body)
        delivery = OaWorkflowActionDelivery(
            target=target,
            attempt_count=1,
            request_body=form,
            request_content_type=content_type,
            http_status=response.status_code,
            response_body=_safe_response_body(
                _scrub_response(body, (token, self._server_secret, encrypted_user_id))
            ),
            business_accepted=accepted,
        )
        if not 200 <= response.status_code < 300 or accepted is not True:
            raise OaAutoReviewCallbackError(
                "OA workflow action was not accepted", delivery=delivery
            )
        return delivery

    def send(self, payload: OaAutoReviewCallbackPayload) -> OaWorkflowActionDelivery:
        return self.send_once(payload)

    def _get_token(self) -> str:
        with self._token_lock:
            if self._token and self._clock() < self._token_expires_at:
                return self._token
            target = self._base_url + _TOKEN_PATH
            delivery = OaWorkflowActionDelivery(target=target, attempt_count=1)
            try:
                encrypted_secret = self._encrypt(self._server_secret)
            except Exception as error:
                raise OaAutoReviewCallbackError(
                    "OA token secret encryption failed", delivery=delivery
                ) from error
            try:
                response = self._post(
                    target,
                    headers={
                        "appid": self._app_id,
                        "secret": encrypted_secret,
                        "time": str(_TOKEN_SECONDS),
                    },
                    content=b"",
                    timeout=self._timeout_seconds,
                    follow_redirects=False,
                )
            except httpx.RequestError as error:
                raise OaAutoReviewCallbackError(
                    "OA token request failed", delivery=delivery
                ) from error
            body = _response_body(response)
            accepted = (
                False if isinstance(body, dict) and body.get("status") is False
                else _workflow_business_accepted(body)
            )
            delivery = OaWorkflowActionDelivery(
                target=target,
                attempt_count=1,
                http_status=response.status_code,
                response_body=_safe_response_body(
                    _scrub_response(body, (self._server_secret, encrypted_secret))
                ),
                business_accepted=accepted,
            )
            if (
                not 200 <= response.status_code < 300
                or not isinstance(body, dict)
                or body.get("status") is not True
                or str(body.get("code")) != "0"
                or not isinstance(body.get("token"), str)
                or not body["token"]
            ):
                raise OaAutoReviewCallbackError(
                    "OA token request was rejected", delivery=delivery
                )
            self._token = body["token"]
            self._token_expires_at = self._clock() + _TOKEN_SECONDS - _TOKEN_REFRESH_MARGIN_SECONDS
            return self._token

    def _encrypt(self, text: str) -> str:
        encrypted = self._public_key.encrypt(text.encode("utf-8"), padding.PKCS1v15())
        return base64.b64encode(encrypted).decode("ascii")


def _completed_manual_review(payload: OaAutoReviewCallbackPayload) -> _CompletedManualReview:
    data = payload.result.get("data")
    manual = data.get("manual_review") if isinstance(data, dict) else None
    try:
        return _CompletedManualReview.model_validate(manual)
    except ValidationError as error:
        raise OaAutoReviewCallbackError(
            "OA workflow action requires a completed manual review and OA user ID"
        ) from error


def _workflow_business_accepted(body: Any) -> bool | None:
    if not isinstance(body, dict):
        return None
    code = body.get("code")
    if isinstance(code, str) and code.upper() == "SUCCESS":
        return True
    if isinstance(code, str) and code.upper() in {
        "NO_PERMISSION", "FAIL", "FAILED", "FAILURE", "ERROR",
        "PARAM_ERROR", "SYSTEM_INNER_ERROR", "USER_EXCEPTION",
    }:
        return False
    return None


def _scrub_response(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {key: _scrub_response(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_response(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
    return value
