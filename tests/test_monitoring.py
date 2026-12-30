import asyncio
import socket
import time

import pytest
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.health import SUCCESS, HealthStore, connect
from gateway.monitoring import MonitoredProvider
from gateway.providers import ErrorKind, ProviderError, SimulatedProvider

URL = "/v1/chat/completions"
BODY = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def test_calls_are_recorded_with_their_outcome_and_latency(health):
    provider = SimulatedProvider("openai", "test-model", latency_seconds=0.05)
    monitored = MonitoredProvider(provider, health)

    async def scenario():
        await monitored.complete({})
        provider.failure = ErrorKind.RATE_LIMIT
        with pytest.raises(ProviderError):
            await monitored.complete({})
        return await health.read("openai")

    result = asyncio.run(scenario())

    assert result.outcomes == {SUCCESS: 1, "rate_limit": 1}
    assert 0.05 <= result.p50 < 1


def test_only_the_provider_that_was_called_is_recorded(client, health, metadata_headers):
    client.post(URL, json=BODY | {"model": "gemini/test-model"}, headers=metadata_headers)

    assert client.portal.call(health.read, "gemini").outcomes == {SUCCESS: 1}
    assert client.portal.call(health.read, "openai").outcomes == {}


def test_requests_that_never_reach_a_provider_are_not_recorded(client, health, metadata_headers):
    client.post(URL, json=BODY)
    client.post(URL, json=BODY | {"model": "nope"}, headers=metadata_headers)

    assert client.portal.call(health.read, "openai").outcomes == {}


@pytest.fixture(params=["refuses", "hangs"])
def broken_redis_url(request):
    """An address where Redis is down, or accepts connections and then never answers."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        if request.param == "hangs":
            server.listen()
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"


def test_calls_are_answered_quickly_without_redis(
    providers, metadata_headers, broken_redis_url, caplog
):
    app = create_app(providers, HealthStore(connect(broken_redis_url)))

    with TestClient(app) as client:
        started = time.monotonic()
        response = client.post(URL, json=BODY, headers=metadata_headers)
        elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert elapsed < 1
    assert "provider health not recorded provider=openai" in caplog.text
