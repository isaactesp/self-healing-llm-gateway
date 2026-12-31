"""The OpenAI compatible endpoints."""

import logging
from collections.abc import Mapping, Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response

from gateway.breaker import CircuitOpenError
from gateway.errors import GatewayError
from gateway.health import is_caller_error
from gateway.metadata import REQUEST_ID_HEADER, RequestMetadata, require_metadata
from gateway.metrics import CIRCUIT_OPEN
from gateway.providers import ErrorKind
from gateway.routing import Failure, Route, RouteError
from gateway.schemas import ChatCompletionRequest

logger = logging.getLogger(__name__)

PROVIDER_HEADER = "X-Gateway-Provider"

# Only the first two are the caller's doing. Everything else is a problem between the gateway
# and the provider, including auth: a 401 here would send callers to check their own keys.
_STATUS_BY_KIND = {
    ErrorKind.INVALID_REQUEST: 400,
    ErrorKind.CONTENT_FILTER: 400,
    ErrorKind.RATE_LIMIT: 429,
    ErrorKind.TIMEOUT: 504,
}


def create_router(routes: Mapping[str, Route]) -> APIRouter:
    """`routes` has one entry for every value that is accepted as `model`."""
    router = APIRouter(prefix="/v1")

    def select_route(model: str) -> Route:
        if model not in routes:
            raise GatewayError(
                404,
                f"Unknown model '{model}'. Available: {', '.join(routes)}",
                code="model_not_found",
                param="model",
            )
        return routes[model]

    @router.get("/models")
    async def list_models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "created": 0,
                    # Only the id of a real model has a slash, after the name of its provider.
                    "owned_by": model.split("/")[0] if "/" in model else "gateway",
                }
                for model in routes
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
        route = select_route(body.model)
        headers = {REQUEST_ID_HEADER: metadata.request_id}
        try:
            answer = await route.complete(body.provider_params())
        except RouteError as error:
            _log_failures(error.failures, metadata)
            raise _to_gateway_error(error.failures, headers) from error
        _log_failures(answer.failures, metadata)
        response.headers.update(headers | {PROVIDER_HEADER: answer.provider})
        return answer.body

    return router


def _log_failures(failures: Sequence[Failure], metadata: RequestMetadata) -> None:
    for failure in failures:
        # Refusals are expected while a circuit is open, and its opening has been logged.
        if isinstance(failure, CircuitOpenError):
            continue
        logger.warning(
            "provider call failed provider=%s kind=%s tenant=%s feature=%s request_id=%s: %s",
            failure.provider,
            failure.kind,
            metadata.tenant,
            metadata.feature,
            metadata.request_id,
            failure.message,
        )


def _to_gateway_error(failures: Sequence[Failure], headers: dict[str, str]) -> GatewayError:
    last = failures[-1]
    if not isinstance(last, CircuitOpenError) and is_caller_error(last.kind):
        return GatewayError(
            _STATUS_BY_KIND[last.kind],
            last.message,
            code=last.kind.value,
            headers=headers | {PROVIDER_HEADER: last.provider},
        )

    # Upstream messages can reveal details of the gateway's accounts. They are only logged.
    summary = ", ".join(f"{failure.provider} ({_reason(failure)})" for failure in failures)
    refusals = [f.retry_after_seconds for f in failures if isinstance(f, CircuitOpenError)]
    if refusals:
        headers = headers | {"Retry-After": str(min(refusals))}
    if len(failures) == 1:
        headers = headers | {PROVIDER_HEADER: last.provider}
        status = 503 if refusals else _STATUS_BY_KIND.get(last.kind, 502)
        code = _reason(last)
    else:
        status, code = 503, "all_providers_failed"
    return GatewayError(
        status,
        f"No provider could answer: {summary}",
        type="provider_error",
        code=code,
        headers=headers,
    )


def _reason(failure: Failure) -> str:
    return CIRCUIT_OPEN if isinstance(failure, CircuitOpenError) else failure.kind.value
