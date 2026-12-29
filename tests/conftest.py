import os

import pytest
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.config import DEFAULT_MODELS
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
def client(providers) -> TestClient:
    return TestClient(create_app(providers), raise_server_exceptions=False)
