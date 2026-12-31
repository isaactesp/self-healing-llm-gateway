"""The OpenAI compatible endpoints."""

import logging
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response

from gateway.breaker import CircuitOpenError
from gateway.errors import GatewayError
from gateway.metadata import REQUEST_ID_HEADER, RequestMetadata, require_metadata
from gateway.providers import ErrorKind, Provider, ProviderError
from gateway.schemas import ChatCompletionRequest

logger = logging.getLogger(__name__)

AUTO_MODEL = "auto"
PROVIDER_HEADER = "X-Gateway-Provider"

# Only the first two are the caller's doing. Everything else is a problem between the gateway
# and the provider, including auth: a 401 here would send callers to check their own keys.
_STATUS_BY_KIND = {
    ErrorKind.INVALID_REQUEST: 400,
    ErrorKind.CONTENT_FILTER: 400,
    ErrorKind.RATE_LIMIT: 429,
    ErrorKind.TIMEOUT: 504,
}
_CALLER_ERRORS = {ErrorKind.INVALID_REQUEST, ErrorKind.CONTENT_FILTER}


def create_router(providers: Sequence[Provider]) -> APIRouter:
    router = APIRouter(prefix="/v1")
    providers_by_model = {provider.model: provider for provider in providers}

    def select_provider(model: str) -> Provider:
        if model == AUTO_MODEL:
            return providers[0]
        if model not in providers_by_model:
            available = ", ".join([AUTO_MODEL, *providers_by_model])
            raise GatewayError(
                404,
                f"Unknown model '{model}'. Available: {available}",
                code="model_not_found",
                param="model",
            )
        return providers_by_model[model]

    @router.get("/models")
    async def list_models() -> dict[str, Any]:
        owners = {AUTO_MODEL: "gateway"} | {p.model: p.name for p in providers}
        return {
            "object": "list",
            "data": [
                {"id": model, "object": "model", "created": 0, "owned_by": owner}
                for model, owner in owners.items()
            ],
        }

    @router.post("/chat/completions")
    async def chat_completions(
        body: ChatCompletionRequest,
        metadata: Annotated[RequestMetadata, Depends(require_metadata)],
        response: Response,
    ) -> dict[str, Any]:
        if body.stream:
            raise GatewayError(
                400, "Streaming is not supported yet", code="unsupported_parameter", param="stream"
            )
        provider = select_provider(body.model)
        headers = {REQUEST_ID_HEADER: metadata.request_id, PROVIDER_HEADER: provider.name}
        try:
            answer = await provider.complete(body.provider_params())
        except CircuitOpenError as error:
            raise GatewayError(
                503,
                f"Provider {error.provider} is unavailable, its circuit is open",
                type="provider_error",
                code="circuit_open",
                headers=headers | {"Retry-After": str(error.retry_after_seconds)},
            ) from error
        except ProviderError as error:
            logger.warning(
                "provider call failed provider=%s kind=%s tenant=%s feature=%s request_id=%s: %s",
                error.provider,
                error.kind,
                metadata.tenant,
                metadata.feature,
                metadata.request_id,
                error.message,
            )
            raise _to_gateway_error(error, headers) from error
        response.headers.update(headers)
        return answer

    return router


def _to_gateway_error(error: ProviderError, headers: dict[str, str]) -> GatewayError:
    caused_by_caller = error.kind in _CALLER_ERRORS
    return GatewayError(
        _STATUS_BY_KIND.get(error.kind, 502),
        # Other upstream messages can reveal details of the gateway's accounts. They are logged.
        error.message if caused_by_caller else f"Provider {error.provider} failed: {error.kind}",
        type="invalid_request_error" if caused_by_caller else "provider_error",
        code=error.kind.value,
        headers=headers,
    )
