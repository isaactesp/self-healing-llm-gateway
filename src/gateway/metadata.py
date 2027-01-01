"""What the headers of a model call say: who it is for, and whether it can wait."""

import re
from dataclasses import dataclass

from fastapi import Request

from gateway.errors import GatewayError

TENANT_HEADER = "X-Tenant"
FEATURE_HEADER = "X-Feature"
REQUEST_ID_HEADER = "X-Request-ID"

REQUEST_MODE_HEADER = "X-Request-Mode"
IDEMPOTENCY_HEADER = "Idempotency-Key"
_MAX_KEY_LENGTH = 255

# Tenant and feature end up as metric labels and all three end up in logs, so they are
# restricted to short identifiers instead of free text.
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_MAX_LENGTH = {TENANT_HEADER: 64, FEATURE_HEADER: 64, REQUEST_ID_HEADER: 128}


@dataclass(frozen=True, slots=True)
class RequestMetadata:
    tenant: str
    feature: str
    request_id: str


def require_metadata(request: Request) -> RequestMetadata:
    """FastAPI dependency that rejects calls which could not be attributed later."""
    values = {name: request.headers.get(name, "").strip() for name in _MAX_LENGTH}

    missing = [name for name, value in values.items() if not value]
    if missing:
        raise GatewayError(
            400,
            f"Missing required headers: {', '.join(missing)}",
            code="missing_metadata",
            param=missing[0],
        )

    for name, value in values.items():
        if len(value) > _MAX_LENGTH[name] or not _IDENTIFIER.fullmatch(value):
            raise GatewayError(
                400,
                f"{name} must be at most {_MAX_LENGTH[name]} characters, start with a letter or "
                "digit and contain only letters, digits, '.', '_', ':' and '-'",
                code="invalid_metadata",
                param=name,
            )

    return RequestMetadata(
        tenant=values[TENANT_HEADER],
        feature=values[FEATURE_HEADER],
        request_id=values[REQUEST_ID_HEADER],
    )


def read_deferral_key(request: Request) -> str | None:
    """FastAPI dependency: the idempotency key of a deferrable call, None if it is interactive."""
    mode = request.headers.get(REQUEST_MODE_HEADER, "interactive").strip().lower()
    if mode == "interactive":
        return None
    if mode != "deferrable":
        raise GatewayError(
            400,
            f"{REQUEST_MODE_HEADER} must be 'interactive' or 'deferrable'",
            code="invalid_request_mode",
            param=REQUEST_MODE_HEADER,
        )
    # Required, because a caller that did not get to see the response could otherwise only repeat
    # the request by duplicating it.
    key = request.headers.get(IDEMPOTENCY_HEADER, "").strip()
    if not key or len(key) > _MAX_KEY_LENGTH:
        raise GatewayError(
            400,
            f"Deferrable requests need an {IDEMPOTENCY_HEADER} header of at most "
            f"{_MAX_KEY_LENGTH} characters",
            code="invalid_idempotency_key" if key else "missing_idempotency_key",
            param=IDEMPOTENCY_HEADER,
        )
    return key
