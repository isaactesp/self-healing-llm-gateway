import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from test_metrics import scrape

from gateway.app import create_app
from gateway.chaos import Fault, FaultyProvider
from gateway.providers import ErrorKind, ProviderError, SimulatedProvider

URL = "/v1/chat/completions"
BODY = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def chaos_client(monkeypatch, providers, redis):
    monkeypatch.setenv("GATEWAY_CHAOS_ENABLED", "true")
    monkeypatch.setenv("GATEWAY_BREAKER_MIN_CALLS", "4")
    monkeypatch.setenv("GATEWAY_BREAKER_OPEN_SECONDS", "0.3")
    monkeypatch.setenv("GATEWAY_BREAKER_PROBE_RATIO", "1")
    with TestClient(create_app(providers, redis)) as client:
        yield client


def test_there_is_no_chaos_unless_it_is_enabled(client):
    assert client.put("/chaos/openai", json={"error": "server_error"}).status_code == 404
    assert "gateway_fault_active" not in {key[0] for key in scrape(client)}


def test_a_provider_is_broken_and_healed_while_requests_are_answered(
    chaos_client, metadata_headers
):
    def ask() -> str:
        response = chaos_client.post(URL, json=BODY, headers=metadata_headers)
        assert response.status_code == 200
        return response.headers["X-Gateway-Provider"]

    def circuit() -> float:
        return scrape(chaos_client)["gateway_circuit_state", "openai"]

    assert ask() == "openai"

    response = chaos_client.put("/chaos/openai", json={"error": "server_error"})
    assert response.json()["openai"]["error"] == "server_error"
    assert response.json()["anthropic"] is None
    assert [ask() for _ in range(5)] == ["anthropic"] * 5
    assert circuit() == 2

    assert chaos_client.delete("/chaos/openai").json()["openai"] is None
    assert ask() == "anthropic"
    time.sleep(0.35)
    assert [ask() for _ in range(3)] == ["openai"] * 3
    assert circuit() == 0


def test_an_active_fault_is_visible_in_the_metrics(chaos_client):
    chaos_client.put("/chaos/openai", json={"latency_seconds": 1})
    samples = scrape(chaos_client)
    assert samples["gateway_fault_active", "openai"] == 1
    assert samples["gateway_fault_active", "gemini"] == 0

    chaos_client.delete("/chaos/openai")
    assert scrape(chaos_client)["gateway_fault_active", "openai"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"latency_seconds": 0},
        {"latency_seconds": -1},
        {"error": "nope"},
        {"error": "server_error", "error_rate": 0},
        {"latency_seconds": 1, "error_rate": 0.5},
        {"latency": 1},
    ],
)
def test_faults_that_make_no_sense_are_rejected(chaos_client, body):
    assert chaos_client.put("/chaos/openai", json=body).status_code == 400
    assert chaos_client.get("/chaos").json()["openai"] is None


@pytest.mark.parametrize("method", ["put", "delete"])
def test_an_unknown_provider_cannot_be_broken(chaos_client, method):
    body = {"json": {"error": "timeout"}} if method == "put" else {}

    response = getattr(chaos_client, method)("/chaos/nope", **body)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "provider_not_found"


def run(fault: Fault, *, calls: int = 1, timeout_seconds: float = 60) -> list[ErrorKind | None]:
    """How each call to a provider with this fault ends."""
    provider = FaultyProvider(
        SimulatedProvider("openai", "test-model"), timeout_seconds=timeout_seconds
    )
    provider.fault = fault

    async def scenario():
        outcomes = []
        for _ in range(calls):
            try:
                await provider.complete({})
                outcomes.append(None)
            except ProviderError as error:
                outcomes.append(error.kind)
        return outcomes

    return asyncio.run(scenario())


def test_only_a_share_of_the_calls_fails():
    outcomes = run(Fault(error=ErrorKind.RATE_LIMIT, error_rate=0.3), calls=1000)

    assert set(outcomes) == {ErrorKind.RATE_LIMIT, None}
    assert 200 < outcomes.count(ErrorKind.RATE_LIMIT) < 400


def test_latency_slows_down_calls_that_succeed():
    started = time.perf_counter()

    assert run(Fault(latency_seconds=0.1)) == [None]
    assert time.perf_counter() - started >= 0.1


def test_too_much_latency_is_a_timeout():
    assert run(Fault(latency_seconds=60), timeout_seconds=0.05) == [ErrorKind.TIMEOUT]
