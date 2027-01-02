"""In-memory task registration and single-root Action tracking."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from google.protobuf import any_pb2, message, timestamp_pb2

from command_platform.common.v1 import task_pb2 as common_task_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_runtime import MetricsRegistry, SiteAdmissionGate
from command_platform_sdk import (
    ActionCallError,
    ActionResultTimeoutError,
    ActionUnknownGoalError,
    Outcome,
    SubmissionUnknown,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from task_control.models import ActionClientLike, GoalHandleLike, TaskRecord
from task_control.registry import TaskRegistry
from task_devkit import InvalidTaskParams, TaskDefinition

_DEFAULT_SUBMIT_TIMEOUT_S = 2.0
_DEFAULT_CANCEL_TIMEOUT_S = 2.0
_DEFAULT_RESULT_WAIT_TIMEOUT_S = 3600.0
_LOGGER = logging.getLogger(__name__)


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
_ACTIVE_STATUSES = frozenset(
    {
        task_pb2.TASK_STATUS_PENDING,
        task_pb2.TASK_STATUS_RUNNING,
        task_pb2.TASK_STATUS_CANCELING,
    }
)
_STOP_STATUSES = frozenset[int]({*_TERMINAL_STATUSES, task_pb2.TASK_STATUS_UNKNOWN})
_STATUS_NAMES = {
    task_pb2.TASK_STATUS_PENDING: "PENDING",
    task_pb2.TASK_STATUS_RUNNING: "RUNNING",
    task_pb2.TASK_STATUS_CANCELING: "CANCELING",
    task_pb2.TASK_STATUS_SUCCEEDED: "SUCCEEDED",
    task_pb2.TASK_STATUS_FAILED: "FAILED",
    task_pb2.TASK_STATUS_CANCELED: "CANCELED",
    task_pb2.TASK_STATUS_UNKNOWN: "UNKNOWN",
}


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
    """Own task records, root Action tracking, cancellation, and retention."""

    def __init__(
        self,
        registry: TaskRegistry,
        *,
        clients: Mapping[str, ActionClientLike],
        max_tasks: int,
        result_timeout_s: float,
        submit_timeout_s: float = _DEFAULT_SUBMIT_TIMEOUT_S,
        cancel_timeout_s: float = _DEFAULT_CANCEL_TIMEOUT_S,
        result_wait_timeout_s: float = _DEFAULT_RESULT_WAIT_TIMEOUT_S,
        publisher: Callable[[task_pb2.TaskSummary], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        uuid_factory: Callable[[], UUID] = uuid4,
        admission: SiteAdmissionGate | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        if not callable(wall_clock):
            raise TypeError("wall_clock must be callable")
        if not callable(uuid_factory):
            raise TypeError("uuid_factory must be callable")
        if publisher is not None and not callable(publisher):
            raise TypeError("publisher must be callable")
        self._registry = registry
        self._clients = self._validate_clients(registry, clients)
        self._max_tasks = _require_positive_int(max_tasks, label="max_tasks")
        self._result_timeout_s = _require_positive_float(
            result_timeout_s,
            label="result_timeout_s",
        )
        self._submit_timeout_s = _require_positive_float(
            submit_timeout_s,
            label="submit_timeout_s",
        )
        self._cancel_timeout_s = _require_positive_float(
            cancel_timeout_s,
            label="cancel_timeout_s",
        )
        self._result_wait_timeout_s = _require_positive_float(
            result_wait_timeout_s,
            label="result_wait_timeout_s",
        )
        self._publisher = publisher
        self._clock = clock
        self._wall_clock = wall_clock
        self._uuid_factory = uuid_factory
        self._admission = admission
        self._metrics = metrics
        self._tasks: dict[str, TaskRecord] = {}
        self._requests: dict[str, str] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._activity_changed = asyncio.Event()
        self._activity_changed.set()
        self._next_order = 0
        self._accepting = True
        self._refresh_activity_event()

    @staticmethod
    def _validate_clients(
        registry: TaskRegistry,
        clients: Mapping[str, ActionClientLike],
    ) -> dict[str, ActionClientLike]:
        expected = registry.action_specs
        if set(clients) != set(expected):
            missing = sorted(set(expected) - set(clients))
            extra = sorted(set(clients) - set(expected))
            raise ValueError(
                f"clients must exactly match registered Action UIDs; "
                f"missing={missing!r}, extra={extra!r}"
            )
        validated: dict[str, ActionClientLike] = {}
        for uid, spec in expected.items():
            client = clients[uid]
            actual_uid: object = getattr(client, "uid", None)
            actual_spec: object = getattr(client, "spec", None)
            if actual_uid != uid or actual_spec != spec:
                raise ValueError(f"client for Action UID {uid!r} does not match registry")
            validated[uid] = client
        return validated

    @property
    def accepting(self) -> bool:
        """Return whether new task intents are currently admitted."""
        return self._accepting and (self._admission is None or self._admission.accepting)

    def stop_accepting(self) -> None:
        """Stop admitting new intents while preserving replay and queries."""
        if self._accepting:
            _LOGGER.info(
                "task control stopped accepting new intents",
                extra={
                    "event": "task_control_stop_accepting",
                    "outcome": "closing",
                },
            )
        self._accepting = False

    @property
    def active_task_count(self) -> int:
        """Return the number of registered tasks still being tracked."""
        return sum(1 for record in self._tasks.values() if record.stopped_at is None)

    @property
    def retained_task_count(self) -> int:
        """Return the number of retained task records including stopped ones."""
        return len(self._tasks)

    @property
    def site_admission(self) -> SiteAdmissionGate | None:
        """Return the optional local site admission gate."""
        return self._admission

    async def wait_until_no_active(self) -> None:
        """Wait until no registered task remains under active tracking."""
        await self._activity_changed.wait()

    async def wait_for_background_tasks(self) -> None:
        """Wait until all manager-owned execution, wait, and cancel tasks exit."""
        while self._background_tasks:
            pending = [task for task in self._background_tasks if not task.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.sleep(0)

    def submit(
        self,
        request: task_control_pb2.SubmitTaskRequest,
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
                self._record_submission("conflict")
                _LOGGER.info(
                    "task request conflict",
                    extra={
                        "event": "task_request_conflict",
                        "request_id": request_id,
                        "task_id": existing.task_id,
                        "outcome": "conflict",
                    },
                )
                raise TaskControlError(
                    TaskControlReason.REQUEST_CONFLICT,
                    f"request_id {request_id!r} was already used with different task input",
                )
            self._record_submission("duplicate")
            _LOGGER.info(
                "task request deduplicated",
                extra={
                    "event": "task_duplicate",
                    "request_id": request_id,
                    "task_id": existing.task_id,
                    "outcome": "duplicate",
                },
            )
            return task_control_pb2.SubmitTaskResponse(task=self._task_info(existing))

        if not self._accepting:
            self._record_submission("closing")
            _LOGGER.info(
                "task intent rejected while closing",
                extra={
                    "event": "task_rejected",
                    "request_id": request_id,
                    "outcome": "closing",
                    "reason": TaskControlReason.SERVER_CLOSING.value,
                },
            )
            raise TaskControlError(
                TaskControlReason.SERVER_CLOSING,
                "task control is not accepting new task intents",
            )
        if self._admission is not None and not self._admission.accepting:
            self._record_submission("site_closing")
            snapshot = self._admission.snapshot
            reason = "SITE_NOT_READY" if snapshot is None else snapshot.reason
            _LOGGER.info(
                "task intent rejected by site admission",
                extra={
                    "event": "task_rejected",
                    "request_id": request_id,
                    "outcome": "site_closing",
                    "reason": reason,
                },
            )
            raise TaskControlError(
                TaskControlReason.SERVER_CLOSING,
                "task control is not accepting new task intents",
            )
        if len(self._tasks) >= self._max_tasks:
            self._record_submission("busy")
            _LOGGER.info(
                "task intent rejected at capacity",
                extra={
                    "event": "task_rejected",
                    "request_id": request_id,
                    "outcome": "busy",
                    "reason": TaskControlReason.BUSY.value,
                },
            )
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
        self._refresh_activity_event()
        self._start_execution(record, definition, goal)
        self._assert_consistent()
        self._publish(record)
        self._record_submission("registered")
        _LOGGER.info(
            "task intent registered",
            extra={
                "event": "task_registered",
                "request_id": request_id,
                "task_id": task_id,
                "outcome": "registered",
            },
        )
        return task_control_pb2.SubmitTaskResponse(task=self._task_info(record))

    def get(self, request: task_control_pb2.GetTaskRequest) -> task_control_pb2.GetTaskResponse:
        """Return one current TaskInfo snapshot; refresh only when explicitly requested."""
        task_id = request.task_id
        if request.request_id:
            if task_id or request.refresh_result or not request.request_id.strip():
                raise TaskControlError(
                    TaskControlReason.INVALID_REQUEST,
                    "request_id requires a non-blank value and excludes task_id and refresh_result",
                )
        elif not task_id.strip():
            raise TaskControlError(
                TaskControlReason.INVALID_REQUEST,
                "task_id must be a non-empty string",
            )
        self._begin_operation()
        if request.request_id:
            task_id = self._requests.get(request.request_id, "")
        record = self._tasks.get(task_id)
        if record is None:
            raise TaskControlError(
                TaskControlReason.TASK_NOT_FOUND,
                f"task for {task_id or request.request_id!r} was not found",
            )
        if request.refresh_result:
            self._maybe_refresh_result(record)
        response = task_control_pb2.GetTaskResponse(task=self._task_info(record))
        self._assert_consistent()
        return response

    def cancel(
        self,
        request: task_control_pb2.CancelTaskRequest,
    ) -> task_control_pb2.CancelTaskResponse:
        """Record one cooperative cancellation intent without waiting for stop."""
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
        self._request_cancel(record)
        response = task_control_pb2.CancelTaskResponse(task=self._task_info(record))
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
        expected_url = f"type.googleapis.com/{expected_name}"
        if request.params.type_url != expected_url:
            raise TaskControlError(
                TaskControlReason.INVALID_TASK_PARAMS,
                f"params Any type_url {request.params.type_url!r} must be {expected_url!r}",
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
        coroutine = self._execute(record, definition, goal)
        try:
            task = asyncio.create_task(coroutine)
        except Exception as exc:
            coroutine.close()
            self._remove_record(record)
            raise TaskControlError(
                TaskControlReason.INTERNAL_ERROR,
                f"failed to schedule task execution: {type(exc).__name__}: {exc}",
            ) from exc
        except BaseException:
            coroutine.close()
            self._remove_record(record)
            raise
        record.execution_task = task
        self._track_task(task)

    async def _execute(
        self,
        record: TaskRecord,
        definition: TaskDefinition[Any, Any],
        goal: message.Message,
    ) -> None:
        current = asyncio.current_task()
        try:
            if not self._is_tracking(record):
                return
            record.submission_started = True
            client = self._clients[definition.action_uid]

            def on_feedback(feedback: message.Message) -> None:
                self._on_feedback(record, feedback)

            try:
                handle = await client.send_goal(
                    goal,
                    feedback=on_feedback,
                    timeout=self._submit_timeout_s,
                )
            except SubmissionUnknown:
                _LOGGER.warning(
                    "task root submission result unknown",
                    extra={
                        "event": "task_submission_unknown",
                        "task_id": record.task_id,
                        "outcome": "unknown",
                        "reason": "SUBMISSION_UNKNOWN",
                    },
                )
                self._commit_stop(
                    record,
                    task_pb2.TASK_STATUS_UNKNOWN,
                    reason="SUBMISSION_UNKNOWN",
                )
                return
            except Exception:
                _LOGGER.warning(
                    "task root submission failed unknown",
                    extra={
                        "event": "task_submission_unknown",
                        "task_id": record.task_id,
                        "outcome": "unknown",
                        "reason": "SUBMISSION_UNKNOWN",
                    },
                )
                self._commit_stop(
                    record,
                    task_pb2.TASK_STATUS_UNKNOWN,
                    reason="SUBMISSION_UNKNOWN",
                )
                return

            if not self._is_tracking(record):
                return
            if not handle.accepted:
                _LOGGER.info(
                    "task root goal rejected",
                    extra={
                        "event": "task_goal_rejected",
                        "task_id": record.task_id,
                        "goal_id": str(handle.goal_id),
                        "outcome": "rejected",
                        "reason": handle.reason,
                    },
                )
                self._commit_stop(
                    record,
                    task_pb2.TASK_STATUS_FAILED,
                    reason=handle.reason,
                )
                return

            record.goal_handle = handle
            _LOGGER.info(
                "task root goal accepted",
                extra={
                    "event": "task_goal_accepted",
                    "task_id": record.task_id,
                    "goal_id": str(handle.goal_id),
                    "outcome": "accepted",
                },
            )
            record.started_at = self._timestamp()
            record.status = (
                task_pb2.TASK_STATUS_CANCELING
                if record.cancel_requested
                else task_pb2.TASK_STATUS_RUNNING
            )
            record.reason = ""
            record.revision += 1
            self._publish(record)
            self._schedule_result_wait(record, handle)
            if record.cancel_requested:
                self._schedule_cancel(record, handle)
        finally:
            if record.execution_task is current:
                record.execution_task = None

    def _on_feedback(self, record: TaskRecord, feedback: message.Message) -> None:
        if not self._is_tracking(record):
            return
        record.feedback = _copy_message(feedback)
        record.revision += 1
        self._publish(record)

    def _request_cancel(self, record: TaskRecord) -> None:
        if not self._is_tracking(record):
            return
        if not record.submission_started:
            record.cancel_requested = True
            self._commit_stop(
                record,
                task_pb2.TASK_STATUS_CANCELED,
                reason="CANCELED_BEFORE_SUBMIT",
            )
            return
        if not record.cancel_requested:
            record.cancel_requested = True
            record.status = task_pb2.TASK_STATUS_CANCELING
            record.revision += 1
            self._publish(record)
        handle = record.goal_handle
        if handle is not None and not record.cancel_attempted and record.cancel_task is None:
            self._schedule_cancel(record, handle)

    def _maybe_refresh_result(self, record: TaskRecord) -> None:
        if not self._is_tracking(record):
            return
        if record.status not in (
            task_pb2.TASK_STATUS_RUNNING,
            task_pb2.TASK_STATUS_CANCELING,
        ):
            return
        handle = record.goal_handle
        if handle is None or record.result_wait_task is not None:
            return
        self._schedule_result_wait(record, handle)

    def _schedule_result_wait(self, record: TaskRecord, handle: GoalHandleLike) -> bool:
        coroutine = self._wait_for_result(record, handle)
        try:
            task = asyncio.create_task(coroutine)
        except Exception:
            coroutine.close()
            return False
        record.result_wait_task = task
        self._track_task(task)
        return True

    async def _wait_for_result(self, record: TaskRecord, handle: GoalHandleLike) -> None:
        current = asyncio.current_task()
        try:
            try:
                outcome = await handle.result(timeout=self._result_wait_timeout_s)
            except ActionResultTimeoutError:
                self._record_result_wait_failure("timeout")
                self._set_reason(record, "RESULT_TIMEOUT")
                return
            except ActionUnknownGoalError:
                self._record_result_wait_failure("unavailable")
                self._commit_stop(
                    record,
                    task_pb2.TASK_STATUS_UNKNOWN,
                    reason="RESULT_UNAVAILABLE",
                )
                return
            except ActionCallError as exc:
                self._record_result_wait_failure("failed")
                self._set_reason(record, exc.reason or "RESULT_WAIT_FAILED")
                return
            except Exception:
                self._record_result_wait_failure("failed")
                self._set_reason(record, "RESULT_WAIT_FAILED")
                return
            if not self._is_tracking(record):
                return
            self._commit_outcome(record, outcome)
        finally:
            if record.result_wait_task is current:
                record.result_wait_task = None

    def _commit_outcome(self, record: TaskRecord, outcome: Outcome[Any]) -> None:
        result = outcome.result
        if result is not None and not isinstance(result, message.Message):
            self._commit_stop(
                record,
                task_pb2.TASK_STATUS_FAILED,
                reason="EXECUTION_ERROR",
                stop_reason=outcome.stop_reason,
            )
            return
        if outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED:
            if result is None:
                self._commit_stop(
                    record,
                    task_pb2.TASK_STATUS_FAILED,
                    reason="EXECUTION_ERROR",
                    stop_reason=outcome.stop_reason,
                )
                return
            status = task_pb2.TASK_STATUS_SUCCEEDED
        elif outcome.status == action_pb2.GOAL_STATUS_CANCELED:
            status = task_pb2.TASK_STATUS_CANCELED
        elif outcome.status == action_pb2.GOAL_STATUS_ABORTED:
            status = task_pb2.TASK_STATUS_FAILED
        else:
            self._commit_stop(
                record,
                task_pb2.TASK_STATUS_FAILED,
                reason="EXECUTION_ERROR",
                stop_reason=outcome.stop_reason,
            )
            return
        self._commit_stop(
            record,
            status,
            reason=outcome.reason,
            result=result,
            stop_reason=outcome.stop_reason,
        )

    def _schedule_cancel(self, record: TaskRecord, handle: GoalHandleLike) -> bool:
        coroutine = self._run_cancel(record, handle)
        try:
            task = asyncio.create_task(coroutine)
        except Exception:
            coroutine.close()
            record.cancel_attempted = False
            return False
        record.cancel_attempted = True
        record.cancel_task = task
        self._track_task(task)
        return True

    async def _run_cancel(self, record: TaskRecord, handle: GoalHandleLike) -> None:
        current = asyncio.current_task()
        try:
            if not self._is_tracking(record):
                return
            try:
                reply = await handle.cancel(timeout=self._cancel_timeout_s)
            except Exception:
                return
            if not self._is_tracking(record):
                return
            if reply.decision == action_pb2.CANCEL_DECISION_DENIED and record.cancel_requested:
                record.cancel_requested = False
                record.cancel_attempted = False
                record.status = task_pb2.TASK_STATUS_RUNNING
                record.revision += 1
                self._publish(record)
        finally:
            if record.cancel_task is current:
                record.cancel_task = None

    def _set_reason(self, record: TaskRecord, reason: str) -> bool:
        if not self._is_tracking(record) or record.reason == reason:
            return False
        record.reason = reason
        record.revision += 1
        self._publish(record)
        return True

    def _commit_stop(
        self,
        record: TaskRecord,
        status: task_pb2.TaskStatus,
        *,
        reason: str = "",
        result: message.Message | None = None,
        feedback: message.Message | None = None,
        stop_reason: str | None = None,
    ) -> bool:
        """Commit one terminal or UNKNOWN stop-tracking state synchronously."""
        if not self._is_tracking(record):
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
        if stop_reason is not None:
            record.stop_reason = stop_reason
        previous_goal_id = None if record.goal_handle is None else str(record.goal_handle.goal_id)
        record.stopped_at = now
        record.goal_handle = None
        record.result_wait_task = None
        record.cancel_task = None
        record.execution_task = None
        record.cancel_requested = False
        record.cancel_attempted = False
        self._refresh_activity_event()
        self._assert_consistent()
        self._publish(record)
        _LOGGER.info(
            "task tracking stopped",
            extra={
                "event": "task_terminal",
                "request_id": record.request_id,
                "task_id": record.task_id,
                "goal_id": previous_goal_id,
                "status": _STATUS_NAMES.get(record.status, str(record.status)),
                "outcome": _STATUS_NAMES.get(record.status, str(record.status)).lower(),
                "reason": record.reason,
            },
        )
        return True

    def _track_task(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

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
        self._refresh_activity_event()

    def _refresh_activity_event(self) -> None:
        active = self.active_task_count
        if self._metrics is not None:
            self._metrics.set(
                "command_platform_active_tasks",
                active,
                help="Tasks under active Task Control tracking",
            )
        if active == 0:
            self._activity_changed.set()
        else:
            self._activity_changed.clear()

    def _record_submission(self, outcome: str) -> None:
        if self._metrics is None:
            return
        self._metrics.inc(
            "command_platform_task_submissions_total",
            help="Task Control submission decisions by bounded outcome",
            labels={"outcome": outcome},
        )

    def _record_result_wait_failure(self, reason: str) -> None:
        if self._metrics is None:
            return
        self._metrics.inc(
            "command_platform_task_result_wait_failures_total",
            help="Task result wait interruptions by bounded reason",
            labels={"reason": reason},
        )

    def _assert_consistent(self) -> None:
        if len(self._tasks) != len(self._requests):
            raise RuntimeError("task and request indexes have different sizes")
        for task_id, record in self._tasks.items():
            if self._requests.get(record.request_id) != task_id:
                raise RuntimeError(f"task {task_id!r} is missing its request index entry")
            if record.task_id != task_id or record.revision < 1:
                raise RuntimeError(f"task {task_id!r} has inconsistent record identity")
            if record.status not in _ACTIVE_STATUSES and record.stopped_at is None:
                raise RuntimeError(f"task {task_id!r} has a stop status without stopped_at")

    def _is_tracking(self, record: TaskRecord) -> bool:
        return self._tasks.get(record.task_id) is record and record.stopped_at is None

    def _publish(self, record: TaskRecord) -> None:
        if self._publisher is None:
            return
        snapshot = self._summary(record)
        try:
            self._publisher(snapshot)
        except Exception:
            return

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
    "TaskManager",
]
