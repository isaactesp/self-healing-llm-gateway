"""Recent health of every provider, kept in Redis so that restarts do not forget it.

The window is cut into slices and each slice is one Redis hash of counters, which expires on its
own. Memory and read cost therefore depend on the length of the window and not on the traffic.
The price is that latencies are counted in buckets, so percentiles are approximate: at most
10% above the real value and never below it. Anything under a millisecond counts as one.
"""

import math
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from gateway.providers.base import ErrorKind

SUCCESS = "success"
# Cancelled because another provider was asked later and still answered first.
OVERTAKEN = "overtaken"
OUTCOMES = (SUCCESS, *(kind.value for kind in ErrorKind), OVERTAKEN)

# The provider did its job here, it is the request that was not acceptable. A caller sending
# broken requests must not be able to make a provider look unhealthy.
_CALLER_OUTCOMES = {ErrorKind.INVALID_REQUEST.value, ErrorKind.CONTENT_FILTER.value}

# Most failures are quick, so counting them would make a broken provider look fast. Timeouts and
# overtaken calls are the exception: leaving them out would hide exactly the calls that were too
# slow. What is known of an overtaken call is only that it would have taken longer.
_TIMED_OUTCOMES = {SUCCESS, ErrorKind.TIMEOUT.value, OVERTAKEN}

_REDIS_TIMEOUT_SECONDS = 0.25

_SLICES = 12
_BUCKET_GROWTH = 1.1
_LATENCY_FIELD = "latency:"


def counts_for_latency(outcome: str) -> bool:
    return outcome in _TIMED_OUTCOMES


def is_caller_error(outcome: str) -> bool:
    return outcome in _CALLER_OUTCOMES


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """What happened to the calls of one provider within the window."""

    outcomes: Mapping[str, int] = field(default_factory=dict)
    p50: float | None = None
    p95: float | None = None
    p99: float | None = None

    @property
    def rated_calls(self) -> int:
        """Calls that the provider had the chance to get right or wrong."""
        unrated = _CALLER_OUTCOMES | {OVERTAKEN}
        return sum(n for outcome, n in self.outcomes.items() if outcome not in unrated)

    @property
    def failed_calls(self) -> int:
        return self.rated_calls - self.outcomes.get(SUCCESS, 0)

    @property
    def overtaken_calls(self) -> int:
        return self.outcomes.get(OVERTAKEN, 0)

    @property
    def timed_calls(self) -> int:
        """Calls that the percentiles are made of."""
        return sum(n for outcome, n in self.outcomes.items() if counts_for_latency(outcome))

    @property
    def success_rate(self) -> float | None:
        """None when there is nothing to judge, which is not the same as being healthy."""
        if not self.rated_calls:
            return None
        return self.outcomes.get(SUCCESS, 0) / self.rated_calls


def connect(url: str) -> Redis:
    """Create the Redis client. The connection itself is only opened when it is first used."""
    return Redis.from_url(
        url,
        decode_responses=True,
        # Redis is touched on every model call. When it is down that must cost the caller a
        # moment, not the several seconds of the client's own timeouts and retries.
        socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
        socket_timeout=_REDIS_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )


class HealthStore:
    def __init__(
        self,
        redis: Redis,
        *,
        window_seconds: float = 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`redis` has to decode responses, as the client made by `connect` does."""
        self._redis = redis
        self._slice_seconds = window_seconds / _SLICES
        self._ttl_ms = math.ceil((window_seconds + self._slice_seconds) * 1000)
        self._clock = clock

    async def record(self, provider: str, outcome: str, latency_seconds: float) -> None:
        key = self._key(provider, self._current_slice())
        # A transaction, so that a slice can never be left behind without an expiry.
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(key, outcome, 1)
            if counts_for_latency(outcome):
                pipe.hincrby(key, f"{_LATENCY_FIELD}{_bucket(latency_seconds)}", 1)
            pipe.pexpire(key, self._ttl_ms)
            await pipe.execute()

    def now(self) -> float:
        """The time by this store's clock, to be used as `since`."""
        return self._clock()

    async def read(self, provider: str, *, since: float = 0) -> ProviderHealth:
        """Health within the window, or only in the slices that began after `since`."""
        current = self._current_slice()
        first = max(current - _SLICES + 1, math.floor(since / self._slice_seconds) + 1)
        if first > current:
            return ProviderHealth()
        async with self._redis.pipeline(transaction=False) as pipe:
            for index in range(first, current + 1):
                pipe.hgetall(self._key(provider, index))
            slices = await pipe.execute()

        outcomes: Counter[str] = Counter()
        buckets: Counter[int] = Counter()
        for counters in slices:
            for name, count in counters.items():
                if name.startswith(_LATENCY_FIELD):
                    buckets[int(name.removeprefix(_LATENCY_FIELD))] += int(count)
                else:
                    outcomes[name] += int(count)

        return ProviderHealth(
            outcomes=dict(outcomes),
            p50=_percentile(buckets, 50),
            p95=_percentile(buckets, 95),
            p99=_percentile(buckets, 99),
        )

    async def close(self) -> None:
        await self._redis.aclose()

    def _current_slice(self) -> int:
        return int(self._clock() // self._slice_seconds)

    @staticmethod
    def _key(provider: str, index: int) -> str:
        return f"gateway:health:{provider}:{index}"


def _bucket(latency_seconds: float) -> int:
    """Bucket n holds latencies up to 1.1 ** n milliseconds."""
    milliseconds = max(latency_seconds * 1000, 1)
    return math.ceil(math.log(milliseconds, _BUCKET_GROWTH))


def _percentile(buckets: Mapping[int, int], percent: int) -> float | None:
    """Nearest rank percentile in seconds, reported as the upper edge of its bucket."""
    rank = math.ceil(sum(buckets.values()) * percent / 100)
    seen = 0
    for bucket in sorted(buckets):
        seen += buckets[bucket]
        if seen >= rank:
            return _BUCKET_GROWTH**bucket / 1000
    return None
