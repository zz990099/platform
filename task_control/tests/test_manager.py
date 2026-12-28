"""TaskManager registration, idempotency, capacity, query, and retention tests."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID

import pytest
from google.protobuf import any_pb2, message, timestamp_pb2

from command_platform.common.v1 import geometry_pb2
from command_platform.common.v1 import task_pb2 as common_task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.tasks.v1 import move_to_pb2, task_control_pb2, task_pb2
from command_platform_sdk import ActionSpec
from task_control import TaskControlError, TaskControlReason, TaskManager, TaskRegistry
from task_control.models import TaskRecord
from task_devkit import InvalidTaskParams, TaskDefinition

pytestmark = pytest.mark.unit

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


class _MoveTask(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    task_type = "move_to"
    display_name = "Move"
    description = "Move one device"
    params_type = move_to_pb2.MoveToParams
    action_uid = "navigation/navigate"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        goal = navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal


class _CopyTask(_MoveTask):
    task_type = "copy_move"
    display_name = "Copy move"
    description = "Second task type sharing the navigation action"


class _MutationTask(_MoveTask):
    task_type = "mutating"
    display_name = "Mutating"
    description = "Mutates input and writes a plugin header"

    def __init__(self) -> None:
        self.returned_goal: navigation_pb2.NavigateGoal | None = None

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        goal = navigation_pb2.NavigateGoal(
            header=common_task_pb2.TaskHeader(task_id="plugin-task"),
            device_id="PLUGIN-CHOSEN",
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        self.returned_goal = goal
        params.device_id = "MUTATED"
        params.target.local.x = 999.0
        return goal


class _InvalidTask(_MoveTask):
    task_type = "invalid_params"
    display_name = "Invalid"
    description = "Rejects valid-shaped parameters"

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        del params
        raise InvalidTaskParams("explicitly rejected")


class _CrashTask(_MoveTask):
    task_type = "crash"
    display_name = "Crash"
    description = "Raises an unexpected exception"

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        del params
        raise RuntimeError("plugin exploded")


class _WrongOutputTask(_MoveTask):
    task_type = "wrong_output"
    display_name = "Wrong output"
    description = "Returns the wrong message type"

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        del params
        return cast(navigation_pb2.NavigateGoal, move_to_pb2.MoveToParams())


@dataclass(frozen=True, slots=True)
class _EntryPoint:
    name: str
    value: str
    target: type[TaskDefinition[Any, Any]]

    def load(self) -> object:
        return self.target


@dataclass(slots=True)
class _Clock:
    monotonic_value: float = 100.0
    wall_value: float = 1_700_000_000.0

    def monotonic(self) -> float:
        return self.monotonic_value

    def wall(self) -> float:
        return self.wall_value


class _UuidSequence:
    def __init__(self) -> None:
        self._next = 0

    def __call__(self) -> UUID:
        self._next += 1
        return UUID(int=self._next)


def _new_calls() -> list[tuple[str, TaskDefinition[Any, Any], message.Message]]:
    return []


@dataclass(slots=True)
class _Recorder:
    calls: list[tuple[str, TaskDefinition[Any, Any], message.Message]] = field(
        default_factory=_new_calls
    )
    gate: asyncio.Event = field(default_factory=asyncio.Event)

    def __call__(
        self,
        task_id: str,
        definition: TaskDefinition[Any, Any],
        goal: message.Message,
    ) -> Coroutine[Any, Any, None]:
        self.calls.append((task_id, definition, goal))
        return self._wait()

    async def _wait(self) -> None:
        await self.gate.wait()


def _registry(
    *definitions: type[TaskDefinition[Any, Any]],
) -> TaskRegistry:
    entries = tuple(
        _EntryPoint(
            name=definition.task_type,
            value=f"test_manager:{definition.__name__}",
            target=definition,
        )
        for definition in definitions
    )
    return TaskRegistry.load(entry_points=entries)


def _params(
    *,
    device_id: str = "UAV-001",
    target_x: float = 20.0,
    speed_mps: float = 1.0,
) -> move_to_pb2.MoveToParams:
    return move_to_pb2.MoveToParams(
        device_id=device_id,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=target_x,
                y=35.0,
                z=0.0,
            )
        ),
        speed_mps=speed_mps,
    )


def _pack_with_prefix(params: message.Message, prefix: str = "type.googleapis.com") -> any_pb2.Any:
    packed = any_pb2.Any()
    packed.Pack(params)
    packed.type_url = f"{prefix}/{params.DESCRIPTOR.full_name}"
    return packed


def _submit_request(
    request_id: str,
    *,
    task_type: str = "move_to",
    params: move_to_pb2.MoveToParams | None = None,
    params_any: any_pb2.Any | None = None,
) -> task_control_pb2.SubmitTaskRequest:
    return task_control_pb2.SubmitTaskRequest(
        request_id=request_id,
        task_type=task_type,
        params=params_any if params_any is not None else _pack_with_prefix(params or _params()),
    )


def _record(manager: TaskManager, task_id: str) -> TaskRecord:
    return cast(dict[str, TaskRecord], cast(Any, manager)._tasks)[task_id]


def _stop(
    manager: TaskManager,
    record: TaskRecord,
    status: task_pb2.TaskStatus,
    *,
    reason: str = "",
    result: message.Message | None = None,
    feedback: message.Message | None = None,
) -> bool:
    return cast(
        bool,
        cast(Any, manager)._commit_stop(
            record,
            status,
            reason=reason,
            result=result,
            feedback=feedback,
        ),
    )


def _assert_reason(
    manager: TaskManager,
    request: task_control_pb2.SubmitTaskRequest,
    reason: TaskControlReason,
) -> TaskControlError:
    with pytest.raises(TaskControlError) as captured:
        manager.submit(request)
    assert captured.value.reason is reason
    return captured.value


@asynccontextmanager
async def _running_manager(
    *,
    definitions: tuple[type[TaskDefinition[Any, Any]], ...] = (_MoveTask, _CopyTask),
    max_tasks: int = 8,
    result_timeout_s: float = 10.0,
    clock: _Clock | None = None,
    uuids: _UuidSequence | None = None,
    execution: Any = None,
) -> AsyncGenerator[tuple[TaskManager, _Recorder, _Clock, _UuidSequence]]:
    recorder = _Recorder()
    resolved_clock = clock or _Clock()
    resolved_uuids = uuids or _UuidSequence()
    manager = TaskManager(
        _registry(*definitions),
        max_tasks=max_tasks,
        result_timeout_s=result_timeout_s,
        execution=recorder if execution is None else execution,
        clock=resolved_clock.monotonic,
        wall_clock=resolved_clock.wall,
        uuid_factory=resolved_uuids,
    )
    try:
        yield manager, recorder, resolved_clock, resolved_uuids
    finally:
        recorder.gate.set()
        tasks = [
            record.execution_task
            for record in cast(dict[str, TaskRecord], cast(Any, manager)._tasks).values()
            if record.execution_task is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _dummy_execution(
    task_id: str,
    definition: TaskDefinition[Any, Any],
    goal: message.Message,
) -> Coroutine[Any, Any, None]:
    del task_id, definition, goal
    return _completed()


async def _completed() -> None:
    return None


def test_task_manager_rejects_invalid_configuration() -> None:
    """Constructor validates positive limits, finite timeout, and callbacks."""
    registry = _registry(_MoveTask)
    invalid_max_tasks: tuple[object, ...] = (0, -1, True, "1")
    for value in invalid_max_tasks:
        with pytest.raises(ValueError, match="max_tasks"):
            TaskManager(
                registry,
                max_tasks=cast(Any, value),
                result_timeout_s=1.0,
                execution=_dummy_execution,
            )
    for value in (0, -1.0, math.nan, math.inf, True):
        with pytest.raises(ValueError, match="result_timeout_s"):
            TaskManager(
                registry,
                max_tasks=1,
                result_timeout_s=cast(Any, value),
                execution=_dummy_execution,
            )
    with pytest.raises(TypeError, match="execution"):
        TaskManager(
            registry,
            max_tasks=1,
            result_timeout_s=1.0,
            execution=cast(Any, None),
        )
    with pytest.raises(TypeError, match="clock"):
        TaskManager(
            registry,
            max_tasks=1,
            result_timeout_s=1.0,
            execution=_dummy_execution,
            clock=cast(Any, None),
        )
    with pytest.raises(TypeError, match="wall_clock"):
        TaskManager(
            registry,
            max_tasks=1,
            result_timeout_s=1.0,
            execution=_dummy_execution,
            wall_clock=cast(Any, None),
        )
    with pytest.raises(TypeError, match="uuid_factory"):
        TaskManager(
            registry,
            max_tasks=1,
            result_timeout_s=1.0,
            execution=_dummy_execution,
            uuid_factory=cast(Any, None),
        )


@pytest.mark.asyncio
async def test_submit_registers_pending_task_and_returns_independent_snapshots() -> None:
    """New tasks are PENDING with copied params, header, timestamps, and task handles."""
    async with _running_manager() as (manager, recorder, clock, _):
        response = manager.submit(_submit_request("req-1"))
        info = response.task
        task_id = info.summary.task_id
        assert task_id == str(UUID(int=1))
        assert info.summary.task_type == "move_to"
        assert info.summary.status == task_pb2.TASK_STATUS_PENDING
        assert info.summary.revision == 1
        assert info.summary.HasField("created_at")
        assert not info.summary.HasField("started_at")
        assert not info.summary.HasField("finished_at")
        assert not info.summary.HasField("feedback")
        assert info.HasField("params")
        assert not info.HasField("result")
        assert info.params.TypeName() == "command_platform.tasks.v1.MoveToParams"
        unpacked = move_to_pb2.MoveToParams()
        assert info.params.Unpack(unpacked)
        assert unpacked == _params()

        assert len(recorder.calls) == 1
        executed_task_id, definition, goal = recorder.calls[0]
        assert executed_task_id == task_id
        assert isinstance(definition, _MoveTask)
        assert isinstance(goal, navigation_pb2.NavigateGoal)
        assert goal.header.task_id == task_id
        assert goal.device_id == "UAV-001"
        record = _record(manager, task_id)
        assert record.execution_task is not None
        assert not record.execution_task.done()
        assert record.created_at == timestamp_pb2.Timestamp(seconds=int(clock.wall_value))

        fresh = manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task
        assert fresh == info
        info.summary.task_id = "mutated"
        info.params.value = b""
        assert manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task == fresh

        summaries = manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [summary.task_id for summary in summaries] == [task_id]
        assert not summaries[0].HasField("feedback")
        summaries[0].task_id = "changed"
        assert manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks[0].task_id == task_id


@pytest.mark.asyncio
async def test_idempotency_uses_decoded_params_not_any_bytes_and_replays_without_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same request/params reuse one task, while new request IDs create separate tasks."""
    async with _running_manager() as (manager, recorder, _, _):
        definition = cast(Any, manager)._registry.get("move_to")
        original_build = definition.build_goal
        build_calls = 0

        def counted_build(params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
            nonlocal build_calls
            build_calls += 1
            return cast(navigation_pb2.NavigateGoal, original_build(params))

        monkeypatch.setattr(definition, "build_goal", counted_build)
        first_request = _submit_request("same-request")
        second_any = _pack_with_prefix(_params(), prefix="example.invalid")
        second_request = _submit_request(
            "same-request",
            params_any=second_any,
        )
        assert first_request.params.SerializeToString() != second_request.params.SerializeToString()

        first = manager.submit(first_request).task
        second = manager.submit(second_request).task
        assert second == first
        assert build_calls == 1
        assert len(recorder.calls) == 1

        third = manager.submit(_submit_request("different-request")).task
        assert third.summary.task_id != first.summary.task_id
        assert build_calls == 2
        assert len(recorder.calls) == 2


@pytest.mark.asyncio
async def test_request_conflicts_preserve_original_record() -> None:
    """Same request_id with changed params or task type returns REQUEST_CONFLICT."""
    async with _running_manager() as (manager, recorder, _, _):
        first = manager.submit(_submit_request("req-conflict")).task
        changed_params = _submit_request(
            "req-conflict",
            params=_params(target_x=21.0),
        )
        with pytest.raises(TaskControlError) as changed_params_error:
            manager.submit(changed_params)
        assert changed_params_error.value.reason is TaskControlReason.REQUEST_CONFLICT

        changed_type = _submit_request("req-conflict", task_type="copy_move")
        with pytest.raises(TaskControlError) as changed_type_error:
            manager.submit(changed_type)
        assert changed_type_error.value.reason is TaskControlReason.REQUEST_CONFLICT

        assert len(recorder.calls) == 1
        current = manager.get(task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)).task
        assert current == first


