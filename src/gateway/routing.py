"""Which providers may answer a request, and moving on to the next one when one cannot."""

import asyncio
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import takewhile
from typing import Any

from gateway.breaker import CircuitOpenError
from gateway.config import RequestClass
from gateway.guard import GuardedProvider
from gateway.health import is_caller_error
from gateway.metrics import CIRCUIT_OPEN, Metrics
from gateway.providers import ProviderError

AUTO_MODEL = "auto"

type Failure = ProviderError | CircuitOpenError


@dataclass(frozen=True, slots=True)
class Answer:
    provider: str
    body: dict[str, Any]
    failures: Sequence[Failure]
    """What went wrong with other providers before this one answered."""


class RouteError(Exception):
    """No provider answered. There is always at least one failure and the last one decided."""

    def __init__(self, failures: Sequence[Failure]) -> None:
        super().__init__("; ".join(str(failure) for failure in failures))
        self.failures = failures


@dataclass(frozen=True, slots=True)
class _Call:
    provider: GuardedProvider
    has_alternative: bool
    overtaken: asyncio.Event = field(default_factory=asyncio.Event)


class Route:
    """Providers in order of preference, and how to get an answer from them."""

    def __init__(
        self,
        name: str,
        providers: Sequence[GuardedProvider],
        metrics: Metrics,
        *,
        hedge_after_seconds: float | None = None,
    ) -> None:
        self.name = name
        self.providers = providers
        self._metrics = metrics
        self._hedge_after_seconds = hedge_after_seconds
        if hedge_after_seconds is not None:
            metrics.prepare_hedges(name)

    async def complete(self, params: dict[str, Any]) -> Answer:
        """Ask one provider after another until one answers.

        With hedging, the next provider is asked as well if the current one takes too long. The
        first answer wins and the other call is cancelled. That happens once per request at most,
        so hedging never does more than add one call to it.
        """
        loop = asyncio.get_running_loop()
        failures: dict[str, Failure] = {}
        has_alternative = len(self.providers) > 1
        pending = deque(_Call(provider, has_alternative) for provider in self.providers)
        running: dict[asyncio.Task[dict[str, Any]], _Call] = {}
        hedge: asyncio.Task[dict[str, Any]] | None = None
        hedge_won = False
        hedge_at: float | None = None

        def start_next() -> asyncio.Task[dict[str, Any]]:
            call = pending.popleft()
            # Tried twice at most, and then only the last failure counts.
            failures.pop(call.provider.name, None)
            task = asyncio.create_task(
                call.provider.complete(
                    params, has_alternative=call.has_alternative, overtaken=call.overtaken
                )
            )
            running[task] = call
            return task

        try:
            while pending or running:
                if not running:
                    start_next()
                    if self._hedge_after_seconds is not None:
                        hedge_at = loop.time() + self._hedge_after_seconds

                may_hedge = (
                    hedge_at is not None
                    and hedge is None
                    # Without an alternative means that it already refused this request once.
                    and bool(pending)
                    and pending[0].has_alternative
                )
                done, _ = await asyncio.wait(
                    running,
                    timeout=max(0, hedge_at - loop.time()) if may_hedge else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    hedge = start_next()
                    continue

                for task in [task for task in running if task in done]:
                    call = running.pop(task)
                    try:
                        body = task.result()
                    except CircuitOpenError as error:
                        failures[call.provider.name] = error
                        if task is hedge:
                            # It cost nothing, so the one after it may be asked right away.
                            hedge = None
                        if call.has_alternative:
                            # A recovering provider only takes a share of the calls that could go
                            # elsewhere. If nobody else answers, this one no longer can.
                            pending.append(_Call(call.provider, has_alternative=False))
                    except ProviderError as error:
                        failures[call.provider.name] = error
                        if is_caller_error(error.kind):
                            # Nothing is wrong with the provider. The next one would say the
                            # same, and looking for one with a laxer content filter is not the
                            # gateway's call.
                            raise RouteError(list(failures.values())) from error
                    else:
                        hedge_won = task is hedge
                        if hedge_won:
                            for slower in running.values():
                                slower.overtaken.set()
                        return self._answer(call.provider, body, failures)

            raise RouteError(list(failures.values()))
        finally:
            if hedge is not None:
                self._metrics.observe_hedge(self.name, won=hedge_won)
            await _cancel(running)

    def _answer(
        self, provider: GuardedProvider, body: dict[str, Any], failures: Mapping[str, Failure]
    ) -> Answer:
        # Counted once there is an answer: a call that nobody could serve was not rerouted.
        for preferred in takewhile(lambda p: p is not provider, self.providers):
            # Without a failure it was not down but overtaken, which is counted as a hedge.
            if failure := failures.get(preferred.name):
                reason = CIRCUIT_OPEN if isinstance(failure, CircuitOpenError) else failure.kind
                self._metrics.observe_failover(preferred.name, provider.name, reason)
        return Answer(provider.name, body, list(failures.values()))


async def _cancel(tasks: Collection[asyncio.Task[Any]]) -> None:
    """Cancel tasks and wait until they have let go of their connection and their circuit."""
    for task in tasks:
        task.cancel()
    # Collects their exceptions as well, which asyncio would complain about otherwise.
    await asyncio.gather(*tasks, return_exceptions=True)


def build_routes(
    providers: Sequence[GuardedProvider],
    classes: Mapping[str, RequestClass],
    metrics: Metrics,
) -> dict[str, Route]:
    """One route for everything that can be asked for in the `model` field.

    A request class goes through its own list of providers. The id of a model stays with the
    provider of that model, because whoever names a model does not want the answer of another.
    """
    by_name = {provider.name: provider for provider in providers}
    routes = {AUTO_MODEL: Route(AUTO_MODEL, providers, metrics)}
    for name, request_class in classes.items():
        hedge_after_ms = request_class.hedge_after_ms
        routes[name] = Route(
            name,
            [by_name[p] for p in request_class.providers],
            metrics,
            hedge_after_seconds=None if hedge_after_ms is None else hedge_after_ms / 1000,
        )
    for provider in providers:
        routes[provider.model] = Route(provider.model, [provider], metrics)
    return routes
