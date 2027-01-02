import pytest
from fastapi.testclient import TestClient
from test_metrics import scrape

from gateway import metrics as metrics_module
from gateway.app import create_app
from gateway.config import DEFAULT_MODELS
from gateway.providers import ErrorKind, SimulatedProvider
from gateway.providers.litellm_setup import litellm
from gateway.usage import cost_usd

URL = "/v1/chat/completions"
# 8 tokens for the simulated provider. Its answer, "Simulated answer from openai.", has also 8.
BODY = {"model": "auto", "messages": [{"role": "user", "content": "x" * 32}]}


@pytest.fixture(autouse=True)
def prices(monkeypatch):
    """Our own prices, because LiteLLM's change with its version."""
    for provider, price in (("openai", 0.001), ("anthropic", 0.002)):
        entry = {
            "litellm_provider": provider,
            "mode": "chat",
            "input_cost_per_token": price,
            "output_cost_per_token": price * 10,
            "cache_read_input_token_cost": price / 10,
        }
        monkeypatch.setitem(litellm.model_cost, f"{provider}/priced", entry)


@pytest.fixture
def providers():
    return [
        SimulatedProvider("openai", "priced"),
        SimulatedProvider("anthropic", "priced"),
        SimulatedProvider("gemini", "unheard-of"),
    ]


def test_cached_tokens_have_their_own_price():
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "total_tokens": 110,
        "prompt_tokens_details": {"cached_tokens": 80},
    }

    cost = cost_usd("openai/priced", {"usage": usage})

    assert cost == pytest.approx(20 * 0.001 + 80 * 0.0001 + 10 * 0.01)


def test_the_price_is_not_taken_from_another_model():
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}

    assert cost_usd("openai/unheard-of", {"model": "openai/priced", "usage": usage}) is None


def test_an_answer_without_usage_has_no_known_cost():
    assert cost_usd("openai/priced", {}) is None


def test_every_default_model_has_a_price():
    usage = {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}
    for provider, model in DEFAULT_MODELS.items():
        assert cost_usd(f"{provider}/{model}", {"usage": usage}) > 0


def test_cost_and_tokens_are_attributed_to_who_asked(client, metadata_headers):
    client.post(URL, json=BODY, headers=metadata_headers)
    client.post(URL, json=BODY, headers=metadata_headers)
    client.post(URL, json=BODY, headers=metadata_headers | {"X-Tenant": "globex"})

    samples = scrape(client)

    # Labels are in alphabetical order: feature, provider, tenant, type.
    assert samples["gateway_tokens_total", "search", "openai", "acme", "prompt"] == 16
    assert samples["gateway_tokens_total", "search", "openai", "acme", "completion"] == 16
    acme = samples["gateway_cost_usd_total", "search", "openai", "acme"]
    assert acme == pytest.approx(2 * (8 * 0.001 + 8 * 0.01))
    assert samples["gateway_cost_usd_total", "search", "openai", "globex"] == pytest.approx(
        acme / 2
    )


def test_a_rerouted_request_has_the_price_of_who_answered(client, providers, metadata_headers):
    providers[0].failure = ErrorKind.SERVER_ERROR

    client.post(URL, json=BODY, headers=metadata_headers)

    samples = scrape(client)
    assert samples["gateway_cost_usd_total", "search", "anthropic", "acme"] > 0
    assert ("gateway_cost_usd_total", "search", "openai", "acme") not in samples


def test_an_unknown_price_is_reported_instead_of_counted_as_free(client, metadata_headers):
    body = BODY | {"model": "gemini/unheard-of"}

    assert client.post(URL, json=body, headers=metadata_headers).status_code == 200

    samples = scrape(client)
    assert samples["gateway_unpriced_answers_total", "gemini"] == 1
    assert samples["gateway_tokens_total", "search", "gemini", "acme", "prompt"] == 8
    assert ("gateway_cost_usd_total", "search", "gemini", "acme") not in samples


def test_repeating_a_deferrable_request_is_not_charged_again(client, metadata_headers):
    headers = metadata_headers | {"X-Request-Mode": "deferrable", "Idempotency-Key": "key-1"}
    for _ in range(3):
        assert client.post(URL, json=BODY, headers=headers).status_code == 200

    assert scrape(client)["gateway_tokens_total", "search", "openai", "acme", "prompt"] == 8


def test_invented_tenants_cannot_fill_the_memory(monkeypatch, providers, redis, metadata_headers):
    monkeypatch.setattr(metrics_module, "_MAX_ATTRIBUTIONS", 2)

    with TestClient(create_app(providers, redis)) as client:
        for tenant in ("a", "b", "c", "d", "a"):
            client.post(URL, json=BODY, headers=metadata_headers | {"X-Tenant": tenant})
        samples = scrape(client)

    tokens = {
        key[3]: value
        for key, value in samples.items()
        if key[0] == "gateway_tokens_total" and key[4] == "prompt"
    }
    assert tokens == {"a": 16, "b": 8, "_other": 16}
