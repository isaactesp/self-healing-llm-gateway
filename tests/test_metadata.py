from dataclasses import asdict
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.metadata import RequestMetadata, require_metadata


@pytest.fixture
def client(providers) -> TestClient:
    app = create_app(providers)

    @app.get("/probe")
    async def probe(metadata: Annotated[RequestMetadata, Depends(require_metadata)]) -> dict:
        return asdict(metadata)

    return TestClient(app)


def test_metadata_is_read_from_headers(client, metadata_headers):
    response = client.get("/probe", headers=metadata_headers)

    assert response.status_code == 200
    assert response.json() == {"tenant": "acme", "feature": "search", "request_id": "req-1"}


@pytest.mark.parametrize("header", ["X-Tenant", "X-Feature", "X-Request-ID"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_each_header_is_required(client, metadata_headers, header, value):
    del metadata_headers[header]
    if value is not None:
        metadata_headers[header] = value

    response = client.get("/probe", headers=metadata_headers)

    assert response.status_code == 400
    assert response.json()["error"] == {
        "message": f"Missing required headers: {header}",
        "type": "invalid_request_error",
        "param": header,
        "code": "missing_metadata",
    }


def test_all_missing_headers_are_reported_at_once(client):
    message = client.get("/probe").json()["error"]["message"]

    assert message == "Missing required headers: X-Tenant, X-Feature, X-Request-ID"


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("X-Tenant", "acme corp"),
        ("X-Tenant", "a" * 65),
        ("X-Feature", '{"a":1}'),
        ("X-Request-ID", "-leading-dash"),
        ("X-Request-ID", "r" * 129),
    ],
)
def test_values_that_are_not_identifiers_are_rejected(client, metadata_headers, header, value):
    response = client.get("/probe", headers=metadata_headers | {header: value})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_metadata"
    assert response.json()["error"]["param"] == header
