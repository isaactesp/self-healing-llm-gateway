"""Attribution metadata that every model call has to carry."""

import re
from dataclasses import dataclass

from fastapi import Request

from gateway.errors import GatewayError

TENANT_HEADER = "X-Tenant"
FEATURE_HEADER = "X-Feature"
REQUEST_ID_HEADER = "X-Request-ID"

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
