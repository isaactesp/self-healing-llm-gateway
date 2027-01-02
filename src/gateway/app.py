"""Application factory."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from gateway.breaker import BreakerPolicy, CircuitBreaker
from gateway.chaos import FaultyProvider, create_chaos_router
from gateway.chat import create_router
from gateway.config import Settings
from gateway.deferred import DeferredRequests, create_jobs_router
from gateway.errors import install_error_handlers
from gateway.guard import GuardedProvider
from gateway.health import HealthStore, connect
from gateway.jobs import JobQueue
from gateway.metrics import Metrics, create_metrics_router
from gateway.monitoring import MonitoredProvider
from gateway.providers import Provider, build_providers
from gateway.routing import build_routes
from gateway.usage import UsageMeter
from gateway.worker import JobRunner, RetryPolicy


def create_app(providers: Sequence[Provider] | None = None, redis: Redis | None = None) -> FastAPI:
    """Build the service. Whatever is not passed in comes from the environment."""
    settings = Settings()
    if providers is None:
        providers = build_providers(settings)
    if redis is None:
        redis = connect(settings.redis_url)
    health = HealthStore(redis, window_seconds=settings.health_window_seconds)
    names = [provider.name for provider in providers]
    metrics = Metrics(names)
    chaos_router = None
    if settings.chaos_enabled:
        timeout = settings.request_timeout_seconds
        providers = [FaultyProvider(provider, timeout_seconds=timeout) for provider in providers]
        chaos_router = create_chaos_router(providers, metrics)
    policy = BreakerPolicy(
        error_rate=settings.breaker_error_rate,
        min_calls=settings.breaker_min_calls,
        p95_seconds=settings.breaker_p95_seconds,
        open_seconds=settings.breaker_open_seconds,
        probe_ratio=settings.breaker_probe_ratio,
        probe_successes=settings.breaker_probe_successes,
    )
    guarded = [
        GuardedProvider(
            MonitoredProvider(provider, health, metrics), CircuitBreaker(policy), health, metrics
        )
        for provider in providers
    ]

    routes = build_routes(guarded, settings.classes, metrics)
    usage = UsageMeter({provider.name: provider.model for provider in providers}, metrics)
    queue = JobQueue(redis, result_ttl_seconds=settings.queue_result_ttl_seconds)
    retry_policy = RetryPolicy(
        max_attempts=settings.queue_max_attempts,
        base_delay_seconds=settings.queue_base_delay_seconds,
        max_delay_seconds=settings.queue_max_delay_seconds,
    )
    runner = JobRunner(queue, routes, retry_policy, metrics, usage)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        workers = [asyncio.create_task(runner.run_forever()) for _ in range(settings.queue_workers)]
        yield
        for worker in workers:
            worker.cancel()
        # Until they have given their jobs back, which needs Redis.
        await asyncio.gather(*workers, return_exceptions=True)
        await redis.aclose()

    app = FastAPI(title="Self-healing LLM gateway", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(create_router(routes, DeferredRequests(queue, runner, metrics), usage))
    app.include_router(create_jobs_router(queue))
    app.include_router(create_metrics_router(metrics, health, queue, names))
    if chaos_router is not None:
        app.include_router(chaos_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness of the gateway process itself, not of the providers behind it."""
        return {"status": "ok"}

    return app
