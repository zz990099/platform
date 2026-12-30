"""Stateless Task Control routes, strict submission, and HTTP error mapping."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Protocol, TypeVar

from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_runtime import MetricsRegistry, SiteAdmissionGate, SiteState
from command_platform_sdk import ServiceCallError
from web_gateway.codec import (
    CodecError,
    InvalidTaskParamsError,
    MessageCodec,
    UnknownTaskTypeError,
    UnsupportedTaskTypeError,
    task_status_value,
)
from web_gateway.errors import (
    GatewayHttpError,
    ServiceReasonMap,
    service_http_error,
)
from web_gateway.models import (
    SubmitTaskRequestJson,
    TaskInfoJson,
    TaskListResponse,
    TaskStatusName,
    TaskTypesResponse,
)
from web_gateway.values import UINT32_MAX, validate_identifier

ResponseT = TypeVar("ResponseT")

TASK_CALL_TIMEOUT_S = 5.0
_SUBMIT_UNKNOWN_NOTE = "task submission result is unknown and the gateway will not retry"
_CANCEL_UNKNOWN_NOTE = "task cancellation result is unknown and the gateway will not retry"

_TASK_REASON_HTTP: ServiceReasonMap = {
    "INVALID_REQUEST": (400, "INVALID_REQUEST"),
    "UNKNOWN_TASK_TYPE": (400, "UNKNOWN_TASK_TYPE"),
    "INVALID_TASK_PARAMS": (422, "INVALID_TASK_PARAMS"),
    "REQUEST_CONFLICT": (409, "REQUEST_CONFLICT"),
    "BUSY": (503, "BUSY"),
    "SERVER_CLOSING": (503, "SERVER_CLOSING"),
    "INTERNAL_ERROR": (500, "INTERNAL_ERROR"),
}
_LOGGER = logging.getLogger(__name__)


def _require_positive_timeout(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("call_timeout_s must be a positive finite number")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0.0:
        raise ValueError("call_timeout_s must be a positive finite number")
    return timeout


def _require_uint32_limit(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= UINT32_MAX:
        raise GatewayHttpError(
            422,
            "INVALID_REQUEST",
            "limit must be an unsigned 32-bit integer",
            field="limit",
        )
    return value


class TaskControlPlatform(Protocol):
    """The five Task Control Service calls exposed through the fixed Gateway clients."""

    async def list_task_types(
        self,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTaskTypesResponse:
        """Read registered task types."""
        ...

    async def submit_task(
        self,
        request: task_control_pb2.SubmitTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.SubmitTaskResponse:
        """Submit one task intent."""
        ...

    async def get_task(
        self,
        request: task_control_pb2.GetTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.GetTaskResponse:
        """Read one task snapshot."""
        ...

    async def list_tasks(
        self,
        request: task_control_pb2.ListTasksRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTasksResponse:
        """List matching task summaries."""
        ...

    async def cancel_task(
        self,
        request: task_control_pb2.CancelTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.CancelTaskResponse:
        """Request one task cancellation."""
        ...


class TaskService:
    """Translate browser task intents to Task Control without state or retries."""

    def __init__(
        self,
        platform: TaskControlPlatform,
        codec: MessageCodec,
        *,
        call_timeout_s: float = TASK_CALL_TIMEOUT_S,
        admission: SiteAdmissionGate | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._platform = platform
        self._codec = codec
        self._call_timeout_s = _require_positive_timeout(call_timeout_s)
        self._admission = admission
        self._metrics = metrics

    async def list_task_types(self) -> TaskTypesResponse:
        """Read and encode the Task Control registry in server order."""
        response = await self._read_task_types_response()
        try:
            self._codec.task_type_catalog(response.types)
        except CodecError as exc:
            raise self._invalid_response(exc.code, str(exc)) from None
        try:
            return self._codec.encode_task_types(response)
        except ValueError as exc:
            raise self._invalid_response("INVALID_TASK_TYPES_RESPONSE", str(exc)) from None

    async def submit_task(self, request: SubmitTaskRequestJson) -> TaskInfoJson:
        """Resolve the registered params type, encode once, and submit exactly once."""
        types_response = await self._read_task_types_response()
        try:
            catalog = self._codec.task_type_catalog(types_response.types)
        except CodecError as exc:
            raise self._invalid_response(exc.code, str(exc)) from None
        try:
            proto_request = self._codec.encode_submit_request(request, catalog)
        except UnknownTaskTypeError as exc:
            raise GatewayHttpError(400, exc.code, str(exc), field="task_type") from None
        except (InvalidTaskParamsError, UnsupportedTaskTypeError) as exc:
            raise GatewayHttpError(422, exc.code, str(exc), field="params") from None

        try:
            response = await self._invoke(
                lambda timeout: self._platform.submit_task(proto_request, timeout=timeout),
                timeout_code="TASK_SUBMIT_TIMEOUT",
                unavailable_code="TASK_SUBMIT_UNAVAILABLE",
                failed_code="TASK_SUBMIT_FAILED",
                operation_name="task_submit",
                result_unknown_note=_SUBMIT_UNKNOWN_NOTE,
            )
        except GatewayHttpError as exc:
            mapped = self._site_submission_error(exc)
            self._record_task_operation("submit", "rejected", mapped.code)
            _LOGGER.info(
                "task submission rejected by gateway",
                extra={
                    "event": "gateway_task_submit",
                    "request_id": proto_request.request_id,
                    "outcome": "rejected",
                    "reason": mapped.code,
                    "status_code": mapped.status_code,
                },
            )
            raise mapped from None
        encoded = self._encode_task_info(
            response.task,
            expected_task_type=request.task_type,
            invalid_code="INVALID_TASK_SUBMIT_RESPONSE",
        )
        self._record_task_operation("submit", "returned", "")
        _LOGGER.info(
            "task submission returned",
            extra={
                "event": "gateway_task_submit",
                "request_id": proto_request.request_id,
                "task_id": encoded.summary.task_id,
                "outcome": "returned",
            },
        )
        return encoded

    async def get_task_by_request(self, request_id: str) -> TaskInfoJson:
        """Look up a retained submission without creating or refreshing a task."""
        return await self._get_snapshot(task_control_pb2.GetTaskRequest(request_id=request_id))

    async def get_task(self, task_id: str, *, refresh_result: bool) -> TaskInfoJson:
        """Read one task snapshot, optionally requesting one explicit result-wait refresh."""
        normalized_task_id = self._require_task_id(task_id)
        request = task_control_pb2.GetTaskRequest(
            task_id=normalized_task_id,
            refresh_result=refresh_result,
        )
        return await self._get_snapshot(request)

    async def _get_snapshot(self, request: task_control_pb2.GetTaskRequest) -> TaskInfoJson:
        if request.refresh_result:
            timeout_code = "TASK_REFRESH_TIMEOUT"
            unavailable_code = "TASK_REFRESH_UNAVAILABLE"
            failed_code = "TASK_REFRESH_FAILED"
        else:
            timeout_code = "TASK_LOOKUP_TIMEOUT"
            unavailable_code = "TASK_LOOKUP_UNAVAILABLE"
            failed_code = "TASK_LOOKUP_FAILED"
        response = await self._invoke(
            lambda timeout: self._platform.get_task(request, timeout=timeout),
            timeout_code=timeout_code,
            unavailable_code=unavailable_code,
            failed_code=failed_code,
            operation_name="task_get",
            not_found_reason="TASK_NOT_FOUND",
        )
        return self._encode_task_info(
            response.task,
            expected_task_id=request.task_id or None,
            invalid_code="INVALID_TASK_RESPONSE",
        )

    async def list_tasks(
        self,
        *,
        status: TaskStatusName | None = None,
        task_type: str | None = None,
        limit: int = 0,
    ) -> TaskListResponse:
        """Read filtered task summaries with only the three frozen query fields."""
        effective_limit = _require_uint32_limit(limit)
        normalized_task_type: str | None = None
        if task_type is not None:
            try:
                normalized_task_type = validate_identifier(task_type)
            except ValueError as exc:
                raise GatewayHttpError(
                    422,
                    "INVALID_REQUEST",
                    f"task_type: {exc}",
                    field="task_type",
                ) from None
        request = task_control_pb2.ListTasksRequest(limit=effective_limit)
        if status is not None:
            try:
                request.status = task_status_value(status)
            except CodecError as exc:
                raise GatewayHttpError(422, exc.code, str(exc), field="status") from None
        if normalized_task_type is not None:
            request.task_type = normalized_task_type
        response = await self._invoke(
            lambda timeout: self._platform.list_tasks(request, timeout=timeout),
            timeout_code="TASK_LIST_TIMEOUT",
            unavailable_code="TASK_LIST_UNAVAILABLE",
            failed_code="TASK_LIST_FAILED",
            operation_name="task_list",
        )
        try:
            return self._codec.encode_task_list(response)
        except CodecError as exc:
            raise self._invalid_response(exc.code, str(exc)) from None
        except ValueError as exc:
            raise self._invalid_response("INVALID_TASK_LIST_RESPONSE", str(exc)) from None

    async def cancel_task(self, task_id: str) -> TaskInfoJson:
        """Request cancellation once and preserve the actual returned state."""
        normalized_task_id = self._require_task_id(task_id)
        request = task_control_pb2.CancelTaskRequest(task_id=normalized_task_id)
        response = await self._invoke(
            lambda timeout: self._platform.cancel_task(request, timeout=timeout),
            timeout_code="TASK_CANCEL_TIMEOUT",
            unavailable_code="TASK_CANCEL_UNAVAILABLE",
            failed_code="TASK_CANCEL_FAILED",
            not_found_reason="TASK_NOT_FOUND",
            operation_name="task_cancel",
            result_unknown_note=_CANCEL_UNKNOWN_NOTE,
        )
        encoded = self._encode_task_info(
            response.task,
            expected_task_id=normalized_task_id,
            invalid_code="INVALID_TASK_CANCEL_RESPONSE",
        )
        _LOGGER.info(
            "task cancellation request returned",
            extra={
                "event": "gateway_task_cancel",
                "task_id": encoded.summary.task_id,
                "status": encoded.summary.status,
                "operation": "cancel",
                "outcome": "returned",
            },
        )
        return encoded

    async def _read_task_types_response(
        self,
    ) -> task_control_pb2.ListTaskTypesResponse:
        return await self._invoke(
            lambda timeout: self._platform.list_task_types(timeout=timeout),
            timeout_code="TASK_TYPES_TIMEOUT",
            unavailable_code="TASK_TYPES_UNAVAILABLE",
            failed_code="TASK_TYPES_FAILED",
            operation_name="task_types",
        )

    async def _invoke(
        self,
        operation: Callable[[float], Awaitable[ResponseT]],
        *,
        timeout_code: str,
        unavailable_code: str,
        failed_code: str,
        operation_name: str,
        not_found_reason: str | None = None,
        result_unknown_note: str | None = None,
    ) -> ResponseT:
        try:
            async with asyncio.timeout(self._call_timeout_s):
                return await operation(self._call_timeout_s)
        except TimeoutError:
            message = f"task service call exceeded {self._call_timeout_s:g}s"
            if result_unknown_note is not None:
                message = f"{message}; {result_unknown_note}"
            error = GatewayHttpError(504, timeout_code, message)
            self._record_task_operation(operation_name, "failed", timeout_code)
            if operation_name in {"task_types", "task_get", "task_list"}:
                self._record_query_failure(operation_name)
            raise error from None
        except ServiceCallError as exc:
            mapped = service_http_error(
                exc,
                not_found_reason=not_found_reason,
                timeout_code=timeout_code,
                unavailable_code=unavailable_code,
                failed_code=failed_code,
                reason_map=_TASK_REASON_HTTP,
            )
            if result_unknown_note is not None and exc.result_unknown:
                mapped = GatewayHttpError(
                    mapped.status_code,
                    mapped.code,
                    f"{mapped.message}; {result_unknown_note}",
                    field=mapped.field,
                )
            self._record_task_operation(operation_name, "failed", mapped.code)
            if operation_name in {"task_types", "task_get", "task_list"}:
                self._record_query_failure(operation_name)
            raise mapped from None

    def _encode_task_info(
        self,
        info: task_pb2.TaskInfo,
        *,
        expected_task_id: str | None = None,
        expected_task_type: str | None = None,
        invalid_code: str,
    ) -> TaskInfoJson:
        try:
            encoded = self._codec.encode_task_info(info)
        except CodecError as exc:
            raise self._invalid_response(exc.code, str(exc)) from None
        except ValueError as exc:
            raise self._invalid_response(invalid_code, str(exc)) from None
        if expected_task_id is not None and encoded.summary.task_id != expected_task_id:
            raise self._invalid_response(
                invalid_code,
                "task identity does not match the request",
            )
        if expected_task_type is not None and encoded.summary.task_type != expected_task_type:
            raise self._invalid_response(
                invalid_code,
                "task type does not match the submitted intent",
            )
        return encoded

    @staticmethod
    def _invalid_response(code: str, detail: str) -> GatewayHttpError:
        return GatewayHttpError(502, code, detail or "invalid Task Control response")

    @staticmethod
    def _require_task_id(task_id: str) -> str:
        try:
            return validate_identifier(task_id)
        except ValueError as exc:
            raise GatewayHttpError(
                400,
                "INVALID_TASK_ID",
                f"task_id: {exc}",
                field="task_id",
            ) from None

    def _site_submission_error(self, error: GatewayHttpError) -> GatewayHttpError:
        admission = self._admission
        if admission is None or error.status_code != 503:
            return error
        if error.code not in {
            "NO_MATCHING_SERVICE",
            "SERVER_CLOSING",
            "SERVER_NOT_READY",
            "TASK_SUBMIT_UNAVAILABLE",
        }:
            return error
        snapshot = admission.snapshot
        if snapshot is None or not snapshot.accepting_at(time.monotonic()):
            if snapshot is not None and snapshot.state is SiteState.DRAINING:
                return GatewayHttpError(
                    503,
                    "SERVER_CLOSING",
                    "site is draining; new task intents are disabled",
                )
            if snapshot is not None and snapshot.state is SiteState.FAULT:
                return GatewayHttpError(
                    503,
                    "SITE_FAULT",
                    "site fault recorded; new task intents are disabled",
                    field=None,
                )
            return GatewayHttpError(
                503,
                "SERVER_NOT_READY",
                "site readiness is missing or expired; new task intents are disabled",
            )
        return error

    def _record_task_operation(self, operation: str, outcome: str, reason: str) -> None:
        if self._metrics is None:
            return
        self._metrics.inc(
            "command_platform_gateway_task_operations_total",
            help="Gateway Task Control calls by operation and outcome",
            labels={"operation": operation, "outcome": outcome},
        )
        _LOGGER.info(
            "gateway task operation completed",
            extra={
                "event": "gateway_task_operation",
                "operation": operation,
                "outcome": outcome,
                "reason": reason,
            },
        )

    def _record_query_failure(self, operation: str) -> None:
        if self._metrics is not None:
            self._metrics.inc(
                "command_platform_gateway_query_failures_total",
                help="Web Gateway read-only query failures by operation",
                labels={"operation": operation},
            )


__all__ = [
    "TASK_CALL_TIMEOUT_S",
    "TaskControlPlatform",
    "TaskService",
]
