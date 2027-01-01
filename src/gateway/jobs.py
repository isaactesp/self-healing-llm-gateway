"""Work that can wait, kept in Redis until a provider has done it.

Every unfinished job is in one sorted set, scored by the time at which it may be taken. Taking a job
does not remove it, it only moves that time to the end of a lease. If the gateway that took it
dies, the lease runs out and another one takes the job, so there is nothing to clean up.

A lease has a token, and only its holder can change the job. A gateway that was stuck for so long
that it lost the lease cannot overwrite what its successor did.
"""

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis

from gateway.metadata import RequestMetadata

_DUE = "gateway:queue:due"
_JOB_PREFIX = "gateway:queue:job:"

# KEYS: job, due. ARGV: id, lease end, then the fields and values of the job.
_CREATE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV, 3))
redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
return 1
"""

# KEYS: due. ARGV: now, lease end, token, prefix of job keys.
_CLAIM = """
while true do
  local id = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 1)[1]
  if not id then return false end
  local job = ARGV[4] .. id
  if redis.call('EXISTS', job) == 1 then
    redis.call('ZADD', KEYS[1], ARGV[2], id)
    redis.call('HINCRBY', job, 'attempts', 1)
    redis.call('HSET', job, 'status', 'running', 'token', ARGV[3])
    return id
  end
  -- Only possible if Redis evicted the job. There is nothing left to run.
  redis.call('ZREM', KEYS[1], id)
