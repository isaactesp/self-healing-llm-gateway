"""The HTTP side of requests that can wait."""

import math
import time
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from gateway.errors import GatewayError, error_response
from gateway.failures import PROVIDER_HEADER
from gateway.jobs import Job, JobQueue, JobStatus, KeyReusedError
from gateway.metadata import IDEMPOTENCY_HEADER, REQUEST_ID_HEADER, RequestMetadata
from gateway.metrics import Metrics
from gateway.worker import JobRunner


class DeferredRequests:
    def __init__(self, queue: JobQueue, runner: JobRunner, metrics: Metrics) -> None:
        self._queue = queue
        self._runner = runner
        self._metrics = metrics

    async def handle(
        self, metadata: RequestMetadata, idempotency_key: str, model: str, params: dict[str, Any]
    ) -> JSONResponse:
        """Answer now if a provider can, and promise an answer if none can.

        The job is stored before the first attempt. From then on it is done even if the gateway
        dies, and a caller that repeats the request finds it instead of starting another.
        """
        try:
            job, is_new = await self._queue.submit(metadata, idempotency_key, model, params)
        except KeyReusedError as error:
            raise GatewayError(
                422,
                f"This {IDEMPOTENCY_HEADER} was already used for a different request",
                code="idempotency_key_reused",
                param=IDEMPOTENCY_HEADER,
                headers={REQUEST_ID_HEADER: metadata.request_id},
            ) from error
        except RedisError as error:
            raise _queue_unavailable() from error
        if is_new:
            job = await self._runner.run(job)
        else:
            self._metrics.observe_job_repeat()
        return _respond(job, {REQUEST_ID_HEADER: metadata.request_id})


def create_jobs_router(queue: JobQueue) -> APIRouter:
    router = APIRouter(prefix="/v1")

    @router.get("/jobs/{job_id}")
    async def read_job(job_id: str) -> dict[str, Any]:
        try:
            job = await queue.get(job_id)
        except RedisError as error:
            raise _queue_unavailable() from error
        if job is None:
            raise GatewayError(404, "Unknown or expired job", code="job_not_found")
        return _describe(job)

    return router


def _respond(job: Job, headers: dict[str, str]) -> JSONResponse:
    if job.status is JobStatus.SUCCEEDED:
        return JSONResponse(job.answer, headers=headers | {PROVIDER_HEADER: job.provider})
    if job.status is JobStatus.FAILED:
        return error_response(GatewayError(**job.error, headers=headers))
    wait = 1
    if job.status is JobStatus.QUEUED and job.due_at is not None:
        wait = max(1, math.ceil(job.due_at - time.time()))
    headers = headers | {"Location": f"/v1/jobs/{job.id}", "Retry-After": str(wait)}
    return JSONResponse(_describe(job), status_code=202, headers=headers)


def _describe(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "object": "gateway.job",
        "status": job.status.value,
        "created_at": int(job.created_at),
        "attempts": job.attempts,
        "provider": job.provider,
        "response": job.answer,
        "error": GatewayError(**job.error).body if job.error else None,
    }


def _queue_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "The job queue is not available. Nothing is lost by trying again with the same key",
        type="server_error",
        code="queue_unavailable",
        headers={"Retry-After": "5"},
    )