@pytest.mark.asyncio
async def test_invalid_requests_and_plugin_failures_do_not_register_or_execute() -> None:
    """Rejected requests and plugin errors leave both indexes and downstream empty."""
    definitions = (
        _MoveTask,
        _InvalidTask,
        _CrashTask,
        _WrongOutputTask,
    )
    async with _running_manager(definitions=definitions) as (manager, recorder, _, _):
        _assert_reason(
            manager,
            _submit_request("   "),
            TaskControlReason.INVALID_REQUEST,
        )
        _assert_reason(
            manager,
            _submit_request("req", task_type="   "),
            TaskControlReason.INVALID_REQUEST,
        )
        _assert_reason(
            manager,
            _submit_request("req", task_type="unknown"),
            TaskControlReason.UNKNOWN_TASK_TYPE,
        )
        _assert_reason(
            manager,
            task_control_pb2.SubmitTaskRequest(request_id="req", task_type="move_to"),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        wrong_any = any_pb2.Any(
            type_url="type.googleapis.com/command_platform.common.v1.Position",
            value=b"",
        )
        _assert_reason(
            manager,
            _submit_request("req", params_any=wrong_any),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        invalid_bytes = any_pb2.Any(
            type_url="type.googleapis.com/command_platform.tasks.v1.MoveToParams",
            value=b"\xff",
        )
        _assert_reason(
            manager,
            _submit_request("req", params_any=invalid_bytes),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        no_slash_type = any_pb2.Any(
            type_url="command_platform.tasks.v1.MoveToParams",
            value=b"",
        )
        _assert_reason(
            manager,
            _submit_request("req", params_any=no_slash_type),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        _assert_reason(
            manager,
            _submit_request("req", task_type="invalid_params"),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        crash = _assert_reason(
            manager,
            _submit_request("req", task_type="crash"),
            TaskControlReason.INTERNAL_ERROR,
        )
        assert "plugin" in crash.detail and "_CrashTask" in crash.detail
        wrong_output = _assert_reason(
            manager,
            _submit_request("req", task_type="wrong_output"),
            TaskControlReason.INTERNAL_ERROR,
        )
        assert "_WrongOutputTask" in wrong_output.detail
        assert "MoveToParams" in wrong_output.detail
        assert cast(dict[str, TaskRecord], cast(Any, manager)._tasks) == {}
        assert cast(dict[str, str], cast(Any, manager)._requests) == {}
        assert recorder.calls == []


@pytest.mark.asyncio
async def test_plugin_gets_input_copy_and_task_manager_overwrites_header() -> None:
    """Plugin mutations do not alter stored params, returned header, or execution copy."""
    async with _running_manager(definitions=(_MoveTask, _MutationTask)) as (
        manager,
        recorder,
        _,
        _,
    ):
        response = manager.submit(_submit_request("mutating", task_type="mutating"))
        task_id = response.task.summary.task_id
        definition = cast(_MutationTask, cast(Any, manager)._registry.get("mutating"))
        assert definition.returned_goal is not None
        assert recorder.calls
        executed_goal = cast(navigation_pb2.NavigateGoal, recorder.calls[0][2])
        assert executed_goal.header.task_id == task_id
        assert executed_goal.device_id == "PLUGIN-CHOSEN"
        assert executed_goal.target.local.x == 20.0
        definition.returned_goal.device_id = "AFTER-RETURN"
        definition.returned_goal.target.local.x = 777.0
        assert executed_goal.device_id == "PLUGIN-CHOSEN"
        assert executed_goal.target.local.x == 20.0

        stored = move_to_pb2.MoveToParams()
        assert response.task.params.Unpack(stored)
        assert stored.device_id == "UAV-001"
        assert stored.target.local.x == 20.0
        replay = manager.submit(_submit_request("mutating", task_type="mutating"))
        assert replay.task.summary.task_id == task_id
        assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_scheduling_failures_rollback_tables_and_allow_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_task/callback failures leave no task/request entries or capacity usage."""
    async with _running_manager(max_tasks=1) as (manager, recorder, _, _):
        real_create_task = asyncio.create_task

        def failing_create_task(
            coro: Coroutine[Any, Any, None],
            *args: Any,
            **kwargs: Any,
        ) -> asyncio.Task[None]:
            del args, kwargs
            coro.close()
            raise RuntimeError("cannot schedule")

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", failing_create_task)
            with pytest.raises(TaskControlError) as captured:
                manager.submit(_submit_request("retry-me"))
        assert captured.value.reason is TaskControlReason.INTERNAL_ERROR
        assert cast(dict[str, TaskRecord], cast(Any, manager)._tasks) == {}
        assert cast(dict[str, str], cast(Any, manager)._requests) == {}
        assert len(recorder.calls) == 1

        retried = manager.submit(_submit_request("retry-me")).task
        assert retried.summary.task_id == str(UUID(int=2))
        assert len(recorder.calls) == 2
        assert asyncio.create_task is real_create_task

        def interrupt_create_task(
            coro: Coroutine[Any, Any, None],
            *args: Any,
            **kwargs: Any,
        ) -> asyncio.Task[None]:
            del args, kwargs
            raise KeyboardInterrupt

    async with _running_manager(max_tasks=1) as (manager, recorder, _, _):
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", interrupt_create_task)
            with pytest.raises(KeyboardInterrupt):
                manager.submit(_submit_request("interrupt-create"))
        assert cast(dict[str, TaskRecord], cast(Any, manager)._tasks) == {}
        assert len(recorder.calls) == 1

    def non_coroutine(
        task_id: str,
        definition: TaskDefinition[Any, Any],
        goal: message.Message,
    ) -> Coroutine[Any, Any, None]:
        del task_id, definition, goal
        return cast(Any, object())

    manager_bad = TaskManager(
        _registry(_MoveTask),
        max_tasks=1,
        result_timeout_s=10.0,
        execution=non_coroutine,
        clock=lambda: 100.0,
        wall_clock=lambda: 1_700_000_000.0,
        uuid_factory=_UuidSequence(),
    )
    with pytest.raises(TaskControlError) as bad_coro:
        manager_bad.submit(_submit_request("bad-coro"))
    assert bad_coro.value.reason is TaskControlReason.INTERNAL_ERROR
    assert cast(dict[str, TaskRecord], cast(Any, manager_bad)._tasks) == {}

    def raising_execution(
        task_id: str,
        definition: TaskDefinition[Any, Any],
        goal: message.Message,
    ) -> Coroutine[Any, Any, None]:
        del task_id, definition, goal
        raise KeyboardInterrupt

    manager_interrupt = TaskManager(
        _registry(_MoveTask),
        max_tasks=1,
        result_timeout_s=10.0,
        execution=raising_execution,
        clock=lambda: 100.0,
        wall_clock=lambda: 1_700_000_000.0,
        uuid_factory=_UuidSequence(),
    )
    with pytest.raises(KeyboardInterrupt):
        manager_interrupt.submit(_submit_request("interrupt"))
    assert cast(dict[str, TaskRecord], cast(Any, manager_interrupt)._tasks) == {}


@pytest.mark.asyncio
async def test_close_acceptance_allows_replay_and_queries_only() -> None:
    """Stopping admission preserves existing task replay/read but rejects new intent."""
    async with _running_manager() as (manager, recorder, _, _):
        first = manager.submit(_submit_request("existing")).task
        manager.stop_accepting()
        assert not manager.accepting
        assert manager.submit(_submit_request("existing")).task == first
        assert (
            manager.get(task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)).task
            == first
        )
        with pytest.raises(TaskControlError) as closed:
            manager.submit(_submit_request("new"))
        assert closed.value.reason is TaskControlReason.SERVER_CLOSING
        assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_capacity_counts_retained_records_and_replay_bypasses_limit() -> None:
    """Capacity checks new intents only, while replay still returns the original task."""
    async with _running_manager(max_tasks=2) as (manager, recorder, _, _):
        first = manager.submit(_submit_request("one")).task
        second = manager.submit(_submit_request("two")).task
        assert first.summary.task_id != second.summary.task_id
        with pytest.raises(TaskControlError) as busy:
            manager.submit(_submit_request("three"))
        assert busy.value.reason is TaskControlReason.BUSY
        assert manager.submit(_submit_request("one")).task == first
        assert len(recorder.calls) == 2


@pytest.mark.asyncio
async def test_get_list_filters_order_limit_and_snapshot_presence() -> None:
    """Queries use reverse registration order, intersection filters, and defensive copies."""
    async with _running_manager() as (manager, recorder, _, _):
        first = manager.submit(_submit_request("first")).task
        second = manager.submit(_submit_request("second", task_type="copy_move")).task
        third = manager.submit(_submit_request("third")).task
        first_record = _record(manager, first.summary.task_id)
        second_record = _record(manager, second.summary.task_id)
        first_record.started_at = timestamp_pb2.Timestamp(seconds=1_700_000_001)
        feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=2.5)
        result = navigation_pb2.NavigateResult(remaining_distance_m=0.0)
        assert _stop(
            manager,
            first_record,
            task_pb2.TASK_STATUS_SUCCEEDED,
            reason="done",
            feedback=feedback,
            result=result,
        )
        assert _stop(
            manager,
            second_record,
            task_pb2.TASK_STATUS_FAILED,
            reason="failed",
        )

        all_tasks = manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [item.task_id for item in all_tasks] == [
            third.summary.task_id,
            second.summary.task_id,
            first.summary.task_id,
        ]
        assert (
            manager.list_tasks(
                task_control_pb2.ListTasksRequest(status=task_pb2.TASK_STATUS_PENDING)
            )
            .tasks[0]
            .task_id
            == third.summary.task_id
        )
        assert (
            manager.list_tasks(task_control_pb2.ListTasksRequest(task_type="copy_move"))
            .tasks[0]
            .task_id
            == second.summary.task_id
        )
        assert (
            manager.list_tasks(
                task_control_pb2.ListTasksRequest(
                    status=task_pb2.TASK_STATUS_FAILED,
                    task_type="move_to",
                )
            ).tasks
            == []
        )
        limited = manager.list_tasks(task_control_pb2.ListTasksRequest(limit=2)).tasks
        assert [item.task_id for item in limited] == [
            third.summary.task_id,
            second.summary.task_id,
        ]
        assert all(
            task.task_id != first.summary.task_id
            for task in manager.list_tasks(task_control_pb2.ListTasksRequest(limit=1)).tasks
        )

        detail = manager.get(task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)).task
        assert detail.summary.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert detail.summary.revision == 2
        assert detail.summary.HasField("started_at")
        assert detail.summary.HasField("finished_at")
        assert detail.summary.HasField("feedback")
        assert detail.HasField("result")
        assert detail.summary.feedback.Unpack(navigation_pb2.NavigateFeedback())
        assert detail.result.Unpack(navigation_pb2.NavigateResult())
        assert all_tasks[2].reason == "done"
        assert not hasattr(all_tasks[0], "params")

        with pytest.raises(TaskControlError) as missing:
            manager.get(task_control_pb2.GetTaskRequest(task_id="missing"))
        assert missing.value.reason is TaskControlReason.TASK_NOT_FOUND
        with pytest.raises(TaskControlError) as blank:
            manager.get(task_control_pb2.GetTaskRequest(task_id=" "))
        assert blank.value.reason is TaskControlReason.INVALID_REQUEST

        types = manager.list_task_types(task_control_pb2.ListTaskTypesRequest()).types
        assert [item.task_type for item in types] == ["copy_move", "move_to"]
        assert len(recorder.calls) == 3


@pytest.mark.asyncio
async def test_retention_uses_monotonic_stop_time_and_reclaims_unknown_terminals() -> None:
    """Active records never expire; terminal/UNKNOWN records expire at the exact boundary."""
    async with _running_manager(
        max_tasks=3,
        result_timeout_s=10.0,
    ) as (manager, recorder, clock, _):
        active = manager.submit(_submit_request("active")).task
        unknown = manager.submit(_submit_request("unknown")).task
        terminal = manager.submit(_submit_request("terminal")).task
        unknown_record = _record(manager, unknown.summary.task_id)
        terminal_record = _record(manager, terminal.summary.task_id)
        execution_tasks = [
            record.execution_task
            for record in cast(dict[str, TaskRecord], cast(Any, manager)._tasks).values()
            if record.execution_task is not None
        ]
        recorder.gate.set()
        await asyncio.gather(*execution_tasks)
        assert _stop(manager, unknown_record, task_pb2.TASK_STATUS_UNKNOWN)
        assert _stop(manager, terminal_record, task_pb2.TASK_STATUS_SUCCEEDED)
        assert unknown_record.finished_at is None
        assert terminal_record.finished_at is not None

        clock.wall_value += 1_000_000.0
        clock.monotonic_value = 109.999
        retained = {
            summary.task_id: summary
            for summary in manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        }
        assert len(retained) == 3
        assert retained[unknown.summary.task_id].status == task_pb2.TASK_STATUS_UNKNOWN
        assert not retained[unknown.summary.task_id].HasField("finished_at")
        assert retained[terminal.summary.task_id].HasField("finished_at")
        assert not _stop(manager, unknown_record, task_pb2.TASK_STATUS_SUCCEEDED)

        clock.monotonic_value = 110.0
        assert [
            item.task_type
            for item in manager.list_task_types(task_control_pb2.ListTaskTypesRequest()).types
        ] == ["copy_move", "move_to"]
        remaining = manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [item.task_id for item in remaining] == [active.summary.task_id]
        assert cast(dict[str, str], cast(Any, manager)._requests) == {
            "active": active.summary.task_id
        }
        with pytest.raises(TaskControlError) as expired:
            manager.get(task_control_pb2.GetTaskRequest(task_id=unknown.summary.task_id))
        assert expired.value.reason is TaskControlReason.TASK_NOT_FOUND
        assert not _stop(manager, unknown_record, task_pb2.TASK_STATUS_FAILED)
        cast(Any, manager)._remove_record(unknown_record)
        assert len(recorder.calls) == 3

        reused = manager.submit(_submit_request("unknown")).task
        assert reused.summary.task_id != unknown.summary.task_id
        assert reused.summary.status == task_pb2.TASK_STATUS_PENDING


@pytest.mark.asyncio
async def test_commit_stop_rejects_nonstop_status_and_is_idempotent() -> None:
    """Invalid stop states fail; a second stop commit cannot change the first one."""
    async with _running_manager() as (manager, _, _, _):
        task = manager.submit(_submit_request("stop")).task
        record = _record(manager, task.summary.task_id)
        with pytest.raises(ValueError, match="terminal or UNKNOWN"):
            _stop(manager, record, task_pb2.TASK_STATUS_RUNNING)
        assert _stop(manager, record, task_pb2.TASK_STATUS_UNKNOWN, reason="lost")
        revision = record.revision
        assert not _stop(manager, record, task_pb2.TASK_STATUS_SUCCEEDED)
        assert record.revision == revision
        assert record.reason == "lost"


@pytest.mark.asyncio
async def test_duplicate_generated_task_id_is_rejected_without_registration() -> None:
    """A UUID factory collision fails before a second task is registered."""
    fixed = UUID(int=1)
    async with _running_manager(uuids=cast(Any, lambda: fixed)) as (
        manager,
        recorder,
        _,
        _,
    ):
        manager.submit(_submit_request("one"))
        with pytest.raises(TaskControlError) as duplicate:
            manager.submit(_submit_request("two"))
        assert duplicate.value.reason is TaskControlReason.INTERNAL_ERROR
        assert len(cast(dict[str, TaskRecord], cast(Any, manager)._tasks)) == 1
        assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_consistency_violations_are_detected_on_reads_and_cleanup() -> None:
    """Corrupted task/request indexes fail loudly on the next operation."""
    async with _running_manager() as (manager, _, _, _):
        task = manager.submit(_submit_request("corrupt")).task
        task_id = task.summary.task_id
        state = cast(Any, manager)
        state._requests["ghost"] = "ghost"
        with pytest.raises(RuntimeError, match="different sizes"):
            manager.get(task_control_pb2.GetTaskRequest(task_id=task_id))
        state._requests.pop("ghost")
        state._requests["corrupt"] = "other-task"
        with pytest.raises(RuntimeError, match="missing its request index entry"):
            manager.list_tasks(task_control_pb2.ListTasksRequest())
        state._requests["corrupt"] = task_id
        _record(manager, task_id).revision = 0
        with pytest.raises(RuntimeError, match="inconsistent record identity"):
            manager.get(task_control_pb2.GetTaskRequest(task_id=task_id))


@pytest.mark.asyncio
async def test_invalid_clock_values_fail_without_registration() -> None:
    """Non-finite clock values are rejected rather than poisoning retention."""
    async with _running_manager(clock=_Clock(monotonic_value=math.nan)) as (manager, _, _, _):
        with pytest.raises(ValueError, match="clock must return a finite"):
            manager.get(task_control_pb2.GetTaskRequest(task_id="missing"))
    async with _running_manager(clock=_Clock(wall_value=math.inf)) as (manager, _, _, _):
        with pytest.raises(ValueError, match="wall_clock must return a finite"):
            manager.submit(_submit_request("bad-wall"))
        assert cast(dict[str, TaskRecord], cast(Any, manager)._tasks) == {}
