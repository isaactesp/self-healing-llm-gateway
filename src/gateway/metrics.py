"""Prometheus metrics.

Counters and the latency histogram describe what this process did and restart with it, as
Prometheus expects. The window gauges are read from Redis on every scrape: they show the same
view of provider health that all gateways share. The same goes for the gauges of the job queue.
"""

import logging
import math
from collections.abc import Callable, Mapping, Sequence

from fastapi import APIRouter, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError

from gateway.breaker import CircuitBreaker, CircuitState, TripReason
from gateway.health import (
    OUTCOMES,
    OVERTAKEN,
    SUCCESS,
    HealthStore,
    ProviderHealth,
    counts_for_latency,
    is_caller_error,
)
from gateway.jobs import JobQueue, QueueStats

logger = logging.getLogger(__name__)

# Model calls take from a fraction of a second to a minute or more.
_LATENCY_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120)

# Callers choose their tenant and feature, and every combination stays in memory and in Prometheus
# for good. Beyond this many they are counted together. A caller cannot send this name, because
# an identifier never starts with an underscore.
_MAX_ATTRIBUTIONS = 1000
_OTHER = "_other"

# In order of severity, so that the worst state of several gateways is their maximum.
_CIRCUIT_VALUES = {CircuitState.CLOSED: 0, CircuitState.HALF_OPEN: 1, CircuitState.OPEN: 2}

# How an attempt at a job can end.
JOB_RESULTS = ("succeeded", "retried", "failed")

