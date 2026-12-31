import pytest
from fake_upstream import FakeUpstream
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.providers import ErrorKind

URL = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "hi"}]


def body(**fields) -> dict:
    return {"model": "auto", "messages": MESSAGES} | fields


def test_answer_has_the_openai_shape_and_says_who_served_it(client, metadata_headers):
    response = client.post(URL, json=body(), headers=metadata_headers)

    assert response.status_code == 200
    assert response.json()["object"] == "chat.completion"
    assert response.json()["choices"][0]["message"]["role"] == "assistant"
    assert response.headers["X-Request-ID"] == "req-1"
    assert response.headers["X-Gateway-Provider"] == "openai"


def test_a_model_id_selects_its_provider(client, metadata_headers):
    response = client.post(URL, json=body(model="gemini/test-model"), headers=metadata_headers)

    assert response.headers["X-Gateway-Provider"] == "gemini"


def test_unknown_model_is_a_404(client, metadata_headers):
    response = client.post(URL, json=body(model="nope"), headers=metadata_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert "anthropic/test-model" in response.json()["error"]["message"]


def test_every_listed_model_can_be_called(client, metadata_headers):
    models = [model["id"] for model in client.get("/v1/models").json()["data"]]

    assert models == ["auto", "openai/test-model", "anthropic/test-model", "gemini/test-model"]
    for model in models:
        response = client.post(URL, json=body(model=model), headers=metadata_headers)
        assert response.status_code == 200


def test_calls_without_metadata_are_rejected(client):
    response = client.post(URL, json=body())

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_metadata"


@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"messages": []}, "messages"),
        ({"messages": [{"role": "wizard", "content": "hi"}]}, "messages.0.role"),
        ({"stream": True}, "stream"),
        # Things LiteLLM would obey if the gateway passed them on.
        ({"api_base": "http://attacker.example"}, "api_base"),
        ({"mock_response": "fake"}, "mock_response"),
    ],
)
def test_unsupported_bodies_are_rejected(client, metadata_headers, fields, param):
    response = client.post(URL, json=body(**fields), headers=metadata_headers)

    assert response.status_code == 400
    assert response.json()["error"]["param"] == param


def test_a_body_that_is_not_json_is_a_400(client, metadata_headers):
    headers = metadata_headers | {"Content-Type": "application/json"}

    response = client.post(URL, content="{", headers=headers)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_json"


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        (ErrorKind.INVALID_REQUEST, 400),
        (ErrorKind.CONTENT_FILTER, 400),
        (ErrorKind.RATE_LIMIT, 429),
        (ErrorKind.TIMEOUT, 504),
        (ErrorKind.CONNECTION, 502),
        (ErrorKind.SERVER_ERROR, 502),
        (ErrorKind.AUTH, 502),
        (ErrorKind.UNKNOWN, 502),
    ],
)
def test_failures_of_a_chosen_model_reach_the_caller(
    client, providers, metadata_headers, kind, status
):
    providers[0].failure = kind

    response = client.post(URL, json=body(model="openai/test-model"), headers=metadata_headers)

    assert response.status_code == status
    assert response.json()["error"]["code"] == kind
    assert response.headers["X-Request-ID"] == "req-1"
    assert response.headers["X-Gateway-Provider"] == "openai"


def test_upstream_details_are_logged_but_not_returned(client, providers, metadata_headers, caplog):
    for provider in providers:
        provider.failure = ErrorKind.AUTH

    response = client.post(URL, json=body(), headers=metadata_headers)

    assert "simulated failure" not in response.text
    assert "simulated failure" in caplog.text
    assert "tenant=acme feature=search request_id=req-1" in caplog.text


def test_live_mode_forwards_the_request_through_litellm(monkeypatch, metadata_headers, health):
    upstream = FakeUpstream()
    upstream.body = {
        "id": "1",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }
    monkeypatch.setenv("GATEWAY_PROVIDERS", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("OPENAI_BASE_URL", upstream.url)

    tool = {"type": "function", "function": {"name": "f", "parameters": {"default": None}}}
    try:
        response = TestClient(create_app(health=health)).post(
            URL, json=body(temperature=0.5, tools=[tool]), headers=metadata_headers
        )
    finally:
        upstream.close()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello"
    assert upstream.requests == [
        {"model": "test-model", "messages": MESSAGES, "temperature": 0.5, "tools": [tool]}
    ]
