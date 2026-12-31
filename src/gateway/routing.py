"""Which providers may answer a request, and moving on to the next one when one cannot."""

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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


class Route:
    """Providers in order of preference, and how to get an answer from them."""

    def __init__(self, providers: Sequence[GuardedProvider], metrics: Metrics) -> None:
        self.providers = providers
        self._metrics = metrics

    async def complete(self, params: dict[str, Any]) -> Answer:
        failures: dict[str, Failure] = {}
        has_alternative = len(self.providers) > 1
        pending = deque((provider, has_alternative) for provider in self.providers)

        while pending:
            provider, has_alternative = pending.popleft()
            # Tried twice at most, and then only the last failure counts.
            failures.pop(provider.name, None)
            try:
                body = await provider.complete(params, has_alternative=has_alternative)
                return self._answer(provider, body, failures)
            except CircuitOpenError as error:
                failures[provider.name] = error
                if has_alternative:
                    # A recovering provider only takes a share of the calls that could go
                    # elsewhere. If nobody else answers, this one no longer can.
                    pending.append((provider, False))
            except ProviderError as error:
                failures[provider.name] = error
                if is_caller_error(error.kind):
                    # Nothing is wrong with the provider. The next one would say the same, and
                    # looking for one with a laxer content filter is not the gateway's call.
                    break

        raise RouteError(list(failures.values()))

    def _answer(
        self, provider: GuardedProvider, body: dict[str, Any], failures: Mapping[str, Failure]
    ) -> Answer:
        # Counted once there is an answer: a call that nobody could serve was not rerouted.
        for name, failure in failures.items():
            reason = CIRCUIT_OPEN if isinstance(failure, CircuitOpenError) else failure.kind
            self._metrics.observe_failover(name, provider.name, reason)
        return Answer(provider.name, body, list(failures.values()))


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
    routes = {AUTO_MODEL: Route(providers, metrics)}
    for name, request_class in classes.items():
        routes[name] = Route([by_name[p] for p in request_class.providers], metrics)
    for provider in providers:
        routes[provider.model] = Route([provider], metrics)
    return routes