# Why a request moved on to another provider.
CIRCUIT_OPEN = "circuit_open"
_FAILOVER_REASONS = (
    CIRCUIT_OPEN,
    *(
        outcome
        for outcome in OUTCOMES
        if outcome not in (SUCCESS, OVERTAKEN) and not is_caller_error(outcome)
    ),
)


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
            "Duration of successful calls, timeouts and overtaken calls.",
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
        self._circuit_state = Gauge(
            "gateway_circuit_state",
            "State of the provider's circuit: 0 closed, 1 half open, 2 open.",
            ["provider"],
            registry=self.registry,
        )
        self._fault_active = Gauge(
            "gateway_fault_active",
            "Whether a fault is being injected into the provider. Absent unless chaos is enabled.",
            ["provider"],
            registry=self.registry,
        )
        self._circuit_trips = Counter(
            "gateway_circuit_trips",
            "Times the provider's circuit opened, by reason.",
            ["provider", "reason"],
            registry=self.registry,
        )
        self._failovers = Counter(
            "gateway_failovers",
            "Requests answered by a provider after a preferred one could not, by reason.",
            ["from_provider", "to_provider", "reason"],
            registry=self.registry,
        )
        self._hedges = Counter(
            "gateway_hedges",
            "Second calls made because the first was slow, by whether their answer was used.",
            ["request_class", "result"],
            registry=self.registry,
        )
        self._job_attempts = Counter(
            "gateway_job_attempts",
            "Attempts at deferrable requests, by what came of them.",
            ["result"],
            registry=self.registry,
        )
        self._job_repeats = Counter(
            "gateway_job_repeats",
            "Deferrable requests that were sent again and led to the job they already had.",
            registry=self.registry,
        )
        self._queue_depth = Gauge(
            "gateway_queue_depth",
            "Unfinished jobs, waiting or running. NaN when Redis could not be read.",
            registry=self.registry,
        )
        self._queue_overdue = Gauge(
            "gateway_queue_overdue_seconds",
            "How long the next job has been waiting for a worker. NaN without Redis.",
            registry=self.registry,
        )
        self._tokens = Counter(
            "gateway_tokens",
            "Tokens of the answers of providers, by who asked and by type.",
            ["provider", "tenant", "feature", "type"],
            registry=self.registry,
        )
        self._cost = Counter(
            "gateway_cost_usd",
            "Estimated cost of the answers of providers, by who asked.",
            ["provider", "tenant", "feature"],
            registry=self.registry,
        )
        self._unpriced = Counter(
            "gateway_unpriced_answers",
            "Answers that are missing from the cost because the price is not known.",
            ["provider"],
            registry=self.registry,
        )
        self._attributions: set[tuple[str, str]] = set()
        # Series exist from the start. Otherwise the first error of a kind would appear as a
        # series that starts at 1, and Prometheus would not see an increase.
        for result in JOB_RESULTS:
            self._job_attempts.labels(result)
        for name in provider_names:
            self._duration.labels(name)
            self._unpriced.labels(name)
            for outcome in OUTCOMES:
                self._calls.labels(name, outcome)
            for reason in TripReason:
                self._circuit_trips.labels(name, reason)
            for other in provider_names:
                if other != name:
                    for reason in _FAILOVER_REASONS:
                        self._failovers.labels(name, other, reason)

    def observe_call(self, provider: str, outcome: str, latency_seconds: float) -> None:
        self._calls.labels(provider, outcome).inc()
        if counts_for_latency(outcome):
            self._duration.labels(provider).observe(latency_seconds)

    def watch_circuit(self, provider: str, breaker: CircuitBreaker) -> None:
        # Asked on every scrape, because a circuit becomes half open by time passing.
        self._circuit_state.labels(provider).set_function(lambda: _CIRCUIT_VALUES[breaker.state])

    def watch_fault(self, provider: str, is_active: Callable[[], bool]) -> None:
        self._fault_active.labels(provider).set_function(is_active)

    def observe_trip(self, provider: str, reason: str) -> None:
        self._circuit_trips.labels(provider, reason).inc()

    def observe_failover(self, from_provider: str, to_provider: str, reason: str) -> None:
        self._failovers.labels(from_provider, to_provider, reason).inc()

    def prepare_hedges(self, request_class: str) -> None:
        for result in ("won", "lost"):
            self._hedges.labels(request_class, result)

    def observe_hedge(self, request_class: str, *, won: bool) -> None:
        self._hedges.labels(request_class, "won" if won else "lost").inc()

    def observe_job_attempt(self, result: str) -> None:
        self._job_attempts.labels(result).inc()

    def observe_job_repeat(self) -> None:
        self._job_repeats.inc()

    def observe_usage(
        self,
        provider: str,
        tenant: str,
        feature: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float | None,
    ) -> None:
        """`cost_usd` is None when the price is not known, which is not the same as free."""
        who = (tenant, feature)
        if who not in self._attributions:
            if len(self._attributions) < _MAX_ATTRIBUTIONS:
                self._attributions.add(who)
            else:
                who = (_OTHER, _OTHER)
        self._tokens.labels(provider, *who, "prompt").inc(prompt_tokens)
        self._tokens.labels(provider, *who, "completion").inc(completion_tokens)
        if cost_usd is None:
            self._unpriced.labels(provider).inc()
        else:
            self._cost.labels(provider, *who).inc(cost_usd)

    def render(
        self, window: Mapping[str, ProviderHealth] | None, queue: QueueStats | None
    ) -> bytes:
        """Text for one scrape. Both arguments are None when Redis could not be read."""
        self._store_up.set(window is not None)
        # Not 0, which would look like an empty queue. Graphs show a gap and no alert fires on it.
        self._queue_depth.set(queue.depth if queue else math.nan)
        self._queue_overdue.set(queue.overdue_seconds if queue else math.nan)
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
    metrics: Metrics, health: HealthStore, queue: JobQueue, provider_names: Sequence[str]
) -> APIRouter:
    router = APIRouter()

    @router.get("/metrics")
    async def scrape() -> Response:
        try:
            window = {name: await health.read(name) for name in provider_names}
            stats = await queue.stats()
        except RedisError as error:
            logger.warning("provider health and job queue not readable: %s", error)
            window = stats = None
        return Response(metrics.render(window, stats), media_type=CONTENT_TYPE_LATEST)

    return router
