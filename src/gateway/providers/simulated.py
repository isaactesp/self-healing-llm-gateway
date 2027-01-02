"""A stand-in provider for development and tests. It never touches the network."""

import asyncio
import math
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
        text = f"Simulated answer from {self.name}."
        prompt_tokens = sum(_count_tokens(m.get("content")) for m in params.get("messages", []))
        completion_tokens = _count_tokens(text)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }


def _count_tokens(content: str | list[dict[str, Any]] | None) -> int:
    """About four characters each, which is close enough for usage that nobody pays."""
    if isinstance(content, list):
        content = "".join(part["text"] for part in content)
    return math.ceil(len(content or "") / 4)
