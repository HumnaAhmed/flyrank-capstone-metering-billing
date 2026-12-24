"""Invalid client input gets a clean 4xx, never a 500.

No test here queries the database: authentication is stubbed, or the request is
refused before any query. Persistence side effects are covered in
test_error_handling_db.py.
"""

import logging
import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app, authenticate
from app.services import MeteringService, SubscriptionService

client = TestClient(app, raise_server_exceptions=False)

JSON = "application/json"
FORM = "application/x-www-form-urlencoded"
ENDPOINTS = [("/generate", "prompt"), ("/billing/checkout", "plan_code")]
SECRET = "do-not-echo-this-value"

# (body template, content type). FIELD is replaced by the endpoint's field name.
INVALID_BODIES = {
    "no content type": (b'{"FIELD":"a"}', None),
    "form body": (b"FIELD=a", FORM),
    "json sent as form": (b'{"FIELD":"a"}', FORM),
    "text/plain": (b'{"FIELD":"a"}', "text/plain"),
    "binary": (b"\xff\x00", "application/octet-stream"),
    "malformed json": (b"{", JSON),
    "empty": (b"", JSON),
    "empty without content type": (b"", None),
    "array": (b"[1]", JSON),
    "string": (b'"a"', JSON),
    "null": (b"null", JSON),
    "missing field": (b"{}", JSON),
    "wrong type": (b'{"FIELD":5}', JSON),
    "unknown field": (b'{"FIELD":"a","input_tokens":-1}', JSON),
    "nan": (b'{"FIELD":NaN}', JSON),
    "infinity": (b'{"FIELD":1e400}', JSON),
    "lone surrogate value": (b'{"FIELD":"\\ud800"}', JSON),
    "lone surrogate key": (b'{"FIELD":"a","\\ud800":1}', JSON),
    "deeply nested": (b'{"FIELD":' + b"[" * 3000 + b"]" * 3000 + b"}", JSON),
}


@pytest.fixture
def authenticated(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, authenticate, lambda: (None, uuid.uuid4()))


def post(path, body, content_type, **headers):
    if content_type:
        headers["Content-Type"] = content_type
    headers.setdefault("Idempotency-Key", "key")
    return client.post(path, content=body, headers=headers)


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "request_id"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    assert body["request_id"] == response.headers["X-Request-ID"]
    return body["error"]


@pytest.mark.parametrize("case", INVALID_BODIES)
@pytest.mark.parametrize("path, field", ENDPOINTS)
def test_invalid_body_is_a_422(authenticated, path, field, case):
    body, content_type = INVALID_BODIES[case]
    response = post(path, body.replace(b"FIELD", field.encode()), content_type)
    errors = assert_error(response, 422, "validation_error")["details"]["errors"]
    assert errors
    for error in errors:
        assert set(error) == {"type", "loc", "msg"}


@pytest.mark.parametrize("path, field", ENDPOINTS)
def test_undecodable_body_is_a_400(authenticated, path, field):
    response = post(path, b'{"' + field.encode() + b'":"\xff"}', JSON)
    assert_error(response, 400, "http_error")


@pytest.mark.parametrize("content_type", [JSON, "text/plain"])
@pytest.mark.parametrize("path, field", ENDPOINTS)
def test_validation_errors_do_not_echo_input(authenticated, path, field, content_type):
    response = post(path, b'{"%s":["%s"]}' % (field.encode(), SECRET.encode()), content_type)
    assert response.status_code == 422
    assert SECRET not in response.text
    assert "Traceback" not in response.text


def test_validation_errors_still_name_the_field(authenticated):
    errors = post("/generate", b"{}", JSON).json()["error"]["details"]["errors"]
    assert errors == [{"type": "missing", "loc": ["body", "prompt"], "msg": "Field required"}]


@pytest.mark.parametrize("key", ["", "k" * 256])
def test_invalid_idempotency_key_is_a_400(authenticated, key):
    response = post("/generate", b'{"prompt":"a"}', JSON, **{"Idempotency-Key": key})
    assert_error(response, 400, "invalid_idempotency_key")


def test_missing_idempotency_key_is_a_400(authenticated):
    response = client.post("/generate", json={"prompt": "a"})
    assert_error(response, 400, "invalid_idempotency_key")


@pytest.mark.parametrize("authorization", [None, "Basic abc", "Bearer "])
@pytest.mark.parametrize("path, field", ENDPOINTS)
def test_missing_or_malformed_authentication_is_a_401(path, field, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    for body, content_type in ((b'{"%s":"a"}' % field.encode(), JSON), (b"a", "text/plain")):
        assert_error(post(path, body, content_type, **headers), 401, "unauthorized")


@pytest.mark.parametrize(
    "path, payload, service, method",
    [
        ("/generate", {"prompt": "a"}, MeteringService, "generate"),
        ("/billing/checkout", {"plan_code": "pro"}, SubscriptionService, "require_upgradeable"),
    ],
)
def test_a_real_failure_stays_a_safe_logged_500(
    authenticated, monkeypatch, caplog, path, payload, service, method
):
    def fail(*args, **kwargs):
        raise TypeError(SECRET)

    monkeypatch.setattr(service, method, fail)
    with caplog.at_level(logging.ERROR, logger="meterflow.api"):
        response = client.post(path, json=payload, headers={"Idempotency-Key": "key"})
    error = assert_error(response, 500, "internal_error")
    assert error["details"] is None
    assert SECRET not in response.text
    assert "Unhandled server error" in caplog.text
