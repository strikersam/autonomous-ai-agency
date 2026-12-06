"""packages/gateway/openai_errors.py — OpenAI-shaped error bodies on ``/v1/*``.

FastAPI renders ``HTTPException`` as ``{"detail": ...}``. OpenAI SDKs and the
tools built on them (Cursor, Continue, LibreChat) read ``error.message``
instead, so on the OpenAI surface a failure surfaced as an opaque blob. This
handler adds the OpenAI envelope ``{"error": {message, type, param, code}}``
for ``/v1/*`` paths and keeps ``detail`` alongside it, so existing clients that
read ``detail`` see no change. Other paths keep FastAPI's default rendering.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

OPENAI_PREFIX = "/v1/"

_TYPE_BY_STATUS = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
}


def error_type(status: int) -> str:
    """The OpenAI ``error.type`` for an HTTP *status*."""
    if status >= 500:
        return "api_error"
    return _TYPE_BY_STATUS.get(status, "invalid_request_error")


def error_body(status: int, detail: Any) -> dict[str, Any]:
    """Build the envelope; *detail* is kept verbatim under ``detail``."""
    message = detail if isinstance(detail, str) else json.dumps(detail, default=str)
    return {
        "error": {"message": message, "type": error_type(status), "param": None, "code": None},
        "detail": detail,
    }


async def openai_http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """Render ``/v1/*`` HTTP errors in the OpenAI envelope; defer elsewhere."""
    if not request.url.path.startswith(OPENAI_PREFIX):
        return await http_exception_handler(request, exc)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.status_code, exc.detail),
        headers=getattr(exc, "headers", None),
    )


async def openai_validation_exception_handler(request: Request, exc: RequestValidationError) -> Response:
    """Render ``/v1/*`` 422 validation errors in the OpenAI envelope; defer elsewhere."""
    if not request.url.path.startswith(OPENAI_PREFIX):
        return await request_validation_exception_handler(request, exc)
    detail = jsonable_encoder(exc.errors())
    return JSONResponse(status_code=422, content=error_body(422, detail))


def install(app: FastAPI) -> None:
    """Register the handlers on *app* for HTTP and request-validation errors."""
    app.add_exception_handler(StarletteHTTPException, openai_http_exception_handler)
    app.add_exception_handler(HTTPException, openai_http_exception_handler)
    app.add_exception_handler(RequestValidationError, openai_validation_exception_handler)
