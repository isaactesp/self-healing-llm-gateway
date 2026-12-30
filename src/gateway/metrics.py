"""Prometheus metrics.

Counters and the latency histogram describe what this process did and restart with it, as
Prometheus expects. The window gauges are read from Redis on every scrape: they show the same
view of provider health that all gateways share.
"""

import logging
from collections.abc import Mapping, Sequence

from fastapi import APIRouter, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError

from gateway.health import OUTCOMES, HealthStore, ProviderHealth, counts_for_latency

logger = logging.getLogger(__name__)

# Model calls take from a fraction of a second to a minute or more.
_LATENCY_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120)


class Metrics:
    def __init__(self, provider_names: Sequence[str]) -> None:
        # Not the global registry, so that several apps can live in one process, as in tests.
        self.registry = CollectorRegistry()
        self._calls = Counter(
            "gateway_provider_calls",
            "Calls made to a provider, by outcome.",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self._duration = Histogram(
            "gateway_provider_call_duration_seconds",
            "Duration of successful calls and timeouts.",
            ["provider"],
            buckets=_LATENCY_BUCKETS,
            registry=self.registry,
        )
        self._window_calls = Gauge(
            "gateway_provider_window_calls",
            "Calls within the health window, by outcome.",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self._window_success_rate = Gauge(
            "gateway_provider_window_success_rate",
            "Success rate within the health window, from 0 to 1. Absent without calls.",
            ["provider"],
            registry=self.registry,
        )
        self._window_latency = Gauge(
            "gateway_provider_window_latency_seconds",
            "Latency percentiles within the health window. Absent without calls.",
            ["provider", "quantile"],
            registry=self.registry,
        )
        self._store_up = Gauge(
            "gateway_health_store_up",
            "Whether provider health could be read from Redis in this scrape.",
            registry=self.registry,
        )
        # Series exist from the start. Otherwise the first error of a kind would appear as a
        # series that starts at 1, and Prometheus would not see an increase.
        for name in provider_names:
            self._duration.labels(name)
            for outcome in OUTCOMES:
                self._calls.labels(name, outcome)

    def observe_call(self, provider: str, outcome: str, latency_seconds: float) -> None:
        self._calls.labels(provider, outcome).inc()
        if counts_for_latency(outcome):
            self._duration.labels(provider).observe(latency_seconds)

    def render(self, window: Mapping[str, ProviderHealth] | None) -> bytes:
        """Text for one scrape. `window` is None when Redis could not be read."""
        self._store_up.set(window is not None)
        # A missing series is honest where the last known value would look current.
        self._window_calls.clear()
        self._window_success_rate.clear()
        self._window_latency.clear()
        for provider, health in (window or {}).items():
            for outcome in OUTCOMES:
                self._window_calls.labels(provider, outcome).set(health.outcomes.get(outcome, 0))
            if health.success_rate is not None:
                self._window_success_rate.labels(provider).set(health.success_rate)
            percentiles = {"0.5": health.p50, "0.95": health.p95, "0.99": health.p99}
            for quantile, value in percentiles.items():
                if value is not None:
                    self._window_latency.labels(provider, quantile).set(value)
        return generate_latest(self.registry)


def create_metrics_router(
    metrics: Metrics, health: HealthStore, provider_names: Sequence[str]
) -> APIRouter:
    router = APIRouter()

    @router.get("/metrics")
    async def scrape() -> Response:
        try:
            window = {name: await health.read(name) for name in provider_names}
        except RedisError as error:
            logger.warning("provider health not readable: %s", error)
            window = None
        return Response(metrics.render(window), media_type=CONTENT_TYPE_LATEST)

    return router
