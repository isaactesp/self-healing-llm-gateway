import os
import socket
from collections.abc import Iterator

import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.config import DEFAULT_MODELS
from gateway.health import HealthStore
from gateway.providers import SimulatedProvider


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    """Keep the developer's own variables and .env file out of the tests."""
    prefixes = ("GATEWAY_", *(f"{name.upper()}_" for name in DEFAULT_MODELS))
    for name in list(os.environ):
        if name.startswith(prefixes):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def metadata_headers() -> dict[str, str]:
    return {"X-Tenant": "acme", "X-Feature": "search", "X-Request-ID": "req-1"}


@pytest.fixture
def providers() -> list[SimulatedProvider]:
    return [SimulatedProvider(name, "test-model") for name in DEFAULT_MODELS]


@pytest.fixture
def redis() -> FakeAsyncRedis:
    return FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def health(redis) -> HealthStore:
    """Sees what a gateway on the same Redis records."""
    return HealthStore(redis)


@pytest.fixture
def client(providers, redis) -> Iterator[TestClient]:
    # Entered as a context manager so that all requests share one event loop, as in production.
    with TestClient(create_app(providers, redis), raise_server_exceptions=False) as client:
        yield client


@pytest.fixture(params=["refuses", "hangs"])
def broken_redis_url(request) -> Iterator[str]:
    """An address where Redis is down, or accepts connections and then never answers."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        if request.param == "hangs":
            server.listen()
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"
