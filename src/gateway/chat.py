"""The OpenAI compatible endpoints."""

from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response

from gateway.deferred import DeferredRequests
from gateway.errors import GatewayError
from gateway.failures import PROVIDER_HEADER, log_failures, to_gateway_error
from gateway.metadata import (
    REQUEST_ID_HEADER,
    RequestMetadata,
    read_deferral_key,
    require_metadata,
)
from gateway.routing import Route, RouteError
from gateway.schemas import ChatCompletionRequest
from gateway.usage import UsageMeter


def create_router(
    routes: Mapping[str, Route], deferred: DeferredRequests, usage: UsageMeter
) -> APIRouter:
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
        deferral_key: Annotated[str | None, Depends(read_deferral_key)],
        response: Response,
    ) -> Any:
        if body.stream:
            raise GatewayError(
                400, "Streaming is not supported yet", code="unsupported_parameter", param="stream"
            )
        route = select_route(body.model)
        if deferral_key is not None:
            return await deferred.handle(metadata, deferral_key, body.model, body.provider_params())
        headers = {REQUEST_ID_HEADER: metadata.request_id}
        try:
            answer = await route.complete(body.provider_params())
        except RouteError as error:
            log_failures(error.failures, metadata)
            raise to_gateway_error(error.failures, headers) from error
        usage.record(metadata, answer)
        log_failures(answer.failures, metadata)
        response.headers.update(headers | {PROVIDER_HEADER: answer.provider})
        return answer.body

    return router
