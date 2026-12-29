"""Application factory."""

from collections.abc import Sequence

from fastapi import FastAPI

from gateway.chat import create_router
from gateway.config import Settings
from gateway.errors import install_error_handlers
from gateway.providers import Provider, build_providers


def create_app(providers: Sequence[Provider] | None = None) -> FastAPI:
    """Build the service. Providers come from the environment unless they are passed in."""
    if providers is None:
        providers = build_providers(Settings())

    app = FastAPI(title="Self-healing LLM gateway")
    install_error_handlers(app)
    app.include_router(create_router(providers))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness of the gateway process itself, not of the providers behind it."""
        return {"status": "ok"}

    return app
