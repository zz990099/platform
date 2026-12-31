"""HTTP routes for static frames, device snapshots, and Task Control operations."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, WebSocket
from pydantic import ValidationError

from web_gateway.codec import CodecError, parse_json_object
from web_gateway.devices import DeviceSnapshotService
from web_gateway.errors import GatewayHttpError, validation_http_error
from web_gateway.models import (
    DeviceJson,
    DevicesResponse,
    FramesResponse,
    IdentifierString,
    RequestIdString,
    SubmitTaskRequestJson,
    TaskInfoJson,
    TaskListResponse,
    TaskStatusName,
    TaskTypesResponse,
)
from web_gateway.runtime import GatewayRuntime
from web_gateway.tasks import TaskService
from web_gateway.values import UINT32_MAX, validate_identifier

_TASK_LIST_QUERY_KEYS = frozenset({"status", "task_type", "limit"})
_WS_TRY_AGAIN_CODE = 1013
_SUBMIT_OPENAPI_EXTRA: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": SubmitTaskRequestJson.model_json_schema(),
            }
        },
    }
}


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


def get_task_service(
    runtime: Annotated[GatewayRuntime, Depends(get_runtime)],
) -> TaskService:
    """Resolve the task service or report startup not ready."""
    service = runtime.task_service
    if service is None:
        raise GatewayHttpError(
            503,
            "SERVER_NOT_READY",
            "gateway platform services are not ready",
        )
    return service


def _get_websocket_runtime(websocket: WebSocket) -> GatewayRuntime:
    runtime: object = websocket.app.state.runtime
    if not isinstance(runtime, GatewayRuntime):
        raise RuntimeError("Web Gateway runtime is not initialized")
    return runtime


async def _parse_submit_payload(request: Request) -> SubmitTaskRequestJson:
    raw_body = await request.body()
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        raise GatewayHttpError(
            400,
            "INVALID_JSON",
            "request body must be UTF-8 JSON",
        ) from None
    try:
        parsed = parse_json_object(text)
    except CodecError as exc:
        raise GatewayHttpError(400, exc.code, str(exc)) from None
    try:
        return SubmitTaskRequestJson.model_validate(parsed)
    except ValidationError as exc:
        raise validation_http_error(exc.errors()) from None


def _reject_unknown_task_list_query(request: Request) -> None:
    unknown = sorted(set(request.query_params.keys()) - _TASK_LIST_QUERY_KEYS)
    if unknown:
        key = unknown[0]
        try:
            field: str | None = validate_identifier(key)
        except ValueError:
            field = None
        raise GatewayHttpError(
            400,
            "INVALID_REQUEST",
            f"unknown query parameter {key!r}",
            field=field,
        )
    repeated = sorted(
        key for key in _TASK_LIST_QUERY_KEYS if len(request.query_params.getlist(key)) > 1
    )
    if repeated:
        key = repeated[0]
        raise GatewayHttpError(
            400,
            "INVALID_REQUEST",
            f"query parameter {key!r} must appear once",
            field=key,
        )


def create_router() -> APIRouter:
    """Create the Phase 6A HTTP API router."""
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

    @router.get(
        "/task-types",
        response_model=TaskTypesResponse,
        response_model_exclude_none=True,
    )
    async def list_task_types(
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskTypesResponse:
        return await service.list_task_types()

    @router.post(
        "/tasks",
        status_code=202,
        response_model=TaskInfoJson,
        response_model_exclude_none=True,
        openapi_extra=_SUBMIT_OPENAPI_EXTRA,
    )
    async def submit_task(
        request: Request,
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskInfoJson:
        payload = await _parse_submit_payload(request)
        return await service.submit_task(payload)

    @router.get(
        "/tasks",
        response_model=TaskListResponse,
        response_model_exclude_none=True,
    )
    async def list_tasks(
        request: Request,
        service: Annotated[TaskService, Depends(get_task_service)],
        status: Annotated[TaskStatusName | None, Query()] = None,
        task_type: Annotated[IdentifierString | None, Query()] = None,
        limit: Annotated[int, Query(ge=0, le=UINT32_MAX)] = 0,
    ) -> TaskListResponse:
        _reject_unknown_task_list_query(request)
        return await service.list_tasks(status=status, task_type=task_type, limit=limit)

    @router.get(
        "/tasks/by-request/{request_id}",
        response_model=TaskInfoJson,
        response_model_exclude_none=True,
    )
    async def get_task_by_request(
        request_id: RequestIdString,
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskInfoJson:
        return await service.get_task_by_request(request_id)

    @router.get(
        "/tasks/{task_id}",
        response_model=TaskInfoJson,
        response_model_exclude_none=True,
    )
    async def get_task(
        task_id: str,
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskInfoJson:
        return await service.get_task(task_id, refresh_result=False)

    @router.post(
        "/tasks/{task_id}/cancel",
        response_model=TaskInfoJson,
        response_model_exclude_none=True,
    )
    async def cancel_task(
        task_id: str,
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskInfoJson:
        return await service.cancel_task(task_id)

    @router.post(
        "/tasks/{task_id}/refresh-result",
        response_model=TaskInfoJson,
        response_model_exclude_none=True,
    )
    async def refresh_task_result(
        task_id: str,
        service: Annotated[TaskService, Depends(get_task_service)],
    ) -> TaskInfoJson:
        return await service.get_task(task_id, refresh_result=True)

    @router.websocket("/events")
    async def events(websocket: WebSocket) -> None:
        runtime = _get_websocket_runtime(websocket)
        hub = runtime.event_hub
        if not runtime.accepting or hub is None:
            await websocket.close(code=_WS_TRY_AGAIN_CODE)
            return
        await hub.serve(websocket)

    return router


__all__ = ["create_router", "get_device_service", "get_runtime", "get_task_service"]
