"""Read-only HTTP routes for frames, device lists, and device details."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from web_gateway.devices import DeviceSnapshotService
from web_gateway.errors import GatewayHttpError
from web_gateway.models import DeviceJson, DevicesResponse, FramesResponse
from web_gateway.runtime import GatewayRuntime


def get_runtime(request: Request) -> GatewayRuntime:
    """Resolve the app's lifespan-scoped Gateway runtime."""
    runtime: object = request.app.state.runtime
    if not isinstance(runtime, GatewayRuntime):
        raise RuntimeError("Web Gateway runtime is not initialized")
    return runtime


def get_device_service(
    runtime: Annotated[GatewayRuntime, Depends(get_runtime)],
) -> DeviceSnapshotService:
    """Resolve the device snapshot service or report startup not ready."""
    service = runtime.device_service
    if service is None:
        raise GatewayHttpError(
            503,
            "SERVER_NOT_READY",
            "gateway platform services are not ready",
        )
    return service


def create_router() -> APIRouter:
    """Create the P6-02 read-only API router."""
    router = APIRouter()

    @router.get(
        "/frames",
        response_model=FramesResponse,
        response_model_exclude_none=True,
    )
    async def frames(
        runtime: Annotated[GatewayRuntime, Depends(get_runtime)],
    ) -> FramesResponse:
        return runtime.frames_response()

    @router.get(
        "/devices",
        response_model=DevicesResponse,
        response_model_exclude_none=True,
    )
    async def devices(
        service: Annotated[DeviceSnapshotService, Depends(get_device_service)],
    ) -> DevicesResponse:
        return DevicesResponse(devices=await service.list_devices())

    @router.get(
        "/devices/{device_id}",
        response_model=DeviceJson,
        response_model_exclude_none=True,
    )
    async def device_detail(
        device_id: str,
        service: Annotated[DeviceSnapshotService, Depends(get_device_service)],
    ) -> DeviceJson:
        return await service.get_device(device_id)

    return router


__all__ = ["create_router", "get_device_service", "get_runtime"]
