import asyncio

import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient
from test_metrics import scrape

from gateway.app import create_app
from gateway.breaker import BreakerPolicy, CircuitBreaker, CircuitOpenError, CircuitState
from gateway.guard import GuardedProvider
from gateway.health import HealthStore, connect
from gateway.metrics import Metrics
from gateway.monitoring import MonitoredProvider
from gateway.providers import ErrorKind, ProviderError, SimulatedProvider

URL = "/v1/chat/completions"
BODY = {"model": "openai/test-model", "messages": [{"role": "user", "content": "hi"}]}


class Rig:
    """One guarded provider whose clock is moved by hand."""

    def __init__(self, **policy) -> None:
        self.now = 1_000_000.0
        self.provider = SimulatedProvider("openai", "test-model")
        self.health = HealthStore(FakeAsyncRedis(decode_responses=True), clock=lambda: self.now)
        self.policy = BreakerPolicy(**({"min_calls": 4, "probe_successes": 1} | policy))
        self.start_gateway()

    def start_gateway(self) -> None:
        metrics = Metrics(["openai"])
        self.breaker = CircuitBreaker(self.policy, clock=lambda: self.now)
        monitored = MonitoredProvider(self.provider, self.health, metrics)
        self.guard = GuardedProvider(monitored, self.breaker, self.health, metrics)

    async def call(self, failure: ErrorKind | None = None) -> None:
        self.provider.failure = failure
        if failure is None:
            await self.guard.complete({})
        else:
            with pytest.raises(ProviderError):
                await self.guard.complete({})

    async def trip(self) -> None:
        for _ in range(4):
            await self.call(ErrorKind.SERVER_ERROR)
        assert self.breaker.state == CircuitState.OPEN


def test_an_unhealthy_provider_is_left_alone():
    async def scenario():
        rig = Rig()
        await rig.trip()
        with pytest.raises(CircuitOpenError):
            await rig.guard.complete({})
        return await rig.health.read("openai")

    assert asyncio.run(scenario()).outcomes == {"server_error": 4}


def test_a_recovered_provider_is_not_judged_by_its_old_failures():
    async def scenario():
        rig = Rig()
        await rig.trip()
        rig.now += 30
        await rig.call()
        assert rig.breaker.state == CircuitState.CLOSED

        # The four failures are still in the window, so these would be more than enough.
        rig.now += 6
        for _ in range(3):
            await rig.call(ErrorKind.SERVER_ERROR)
        assert (await rig.health.read("openai")).rated_calls == 8
        assert rig.breaker.state == CircuitState.CLOSED

        await rig.call(ErrorKind.SERVER_ERROR)
        assert rig.breaker.state == CircuitState.OPEN

    asyncio.run(scenario())


def test_a_failed_probe_opens_the_circuit_again():
    async def scenario():
        rig = Rig()
        await rig.trip()
        rig.now += 30
        await rig.call(ErrorKind.TIMEOUT)
        assert rig.breaker.state == CircuitState.OPEN

    asyncio.run(scenario())


def test_a_probe_that_is_too_slow_is_a_failed_one():
    async def scenario():
        rig = Rig(p95_seconds=0.01)
        await rig.trip()
        rig.now += 30
        rig.provider.latency_seconds = 0.03
        await rig.call()
        assert rig.breaker.state == CircuitState.OPEN

    asyncio.run(scenario())


def test_slow_answers_open_the_circuit():
    async def scenario():
        rig = Rig(p95_seconds=0.001)
        rig.provider.latency_seconds = 0.005
        for _ in range(20):
            assert rig.breaker.state == CircuitState.CLOSED
            await rig.call()
        assert rig.breaker.state == CircuitState.OPEN

    asyncio.run(scenario())


def test_probes_without_a_verdict_make_room_for_the_next_one():
    async def scenario():
        rig = Rig()
        await rig.trip()
        rig.now += 30
        await rig.call(ErrorKind.INVALID_REQUEST)

        rig.provider.failure = None
        rig.provider.latency_seconds = 60
        probe = asyncio.create_task(rig.guard.complete({}))
        await asyncio.sleep(0.01)
        with pytest.raises(CircuitOpenError):
            await rig.guard.complete({})
        probe.cancel()
        await asyncio.wait([probe])

        assert rig.breaker.state == CircuitState.HALF_OPEN
        rig.provider.latency_seconds = 0
        await rig.call()
        assert rig.breaker.state == CircuitState.CLOSED

    asyncio.run(scenario())


def test_a_restarted_gateway_needs_one_failure_to_open_the_circuit():
    async def scenario():
        rig = Rig()
        await rig.trip()
        rig.start_gateway()
        assert rig.breaker.state == CircuitState.CLOSED
        await rig.call(ErrorKind.SERVER_ERROR)
        assert rig.breaker.state == CircuitState.OPEN

    asyncio.run(scenario())


def test_callers_are_told_when_to_come_back(client, providers, metadata_headers):
    providers[0].failure = ErrorKind.SERVER_ERROR
    for _ in range(10):
        assert client.post(URL, json=BODY, headers=metadata_headers).status_code == 502

    response = client.post(URL, json=BODY, headers=metadata_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "circuit_open"
    assert 0 < int(response.headers["Retry-After"]) <= 30


def test_the_circuit_shows_in_the_metrics_and_heals(
    providers, health, metadata_headers, monkeypatch
):
    monkeypatch.setenv("GATEWAY_BREAKER_MIN_CALLS", "2")
    monkeypatch.setenv("GATEWAY_BREAKER_OPEN_SECONDS", "0.2")
    monkeypatch.setenv("GATEWAY_BREAKER_PROBE_SUCCESSES", "1")

    with TestClient(create_app(providers, health)) as client:
        assert scrape(client)["gateway_circuit_state", "openai"] == 0

        providers[0].failure = ErrorKind.SERVER_ERROR
        for _ in range(2):
            client.post(URL, json=BODY, headers=metadata_headers)
        samples = scrape(client)
        assert samples["gateway_circuit_state", "openai"] == 2
        assert samples["gateway_circuit_state", "gemini"] == 0
        assert samples["gateway_circuit_trips_total", "openai", "error_rate"] == 1

        client.portal.call(asyncio.sleep, 0.2)
        assert scrape(client)["gateway_circuit_state", "openai"] == 1

        providers[0].failure = None
        assert client.post(URL, json=BODY, headers=metadata_headers).status_code == 200
        assert scrape(client)["gateway_circuit_state", "openai"] == 0


def test_without_redis_failures_are_reported_as_they_are(
    providers, metadata_headers, broken_redis_url, caplog
):
    providers[0].failure = ErrorKind.SERVER_ERROR

    with TestClient(create_app(providers, HealthStore(connect(broken_redis_url)))) as client:
        response = client.post(URL, json=BODY, headers=metadata_headers)

    assert response.status_code == 502
    assert "provider health not judged provider=openai" in caplog.text
