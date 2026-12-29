"""What the rest of the gateway needs to know about a provider."""

from enum import StrEnum
from typing import Any, Protocol


class ErrorKind(StrEnum):
    """Why a provider call failed, whichever provider it was."""

    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    SERVER_ERROR = "server_error"
    CONTENT_FILTER = "content_filter"
    AUTH = "auth"
    INVALID_REQUEST = "invalid_request"
    UNKNOWN = "unknown"


class ProviderError(Exception):
    def __init__(self, provider: str, kind: ErrorKind, message: str) -> None:
        super().__init__(f"{provider}: {kind}: {message}")
        self.provider = provider
        self.kind = kind
        self.message = message


class Provider(Protocol):
    name: str
    model: str
    """Public model id, such as "openai/gpt-5.4-mini"."""

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run a chat completion and return an OpenAI shaped body, or raise ProviderError."""
        ...
