"""Application factory."""

from fastapi import FastAPI

from gateway.errors import install_error_handlers


def create_app() -> FastAPI:
    app = FastAPI(title="Self-healing LLM gateway")
    install_error_handlers(app)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness of the gateway process itself, not of the providers behind it."""
        return {"status": "ok"}

    return app
