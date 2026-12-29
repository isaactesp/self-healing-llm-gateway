import pytest
from pydantic import ValidationError

from gateway.config import Settings
from gateway.providers import SimulatedProvider, build_providers


def test_three_providers_are_configured_by_default(monkeypatch):
    monkeypatch.setenv("GATEWAY_MODE", "simulated")

    providers = build_providers(Settings())

    assert [provider.name for provider in providers] == ["openai", "anthropic", "gemini"]
    assert all(isinstance(provider, SimulatedProvider) for provider in providers)


def test_order_and_models_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("GATEWAY_MODE", "simulated")
    monkeypatch.setenv("GATEWAY_PROVIDERS", "mistral, OpenAI")
    monkeypatch.setenv("MISTRAL_MODEL", "some-model")
    monkeypatch.setenv("OPENAI_MODEL", "other-model")

    providers = build_providers(Settings())

    assert [provider.model for provider in providers] == [
        "mistral/some-model",
        "openai/other-model",
    ]


def test_a_provider_without_a_default_needs_a_model(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROVIDERS", "mistral")

    with pytest.raises(ValueError, match="MISTRAL_MODEL is required"):
        build_providers(Settings())


def test_live_is_the_default_and_names_every_missing_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    with pytest.raises(ValueError, match="Missing ANTHROPIC_API_KEY, GEMINI_API_KEY"):
        build_providers(Settings())


def test_live_providers_are_built_when_keys_are_present(monkeypatch):
    for name in ("OPENAI", "ANTHROPIC", "GEMINI"):
        monkeypatch.setenv(f"{name}_API_KEY", "test-key")

    providers = build_providers(Settings())

    assert [provider.name for provider in providers] == ["openai", "anthropic", "gemini"]
    assert not any(isinstance(provider, SimulatedProvider) for provider in providers)


@pytest.mark.parametrize("names", [",", "openai,openai"])
def test_provider_list_must_be_non_empty_and_unique(monkeypatch, names):
    monkeypatch.setenv("GATEWAY_PROVIDERS", names)

    with pytest.raises(ValidationError):
        Settings()
