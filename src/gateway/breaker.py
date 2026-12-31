"""Circuit breaker: decides whether a provider may be called.

It is closed while the provider is healthy, open while it is left alone, and half open while a
few calls find out whether it has recovered. This module only holds the decisions. Reading health
and making calls is up to `gateway.guard`.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from gateway.health import ProviderHealth

# With fewer calls the 95th percentile is the slowest one, so a single slow call would decide.
_MIN_CALLS_FOR_P95 = 20


class CircuitState(StrEnum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


class TripReason(StrEnum):
    ERROR_RATE = "error_rate"
    LATENCY = "latency"
    PROBE_FAILED = "probe_failed"


class CircuitOpenError(Exception):
    """The provider was not called, because its circuit does not let this call through."""

    def __init__(self, provider: str, retry_after_seconds: int) -> None:
        super().__init__(f"{provider}: circuit open")
        self.provider = provider
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    error_rate: float = 0.5
    min_calls: int = 10
    p95_seconds: float = 30
    open_seconds: float = 30
    probe_ratio: float = 0.1
    probe_successes: int = 3


class CircuitBreaker:
    def __init__(
        self, policy: BreakerPolicy, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.policy = policy
        self._clock = clock
        self._opened_at: float | None = None
        self._probe_running = False
        self._probe_successes = 0
        self._half_open_calls = 0

    @property
    def state(self) -> CircuitState:
        if self._opened_at is None:
            return CircuitState.CLOSED
        if self._clock() - self._opened_at < self.policy.open_seconds:
            return CircuitState.OPEN
        return CircuitState.HALF_OPEN

    @property
    def retry_after_seconds(self) -> int:
        """When it is worth trying again, in whole seconds as the Retry-After header wants."""
        if self._opened_at is None:
            return 0
        return max(1, math.ceil(self._opened_at + self.policy.open_seconds - self._clock()))

    def try_probe(self, *, has_alternative: bool) -> bool:
        """Whether this call may go to a half open provider to find out how it is doing.

        Only a share of the calls is risked, starting with the first one, and one at a time.
        A call that has nowhere else to go has nothing to lose, so it does not wait its turn.
        Every probe that is granted has to be ended with `finish_probe`.
        """
        if self.state is not CircuitState.HALF_OPEN:
            return False
        its_turn = self._half_open_calls % round(1 / self.policy.probe_ratio) == 0
        self._half_open_calls += 1
        if self._probe_running or (has_alternative and not its_turn):
            return False
        self._probe_running = True
        return True

    def finish_probe(self, healthy: bool | None) -> TripReason | None:
        """Close after enough good probes and reopen after a bad one. None says nothing."""
        self._probe_running = False
        if healthy is None:
            return None
        if not healthy:
            self._open()
            return TripReason.PROBE_FAILED
        self._probe_successes += 1
        if self._probe_successes >= self.policy.probe_successes:
            self._opened_at = None
        return None

    def judge(self, health: ProviderHealth) -> TripReason | None:
        """Open a closed circuit if this health calls for it, and say why."""
        if self.state is not CircuitState.CLOSED:
            return None
        reason = self._reason_to_trip(health)
        if reason is not None:
            self._open()
        return reason

    def _reason_to_trip(self, health: ProviderHealth) -> TripReason | None:
        policy = self.policy
        if (
            health.rated_calls >= policy.min_calls
            and health.failed_calls / health.rated_calls >= policy.error_rate
        ):
            return TripReason.ERROR_RATE
        # Overtaken calls are cancelled long before the latency budget. Without this, a provider
        # that hangs would have all its calls hedged, at double the cost, and never be given up.
        judged_calls = health.rated_calls + health.overtaken_calls
        if (
            health.overtaken_calls
            and judged_calls >= policy.min_calls
            and (health.failed_calls + health.overtaken_calls) / judged_calls >= policy.error_rate
        ):
            return TripReason.LATENCY
        if (
            health.p95 is not None
            and health.timed_calls >= max(policy.min_calls, _MIN_CALLS_FOR_P95)
            and health.p95 > policy.p95_seconds
        ):
            return TripReason.LATENCY
        return None

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._probe_successes = 0
        self._half_open_calls = 0
