"""FastAPI application factory for the Web Gateway."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse, Response

from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig
from web_gateway.errors import GatewayHttpError, validation_http_error
from web_gateway.routes import create_router
from web_gateway.runtime import GatewayRuntime

_LOGGER = logging.getLogger(__name__)


def _error_response(error: GatewayHttpError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content=error.as_response().model_dump(mode="json", exclude_none=True),
    )


async def _gateway_error_handler(
    _request: Request,
    exc: Exception,
) -> JSONResponse:
    return _error_response(cast(GatewayHttpError, exc))


async def _request_validation_error_handler(
    _request: Request,
    exc: Exception,
) -> JSONResponse:
    validation_exc = cast(RequestValidationError, exc)
    return _error_response(validation_http_error(validation_exc.errors()))


async def _unexpected_error_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    _LOGGER.error(
        "unhandled gateway error on %s %s: %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
        exc,
    )
    return _error_response(GatewayHttpError(500, "INTERNAL_ERROR", "gateway internal error"))


def create_app(config: GatewayConfig) -> FastAPI:
    """Create one single-worker Web Gateway application from validated config."""
    codec = MessageCodec()
    runtime = GatewayRuntime(config, codec)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        await runtime.start()
        try:
            yield
        finally:
            await runtime.close()

    app = FastAPI(
        title="command_platform Web Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.add_exception_handler(GatewayHttpError, _gateway_error_handler)
    app.add_exception_handler(RequestValidationError, _request_validation_error_handler)
    app.add_exception_handler(Exception, _unexpected_error_handler)

    @app.middleware("http")
    async def request_gate(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        try:
            async with runtime.track_request():
                return await call_next(request)
        except GatewayHttpError as exc:
            return _error_response(exc)

    app.include_router(create_router(), prefix="/api/v1")
    return app


__all__ = ["create_app"]
