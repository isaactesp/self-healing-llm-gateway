"""Runs the jobs of the queue, and decides what happens to those that could not be done."""

import asyncio
import logging
import random
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace

from redis.exceptions import RedisError

from gateway.breaker import CircuitOpenError
from gateway.errors import GatewayError
from gateway.failures import is_final, log_failures, to_gateway_error
from gateway.jobs import Job, JobQueue, JobStatus
from gateway.metrics import Metrics
from gateway.routing import Failure, Route, RouteError
from gateway.usage import UsageMeter

logger = logging.getLogger(__name__)

_POLL_SECONDS = 1
_REDIS_DOWN_SECONDS = 5

# Anything that is not finished will be tried again.
_RESULTS = {JobStatus.SUCCEEDED: "succeeded", JobStatus.FAILED: "failed"}


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 20
    base_delay_seconds: float = 5
    max_delay_seconds: float = 600

    def delay(self, attempts: int, failures: Sequence[Failure] = ()) -> float:
        """How long to wait after this many attempts.

        The delay doubles every time. Half of it is random, because the jobs of an outage all
        failed together and would otherwise come back together as well.
        """
        longest = min(self.max_delay_seconds, self.base_delay_seconds * 2 ** (attempts - 1))
        delay = random.uniform(longest / 2, longest)
        refusals = [f.retry_after_seconds for f in failures if isinstance(f, CircuitOpenError)]
        if refusals and len(refusals) == len(failures):
            # Until the first circuit lets calls through again, an attempt would be wasted.
            delay += min(refusals)
        return delay


class JobRunner:
    def __init__(
        self,
        queue: JobQueue,
        routes: Mapping[str, Route],
        policy: RetryPolicy,
        metrics: Metrics,
        usage: UsageMeter,
    ) -> None:
        self._queue = queue
        self._routes = routes
        self._policy = policy
        self._metrics = metrics
        self._usage = usage

    async def run_forever(self) -> None:
        """Take one job after another. Run several of these to work on several jobs at once."""
        while True:
            try:
                job = await self._queue.claim()
                if job is not None:
                    await self.run(job)
                    continue
                pause = _POLL_SECONDS
            except RedisError as error:
                logger.warning("job queue not readable: %s", error)
                pause = _REDIS_DOWN_SECONDS
            except Exception:
                # A worker that dies would leave the queue unattended without anyone noticing.
                logger.exception("job queue worker failed")
                pause = _REDIS_DOWN_SECONDS
            await asyncio.sleep(pause)

    async def run(self, job: Job) -> Job:
        """Make one attempt at a job whose lease is held, and return what became of it.

        If Redis is lost halfway the outcome is still returned, but not stored: the job is then
        run again when its lease ends.
        """
        heartbeat = asyncio.create_task(self._keep_lease(job))
        try:
            job_after = await self._attempt(job)
            self._metrics.observe_job_attempt(_RESULTS.get(job_after.status, "retried"))
            return job_after
        except asyncio.CancelledError:
            # The gateway is stopping. Another one can go on without waiting for the lease.
            with suppress(RedisError):
                await self._queue.retry(job, delay_seconds=0)
            raise
        finally:
            heartbeat.cancel()

    async def _attempt(self, job: Job) -> Job:
        if job.attempts > self._policy.max_attempts:
            # The last attempt never ended. It may be this job that takes gateways down.
            return await self._fail(job, GatewayError(503, "Gave up", code="attempts_exhausted"))
        route = self._routes.get(job.model)
        if route is None:
            message = f"Model '{job.model}' is no longer available"
            return await self._fail(job, GatewayError(404, message, code="model_not_found"))

        failures: Sequence[Failure] = ()
        try:
            answer = await route.complete(job.params)
        except RouteError as error:
            failures = error.failures
            log_failures(failures, job.metadata)
            reason = to_gateway_error(failures)
            if is_final(failures):
                return await self._fail(job, reason)
        except Exception:
            logger.exception("job attempt crashed job=%s", job.id)
            reason = GatewayError(
                500, "Internal gateway error", type="server_error", code="internal_error"
            )
        else:
            self._usage.record(job.metadata, answer)
            log_failures(answer.failures, job.metadata)
            return await self._succeed(job, answer.provider, answer.body)

        if job.attempts >= self._policy.max_attempts:
            return await self._fail(job, reason)
        return await self._retry(job, self._policy.delay(job.attempts, failures), reason)

    async def _succeed(self, job: Job, provider: str, answer: dict) -> Job:
        try:
            self._check_lease(job, await self._queue.succeed(job, provider, answer))
        except RedisError as error:
            logger.warning("job answer not stored job=%s: %s", job.id, error)
        return replace(job, status=JobStatus.SUCCEEDED, provider=provider, answer=answer)

    async def _fail(self, job: Job, reason: GatewayError) -> Job:
        error_fields = reason.to_dict()
        logger.warning("job failed job=%s attempts=%d: %s", job.id, job.attempts, reason.message)
        try:
            self._check_lease(job, await self._queue.fail(job, error_fields))
        except RedisError as error:
            logger.warning("job failure not stored job=%s: %s", job.id, error)
        return replace(job, status=JobStatus.FAILED, error=error_fields)

    async def _retry(self, job: Job, delay_seconds: float, reason: GatewayError) -> Job:
        logger.info(
            "job postponed job=%s attempts=%d seconds=%.1f: %s",
            job.id,
            job.attempts,
            delay_seconds,
            reason.message,
        )
        try:
            queued, changed = await self._queue.retry(job, delay_seconds=delay_seconds)
        except RedisError as error:
            logger.warning("job not postponed, its lease has to run out job=%s: %s", job.id, error)
            return job
        self._check_lease(job, changed)
        return queued

    async def _keep_lease(self, job: Job) -> None:
        """Model calls can take longer than a lease, which is short so that crashes show early."""
        while True:
            await asyncio.sleep(self._queue.lease_seconds / 3)
            try:
                if not await self._queue.renew(job):
                    return
            except RedisError as error:
                logger.warning("job lease not renewed job=%s: %s", job.id, error)

    @staticmethod
    def _check_lease(job: Job, held: bool) -> None:
        if not held:
            logger.warning("job was taken over by another gateway job=%s", job.id)
