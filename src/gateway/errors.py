"""Errors in the shape OpenAI clients already know how to parse."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


class GatewayError(Exception):
    """An error that is reported to the caller as an OpenAI style error body."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        type: str = "invalid_request_error",
        code: str | None = None,
        param: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.type = type
        self.code = code
        self.param = param
        self.headers = headers

    @property
    def body(self) -> dict[str, str | None]:
        """What goes under "error" in the response."""
        return {
            "message": self.message,
            "type": self.type,
            "param": self.param,
            "code": self.code,
        }

    def to_dict(self) -> dict[str, Any]:
        """The arguments to build the same error again, except its headers."""
        return self.body | {"status_code": self.status_code}


def error_response(error: GatewayError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        headers=error.headers,
        content={"error": error.body},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def handle_gateway_error(_: Request, error: GatewayError) -> JSONResponse:
        return error_response(error)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        first = error.errors()[0]
        if first["type"] == "json_invalid":
            return error_response(GatewayError(400, "Body is not valid JSON", code="invalid_json"))
        # The first element of loc is where the value came from ("body", "query"...).
        param = ".".join(str(part) for part in first["loc"][1:]) or None
        message = f"{param}: {first['msg']}" if param else first["msg"]
        return error_response(GatewayError(400, message, code="invalid_request", param=param))

    @app.exception_handler(HTTPException)
    async def handle_http_exception(_: Request, error: HTTPException) -> JSONResponse:
        return error_response(
            GatewayError(error.status_code, str(error.detail), headers=dict(error.headers or {}))
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_: Request, error: Exception) -> JSONResponse:
        # Starlette raises the original error again after this response, so it is still logged.
        return error_response(
            GatewayError(500, "Internal gateway error", type="server_error", code="internal_error")
        )
