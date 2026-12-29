"""Providers the gateway can send a call to."""

from gateway.config import Settings, load_provider_settings
from gateway.providers.base import ErrorKind, Provider, ProviderError
from gateway.providers.simulated import SimulatedProvider

__all__ = ["ErrorKind", "Provider", "ProviderError", "SimulatedProvider", "build_providers"]


def build_providers(settings: Settings) -> list[Provider]:
    """Create the configured providers, in the order in which they were listed."""
    configs = {name: load_provider_settings(name) for name in settings.providers}

    if settings.mode == "simulated":
        return [SimulatedProvider(name, config.model) for name, config in configs.items()]

    missing = [f"{name.upper()}_API_KEY" for name, config in configs.items() if not config.api_key]
    if missing:
        raise ValueError(
            f"Missing {', '.join(missing)}. Set them, remove the provider from "
            "GATEWAY_PROVIDERS, or use GATEWAY_MODE=simulated."
        )

    # Imported here because LiteLLM is slow to load and simulated mode does not need it.
    from gateway.providers.live import LiteLLMProvider

    return [
        LiteLLMProvider(
            name,
            config.model,
            config.api_key.get_secret_value(),
            base_url=config.base_url,
            timeout_seconds=settings.request_timeout_seconds,
        )
        for name, config in configs.items()
    ]
