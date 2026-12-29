"""A stand-in provider for development and tests. It never touches the network."""

import asyncio
import time
import uuid
from typing import Any

from gateway.providers.base import ErrorKind, ProviderError


class SimulatedProvider:
    """Answers with a fixed text. Set `failure` or `latency_seconds` to degrade it."""

    def __init__(self, name: str, model: str, *, latency_seconds: float = 0) -> None:
        self.name = name
        self.model = f"{name}/{model}"
        self.latency_seconds = latency_seconds
        self.failure: ErrorKind | None = None

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(self.latency_seconds)
        if self.failure is not None:
            raise ProviderError(self.name, self.failure, "simulated failure")
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"Simulated answer from {self.name}.",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
