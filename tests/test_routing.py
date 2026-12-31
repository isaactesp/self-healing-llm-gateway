import json
import time

import pytest
from fastapi.testclient import TestClient
from test_metrics import scrape

from gateway.app import create_app
from gateway.health import HealthStore, connect
from gateway.providers import ErrorKind

URL = "/v1/chat/completions"
CLASSES = {
    "classification": {"providers": ["gemini", "openai", "anthropic"]},
    "generation": {"providers": ["anthropic", "openai"]},
}
PROVIDER_FAULTS = set(ErrorKind) - {ErrorKind.INVALID_REQUEST, ErrorKind.CONTENT_FILTER}


@pytest.fixture(autouse=True)
def configuration(monkeypatch):
    monkeypatch.setenv("GATEWAY_CLASSES", json.dumps(CLASSES))
    monkeypatch.setenv("GATEWAY_BREAKER_MIN_CALLS", "2")


@pytest.fixture
def ask(client, metadata_headers):
    def ask(model: str = "auto", client: TestClient = client):
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        return client.post(URL, json=body, headers=metadata_headers)

    return ask


@pytest.fixture
def degrade(providers):
    by_name = {provider.name: provider for provider in providers}

    def degrade(*names: str, kind: ErrorKind | None = ErrorKind.SERVER_ERROR) -> None:
        for name in names:
            by_name[name].failure = kind

    return degrade


@pytest.mark.parametrize("kind", sorted(PROVIDER_FAULTS))
def test_a_failed_call_is_answered_by_the_next_provider(client, ask, degrade, kind):
    degrade("openai", kind=kind)

    response = ask()

    assert response.status_code == 200
    assert response.headers["X-Gateway-Provider"] == "anthropic"
    assert scrape(client)["gateway_failovers_total", "openai", kind, "anthropic"] == 1


@pytest.mark.parametrize("kind", [ErrorKind.INVALID_REQUEST, ErrorKind.CONTENT_FILTER])
def test_errors_of_the_caller_are_not_taken_to_another_provider(client, ask, degrade, kind):
    degrade("openai", kind=kind)

    response = ask()

    assert response.status_code == 400
    assert response.json()["error"]["code"] == kind
    assert response.headers["X-Gateway-Provider"] == "openai"
    assert scrape(client)["gateway_provider_calls_total", "success", "anthropic"] == 0


def test_every_class_fails_over_in_its_own_order(ask, degrade):
    def served_by(model: str) -> str:
        return ask(model).headers["X-Gateway-Provider"]

    assert served_by("classification") == "gemini"
    assert served_by("generation") == "anthropic"
    degrade("gemini", "anthropic")
    assert served_by("classification") == "openai"
    assert served_by("generation") == "openai"


def test_a_class_does_not_leave_its_list(ask, degrade):
    degrade("anthropic", "openai")

    response = ask("generation")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "all_providers_failed"
    assert response.json()["error"]["message"] == (
        "No provider could answer: anthropic (server_error), openai (server_error)"
    )
    assert "X-Gateway-Provider" not in response.headers


def test_a_chosen_model_is_never_replaced(ask, degrade):
    degrade("openai")

    assert ask("openai/test-model").status_code == 502


def test_classes_are_listed_as_models(client):
    models = {m["id"]: m["owned_by"] for m in client.get("/v1/models").json()["data"]}

    assert models["classification"] == "gateway"
    assert models["auto"] == "gateway"
    assert models["gemini/test-model"] == "gemini"


def test_an_open_circuit_is_skipped_without_a_call(client, ask, degrade):
    degrade("openai")
    for _ in range(5):
        assert ask().status_code == 200

    samples = scrape(client)

    assert samples["gateway_provider_calls_total", "server_error", "openai"] == 2
    assert samples["gateway_failovers_total", "openai", "server_error", "anthropic"] == 2
    assert samples["gateway_failovers_total", "openai", "circuit_open", "anthropic"] == 3


def test_a_total_outage_fails_fast_and_is_not_a_failover(client, ask, degrade):
    degrade("openai", "anthropic", "gemini")
    for _ in range(2):
        ask()

    response = ask()

    assert response.status_code == 503
    assert "openai (circuit_open)" in response.json()["error"]["message"]
    assert 0 < int(response.headers["Retry-After"]) <= 30
    samples = scrape(client)
    assert samples["gateway_provider_calls_total", "server_error", "openai"] == 2
    failovers = [v for key, v in samples.items() if key[0] == "gateway_failovers_total"]
    assert failovers and not any(failovers)


def test_callers_see_no_error_while_a_provider_breaks_and_recovers(
    providers, health, ask, degrade, monkeypatch
):
    monkeypatch.setenv("GATEWAY_BREAKER_OPEN_SECONDS", "0.3")
    monkeypatch.setenv("GATEWAY_BREAKER_PROBE_RATIO", "0.5")

    with TestClient(create_app(providers, health)) as client:

        def served_by(calls: int) -> list[str]:
            responses = [ask(client=client) for _ in range(calls)]
            assert {response.status_code for response in responses} == {200}
            return [response.headers["X-Gateway-Provider"] for response in responses]

        assert served_by(3) == ["openai"] * 3
        degrade("openai")
        assert served_by(5) == ["anthropic"] * 5
        time.sleep(0.3)
        # This probe fails, but its caller is served by somebody else.
        assert served_by(1) == ["anthropic"]
        assert scrape(client)["gateway_circuit_trips_total", "openai", "probe_failed"] >= 1

        degrade("openai", kind=None)
        time.sleep(0.3)
        # Half of the calls are probes until three of them went well.
        assert served_by(7) == ["openai", "anthropic"] * 2 + ["openai"] * 3
        assert scrape(client)["gateway_circuit_state", "openai"] == 0


def test_a_recovering_provider_takes_every_call_when_nobody_else_can(
    providers, health, ask, degrade, monkeypatch
):
    monkeypatch.setenv("GATEWAY_BREAKER_OPEN_SECONDS", "0.3")

    with TestClient(create_app(providers, health)) as client:
        degrade("openai", "anthropic", "gemini")
        for _ in range(2):
            ask(client=client)
        time.sleep(0.3)
        # One probe for each, so that the next turn is nine calls away.
        degrade("openai", kind=ErrorKind.INVALID_REQUEST)
        assert ask(client=client).status_code == 400
        degrade("openai", kind=None)

        responses = [ask(client=client) for _ in range(5)]

    assert [r.headers.get("X-Gateway-Provider") for r in responses] == ["openai"] * 5


def test_failover_works_without_redis(providers, ask, degrade, broken_redis_url):
    degrade("openai")

    with TestClient(create_app(providers, HealthStore(connect(broken_redis_url)))) as client:
        response = ask(client=client)

    assert response.status_code == 200
    assert response.headers["X-Gateway-Provider"] == "anthropic"
