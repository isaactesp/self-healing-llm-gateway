import asyncio

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError

from gateway.breaker import CircuitOpenError
from gateway.jobs import JobQueue, JobStatus
from gateway.metadata import RequestMetadata
from gateway.metrics import Metrics
from gateway.providers import ErrorKind, ProviderError
from gateway.routing import Answer, RouteError
from gateway.usage import UsageMeter
from gateway.worker import JobRunner, RetryPolicy

METADATA = RequestMetadata("acme", "summaries", "req-1")
DOWN = ProviderError("openai", ErrorKind.SERVER_ERROR, "down")


class FakeRoute:
    """Takes a while and then answers, or raises what it was given."""

    def __init__(self, error: Exception | None = None, seconds: float = 0) -> None:
        self.error = error
        self.seconds = seconds
        self.calls = 0

    async def complete(self, params):
        self.calls += 1
        await asyncio.sleep(self.seconds)
        if self.error:
            raise self.error
        return Answer("openai", {"ok": True}, [])


def rig(route, *, lease_seconds=30, **policy):
    queue = JobQueue(FakeAsyncRedis(decode_responses=True), lease_seconds=lease_seconds)
    metrics = Metrics([])
    usage = UsageMeter({"openai": "openai/test-model"}, metrics)
    return queue, JobRunner(queue, {"auto": route}, RetryPolicy(**policy), metrics, usage)


async def submit(queue, model="auto"):
    return (await queue.submit(METADATA, "key-1", model, {}))[0]


def test_delays_double_up_to_the_maximum_and_are_half_random():
    policy = RetryPolicy(base_delay_seconds=4, max_delay_seconds=60)

    for attempts, longest in ((1, 4), (2, 8), (3, 16), (4, 32), (5, 60), (1000, 60)):
        delays = [policy.delay(attempts) for _ in range(200)]
        assert longest / 2 <= min(delays) < max(delays) <= longest
        assert len(set(delays)) > 100


def test_an_attempt_waits_for_the_first_circuit_only_if_all_are_open():
    policy = RetryPolicy(base_delay_seconds=2)
    refusals = [CircuitOpenError("openai", 25), CircuitOpenError("gemini", 20)]

    assert 21 <= policy.delay(1, refusals) <= 22
    assert policy.delay(1, [*refusals, DOWN]) <= 2


def test_a_long_call_keeps_its_lease():
    route = FakeRoute(seconds=0.5)
    queue, runner = rig(route, lease_seconds=0.15)

    async def scenario():
        job = await submit(queue)
        running = asyncio.create_task(runner.run(job))
        claims = []
        while not running.done():
            claims.append(await queue.claim())
            await asyncio.sleep(0.02)
        return claims, await queue.get(job.id)

    claims, job = asyncio.run(scenario())

    assert claims and not any(claims)
    assert job.status is JobStatus.SUCCEEDED


def test_a_stopping_gateway_gives_its_job_back():
    queue, runner = rig(FakeRoute(seconds=60))

    async def scenario():
        job = await submit(queue)
        running = asyncio.create_task(runner.run(job))
        await asyncio.sleep(0.01)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        return await queue.claim()

    assert asyncio.run(scenario()).attempts == 2


def test_an_unexpected_error_is_retried_and_does_not_leak():
    queue, runner = rig(
        FakeRoute(RuntimeError("secret detail")), max_attempts=2, base_delay_seconds=0.01
    )

    async def scenario():
        first = await runner.run(await submit(queue))
        await asyncio.sleep(0.02)
        return first, await runner.run(await queue.claim())

    first, second = asyncio.run(scenario())

    assert first.status is JobStatus.QUEUED
    assert second.status is JobStatus.FAILED
    assert second.error["message"] == "Internal gateway error"


def test_a_job_whose_model_was_removed_fails():
    queue, runner = rig(FakeRoute())

    async def scenario():
        job = await submit(queue, model="openai/old-model")
        await runner.run(job)
        return await queue.get(job.id)

    job = asyncio.run(scenario())

    assert job.status is JobStatus.FAILED
    assert job.error["code"] == "model_not_found"


def test_a_job_that_takes_gateways_down_is_given_up():
    route = FakeRoute()
    queue, runner = rig(route, lease_seconds=0, max_attempts=1)

    async def scenario():
        await submit(queue)
        # Its gateway died without a word, so the lease ran out.
        return await runner.run(await queue.claim())

    job = asyncio.run(scenario())

    assert job.error["code"] == "attempts_exhausted"
    assert route.calls == 0


def test_an_answer_reaches_the_caller_even_if_it_cannot_be_stored(monkeypatch):
    queue, runner = rig(FakeRoute())

    async def refuse(*_):
        raise ConnectionError("down")

    async def scenario():
        job = await submit(queue)
        monkeypatch.setattr(queue, "succeed", refuse)
        return await runner.run(job)

    job = asyncio.run(scenario())

    assert (job.status, job.answer) == (JobStatus.SUCCEEDED, {"ok": True})


def test_the_worker_survives_a_broken_queue(monkeypatch):
    route = FakeRoute()
    queue, runner = rig(route)
    monkeypatch.setattr("gateway.worker._REDIS_DOWN_SECONDS", 0.01)
    problems = [ConnectionError("down"), ValueError("unreadable job")]
    claim = queue.claim

    async def flaky():
        if problems:
            raise problems.pop()
        return await claim()

    async def scenario():
        job = await submit(queue)
        await queue.retry(job, delay_seconds=0)
        monkeypatch.setattr(queue, "claim", flaky)
        worker = asyncio.create_task(runner.run_forever())
        async with asyncio.timeout(5):
            while (await queue.get(job.id)).status is not JobStatus.SUCCEEDED:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        worker.cancel()

    asyncio.run(scenario())

    assert route.calls == 1


def test_failures_of_providers_are_retried():
    queue, runner = rig(FakeRoute(RouteError([DOWN])))

    async def scenario():
        return await runner.run(await submit(queue))

    job = asyncio.run(scenario())

    assert job.status is JobStatus.QUEUED
    assert job.attempts == 1
