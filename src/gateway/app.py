"""Application factory."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI

from gateway.breaker import BreakerPolicy, CircuitBreaker
from gateway.chat import create_router
from gateway.config import Settings
from gateway.errors import install_error_handlers
from gateway.guard import GuardedProvider
from gateway.health import HealthStore, connect
from gateway.metrics import Metrics, create_metrics_router
from gateway.monitoring import MonitoredProvider
from gateway.providers import Provider, build_providers
from gateway.routing import build_routes


def create_app(
    providers: Sequence[Provider] | None = None, health: HealthStore | None = None
) -> FastAPI:
    """Build the service. Whatever is not passed in comes from the environment."""
    settings = Settings()
    if providers is None:
        providers = build_providers(settings)
    if health is None:
        health = HealthStore(
            connect(settings.redis_url), window_seconds=settings.health_window_seconds
        )
    names = [provider.name for provider in providers]
    metrics = Metrics(names)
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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await health.close()

    app = FastAPI(title="Self-healing LLM gateway", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(create_router(build_routes(guarded, settings.classes, metrics)))
    app.include_router(create_metrics_router(metrics, health, names))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness of the gateway process itself, not of the providers behind it."""
        return {"status": "ok"}

    return app
