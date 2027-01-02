"""Who used how many tokens, and what they cost."""

import logging
from collections.abc import Mapping
from typing import Any

from gateway.metadata import RequestMetadata
from gateway.metrics import Metrics
from gateway.providers.litellm_setup import litellm
from gateway.routing import Answer

logger = logging.getLogger(__name__)


def cost_usd(model: str, body: Mapping[str, Any]) -> float | None:
    """Price of an answer according to LiteLLM's list, None if it does not know the model."""
    if not body.get("usage"):
        return None
    try:
        # The body can name a dated version of the model, and LiteLLM would fall back to that one.
        return litellm.completion_cost(completion_response={**body, "model": model}, model=model)
    except Exception as error:
        # LiteLLM raises a plain Exception here. An answer must not be lost over its price.
        logger.debug("no price for model=%s: %s", model, error)
        return None


class UsageMeter:
    def __init__(self, models: Mapping[str, str], metrics: Metrics) -> None:
        """`models` has the model id of every provider by name."""
        self._models = models
        self._metrics = metrics

    def record(self, metadata: RequestMetadata, answer: Answer) -> None:
        """Count an answer that a provider has just given, and will therefore bill."""
        usage = answer.body.get("usage") or {}
        self._metrics.observe_usage(
            answer.provider,
            metadata.tenant,
            metadata.feature,
            prompt_tokens=usage.get("prompt_tokens") or 0,
            completion_tokens=usage.get("completion_tokens") or 0,
            cost_usd=cost_usd(self._models[answer.provider], answer.body),
        )
