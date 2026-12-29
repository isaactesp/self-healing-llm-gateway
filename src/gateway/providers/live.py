"""Real providers, reached through LiteLLM."""

import asyncio
import os
from collections.abc import Iterator
from typing import Any

# Without this LiteLLM downloads its price list from GitHub every time it is imported.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import httpx  # noqa: E402
import litellm  # noqa: E402
import openai  # noqa: E402

from gateway.providers.base import ErrorKind, ProviderError  # noqa: E402

litellm.suppress_debug_info = True

_CONTENT_FILTER_CODES = {"content_filter", "content_policy_violation"}


def _causes(error: BaseException | None) -> Iterator[BaseException]:
    while error is not None:
        yield error
        error = error.__cause__ or error.__context__


def classify(error: Exception) -> ErrorKind:
    """Work out why a call failed.

    LiteLLM's exception classes are not consistent across providers: a refused connection is
    an InternalServerError for one and an APIConnectionError for another, which in turn also
    covers some 502s. The original HTTP error is kept as the cause, so that is what decides.
    """
    causes = list(_causes(error))

    if any(isinstance(e, TimeoutError | openai.APITimeoutError) for e in causes):
        return ErrorKind.TIMEOUT
    if isinstance(error, litellm.ContentPolicyViolationError) or any(
        getattr(e, "code", None) in _CONTENT_FILTER_CODES for e in causes
    ):
        return ErrorKind.CONTENT_FILTER
    # Gemini rejects a bad key with a 400, which LiteLLM does recognise.
    if isinstance(error, openai.AuthenticationError):
        return ErrorKind.AUTH

    for cause in causes:
        if isinstance(cause, httpx.HTTPStatusError):
            return _classify_status(cause.response.status_code)
        if isinstance(cause, httpx.TransportError):
            return ErrorKind.CONNECTION

    # The request never left the gateway, so a 4xx is LiteLLM rejecting it.
    if isinstance(error, openai.BadRequestError):
        return ErrorKind.INVALID_REQUEST
    return ErrorKind.UNKNOWN


def _classify_status(status: int) -> ErrorKind:
    match status:
        # 402 is a provider account without credit: the gateway's problem, not the caller's.
        case 401 | 402 | 403:
            return ErrorKind.AUTH
        case 408:
            return ErrorKind.TIMEOUT
        case 429:
            return ErrorKind.RATE_LIMIT
        case 400 | 413 | 422:
            return ErrorKind.INVALID_REQUEST
        case _ if status >= 500:
            return ErrorKind.SERVER_ERROR
        case _:
            return ErrorKind.UNKNOWN


class LiteLLMProvider:
    def __init__(
        self,
        name: str,
        model: str,
        api_key: str,
        *,
        base_url: str | None = None,
        timeout_seconds: float = 60,
    ) -> None:
        self.name = name
        self.model = f"{name}/{model}"
        self._api_key = api_key
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            # LiteLLM's timeout applies to each network read, this one to the whole call.
            async with asyncio.timeout(self._timeout_seconds):
                response = await litellm.acompletion(
                    **params,
                    model=self.model,
                    api_key=self._api_key,
                    api_base=self._base_url,
                    timeout=self._timeout_seconds,
                    # Hidden retries would make a failing provider look slow but healthy.
                    max_retries=0,
                    num_retries=0,
                    # Optional parameters a provider lacks are dropped, so that the same
                    # request can be served by any of them.
                    drop_params=True,
                )
        except Exception as error:
            message = str(error) or type(error).__name__
            raise ProviderError(self.name, classify(error), message) from error
        return response.model_dump(mode="json", exclude_none=True)
