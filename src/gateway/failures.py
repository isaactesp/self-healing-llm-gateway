"""What callers and logs are told when providers fail."""

import logging
from collections.abc import Mapping, Sequence

from gateway.breaker import CircuitOpenError
from gateway.errors import GatewayError
from gateway.health import is_caller_error
from gateway.metadata import RequestMetadata
from gateway.metrics import CIRCUIT_OPEN
from gateway.providers import ErrorKind
from gateway.routing import Failure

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


def log_failures(failures: Sequence[Failure], metadata: RequestMetadata) -> None:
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


def is_final(failures: Sequence[Failure]) -> bool:
    """Whether the request itself was the problem, so that asking again would change nothing."""
    last = failures[-1]
    return not isinstance(last, CircuitOpenError) and is_caller_error(last.kind)


def to_gateway_error(
    failures: Sequence[Failure], headers: Mapping[str, str] | None = None
) -> GatewayError:
    headers = dict(headers or {})
    last = failures[-1]
    if is_final(failures):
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
        headers["Retry-After"] = str(min(refusals))
    if len(failures) == 1:
        headers[PROVIDER_HEADER] = last.provider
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
