import math

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from gateway.app import create_app
from gateway.health import OUTCOMES, connect
from gateway.providers import ErrorKind

URL = "/v1/chat/completions"
BODY = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def scrape(client: TestClient) -> dict[tuple, float]:
    """All samples, keyed by name followed by the label values in alphabetical label order."""
    response = client.get("/metrics")
    assert response.status_code == 200
    return {
        (sample.name, *(value for _, value in sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
    }


def test_all_call_series_exist_before_the_first_call(client, providers):
    samples = scrape(client)

    for provider in providers:
        for outcome in OUTCOMES:
            assert samples["gateway_provider_calls_total", outcome, provider.name] == 0


def test_calls_show_up_in_the_counters_and_in_the_window(client, providers, metadata_headers):
    for _ in range(3):
        client.post(URL, json=BODY, headers=metadata_headers)
    providers[0].failure = ErrorKind.SERVER_ERROR
    client.post(URL, json=BODY, headers=metadata_headers)

    samples = scrape(client)

    for name in ("gateway_provider_calls_total", "gateway_provider_window_calls"):
        assert samples[name, "success", "openai"] == 3
        assert samples[name, "server_error", "openai"] == 1
        assert samples[name, "success", "gemini"] == 0
    assert samples["gateway_provider_call_duration_seconds_count", "openai"] == 3
    assert samples["gateway_provider_window_success_rate", "openai"] == 0.75
    for quantile in ("0.5", "0.95", "0.99"):
        assert samples["gateway_provider_window_latency_seconds", "openai", quantile] > 0


def test_a_provider_without_calls_has_no_success_rate(client):
    samples = scrape(client)

    assert ("gateway_provider_window_success_rate", "openai") not in samples
    assert ("gateway_provider_window_latency_seconds", "openai", "0.95") not in samples


def test_the_window_outlives_the_process_and_the_counters_do_not(providers, metadata_headers):
    redis = FakeServer()

    def start_gateway() -> TestClient:
        client = FakeAsyncRedis(server=redis, decode_responses=True)
        return TestClient(create_app(providers, client))

    with start_gateway() as client:
        client.post(URL, json=BODY, headers=metadata_headers)
    with start_gateway() as client:
        samples = scrape(client)

    assert samples["gateway_provider_calls_total", "success", "openai"] == 0
    assert samples["gateway_provider_window_calls", "success", "openai"] == 1


def test_metrics_work_without_redis(providers, metadata_headers, broken_redis_url):
    app = create_app(providers, connect(broken_redis_url))

    with TestClient(app) as client:
        client.post(URL, json=BODY, headers=metadata_headers)
        samples = scrape(client)

    assert samples["gateway_health_store_up",] == 0
    assert math.isnan(samples["gateway_queue_depth",])
    assert math.isnan(samples["gateway_queue_overdue_seconds",])
    assert samples["gateway_provider_calls_total", "success", "openai"] == 1
    assert not [key for key in samples if key[0].startswith("gateway_provider_window")]


@pytest.mark.parametrize("path", ["/metrics", "/healthz"])
def test_operational_endpoints_do_not_call_providers(client, path):
    client.get(path)

    assert scrape(client)["gateway_provider_calls_total", "success", "openai"] == 0
