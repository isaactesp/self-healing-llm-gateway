from fastapi.testclient import TestClient

from gateway.app import create_app


def test_healthz_does_not_need_metadata():
    response = TestClient(create_app()).get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_routes_use_the_openai_error_shape():
    response = TestClient(create_app()).get("/nope")

    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Not Found"
