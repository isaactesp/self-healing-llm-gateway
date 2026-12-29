import pytest


@pytest.fixture
def metadata_headers() -> dict[str, str]:
    return {"X-Tenant": "acme", "X-Feature": "search", "X-Request-ID": "req-1"}
