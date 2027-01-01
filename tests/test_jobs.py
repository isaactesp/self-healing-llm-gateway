import asyncio

import pytest
from fakeredis import FakeAsyncRedis

from gateway.jobs import JobQueue, JobStatus, KeyReusedError, QueueStats
from gateway.metadata import RequestMetadata

ACME = RequestMetadata("acme", "summaries", "req-1")
PARAMS = {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.5}
ANSWER = {"object": "chat.completion", "choices": []}


class Queue(JobQueue):
    """A queue on its own Redis, with a clock that only moves when told to."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.redis = FakeAsyncRedis(decode_responses=True)
        super().__init__(
            self.redis, lease_seconds=30, result_ttl_seconds=100, clock=lambda: self.now
        )

    async def add(self, key: str = "key-1", metadata: RequestMetadata = ACME, params=PARAMS):
        return await self.submit(metadata, key, "auto", params)


def scenario(test):
    """Run an async test with a fresh queue."""

    def run():
        asyncio.run(test(Queue()))

    run.__name__ = test.__name__
    return run


@scenario
async def test_a_new_job_is_already_taken_by_whoever_submitted_it(queue):
    job, is_new = await queue.add()

    assert is_new
    assert await queue.get(job.id) == job
    assert (job.status, job.attempts) == (JobStatus.RUNNING, 1)
    assert await queue.claim() is None


@scenario
async def test_the_same_key_finds_the_same_job(queue):
    job, _ = await queue.add()

    again, is_new = await queue.add(metadata=RequestMetadata("acme", "summaries", "req-2"))

    assert not is_new
    assert again == job


@scenario
async def test_simultaneous_submissions_create_one_job(queue):
    results = await asyncio.gather(*(queue.add() for _ in range(10)))

    assert sum(is_new for _, is_new in results) == 1
    assert len({job.id for job, _ in results}) == 1


@scenario
async def test_a_key_cannot_be_used_for_another_request(queue):
    await queue.add()

    with pytest.raises(KeyReusedError):
        await queue.add(params=PARAMS | {"temperature": 1})


@scenario
async def test_tenants_do_not_share_keys(queue):
    job, _ = await queue.add()

    other, is_new = await queue.add(metadata=RequestMetadata("globex", "summaries", "req-1"))

    assert is_new
    assert other.id != job.id


@scenario
async def test_a_retry_waits_for_its_delay(queue):
    job, _ = await queue.add()

    returned, changed = await queue.retry(job, delay_seconds=10)

    assert changed
    assert await queue.get(job.id) == returned
    assert returned.status is JobStatus.QUEUED
    queue.now += 9
    assert await queue.claim() is None
    queue.now += 1
    claimed = await queue.claim()
    assert (claimed.id, claimed.params, claimed.attempts) == (job.id, PARAMS, 2)
    assert await queue.claim() is None


@scenario
async def test_the_job_that_is_due_for_longest_goes_first(queue):
    for key, delay in (("late", 5), ("early", 1), ("middle", 3)):
        job, _ = await queue.add(key, RequestMetadata("acme", key, "req-1"))
        await queue.retry(job, delay_seconds=delay)
    queue.now += 10

    claimed = [(await queue.claim()).metadata.feature for _ in range(3)]

    assert claimed == ["early", "middle", "late"]


@scenario
async def test_a_job_is_claimed_once_however_many_ask(queue):
    job, _ = await queue.add()
    await queue.retry(job, delay_seconds=0)

    claims = await asyncio.gather(*(queue.claim() for _ in range(10)))

    assert len([claim for claim in claims if claim]) == 1


@scenario
async def test_the_job_of_a_dead_gateway_is_taken_by_another(queue):
    job, _ = await queue.add()

    queue.now += 30

    assert (await queue.claim()).attempts == 2


@scenario
async def test_a_renewed_lease_keeps_the_job(queue):
    job, _ = await queue.add()
    queue.now += 20
    assert await queue.renew(job)

    queue.now += 20

    assert await queue.claim() is None


@scenario
async def test_whoever_lost_the_lease_cannot_change_the_job(queue):
    stuck, _ = await queue.add()
    queue.now += 30
    successor = await queue.claim()

    assert not await queue.renew(stuck)
    assert not (await queue.retry(stuck, delay_seconds=0))[1]
    assert not await queue.fail(stuck, {"message": "no"})
    assert not await queue.succeed(stuck, "openai", {"late": True})
    assert await queue.get(stuck.id) == successor

    assert await queue.succeed(successor, "gemini", ANSWER)
    assert not await queue.succeed(stuck, "openai", {"late": True})
    assert (await queue.get(stuck.id)).answer == ANSWER


@scenario
async def test_a_finished_job_keeps_its_answer_but_not_the_request(queue):
    job, _ = await queue.add()

    assert await queue.succeed(job, "openai", ANSWER)

    done = await queue.get(job.id)
    assert (done.status, done.provider, done.answer) == (JobStatus.SUCCEEDED, "openai", ANSWER)
    assert done.params == {}
    assert done.due_at is None
    queue.now += 1000
    assert await queue.claim() is None
    # The key still leads to it, and is still protected.
    assert (await queue.add())[0] == done
    with pytest.raises(KeyReusedError):
        await queue.add(params={})


@scenario
async def test_a_failed_job_keeps_its_error(queue):
    job, _ = await queue.add()

    assert await queue.fail(job, {"message": "no"})

    failed = await queue.get(job.id)
    assert (failed.status, failed.error) == (JobStatus.FAILED, {"message": "no"})


@scenario
async def test_only_finished_jobs_expire(queue):
    job, _ = await queue.add()
    key = f"gateway:queue:job:{job.id}"

    assert await queue.redis.ttl(key) == -1
    await queue.succeed(job, "openai", ANSWER)
    assert 0 < await queue.redis.ttl(key) <= 100


@scenario
async def test_a_job_that_redis_evicted_does_not_block_the_queue(queue):
    evicted, _ = await queue.add("evicted")
    await queue.retry(evicted, delay_seconds=0)
    await queue.redis.delete(f"gateway:queue:job:{evicted.id}")
    job, _ = await queue.add("kept")
    await queue.retry(job, delay_seconds=1)
    queue.now += 1

    assert (await queue.claim()).id == job.id
    assert await queue.claim() is None


@scenario
async def test_stats_tell_a_busy_queue_from_a_neglected_one(queue):
    assert await queue.stats() == QueueStats(depth=0, overdue_seconds=0)
    await queue.add("running")
    job, _ = await queue.add("waiting")
    await queue.retry(job, delay_seconds=10)
    assert await queue.stats() == QueueStats(depth=2, overdue_seconds=0)

    queue.now += 25

    assert await queue.stats() == QueueStats(depth=2, overdue_seconds=15)
    await queue.succeed(await queue.claim(), "openai", ANSWER)
    assert await queue.stats() == QueueStats(depth=1, overdue_seconds=0)
