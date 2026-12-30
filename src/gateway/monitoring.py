"""Measures provider calls."""

import logging
import time
from typing import Any

from redis.exceptions import RedisError

from gateway.health import SUCCESS, HealthStore
from gateway.metrics import Metrics
from gateway.providers import Provider, ProviderError

logger = logging.getLogger(__name__)


class MonitoredProvider:
    """A provider that behaves like the one it wraps and records how every call went."""

    def __init__(self, provider: Provider, health: HealthStore, metrics: Metrics) -> None:
        self.name = provider.name
        self.model = provider.model
        self._provider = provider
        self._health = health
        self._metrics = metrics

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            answer = await self._provider.complete(params)
        except ProviderError as error:
            await self._record(error.kind.value, time.perf_counter() - started)
            raise
        await self._record(SUCCESS, time.perf_counter() - started)
        return answer

    async def _record(self, outcome: str, latency_seconds: float) -> None:
        self._metrics.observe_call(self.name, outcome, latency_seconds)
        try:
            await self._health.record(self.name, outcome, latency_seconds)
        except RedisError as error:
            # Losing a measurement is better than losing an answer that already arrived.
            logger.warning("provider health not recorded provider=%s: %s", self.name, error)
