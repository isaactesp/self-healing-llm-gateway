import os

import pytest

from gateway.config import DEFAULT_MODELS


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
