"""Breaks providers on purpose, to see whether the rest of the gateway copes."""

import asyncio
import logging
import random
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from gateway.errors import GatewayError
from gateway.metrics import Metrics
from gateway.providers import ErrorKind, Provider, ProviderError

logger = logging.getLogger(__name__)


class Fault(BaseModel):
    """What goes wrong with the calls to a provider."""

    model_config = ConfigDict(extra="forbid")

    error: ErrorKind | None = None
    error_rate: float = Field(default=1, gt=0, le=1)
    """Share of calls that fail with `error`. The rest reach the provider."""

    latency_seconds: float = Field(default=0, ge=0, allow_inf_nan=False)
    """Added to every call, whether it fails or not."""

    @model_validator(mode="after")
    def check_effect(self) -> "Fault":
        if self.error is None and "error_rate" in self.model_fields_set:
            raise ValueError("error_rate needs an error")
        if self.error is None and not self.latency_seconds:
            raise ValueError("set error, latency_seconds or both")
        return self


class FaultyProvider:
    """A provider that behaves like the one it wraps until it is given a fault.

    It goes right around the provider, so that everything else takes the fault for a real one.
    """

    def __init__(self, provider: Provider, *, timeout_seconds: float = 60) -> None:
        self.name = provider.name
        self.model = provider.model
        self.fault: Fault | None = None
        self._provider = provider
        self._timeout_seconds = timeout_seconds

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        # Read once, so that a call is not affected by a change that comes halfway.
        fault = self.fault
        if fault is None:
            return await self._provider.complete(params)
        try:
            # The provider has its own limit, but it does not know about the added latency.
            async with asyncio.timeout(self._timeout_seconds):
                await asyncio.sleep(fault.latency_seconds)
                if fault.error is not None and random.random() < fault.error_rate:
                    raise ProviderError(self.name, fault.error, "injected fault")
                return await self._provider.complete(params)
        except TimeoutError as error:
            raise ProviderError(self.name, ErrorKind.TIMEOUT, "injected latency") from error


def create_chaos_router(providers: Sequence[FaultyProvider], metrics: Metrics) -> APIRouter:
    router = APIRouter(prefix="/chaos")
    by_name = {provider.name: provider for provider in providers}
    for provider in providers:
        metrics.watch_fault(provider.name, lambda p=provider: p.fault is not None)

    def select(name: str) -> FaultyProvider:
        if name not in by_name:
            raise GatewayError(
                404,
                f"Unknown provider '{name}'. Available: {', '.join(by_name)}",
                code="provider_not_found",
            )
        return by_name[name]

    def describe() -> Mapping[str, Fault | None]:
        return {name: provider.fault for name, provider in by_name.items()}

    @router.get("")
    async def list_faults() -> Mapping[str, Fault | None]:
        """The fault of every provider, null for those that are left alone."""
        return describe()

    @router.put("/{name}")
    async def inject(name: str, fault: Fault) -> Mapping[str, Fault | None]:
        select(name).fault = fault
        logger.warning("fault injected provider=%s %s", name, fault)
        return describe()

    @router.delete("/{name}")
    async def heal(name: str) -> Mapping[str, Fault | None]:
        select(name).fault = None
        logger.warning("fault removed provider=%s", name)
        return describe()

    return router
