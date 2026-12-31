import asyncio

import pytest
from fakeredis import FakeAsyncRedis
from prometheus_client import CollectorRegistry

from gateway.breaker import BreakerPolicy, CircuitBreaker, CircuitState
from gateway.guard import GuardedProvider
from gateway.health import OVERTAKEN, SUCCESS, HealthStore
from gateway.metrics import Metrics
from gateway.monitoring import MonitoredProvider
from gateway.providers import ErrorKind, SimulatedProvider
from gateway.routing import Route, RouteError

NEVER = 60
HEDGE_AFTER = 0.05


class CountingProvider(SimulatedProvider):
    """Knows how many calls it got and how many are still running."""

    calls = 0
    running = 0

    async def complete(self, params):
        self.calls += 1
        self.running += 1
        try:
            return await super().complete(params)
        finally:
            self.running -= 1


class Rig:
    """A hedged route over three providers called first, second and third."""

    def __init__(self) -> None:
        names = ["first", "second", "third"]
        self.metrics = Metrics(names)
        self.health = HealthStore(FakeAsyncRedis(decode_responses=True))
        policy = BreakerPolicy(min_calls=2, open_seconds=0.2, probe_successes=1)
        self.providers = [CountingProvider(name, "test-model") for name in names]
        self.first, self.second, self.third = self.providers
        self.breakers = {name: CircuitBreaker(policy) for name in names}
        guarded = [
            GuardedProvider(
                MonitoredProvider(provider, self.health, self.metrics),
                self.breakers[provider.name],
                self.health,
                self.metrics,
            )
            for provider in self.providers
        ]
        self.route = Route("chat", guarded, self.metrics, hedge_after_seconds=HEDGE_AFTER)

    async def served_by(self) -> str:
        async with asyncio.timeout(5):
            answer = await self.route.complete({"messages": []})
        assert not any(provider.running for provider in self.providers)
        return answer.provider

    @property
    def calls(self) -> list[int]:
        return [provider.calls for provider in self.providers]

    def hedges(self) -> dict[str, float]:
        registry: CollectorRegistry = self.metrics.registry
        return {
            result: registry.get_sample_value(
                "gateway_hedges_total", {"request_class": "chat", "result": result}
            )
            for result in ("won", "lost")
        }

    def failovers(self) -> float:
        families = self.metrics.registry.collect()
        return sum(
            sample.value
            for family in families
            for sample in family.samples
            if sample.name == "gateway_failovers_total"
        )


def test_a_quick_answer_is_not_hedged():
    async def scenario():
        rig = Rig()
        assert await rig.served_by() == "first"
        assert rig.calls == [1, 0, 0]
        assert rig.hedges() == {"won": 0, "lost": 0}

    asyncio.run(scenario())


def test_a_slow_call_is_overtaken_and_cancelled():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = NEVER
        assert await rig.served_by() == "second"
        assert rig.calls == [1, 1, 0]
        assert rig.hedges() == {"won": 1, "lost": 0}
        assert rig.failovers() == 0
        health = await rig.health.read("first")
        assert health.outcomes == {OVERTAKEN: 1}
        assert health.p50 >= HEDGE_AFTER

    asyncio.run(scenario())


def test_a_hedge_that_loses_says_nothing_about_its_provider():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = HEDGE_AFTER * 3
        rig.second.latency_seconds = NEVER
        assert await rig.served_by() == "first"
        assert rig.calls == [1, 1, 0]
        assert rig.hedges() == {"won": 0, "lost": 1}
        assert (await rig.health.read("first")).outcomes == {SUCCESS: 1}
        assert (await rig.health.read("second")).outcomes == {}

    asyncio.run(scenario())


def test_there_is_only_one_hedge_per_request():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = HEDGE_AFTER * 5
        rig.second.latency_seconds = NEVER
        assert await rig.served_by() == "first"
        assert rig.calls == [1, 1, 0]

    asyncio.run(scenario())


def test_a_failed_hedge_does_not_end_the_first_call():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = HEDGE_AFTER * 3
        rig.second.failure = ErrorKind.SERVER_ERROR
        assert await rig.served_by() == "first"
        assert rig.calls == [1, 1, 0]
        assert rig.hedges() == {"won": 0, "lost": 1}
        # The second provider was never the preferred one, so nothing was rerouted.
        assert rig.failovers() == 0

    asyncio.run(scenario())


def test_the_third_provider_is_used_when_both_calls_fail():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = HEDGE_AFTER * 2
        rig.first.failure = rig.second.failure = ErrorKind.SERVER_ERROR
        assert await rig.served_by() == "third"
        assert rig.calls == [1, 1, 1]

    asyncio.run(scenario())


def test_an_open_circuit_does_not_use_up_the_hedge():
    async def scenario():
        rig = Rig()
        rig.second.failure = ErrorKind.SERVER_ERROR
        rig.first.latency_seconds = HEDGE_AFTER * 2
        for _ in range(2):
            await rig.served_by()
        assert rig.breakers["second"].state == CircuitState.OPEN

        rig.first.latency_seconds = NEVER
        assert await rig.served_by() == "third"
        assert rig.second.calls == 2

    asyncio.run(scenario())


def test_a_provider_that_hangs_is_given_up_and_comes_back():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = NEVER
        for _ in range(2):
            assert await rig.served_by() == "second"
        assert rig.breakers["first"].state == CircuitState.OPEN

        # No longer called, so its slowness costs neither time nor a second call.
        assert await rig.served_by() == "second"
        assert rig.first.calls == 2
        assert rig.hedges() == {"won": 2, "lost": 0}

        await asyncio.sleep(0.2)
        assert await rig.served_by() == "second"
        assert rig.first.calls == 3
        assert rig.breakers["first"].state == CircuitState.OPEN

        rig.first.latency_seconds = 0
        await asyncio.sleep(0.2)
        assert await rig.served_by() == "first"
        assert rig.breakers["first"].state == CircuitState.CLOSED

    asyncio.run(scenario())


def test_an_error_of_the_caller_ends_both_calls():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = NEVER
        rig.second.failure = ErrorKind.CONTENT_FILTER
        with pytest.raises(RouteError):
            await rig.served_by()
        assert rig.first.running == 0
        assert (await rig.health.read("first")).outcomes == {}

    asyncio.run(scenario())


def test_a_cancelled_request_cancels_its_calls():
    async def scenario():
        rig = Rig()
        rig.first.latency_seconds = rig.second.latency_seconds = NEVER
        request = asyncio.create_task(rig.route.complete({"messages": []}))
        await asyncio.sleep(HEDGE_AFTER * 2)
        assert [provider.running for provider in rig.providers] == [1, 1, 0]
        request.cancel()
        await asyncio.wait([request])
        assert request.cancelled()
        assert [provider.running for provider in rig.providers] == [0, 0, 0]

    asyncio.run(scenario())
