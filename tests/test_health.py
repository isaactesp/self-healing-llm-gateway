import asyncio

import pytest
from fakeredis import FakeAsyncRedis, FakeServer

from gateway.health import OUTCOMES, OVERTAKEN, SUCCESS, HealthStore, ProviderHealth
from gateway.providers import ErrorKind


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


def make_store(server: FakeServer, clock: Clock) -> HealthStore:
    redis = FakeAsyncRedis(server=server, decode_responses=True)
    return HealthStore(redis, window_seconds=60, clock=clock)


@pytest.fixture
def store(server, clock) -> HealthStore:
    return make_store(server, clock)


def test_a_provider_without_calls_has_no_verdict(store):
    health = asyncio.run(store.read("openai"))

    assert health == ProviderHealth()
    assert health.success_rate is None


def test_every_outcome_is_counted_apart(store):
    async def scenario():
        for outcome in OUTCOMES:
            await store.record("openai", outcome, 0.1)
        await store.record("openai", SUCCESS, 0.1)
        return await store.read("openai")

    health = asyncio.run(scenario())

    assert health.outcomes == dict.fromkeys(OUTCOMES, 1) | {SUCCESS: 2}


def test_providers_do_not_share_counters(store):
    async def scenario():
        await store.record("openai", ErrorKind.SERVER_ERROR, 0.1)
        await store.record("gemini", SUCCESS, 0.1)
        return await store.read("openai"), await store.read("gemini")

    openai, gemini = asyncio.run(scenario())

    assert openai.success_rate == 0
    assert gemini.success_rate == 1


def test_errors_of_the_caller_do_not_lower_the_success_rate(store):
    async def scenario():
        for outcome in (
            SUCCESS,
            SUCCESS,
            SUCCESS,
            ErrorKind.RATE_LIMIT,
            ErrorKind.INVALID_REQUEST,
            ErrorKind.CONTENT_FILTER,
        ):
            await store.record("openai", outcome, 0.1)
        return await store.read("openai")

    health = asyncio.run(scenario())

    assert health.rated_calls == 4
    assert health.success_rate == 0.75


def test_overtaken_calls_count_as_slow_but_not_as_failed(store):
    async def scenario():
        await store.record("openai", SUCCESS, 0.1)
        for _ in range(3):
            await store.record("openai", OVERTAKEN, 0.5)
        return await store.read("openai")

    health = asyncio.run(scenario())

    assert health.success_rate == 1
    assert health.overtaken_calls == 3
    assert health.p50 >= 0.5


def test_percentiles_are_at_most_ten_percent_above_the_real_value(store):
    async def scenario():
        for hundredths in range(1, 101):
            await store.record("openai", SUCCESS, hundredths / 100)
        return await store.read("openai")

    health = asyncio.run(scenario())

    assert 0.50 <= health.p50 <= 0.50 * 1.1
    assert 0.95 <= health.p95 <= 0.95 * 1.1
    assert 0.99 <= health.p99 <= 0.99 * 1.1


def test_latency_counts_timeouts_but_not_quick_failures(store):
    async def scenario():
        await store.record("openai", ErrorKind.TIMEOUT, 60)
        for _ in range(50):
            await store.record("openai", ErrorKind.SERVER_ERROR, 0.001)
        return await store.read("openai")

    assert asyncio.run(scenario()).p50 >= 60


def test_old_calls_leave_the_window_little_by_little(store, clock):
    async def scenario():
        await store.record("openai", ErrorKind.SERVER_ERROR, 0.1)
        clock.now += 30
        await store.record("openai", SUCCESS, 0.1)
        halfway = await store.read("openai")
        clock.now += 30
        only_the_second = await store.read("openai")
        clock.now += 30
        return halfway, only_the_second, await store.read("openai")

    halfway, only_the_second, empty = asyncio.run(scenario())

    assert halfway.success_rate == 0.5
    assert only_the_second.success_rate == 1
    assert empty.success_rate is None


def test_health_survives_a_restart(server, clock):
    asyncio.run(make_store(server, clock).record("openai", SUCCESS, 0.1))

    health = asyncio.run(make_store(server, clock).read("openai"))

    assert health.outcomes == {SUCCESS: 1}


def test_every_key_expires(server, store):
    async def scenario():
        await store.record("openai", SUCCESS, 0.1)
        redis = FakeAsyncRedis(server=server)
        return [await redis.pttl(key) for key in await redis.keys("*")]

    ttls = asyncio.run(scenario())

    assert len(ttls) == 1
    assert 60_000 < ttls[0] <= 65_000


def test_a_reading_can_leave_out_everything_before_a_moment(store, clock):
    async def scenario():
        await store.record("openai", ErrorKind.SERVER_ERROR, 0.1)
        since = store.now()
        nothing_yet = await store.read("openai", since=since)
        clock.now += 5
        await store.record("openai", SUCCESS, 0.1)
        return nothing_yet, await store.read("openai", since=since)

    nothing_yet, health = asyncio.run(scenario())

    assert nothing_yet == ProviderHealth()
    assert health.outcomes == {SUCCESS: 1}
