"""FastAPI application factory for the Web Gateway."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles

from command_platform_runtime import (
    MetricsRegistry,
    SiteAdmissionGate,
    SiteControlStore,
)
from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig
from web_gateway.errors import GatewayHttpError, validation_http_error
from web_gateway.routes import create_router
from web_gateway.runtime import GatewayRuntime

_LOGGER = logging.getLogger(__name__)


def _register_static_ui(app: FastAPI, static_dir: Path) -> None:
    root = static_dir.resolve()
    index_file = root / "index.html"
    assets_dir = root / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir, html=False), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str) -> Response:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = (root / path).resolve()
        if not candidate.is_relative_to(root):
            raise HTTPException(status_code=404, detail="Not Found")
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index_file)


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


def create_app(
    config: GatewayConfig,
    *,
    site_control: SiteControlStore | None = None,
    site_admission: SiteAdmissionGate | None = None,
    metrics: MetricsRegistry | None = None,
    metrics_port: int | None = None,
    on_control_shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    """Create one single-worker Web Gateway application from validated config."""
    codec = MessageCodec()
    if site_control is not None and site_admission is None:
        site_admission = SiteAdmissionGate(enabled=True)
    runtime = GatewayRuntime(
        config,
        codec,
        site_admission=site_admission,
        site_control=site_control,
        metrics=metrics,
        metrics_port=metrics_port,
        on_control_shutdown=on_control_shutdown,
    )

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
    if config.static_dir is not None:
        _register_static_ui(app, config.static_dir)
    return app


__all__ = ["create_app"]
