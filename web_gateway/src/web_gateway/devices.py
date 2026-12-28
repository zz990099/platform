"""Bounded read-only Device Manager and Resource Manager snapshot aggregation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol, TypeVar

from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import (
    ServiceCallError,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from web_gateway.codec import CodecError, MessageCodec
from web_gateway.config import DeviceQueryConfig
from web_gateway.errors import GatewayHttpError, stable_error_code
from web_gateway.models import (
    DeviceJson,
    DeviceStateJson,
    ErrorDetail,
    ResourceJson,
)

ResponseT = TypeVar("ResponseT")

_LOGGER = logging.getLogger(__name__)
_UNAVAILABLE_ERROR_CODES = frozenset(
    {
        error_pb2.ERROR_CODE_UNAVAILABLE,
        error_pb2.ERROR_CODE_BUSY,
        error_pb2.ERROR_CODE_SERVER_CLOSING,
    }
)


class DeviceQueryPlatform(Protocol):
    """The three read-only platform calls needed by P6-02 device snapshots."""

    async def list_devices(
        self,
        *,
        timeout: float,
    ) -> device_pb2.ListDevicesReply:
        """Read the device directory."""
        ...

    async def get_device(
        self,
        device_id: str,
        *,
        timeout: float,
    ) -> device_pb2.GetDeviceReply:
        """Read one device record."""
        ...

    async def get_resource(
        self,
        resource: resource_pb2.ResourceKey,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        """Read one read-only resource summary."""
        ...


def _service_http_error(
    exc: ServiceCallError,
    *,
    not_found_reason: str | None,
    timeout_code: str,
    unavailable_code: str,
    failed_code: str,
) -> GatewayHttpError:
    message = str(exc).strip() or failed_code
    if not_found_reason is not None and exc.reason == not_found_reason:
        return GatewayHttpError(404, not_found_reason, message)
    if isinstance(exc, ServiceTimeoutError) or exc.code == error_pb2.ERROR_CODE_TIMEOUT:
        return GatewayHttpError(504, timeout_code, message)
    if isinstance(exc, ServiceUnavailableError) or exc.code in _UNAVAILABLE_ERROR_CODES:
        return GatewayHttpError(
            503,
            stable_error_code(exc.reason, unavailable_code),
            message,
        )
    return GatewayHttpError(
        502,
        stable_error_code(exc.reason, failed_code),
        message,
    )


def _proto_http_error(
    error: error_pb2.Error,
    *,
    not_found_reason: str | None,
    timeout_code: str,
    unavailable_code: str,
    failed_code: str,
) -> GatewayHttpError:
    message = error.message.strip() or error.reason.strip() or failed_code
    if not_found_reason is not None and error.reason == not_found_reason:
        return GatewayHttpError(404, not_found_reason, message)
    if error.code == error_pb2.ERROR_CODE_TIMEOUT:
        return GatewayHttpError(504, timeout_code, message)
    if error.code in _UNAVAILABLE_ERROR_CODES:
        return GatewayHttpError(
            503,
            stable_error_code(error.reason, unavailable_code),
            message,
        )
    return GatewayHttpError(
        502,
        stable_error_code(error.reason, failed_code),
        message,
    )


def _error_detail_from_http(exc: GatewayHttpError) -> ErrorDetail:
    return ErrorDetail(code=exc.code, message=exc.message)


def _service_error_detail(exc: ServiceCallError, *, fallback_code: str) -> ErrorDetail:
    if isinstance(exc, ServiceTimeoutError) or exc.code == error_pb2.ERROR_CODE_TIMEOUT:
        code = "TIMEOUT"
    elif isinstance(exc, ServiceUnavailableError) or exc.code in _UNAVAILABLE_ERROR_CODES:
        code = stable_error_code(exc.reason, fallback_code)
    else:
        code = stable_error_code(exc.reason, fallback_code)
    message = str(exc).strip() or code
    return ErrorDetail(code=code, message=message)


class DeviceSnapshotService:
    """Read device descriptions, states, and read-only resource summaries."""

    def __init__(
        self,
        platform: DeviceQueryPlatform,
        codec: MessageCodec,
        *,
        site_id: str,
        config: DeviceQueryConfig,
    ) -> None:
        if not site_id.strip():
            raise ValueError("site_id must be non-empty")
        self._platform = platform
        self._codec = codec
        self._site_id = site_id
        self._config = config
        self._semaphore = asyncio.Semaphore(config.max_concurrency)

    async def list_devices(self) -> list[DeviceJson]:
        """Return every directory entry with partial state/resource diagnostics."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.total_timeout_s
        directory = await self._read_directory(deadline)
        infos = list(directory.devices)
        if not infos:
            return []

        async with asyncio.TaskGroup() as group:
            state_tasks = [
                group.create_task(self._read_state_for_info(info, deadline)) for info in infos
            ]
            resource_tasks = [
                group.create_task(self._read_resource(info.device_id, deadline)) for info in infos
            ]

        records: list[DeviceJson] = []
        for info, state_task, resource_task in zip(
            infos,
            state_tasks,
            resource_tasks,
            strict=True,
        ):
            state, state_error = state_task.result()
            resource, resource_error = resource_task.result()
            try:
                records.append(
                    self._codec.encode_device_record(
                        info,
                        state=state,
                        state_error=state_error,
                        resource=resource,
                        resource_error=resource_error,
                    )
                )
            except ValueError as exc:
                raise GatewayHttpError(
                    502,
                    "INVALID_DEVICE_DIRECTORY_RESPONSE",
                    str(exc) or "device directory response is invalid",
                ) from None
        return records

    async def get_device(self, device_id: str) -> DeviceJson:
        """Return one device record after confirming its existence first."""
        if not device_id.strip():
            raise GatewayHttpError(400, "INVALID_DEVICE_ID", "device_id must be non-empty")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.total_timeout_s
        record = await self._get_device_record(device_id, deadline)
        state, state_error = self._state_from_record(record)
        resource, resource_error = await self._read_resource(device_id, deadline)
        try:
            return self._codec.encode_device_record(
                record.info,
                state=state,
                state_error=state_error,
                resource=resource,
                resource_error=resource_error,
            )
        except ValueError as exc:
            raise GatewayHttpError(
                502,
                "INVALID_DEVICE_RESPONSE",
                str(exc) or "device record response is invalid",
            ) from None

    async def _call_bounded(
        self,
        deadline: float,
        operation: Callable[[float], Awaitable[ResponseT]],
    ) -> ResponseT:
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0.0:
            raise TimeoutError("device query budget exhausted")
        async with asyncio.timeout(remaining):
            async with self._semaphore:
                remaining = deadline - loop.time()
                if remaining <= 0.0:
                    raise TimeoutError("device query budget exhausted")
                timeout = min(self._config.single_timeout_s, remaining)
                async with asyncio.timeout(timeout):
                    return await operation(timeout)

    async def _read_directory(self, deadline: float) -> device_pb2.ListDevicesReply:
        try:
            reply = await self._call_bounded(
                deadline,
                lambda timeout: self._platform.list_devices(timeout=timeout),
            )
        except TimeoutError as exc:
            raise GatewayHttpError(
                504,
                "DEVICE_DIRECTORY_TIMEOUT",
                str(exc) or "device directory read timed out",
            ) from None
        except ServiceCallError as exc:
            raise _service_http_error(
                exc,
                not_found_reason=None,
                timeout_code="DEVICE_DIRECTORY_TIMEOUT",
                unavailable_code="DEVICE_DIRECTORY_UNAVAILABLE",
                failed_code="DEVICE_DIRECTORY_FAILED",
            ) from None
        if reply.HasField("error"):
            raise _proto_http_error(
                reply.error,
                not_found_reason=None,
                timeout_code="DEVICE_DIRECTORY_TIMEOUT",
                unavailable_code="DEVICE_DIRECTORY_UNAVAILABLE",
                failed_code="DEVICE_DIRECTORY_FAILED",
            )
        return reply

    async def _get_device_record(
        self,
        device_id: str,
        deadline: float,
    ) -> device_pb2.DeviceRecord:
        try:
            reply = await self._call_bounded(
                deadline,
                lambda timeout: self._platform.get_device(device_id, timeout=timeout),
            )
        except TimeoutError as exc:
            raise GatewayHttpError(
                504,
                "DEVICE_LOOKUP_TIMEOUT",
                str(exc) or "device lookup timed out",
            ) from None
        except ServiceCallError as exc:
            raise _service_http_error(
                exc,
                not_found_reason="DEVICE_NOT_FOUND",
                timeout_code="DEVICE_LOOKUP_TIMEOUT",
                unavailable_code="DEVICE_MANAGER_UNAVAILABLE",
                failed_code="DEVICE_LOOKUP_FAILED",
            ) from None
        outcome = reply.WhichOneof("outcome")
        if outcome == "error":
            raise _proto_http_error(
                reply.error,
                not_found_reason="DEVICE_NOT_FOUND",
                timeout_code="DEVICE_LOOKUP_TIMEOUT",
                unavailable_code="DEVICE_MANAGER_UNAVAILABLE",
                failed_code="DEVICE_LOOKUP_FAILED",
            )
        if outcome != "device":
            raise GatewayHttpError(
                502,
                "INVALID_DEVICE_RESPONSE",
                "GetDeviceReply must select the device or error branch",
            )
        record = reply.device
        if record.info.device_id != device_id:
            raise GatewayHttpError(
                502,
                "INVALID_DEVICE_RESPONSE",
                "device record identity does not match the request",
            )
        return record

    def _state_from_record(
        self,
        record: device_pb2.DeviceRecord,
    ) -> tuple[DeviceStateJson | None, ErrorDetail | None]:
        if not record.HasField("state"):
            return None, ErrorDetail(
                code="STATE_UNAVAILABLE",
                message="device state is unavailable",
            )
        if record.state.device_id != record.info.device_id:
            return None, ErrorDetail(
                code="INVALID_DEVICE_STATE",
                message="device state identity does not match the device record",
            )
        try:
            return self._codec.encode_device_state(record.state), None
        except ValueError as exc:
            return None, ErrorDetail(
                code="INVALID_DEVICE_STATE",
                message=str(exc) or "device state is invalid",
            )

    async def _read_state_for_info(
        self,
        info: device_pb2.DeviceInfo,
        deadline: float,
    ) -> tuple[DeviceStateJson | None, ErrorDetail | None]:
        try:
            record = await self._get_device_record(info.device_id, deadline)
            return self._state_from_record(record)
        except GatewayHttpError as exc:
            return None, _error_detail_from_http(exc)
        except Exception as exc:
            _LOGGER.warning(
                "device state read failed for %s: %s: %s",
                info.device_id,
                type(exc).__name__,
                exc,
            )
            return None, ErrorDetail(
                code="STATE_READ_FAILED",
                message=f"{type(exc).__name__}: {exc}",
            )

    async def _read_resource(
        self,
        device_id: str,
        deadline: float,
    ) -> tuple[ResourceJson, ErrorDetail | None]:
        unknown = ResourceJson(status="UNKNOWN")
        key = resource_pb2.ResourceKey(site_id=self._site_id, resource_id=device_id)
        try:
            response = await self._call_bounded(
                deadline,
                lambda timeout: self._platform.get_resource(key, timeout=timeout),
            )
            return self._codec.encode_resource_summary(response), None
        except TimeoutError as exc:
            return unknown, ErrorDetail(
                code="TIMEOUT",
                message=str(exc) or "resource summary read timed out",
            )
        except ServiceCallError as exc:
            return unknown, _service_error_detail(exc, fallback_code="RESOURCE_READ_FAILED")
        except ValueError as exc:
            code = exc.code if isinstance(exc, CodecError) else "INVALID_RESOURCE_RESPONSE"
            return unknown, ErrorDetail(
                code=stable_error_code(code, "INVALID_RESOURCE_RESPONSE"),
                message=str(exc) or "resource summary response is invalid",
            )
        except Exception as exc:
            _LOGGER.warning(
                "resource read failed for %s: %s: %s",
                device_id,
                type(exc).__name__,
                exc,
            )
            return unknown, ErrorDetail(
                code="RESOURCE_READ_FAILED",
                message=f"{type(exc).__name__}: {exc}",
            )


__all__ = ["DeviceQueryPlatform", "DeviceSnapshotService"]