end
"""

# The next three do nothing and return 0 when the lease belongs to somebody else by now.
# KEYS: job, due. ARGV: token, id, and what each one needs.
_RENEW = """
if redis.call('HGET', KEYS[1], 'token') ~= ARGV[1] then return 0 end
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[2])
return 1
"""

_RETRY = """
if redis.call('HGET', KEYS[1], 'token') ~= ARGV[1] then return 0 end
redis.call('HDEL', KEYS[1], 'token')
redis.call('HSET', KEYS[1], 'status', 'queued')
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[2])
return 1
"""

_FINISH = """
if redis.call('HGET', KEYS[1], 'token') ~= ARGV[1] then return 0 end
redis.call('HDEL', KEYS[1], 'token', 'params')
redis.call('HSET', KEYS[1], unpack(ARGV, 4))
redis.call('ZREM', KEYS[2], ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
"""


class JobStatus(StrEnum):
    RUNNING = "running"
    QUEUED = "queued"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class KeyReusedError(Exception):
    """The idempotency key already belongs to a different request."""


@dataclass(frozen=True, slots=True)
class Job:
    id: str
    metadata: RequestMetadata
    model: str
    params: dict[str, Any]
    """The request as providers get it. Empty once the job is finished."""
    fingerprint: str
    created_at: float
    attempts: int
    """How many times it has been taken, including the one that is running."""
    status: JobStatus
    due_at: float | None = None
    """When it can be taken next. None once the job is finished."""
    token: str | None = None
    provider: str | None = None
    answer: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class QueueStats:
    depth: int
    """Jobs that are not finished, whether they are waiting or running."""
    overdue_seconds: float
    """How long the job that is due for longest has been waiting for a worker. 0 without one."""


class JobQueue:
    def __init__(
        self,
        redis: Redis,
        *,
        lease_seconds: float = 30,
        result_ttl_seconds: float = 86400,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`redis` has to decode responses. Finished jobs are forgotten after the TTL."""
        self.lease_seconds = lease_seconds
        self._redis = redis
        self._result_ttl_ms = round(result_ttl_seconds * 1000)
        self._clock = clock

    async def submit(
        self,
        metadata: RequestMetadata,
        idempotency_key: str,
        model: str,
        params: dict[str, Any],
    ) -> tuple[Job, bool]:
        """Store a job and take it, or find the one that this key already belongs to.

        The second value says whether it is new. In that case the caller holds its lease and has
        to run it. Keys belong to a tenant, so two tenants can use the same one.
        """
        job_id = _job_id(metadata.tenant, idempotency_key)
        encoded = json.dumps(params)
        now = self._clock()
        job = Job(
            id=job_id,
            metadata=metadata,
            model=model,
            params=params,
            fingerprint=_fingerprint(model, params),
            created_at=now,
            attempts=1,
            status=JobStatus.RUNNING,
            due_at=now + self.lease_seconds,
            token=secrets.token_hex(8),
        )
        fields = {
            "tenant": metadata.tenant,
            "feature": metadata.feature,
            "request_id": metadata.request_id,
            "model": model,
            "params": encoded,
            "fingerprint": job.fingerprint,
            "created_at": now,
            "attempts": job.attempts,
            "status": job.status.value,
            "token": job.token,
        }
        while True:
            created = await self._redis.eval(
                _CREATE, 2, _job_key(job_id), _DUE, job_id, job.due_at, *_flatten(fields)
            )
            if created:
                return job, True
            existing = await self.get(job_id)
            # None if it was forgotten just now, which makes the key free again.
            if existing is not None:
                if existing.fingerprint != job.fingerprint:
                    raise KeyReusedError(job_id)
                return existing, False

    async def get(self, job_id: str) -> Job | None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hgetall(_job_key(job_id))
            pipe.zscore(_DUE, job_id)
            fields, due_at = await pipe.execute()
        return _decode(job_id, fields, due_at) if fields else None

    async def stats(self) -> QueueStats:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zcard(_DUE)
            pipe.zrange(_DUE, 0, 0, withscores=True)
            depth, first = await pipe.execute()
        overdue = self._clock() - first[0][1] if first else 0
        return QueueStats(depth, max(0, overdue))

    async def claim(self) -> Job | None:
        """Take the job that has been due for longest, if there is any."""
        now = self._clock()
        token = secrets.token_hex(8)
        job_id = await self._redis.eval(
            _CLAIM, 1, _DUE, now, now + self.lease_seconds, token, _JOB_PREFIX
        )
        return None if job_id is None else await self.get(job_id)

    async def renew(self, job: Job) -> bool:
        """Extend the lease. This and the methods below return False if it was lost."""
        return await self._change(_RENEW, job, self._clock() + self.lease_seconds)

    async def retry(self, job: Job, *, delay_seconds: float) -> tuple[Job, bool]:
        """Give the job back, to be taken again after the delay."""
        due_at = self._clock() + delay_seconds
        changed = await self._change(_RETRY, job, due_at)
        return replace(job, status=JobStatus.QUEUED, due_at=due_at, token=None), changed

    async def succeed(self, job: Job, provider: str, answer: dict[str, Any]) -> bool:
        return await self._finish(
            job, status=JobStatus.SUCCEEDED.value, provider=provider, answer=json.dumps(answer)
        )

    async def fail(self, job: Job, error: dict[str, Any]) -> bool:
        return await self._finish(job, status=JobStatus.FAILED.value, error=json.dumps(error))

    async def _finish(self, job: Job, **fields: str) -> bool:
        return await self._change(_FINISH, job, self._result_ttl_ms, *_flatten(fields))

    async def _change(self, script: str, job: Job, *args: str | float) -> bool:
        changed = await self._redis.eval(
            script, 2, _job_key(job.id), _DUE, job.token or "", job.id, *args
        )
        return bool(changed)


def _job_id(tenant: str, idempotency_key: str) -> str:
    # Derived from the key instead of random: looking a key up and creating its job is then one
    # atomic step on one Redis key. Tenants cannot contain the separator.
    return "job_" + hashlib.sha256(f"{tenant}\n{idempotency_key}".encode()).hexdigest()[:32]


def _fingerprint(model: str, params: Mapping[str, Any]) -> str:
    content = json.dumps([model, params], sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()


def _job_key(job_id: str) -> str:
    return _JOB_PREFIX + job_id


def _flatten(fields: Mapping[str, Any]) -> list[Any]:
    return [part for pair in fields.items() for part in pair]


def _decode(job_id: str, fields: Mapping[str, str], due_at: float | None) -> Job:
    def load(name: str) -> dict[str, Any] | None:
        return json.loads(fields[name]) if name in fields else None

    return Job(
        id=job_id,
        metadata=RequestMetadata(fields["tenant"], fields["feature"], fields["request_id"]),
        model=fields["model"],
        params=load("params") or {},
        fingerprint=fields["fingerprint"],
        created_at=float(fields["created_at"]),
        attempts=int(fields["attempts"]),
        status=JobStatus(fields["status"]),
        due_at=due_at,
        token=fields.get("token"),
        provider=fields.get("provider"),
        answer=load("answer"),
        error=load("error"),
    )
