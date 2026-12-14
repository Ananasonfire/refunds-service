from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from refunds_service.adapters.http import configure_http
from refunds_service.application import RefundService, StoreUnavailable
from refunds_service.domain import MAX_AMOUNT_KOPECKS


@pytest.fixture
def api():
    app = FastAPI()
    service = Mock(spec=RefundService)
    configure_http(app, service, {"support": "local-test-token"})
    with TestClient(app) as client:
        yield client, service


def headers(key=None):
    return {"Authorization": "Bearer local-test-token", "Idempotency-Key": str(key or uuid4())}


@pytest.mark.parametrize(
    "fields",
    [
        {"amount_kopecks": 0},
        {"amount_kopecks": -1},
        {"amount_kopecks": "1"},
        {"amount_kopecks": 1.0},
        {"amount_kopecks": True},
        {"amount_kopecks": MAX_AMOUNT_KOPECKS + 1},
        {"reason_code": "UNKNOWN"},
        {"comment": "x" * 501},
        {"comment": "bad\x00comment"},
        {"unrecognized": "value"},
    ],
)
def test_invalid_body_is_rejected_before_storage(api, fields):
    client, service = api
    response = client.post(
        f"/api/v1/orders/{uuid4()}/refunds",
        headers=headers(),
        json={"amount_kopecks": 1, "reason_code": "OTHER"} | fields,
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert response.json()["details"]["fields"]
    service.create.assert_not_called()


def test_invalid_key_and_order_uuid(api):
    client, service = api
    body = {"amount_kopecks": 1, "reason_code": "OTHER"}
    for path, key in [
        (f"/api/v1/orders/{uuid4()}/refunds", "not-a-uuid"),
        ("/api/v1/orders/not-a-uuid/refunds", uuid4()),
    ]:
        response = client.post(path, headers=headers(key), json=body)
        assert response.status_code == 422
    service.create.assert_not_called()


def test_missing_token_is_rejected_even_for_malformed_json(api):
    client, service = api
    response = client.post(
        f"/api/v1/orders/{uuid4()}/refunds",
        headers={"Content-Type": "application/json"},
        content="{",
    )
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert response.headers["WWW-Authenticate"] == "Bearer"
    service.create.assert_not_called()


def test_authenticated_malformed_json_is_validation_error(api):
    client, service = api
    response = client.post(
        f"/api/v1/orders/{uuid4()}/refunds",
        headers=headers() | {"Content-Type": "application/json"},
        content="{",
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    service.create.assert_not_called()


def test_temporary_storage_error_preserves_retry_contract(api):
    client, service = api
    service.create.side_effect = StoreUnavailable
    response = client.post(
        f"/api/v1/orders/{uuid4()}/refunds",
        headers=headers(),
        json={"amount_kopecks": 1, "reason_code": "OTHER"},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "TEMPORARILY_UNAVAILABLE"
