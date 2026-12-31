"""Keeps calls away from providers whose circuit is open."""

import asyncio
import logging
import time
from typing import Any

from redis.exceptions import RedisError

from gateway.breaker import CircuitBreaker, CircuitOpenError, CircuitState
from gateway.health import OVERTAKEN, HealthStore, is_caller_error
from gateway.metrics import Metrics
from gateway.monitoring import MonitoredProvider
from gateway.providers import ProviderError

logger = logging.getLogger(__name__)


class GuardedProvider:
    """A monitored provider behind a circuit breaker.

    The state of the circuit belongs to this process, while the health it is judged by is shared
    through Redis. A gateway that has just started knows nothing about open circuits, but the
    first failure it sees is judged together with everything that is still in the window.
    """

    def __init__(
        self,
        provider: MonitoredProvider,
        breaker: CircuitBreaker,
        health: HealthStore,
        metrics: Metrics,
    ) -> None:
        self.name = provider.name
        self.model = provider.model
        self._provider = provider
        self._breaker = breaker
        self._health = health
        self._metrics = metrics
        self._judge_since = 0.0
        metrics.watch_circuit(self.name, breaker)

    async def complete(
        self,
        params: dict[str, Any],
        *,
        has_alternative: bool = False,
        overtaken: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Like any provider, but raises CircuitOpenError instead of calling an unhealthy one.

        `has_alternative` says that the caller can use another provider if this one refuses.
        `overtaken` is set by a caller that cancels the call because another provider was faster,
        which counts against this one. Being cancelled for any other reason does not.
        """
        is_probe = self._breaker.try_probe(has_alternative=has_alternative)
        if not is_probe and self._breaker.state is not CircuitState.CLOSED:
            raise CircuitOpenError(self.name, self._breaker.retry_after_seconds)

        # Stays None when the call says nothing about the provider, or when it is cancelled.
        healthy: bool | None = None
        started = time.perf_counter()
        try:
            answer = await self._provider.complete(params)
            healthy = time.perf_counter() - started <= self._breaker.policy.p95_seconds
            return answer
        except ProviderError as error:
            if not is_caller_error(error.kind):
                healthy = False
            raise
        except asyncio.CancelledError:
            if overtaken is not None and overtaken.is_set():
                healthy = False
                await self._provider.record(OVERTAKEN, time.perf_counter() - started)
            raise
        finally:
            if is_probe:
                self._finish_probe(healthy)
            elif healthy is False:
                # Only a bad call can be the one that trips the circuit, so good ones do not
                # pay for reading the window.
                await self._judge()

    def _finish_probe(self, healthy: bool | None) -> None:
        reason = self._breaker.finish_probe(healthy)
        if reason is not None:
            self._report_trip(reason)
        elif self._breaker.state is CircuitState.CLOSED:
            # The window still holds the failures that opened the circuit. Judging by them
            # again would open it at the first hiccup.
            self._judge_since = self._health.now()
            logger.warning("circuit closed provider=%s", self.name)

    async def _judge(self) -> None:
        if self._breaker.state is not CircuitState.CLOSED:
            return
        since = self._judge_since
        try:
            health = await self._health.read(self.name, since=since)
        except RedisError as error:
            logger.warning("provider health not judged provider=%s: %s", self.name, error)
            return
        # The circuit may have opened and closed again while Redis was answering.
        if since != self._judge_since:
            return
        reason = self._breaker.judge(health)
        if reason is not None:
            self._report_trip(reason)

    def _report_trip(self, reason: str) -> None:
        self._metrics.observe_trip(self.name, reason)
        logger.warning("circuit opened provider=%s reason=%s", self.name, reason)
