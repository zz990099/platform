"""Synchronous task registration, lookup, capacity, and retention manager."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from google.protobuf import any_pb2, message, timestamp_pb2

from command_platform.common.v1 import task_pb2 as common_task_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from task_control.models import TaskRecord
from task_control.registry import TaskRegistry
from task_devkit import InvalidTaskParams, TaskDefinition

type TaskExecution = Callable[
    [str, TaskDefinition[Any, Any], message.Message],
    Coroutine[Any, Any, None],
]


class _HeaderCarrier(Protocol):
    header: common_task_pb2.TaskHeader


class _MessageClass(Protocol):
    DESCRIPTOR: Any


class TaskControlReason(StrEnum):
    """Stable reasons returned by Task Control business errors."""

    INVALID_REQUEST = "INVALID_REQUEST"
    UNKNOWN_TASK_TYPE = "UNKNOWN_TASK_TYPE"
    INVALID_TASK_PARAMS = "INVALID_TASK_PARAMS"
    REQUEST_CONFLICT = "REQUEST_CONFLICT"
    BUSY = "BUSY"
    SERVER_CLOSING = "SERVER_CLOSING"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class TaskControlError(RuntimeError):
    """Structured Task Control business error shared with the Server boundary."""

    def __init__(self, reason: TaskControlReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


_TERMINAL_STATUSES = frozenset(
    {
        task_pb2.TASK_STATUS_SUCCEEDED,
        task_pb2.TASK_STATUS_FAILED,
        task_pb2.TASK_STATUS_CANCELED,
    }
)
_STOP_STATUSES = frozenset[int]({*_TERMINAL_STATUSES, task_pb2.TASK_STATUS_UNKNOWN})


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _require_positive_float(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a positive finite number")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{label} must be a positive finite number")
    return result


def _copy_message(value: message.Message) -> message.Message:
    copied = type(value)()
    copied.CopyFrom(value)
    return copied


def _pack(value: message.Message) -> any_pb2.Any:
    packed = any_pb2.Any()
    packed.Pack(value)
    return packed


def _descriptor_of(message_type: object) -> Any:
    return cast(_MessageClass, message_type).DESCRIPTOR


def _plugin_name(definition: TaskDefinition[Any, Any]) -> str:
    definition_type = type(definition)
    return f"{definition_type.__module__}.{definition_type.__qualname__}"


class TaskManager:
    """Own tasks, idempotent request keys, capacity, and retention cleanup."""

    def __init__(
        self,
        registry: TaskRegistry,
        *,
        max_tasks: int,
        result_timeout_s: float,
        execution: TaskExecution,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        uuid_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        if not callable(execution):
            raise TypeError("execution must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if not callable(wall_clock):
            raise TypeError("wall_clock must be callable")
        if not callable(uuid_factory):
            raise TypeError("uuid_factory must be callable")
        self._registry = registry
        self._max_tasks = _require_positive_int(max_tasks, label="max_tasks")
        self._result_timeout_s = _require_positive_float(
            result_timeout_s,
            label="result_timeout_s",
        )
        self._execution = execution
        self._clock = clock
        self._wall_clock = wall_clock
        self._uuid_factory = uuid_factory
        self._tasks: dict[str, TaskRecord] = {}
        self._requests: dict[str, str] = {}
        self._next_order = 0
        self._accepting = True

    @property
    def accepting(self) -> bool:
        """Return whether new task intents are currently admitted."""
        return self._accepting

    def stop_accepting(self) -> None:
        """Stop admitting new intents while preserving replay and queries."""
        self._accepting = False

    def submit(
        self, request: task_control_pb2.SubmitTaskRequest
    ) -> task_control_pb2.SubmitTaskResponse:
        """Validate, deduplicate, register, and schedule one task synchronously."""
        request_id = request.request_id
        task_type = request.task_type
        if not request_id.strip():
            raise TaskControlError(
                TaskControlReason.INVALID_REQUEST,
                "request_id must be a non-empty string",
            )
        if not task_type.strip():
            raise TaskControlError(
                TaskControlReason.INVALID_REQUEST,
                "task_type must be a non-empty string",
            )
        definition = self._registry.get(task_type)
        if definition is None:
            raise TaskControlError(
                TaskControlReason.UNKNOWN_TASK_TYPE,
                f"task_type {task_type!r} is not registered",
            )
        params = self._decode_params(request, definition)
        self._begin_operation()

        existing_task_id = self._requests.get(request_id)
        if existing_task_id is not None:
            existing = self._tasks[existing_task_id]
            if existing.task_type != task_type or existing.params != params:
                raise TaskControlError(
                    TaskControlReason.REQUEST_CONFLICT,
                    f"request_id {request_id!r} was already used with different task input",
                )
            return task_control_pb2.SubmitTaskResponse(task=self._task_info(existing))

        if not self._accepting:
            raise TaskControlError(
                TaskControlReason.SERVER_CLOSING,
                "task control is not accepting new task intents",
            )
        if len(self._tasks) >= self._max_tasks:
            raise TaskControlError(
                TaskControlReason.BUSY,
                f"task capacity {self._max_tasks} is exhausted",
            )

        raw_goal = self._invoke_plugin(definition, params)
        goal = self._copy_goal(definition, raw_goal)
        task_id = self._new_task_id()
        cast(_HeaderCarrier, goal).header.CopyFrom(common_task_pb2.TaskHeader(task_id=task_id))

        self._next_order += 1
        record = TaskRecord(
            task_id=task_id,
            request_id=request_id,
            task_type=task_type,
            params=params,
            status=task_pb2.TASK_STATUS_PENDING,
            revision=1,
            reason="",
            created_at=self._timestamp(),
            registration_order=self._next_order,
        )
        self._tasks[task_id] = record
        self._requests[request_id] = task_id
        self._start_execution(record, definition, goal)
        self._assert_consistent()
        return task_control_pb2.SubmitTaskResponse(task=self._task_info(record))

    def get(self, request: task_control_pb2.GetTaskRequest) -> task_control_pb2.GetTaskResponse:
        """Return one current TaskInfo snapshot without refreshing a result wait."""
        task_id = request.task_id
        if not task_id.strip():
            raise TaskControlError(
                TaskControlReason.INVALID_REQUEST,
                "task_id must be a non-empty string",
            )
        self._begin_operation()
        record = self._tasks.get(task_id)
        if record is None:
            raise TaskControlError(
                TaskControlReason.TASK_NOT_FOUND,
                f"task {task_id!r} was not found",
            )
        response = task_control_pb2.GetTaskResponse(task=self._task_info(record))
        self._assert_consistent()
        return response

    def list_tasks(
        self,
        request: task_control_pb2.ListTasksRequest,
    ) -> task_control_pb2.ListTasksResponse:
        """Return filtered summaries in reverse registration order."""
        self._begin_operation()
        records = sorted(
            self._tasks.values(),
            key=lambda record: record.registration_order,
            reverse=True,
        )
        if request.HasField("status"):
            records = [record for record in records if record.status == request.status]
        if request.HasField("task_type"):
            records = [record for record in records if record.task_type == request.task_type]
        if request.limit > 0:
            records = records[: request.limit]
        response = task_control_pb2.ListTasksResponse(
            tasks=[self._summary(record) for record in records]
        )
        self._assert_consistent()
        return response

    def list_task_types(
        self,
        request: task_control_pb2.ListTaskTypesRequest,
    ) -> task_control_pb2.ListTaskTypesResponse:
        """Return the registry's stable public task type descriptions."""
        del request
        self._begin_operation()
        return task_control_pb2.ListTaskTypesResponse(types=self._registry.task_type_infos())

    def _decode_params(
        self,
        request: task_control_pb2.SubmitTaskRequest,
        definition: TaskDefinition[Any, Any],
    ) -> message.Message:
        if not request.HasField("params"):
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                "SubmitTaskRequest.params is required",
            )
        expected_name = _descriptor_of(definition.params_type).full_name
        if request.params.TypeName() != expected_name:
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                f"params type {request.params.TypeName()!r} does not match {expected_name!r}",
            )
        decoded: message.Message = definition.params_type()
        try:
            unpacked = request.params.Unpack(decoded)
        except message.DecodeError:
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                "params Any payload could not be decoded",
            ) from None
        if not unpacked:
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                "params Any payload could not be unpacked as the registered type",
            )
        return decoded

    def _invoke_plugin(
        self,
        definition: TaskDefinition[Any, Any],
        params: message.Message,
    ) -> message.Message:
        plugin_params = definition.params_type()
        plugin_params.CopyFrom(params)
        try:
            raw_goal = definition.build_goal(plugin_params)
        except InvalidTaskParams as exc:
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                str(exc),
            ) from None
        except Exception as exc:
            raise TaskControlError(
                TaskControlReason.INTERNAL_ERROR,
                f"plugin {_plugin_name(definition)} failed: {type(exc).__name__}: {exc}",
            ) from exc
        expected_goal_type = definition.action_spec.goal_type
        if not isinstance(raw_goal, expected_goal_type):
            actual_name = type(raw_goal).__module__ + "." + type(raw_goal).__qualname__
            expected_name = (
                cast(type[message.Message], expected_goal_type).__module__
                + "."
                + cast(type[message.Message], expected_goal_type).__qualname__
            )
            raise TaskControlError(
                TaskControlReason.INTERNAL_ERROR,
                f"plugin {_plugin_name(definition)} returned {actual_name}, "
                f"expected {expected_name}",
            )
        return raw_goal

    @staticmethod
    def _copy_goal(
        definition: TaskDefinition[Any, Any],
        raw_goal: message.Message,
    ) -> message.Message:
        goal_type = cast(type[message.Message], definition.action_spec.goal_type)
        copied = goal_type()
        copied.CopyFrom(raw_goal)
        return copied

    def _new_task_id(self) -> str:
        generated = self._uuid_factory()
        task_id = str(generated)
        if task_id in self._tasks:
            raise TaskControlError(
                TaskControlReason.INTERNAL_ERROR,
                f"generated duplicate task_id {task_id!r}",
            )
        return task_id

    def _start_execution(
        self,
        record: TaskRecord,
        definition: TaskDefinition[Any, Any],
        goal: message.Message,
    ) -> None:
        coroutine: Coroutine[Any, Any, None] | None = None
        try:
            coroutine = self._execution(record.task_id, definition, goal)
            if not inspect.iscoroutine(coroutine):
                raise TypeError("execution must return a coroutine")
            record.execution_task = asyncio.create_task(coroutine)
        except Exception as exc:
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            self._remove_record(record)
            raise TaskControlError(
                TaskControlReason.INTERNAL_ERROR,
                f"failed to schedule task execution: {type(exc).__name__}: {exc}",
            ) from exc
        except BaseException:
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            self._remove_record(record)
            raise

    def _commit_stop(
        self,
        record: TaskRecord,
        status: task_pb2.TaskStatus,
        *,
        reason: str = "",
        result: message.Message | None = None,
        feedback: message.Message | None = None,
    ) -> bool:
        """Commit one terminal or UNKNOWN stop-tracking state synchronously."""
        if self._tasks.get(record.task_id) is not record or record.stopped_at is not None:
            return False
        if status not in _STOP_STATUSES:
            raise ValueError("task status must be terminal or UNKNOWN")
        now = self._now()
        record.status = status
        record.reason = reason
        record.revision += 1
        if result is not None:
            record.result = _copy_message(result)
        if feedback is not None:
            record.feedback = _copy_message(feedback)
        if status in _TERMINAL_STATUSES:
            record.finished_at = self._timestamp()
        record.stopped_at = now
        self._assert_consistent()
        return True

    def _begin_operation(self) -> float:
        now = self._now()
        self._purge_expired(now)
        self._assert_consistent()
        return now

    def _purge_expired(self, now: float) -> None:
        expired = [
            record
            for record in self._tasks.values()
            if record.stopped_at is not None and now >= record.stopped_at + self._result_timeout_s
        ]
        for record in expired:
            self._remove_record(record)

    def _remove_record(self, record: TaskRecord) -> None:
        if self._tasks.get(record.task_id) is not record:
            return
        del self._tasks[record.task_id]
        self._requests.pop(record.request_id, None)

    def _assert_consistent(self) -> None:
        if len(self._tasks) != len(self._requests):
            raise RuntimeError("task and request indexes have different sizes")
        for task_id, record in self._tasks.items():
            if self._requests.get(record.request_id) != task_id:
                raise RuntimeError(f"task {task_id!r} is missing its request index entry")
            if record.task_id != task_id or record.revision < 1:
                raise RuntimeError(f"task {task_id!r} has inconsistent record identity")

    def _now(self) -> float:
        result = float(self._clock())
        if not math.isfinite(result):
            raise ValueError("clock must return a finite monotonic value")
        return result

    def _timestamp(self) -> timestamp_pb2.Timestamp:
        seconds = float(self._wall_clock())
        if not math.isfinite(seconds):
            raise ValueError("wall_clock must return a finite number")
        stamp = timestamp_pb2.Timestamp()
        stamp.FromDatetime(datetime.fromtimestamp(seconds, tz=UTC))
        return stamp

    def _summary(self, record: TaskRecord) -> task_pb2.TaskSummary:
        summary = task_pb2.TaskSummary(
            task_id=record.task_id,
            task_type=record.task_type,
            status=record.status,
            revision=record.revision,
            reason=record.reason,
        )
        summary.created_at.CopyFrom(record.created_at)
        if record.started_at is not None:
            summary.started_at.CopyFrom(record.started_at)
        if record.finished_at is not None:
            summary.finished_at.CopyFrom(record.finished_at)
        if record.feedback is not None:
            summary.feedback.CopyFrom(_pack(record.feedback))
        return summary

    def _task_info(self, record: TaskRecord) -> task_pb2.TaskInfo:
        info = task_pb2.TaskInfo(
            summary=self._summary(record),
            params=_pack(record.params),
        )
        if record.result is not None:
            info.result.CopyFrom(_pack(record.result))
        return info


__all__ = [
    "TaskControlError",
    "TaskControlReason",
    "TaskExecution",
    "TaskManager",
]
