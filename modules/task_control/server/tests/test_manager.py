"""TaskManager registration, root Action tracking, cancellation, and refresh tests."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import pytest
from google.protobuf import any_pb2, message, timestamp_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.common.v1 import task_pb2 as common_task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_runtime import (
    MetricsRegistry,
    SiteAdmissionGate,
    SiteAdmissionSnapshot,
    SiteState,
)
from command_platform_sdk import (
    ActionCallError,
    ActionCancelTimeoutError,
    ActionResultTimeoutError,
    ActionSpec,
    ActionUnavailableError,
    ActionUnknownGoalError,
    Outcome,
    SubmissionUnknown,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from task_control import TaskControlError, TaskControlReason, TaskManager, TaskRegistry
from task_control.models import ActionClientLike, GoalHandleLike, TaskRecord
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


@dataclass(eq=False, slots=True)
class _SendCall:
    goal: message.Message
    feedback: Callable[[message.Message], None] | None
    timeout: float
    future: asyncio.Future[GoalHandleLike]

    def complete(self, handle: GoalHandleLike) -> None:
        if not self.future.done():
            self.future.set_result(handle)

    def fail(self, error: BaseException) -> None:
        if not self.future.done():
            self.future.set_exception(error)


@dataclass(eq=False, slots=True)
class _ResultCall:
    timeout: float
    future: asyncio.Future[Outcome[Any]]

    def complete(self, outcome: Outcome[Any]) -> None:
        if not self.future.done():
            self.future.set_result(outcome)

    def fail(self, error: BaseException) -> None:
        if not self.future.done():
            self.future.set_exception(error)


@dataclass(eq=False, slots=True)
class _CancelCall:
    timeout: float
    future: asyncio.Future[action_pb2.CancelReply]

    def complete(self, reply: action_pb2.CancelReply) -> None:
        if not self.future.done():
            self.future.set_result(reply)

    def fail(self, error: BaseException) -> None:
        if not self.future.done():
            self.future.set_exception(error)


class _FakeHandle:
    """Controllable accepted/rejected Goal handle with explicit call barriers."""

    def __init__(
        self,
        *,
        accepted: bool = True,
        decision: action_pb2.SubmitDecision = action_pb2.SUBMIT_DECISION_ACCEPTED,
        reason: str = "",
        goal_id: UUID | None = None,
    ) -> None:
        self.accepted = accepted
        self.decision = decision
        self.reason = reason
        self.goal_id = goal_id or UUID(int=10_000)
        self.result_calls: list[_ResultCall] = []
        self.cancel_calls: list[_CancelCall] = []
        self._result_condition = asyncio.Condition()
        self._cancel_condition = asyncio.Condition()

    async def result(self, *, timeout: float) -> Outcome[Any]:
        future: asyncio.Future[Outcome[Any]] = asyncio.get_running_loop().create_future()
        call = _ResultCall(timeout=timeout, future=future)
        async with self._result_condition:
            self.result_calls.append(call)
            self._result_condition.notify_all()
        return await future

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        future: asyncio.Future[action_pb2.CancelReply] = asyncio.get_running_loop().create_future()
        call = _CancelCall(timeout=timeout, future=future)
        async with self._cancel_condition:
            self.cancel_calls.append(call)
            self._cancel_condition.notify_all()
        return await future

    async def wait_for_result_call(self, index: int = 0) -> _ResultCall:
        async with self._result_condition:
            await self._result_condition.wait_for(lambda: len(self.result_calls) > index)
        return self.result_calls[index]

    async def wait_for_cancel_call(self, index: int = 0) -> _CancelCall:
        async with self._cancel_condition:
            await self._cancel_condition.wait_for(lambda: len(self.cancel_calls) > index)
        return self.cancel_calls[index]


class _FakeActionClient:
    """One controllable ActionClient implementation keyed by UID and ActionSpec."""

    def __init__(
        self,
        *,
        uid: str,
        spec: ActionSpec[Any, Any, Any],
    ) -> None:
        self.uid = uid
        self.spec = spec
        self.send_calls: list[_SendCall] = []
        self._send_condition = asyncio.Condition()

    async def send_goal(
        self,
        goal: message.Message,
        *,
        feedback: Callable[[message.Message], None] | None = None,
        timeout: float,
    ) -> GoalHandleLike:
        future: asyncio.Future[GoalHandleLike] = asyncio.get_running_loop().create_future()
        call = _SendCall(goal=goal, feedback=feedback, timeout=timeout, future=future)
        async with self._send_condition:
            self.send_calls.append(call)
            self._send_condition.notify_all()
        return await future

    async def wait_for_send_call(self, index: int = 0) -> _SendCall:
        async with self._send_condition:
            await self._send_condition.wait_for(lambda: len(self.send_calls) > index)
        return self.send_calls[index]

    def cancel_pending(self) -> None:
        for call in self.send_calls:
            call.future.cancel()


class _Publisher:
    def __init__(self, *, fail_on_revisions: set[int] | None = None) -> None:
        self.snapshots: list[task_pb2.TaskSummary] = []
        self.fail_on_revisions: set[int] = set() if fail_on_revisions is None else fail_on_revisions

    def __call__(self, summary: task_pb2.TaskSummary) -> None:
        self.snapshots.append(summary)
        if summary.revision in self.fail_on_revisions:
            raise RuntimeError("publisher failed")


@dataclass(slots=True)
class _Harness:
    manager: TaskManager
    registry: TaskRegistry
    clients: dict[str, _FakeActionClient]
    client: _FakeActionClient
    clock: _Clock
    uuids: _UuidSequence
    publisher: _Publisher | None

    @property
    def background_tasks(self) -> set[asyncio.Task[None]]:
        return cast(
            set[asyncio.Task[None]],
            cast(Any, self.manager)._background_tasks,
        )

    async def idle(self) -> None:
        while self.background_tasks:
            pending = [task for task in self.background_tasks if not task.done()]
            if pending:
                await asyncio.gather(*pending)
            await asyncio.sleep(0)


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


def _valid_clients(registry: TaskRegistry) -> dict[str, _FakeActionClient]:
    return {
        uid: _FakeActionClient(uid=uid, spec=spec) for uid, spec in registry.action_specs.items()
    }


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


def _require_task(task: asyncio.Task[None] | None) -> asyncio.Task[None]:
    if task is None:
        raise AssertionError("expected a pending asyncio task")
    return task


def _stop(
    manager: TaskManager,
    record: TaskRecord,
    status: task_pb2.TaskStatus,
    *,
    reason: str = "",
    result: message.Message | None = None,
    feedback: message.Message | None = None,
    stop_reason: str | None = None,
) -> bool:
    return cast(
        bool,
        cast(Any, manager)._commit_stop(
            record,
            status,
            reason=reason,
            result=result,
            feedback=feedback,
            stop_reason=stop_reason,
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


def _accepted_outcome(
    *,
    remaining_distance_m: float = 0.0,
    stop_reason: str | None = None,
) -> Outcome[navigation_pb2.NavigateResult]:
    return Outcome.succeeded(
        navigation_pb2.NavigateResult(remaining_distance_m=remaining_distance_m),
        stop_reason=stop_reason,
    )


@asynccontextmanager
async def _running_manager(
    *,
    definitions: tuple[type[TaskDefinition[Any, Any]], ...] = (_MoveTask, _CopyTask),
    max_tasks: int = 8,
    result_timeout_s: float = 10.0,
    submit_timeout_s: float = 2.0,
    cancel_timeout_s: float = 2.0,
    result_wait_timeout_s: float = 3600.0,
    publisher: _Publisher | None = None,
    clock: _Clock | None = None,
    uuids: _UuidSequence | None = None,
    admission: SiteAdmissionGate | None = None,
    metrics: MetricsRegistry | None = None,
) -> AsyncGenerator[_Harness, None]:
    registry = _registry(*definitions)
    clients = _valid_clients(registry)
    resolved_clock = clock or _Clock()
    resolved_uuids = uuids or _UuidSequence()
    manager = TaskManager(
        registry,
        clients=cast(Mapping[str, ActionClientLike], clients),
        max_tasks=max_tasks,
        result_timeout_s=result_timeout_s,
        submit_timeout_s=submit_timeout_s,
        cancel_timeout_s=cancel_timeout_s,
        result_wait_timeout_s=result_wait_timeout_s,
        publisher=publisher,
        clock=resolved_clock.monotonic,
        wall_clock=resolved_clock.wall,
        uuid_factory=resolved_uuids,
        admission=admission,
        metrics=metrics,
    )
    harness = _Harness(
        manager=manager,
        registry=registry,
        clients=clients,
        client=next(iter(clients.values())),
        clock=resolved_clock,
        uuids=resolved_uuids,
        publisher=publisher,
    )
    try:
        yield harness
    finally:
        for client in clients.values():
            client.cancel_pending()
        for task in list(harness.background_tasks):
            if not task.done():
                task.cancel()
        while harness.background_tasks:
            await asyncio.gather(*list(harness.background_tasks), return_exceptions=True)
            await asyncio.sleep(0)


def test_task_manager_rejects_invalid_configuration() -> None:
    """Constructor validates limits, timeouts, callbacks, and exact client wiring."""
    registry = _registry(_MoveTask)
    clients = _valid_clients(registry)
    valid_clients = cast(Mapping[str, ActionClientLike], clients)

    for value in (0, -1, True, "1"):
        with pytest.raises(ValueError, match="max_tasks"):
            TaskManager(
                registry,
                clients=valid_clients,
                max_tasks=cast(Any, value),
                result_timeout_s=1.0,
            )
    for field_name in (
        "result_timeout_s",
        "submit_timeout_s",
        "cancel_timeout_s",
        "result_wait_timeout_s",
    ):
        for value in (0, -1.0, math.nan, math.inf, True):
            kwargs: dict[str, Any] = {
                "clients": valid_clients,
                "max_tasks": 1,
                "result_timeout_s": 1.0,
            }
            kwargs[field_name] = value
            with pytest.raises(ValueError, match=field_name):
                TaskManager(registry, **kwargs)
    for callback_name in ("clock", "wall_clock", "uuid_factory"):
        kwargs = {
            "clients": valid_clients,
            "max_tasks": 1,
            "result_timeout_s": 1.0,
            callback_name: cast(Any, None),
        }
        with pytest.raises(TypeError, match=callback_name):
            TaskManager(registry, **kwargs)
    with pytest.raises(TypeError, match="publisher"):
        TaskManager(
            registry,
            clients=valid_clients,
            max_tasks=1,
            result_timeout_s=1.0,
            publisher=cast(Any, 1),
        )

    with pytest.raises(ValueError, match="missing"):
        TaskManager(registry, clients={}, max_tasks=1, result_timeout_s=1.0)
    extra = _FakeActionClient(uid="extra/action", spec=cast(Any, NAVIGATE_SPEC))
    with pytest.raises(ValueError, match="extra"):
        TaskManager(
            registry,
            clients=cast(
                Mapping[str, ActionClientLike],
                {"navigation/navigate": clients["navigation/navigate"], "extra/action": extra},
            ),
            max_tasks=1,
            result_timeout_s=1.0,
        )
    bad_uid = _FakeActionClient(uid="wrong/action", spec=cast(Any, NAVIGATE_SPEC))
    with pytest.raises(ValueError, match="does not match registry"):
        TaskManager(
            registry,
            clients=cast(
                Mapping[str, ActionClientLike],
                {"navigation/navigate": bad_uid},
            ),
            max_tasks=1,
            result_timeout_s=1.0,
        )
    bad_spec = _FakeActionClient(uid="navigation/navigate", spec=cast(Any, object()))
    with pytest.raises(ValueError, match="does not match registry"):
        TaskManager(
            registry,
            clients=cast(
                Mapping[str, ActionClientLike],
                {"navigation/navigate": bad_spec},
            ),
            max_tasks=1,
            result_timeout_s=1.0,
        )


@pytest.mark.asyncio
async def test_submit_registers_pending_task_and_returns_independent_snapshots() -> None:
    """New tasks are PENDING with copied params, header, timestamps, and task handles."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("req-1"))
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
        assert info.params.TypeName() == "command_platform.builtin_tasks.v1.MoveToParams"
        unpacked = move_to_pb2.MoveToParams()
        assert info.params.Unpack(unpacked)
        assert unpacked == _params()

        send_call = await harness.client.wait_for_send_call(0)
        assert isinstance(send_call.goal, navigation_pb2.NavigateGoal)
        assert send_call.goal.header.task_id == task_id
        assert send_call.goal.device_id == "UAV-001"
        assert send_call.timeout == 2.0
        assert send_call.feedback is not None
        record = _record(harness.manager, task_id)
        assert record.execution_task is not None
        assert not record.execution_task.done()
        assert record.created_at == timestamp_pb2.Timestamp(seconds=int(harness.clock.wall_value))

        fresh = harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task
        assert fresh == info
        info.summary.task_id = "mutated"
        info.params.value = b""
        assert harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task == fresh

        summaries = harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [summary.task_id for summary in summaries] == [task_id]
        assert not summaries[0].HasField("feedback")
        summaries[0].task_id = "changed"
        assert (
            harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks[0].task_id
            == task_id
        )


@pytest.mark.asyncio
async def test_shared_action_uid_reuses_one_client() -> None:
    """Different task definitions with the same Action UID share one injected client."""
    async with _running_manager() as harness:
        first = harness.manager.submit(_submit_request("shared-1")).task
        second = harness.manager.submit(_submit_request("shared-2", task_type="copy_move")).task
        first_call = await harness.client.wait_for_send_call(0)
        second_call = await harness.client.wait_for_send_call(1)
        assert list(harness.clients) == ["navigation/navigate"]
        assert cast(navigation_pb2.NavigateGoal, first_call.goal).header.task_id == (
            first.summary.task_id
        )
        assert cast(navigation_pb2.NavigateGoal, second_call.goal).header.task_id == (
            second.summary.task_id
        )


@pytest.mark.asyncio
async def test_idempotency_uses_decoded_params_not_any_bytes_and_replays_without_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same request/params reuse one task, while new request IDs create separate tasks."""
    async with _running_manager() as harness:
        definition = cast(Any, harness.manager)._registry.get("move_to")
        original_build = definition.build_goal
        build_calls = 0

        def counted_build(params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
            nonlocal build_calls
            build_calls += 1
            return cast(navigation_pb2.NavigateGoal, original_build(params))

        monkeypatch.setattr(definition, "build_goal", counted_build)
        first_request = _submit_request("same-request")
        params = _params()
        reordered_value = (
            move_to_pb2.MoveToParams(target=params.target).SerializeToString()
            + move_to_pb2.MoveToParams(speed_mps=params.speed_mps).SerializeToString()
            + move_to_pb2.MoveToParams(device_id=params.device_id).SerializeToString()
        )
        second_request = _submit_request(
            "same-request",
            params_any=any_pb2.Any(
                type_url=("type.googleapis.com/command_platform.builtin_tasks.v1.MoveToParams"),
                value=reordered_value,
            ),
        )
        assert first_request.params.SerializeToString() != second_request.params.SerializeToString()

        first = harness.manager.submit(first_request).task
        second = harness.manager.submit(second_request).task
        assert second == first
        assert build_calls == 1
        await harness.client.wait_for_send_call(0)
        assert len(harness.client.send_calls) == 1

        third = harness.manager.submit(_submit_request("different-request")).task
        assert third.summary.task_id != first.summary.task_id
        assert build_calls == 2
        await harness.client.wait_for_send_call(1)
        assert len(harness.client.send_calls) == 2


@pytest.mark.asyncio
async def test_request_conflicts_preserve_original_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same request_id with changed params or task type returns REQUEST_CONFLICT."""
    async with _running_manager() as harness:
        definition = cast(Any, harness.manager)._registry.get("move_to")
        original_build = definition.build_goal
        build_calls = 0

        def counted_build(params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
            nonlocal build_calls
            build_calls += 1
            return cast(navigation_pb2.NavigateGoal, original_build(params))

        monkeypatch.setattr(definition, "build_goal", counted_build)
        first = harness.manager.submit(_submit_request("req-conflict")).task
        changed_params = _submit_request(
            "req-conflict",
            params=_params(target_x=21.0),
        )
        with pytest.raises(TaskControlError) as changed_params_error:
            harness.manager.submit(changed_params)
        assert changed_params_error.value.reason is TaskControlReason.REQUEST_CONFLICT

        changed_type = _submit_request("req-conflict", task_type="copy_move")
        with pytest.raises(TaskControlError) as changed_type_error:
            harness.manager.submit(changed_type)
        assert changed_type_error.value.reason is TaskControlReason.REQUEST_CONFLICT

        await harness.client.wait_for_send_call(0)
        assert len(harness.client.send_calls) == 1
        assert build_calls == 1
        current = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)
        ).task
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
    async with _running_manager(definitions=definitions) as harness:
        _assert_reason(
            harness.manager,
            _submit_request("   "),
            TaskControlReason.INVALID_REQUEST,
        )
        _assert_reason(
            harness.manager,
            _submit_request("req", task_type="   "),
            TaskControlReason.INVALID_REQUEST,
        )
        _assert_reason(
            harness.manager,
            _submit_request("req", task_type="unknown"),
            TaskControlReason.UNKNOWN_TASK_TYPE,
        )
        _assert_reason(
            harness.manager,
            task_control_pb2.SubmitTaskRequest(request_id="req", task_type="move_to"),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        wrong_any = any_pb2.Any(
            type_url="type.googleapis.com/command_platform.common.v1.Position",
            value=b"",
        )
        _assert_reason(
            harness.manager,
            _submit_request("req", params_any=wrong_any),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        invalid_bytes = any_pb2.Any(
            type_url="type.googleapis.com/command_platform.builtin_tasks.v1.MoveToParams",
            value=b"\xff",
        )
        _assert_reason(
            harness.manager,
            _submit_request("req", params_any=invalid_bytes),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        no_slash_type = any_pb2.Any(
            type_url="command_platform.builtin_tasks.v1.MoveToParams",
            value=b"",
        )
        _assert_reason(
            harness.manager,
            _submit_request("req", params_any=no_slash_type),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        for invalid_url in (
            "https://example.invalid/command_platform.builtin_tasks.v1.MoveToParams",
            "type.googleapis.com.command_platform.builtin_tasks.v1.MoveToParams",
            "/command_platform.builtin_tasks.v1.MoveToParams",
            "",
        ):
            _assert_reason(
                harness.manager,
                _submit_request(
                    "req",
                    params_any=any_pb2.Any(type_url=invalid_url, value=b""),
                ),
                TaskControlReason.INVALID_TASK_PARAMS,
            )
        _assert_reason(
            harness.manager,
            _submit_request("req", task_type="invalid_params"),
            TaskControlReason.INVALID_TASK_PARAMS,
        )
        crash = _assert_reason(
            harness.manager,
            _submit_request("req", task_type="crash"),
            TaskControlReason.INTERNAL_ERROR,
        )
        assert "plugin" in crash.detail and "_CrashTask" in crash.detail
        wrong_output = _assert_reason(
            harness.manager,
            _submit_request("req", task_type="wrong_output"),
            TaskControlReason.INTERNAL_ERROR,
        )
        assert "_WrongOutputTask" in wrong_output.detail
        assert "MoveToParams" in wrong_output.detail
        assert cast(dict[str, TaskRecord], cast(Any, harness.manager)._tasks) == {}
        assert cast(dict[str, str], cast(Any, harness.manager)._requests) == {}
        assert harness.client.send_calls == []
        assert harness.background_tasks == set()


@pytest.mark.asyncio
async def test_plugin_gets_input_copy_and_task_manager_overwrites_header() -> None:
    """Plugin mutations do not alter stored params, returned header, or execution copy."""
    async with _running_manager(definitions=(_MoveTask, _MutationTask)) as harness:
        response = harness.manager.submit(_submit_request("mutating", task_type="mutating"))
        task_id = response.task.summary.task_id
        definition = cast(_MutationTask, cast(Any, harness.manager)._registry.get("mutating"))
        assert definition.returned_goal is not None
        send_call = await harness.client.wait_for_send_call(0)
        executed_goal = cast(navigation_pb2.NavigateGoal, send_call.goal)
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
        replay = harness.manager.submit(_submit_request("mutating", task_type="mutating"))
        assert replay.task.summary.task_id == task_id
        assert len(harness.client.send_calls) == 1


@pytest.mark.asyncio
async def test_scheduling_failures_rollback_tables_and_allow_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_task failures leave no task/request entries or capacity usage."""
    async with _running_manager(max_tasks=1) as harness:
        real_create_task = asyncio.create_task

        def failing_create_task(
            coro: Any,
            *args: Any,
            **kwargs: Any,
        ) -> asyncio.Task[None]:
            del args, kwargs
            coro.close()
            raise RuntimeError("cannot schedule")

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", failing_create_task)
            with pytest.raises(TaskControlError) as captured:
                harness.manager.submit(_submit_request("retry-me"))
        assert captured.value.reason is TaskControlReason.INTERNAL_ERROR
        assert cast(dict[str, TaskRecord], cast(Any, harness.manager)._tasks) == {}
        assert cast(dict[str, str], cast(Any, harness.manager)._requests) == {}
        assert harness.client.send_calls == []
        assert harness.background_tasks == set()

        retried = harness.manager.submit(_submit_request("retry-me")).task
        assert retried.summary.task_id == str(UUID(int=2))
        await harness.client.wait_for_send_call(0)
        assert len(harness.client.send_calls) == 1
        assert asyncio.create_task is real_create_task

        def interrupt_create_task(
            coro: Any,
            *args: Any,
            **kwargs: Any,
        ) -> asyncio.Task[None]:
            del args, kwargs
            coro.close()
            raise KeyboardInterrupt

    async with _running_manager(max_tasks=1) as harness:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", interrupt_create_task)
            with pytest.raises(KeyboardInterrupt):
                harness.manager.submit(_submit_request("interrupt-create"))
        assert cast(dict[str, TaskRecord], cast(Any, harness.manager)._tasks) == {}
        assert harness.client.send_calls == []


@pytest.mark.asyncio
async def test_close_acceptance_allows_replay_and_queries_only() -> None:
    """Stopping admission preserves existing task replay/read but rejects new intent."""
    async with _running_manager() as harness:
        first = harness.manager.submit(_submit_request("existing")).task
        await harness.client.wait_for_send_call(0)
        harness.manager.stop_accepting()
        assert not harness.manager.accepting
        assert harness.manager.submit(_submit_request("existing")).task == first
        assert (
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)).task
            == first
        )
        with pytest.raises(TaskControlError) as closed:
            harness.manager.submit(_submit_request("new"))
        assert closed.value.reason is TaskControlReason.SERVER_CLOSING
        assert len(harness.client.send_calls) == 1


@pytest.mark.asyncio
async def test_site_admission_gate_checks_after_replay_and_records_bounded_metrics() -> None:
    """Draining rejects new intents only after preserving known request replay."""
    gate = SiteAdmissionGate(clock=lambda: 100.0)
    metrics = MetricsRegistry()
    async with _running_manager(admission=gate, metrics=metrics) as harness:
        assert not harness.manager.accepting
        with pytest.raises(TaskControlError) as site_closed:
            harness.manager.submit(_submit_request("before-ready"))
        assert site_closed.value.reason is TaskControlReason.SERVER_CLOSING
        assert (
            metrics.get(
                "command_platform_task_submissions_total",
                labels={"outcome": "site_closing"},
            )
            == 1.0
        )

        gate.apply(
            SiteAdmissionSnapshot(
                state=SiteState.READY,
                reason="READY",
                generation=None,
                ready_until=200.0,
                observed_at=100.0,
            )
        )
        first = harness.manager.submit(_submit_request("known")).task
        await harness.client.wait_for_send_call(0)
        assert (
            metrics.get(
                "command_platform_task_submissions_total",
                labels={"outcome": "registered"},
            )
            == 1.0
        )
        assert metrics.get("command_platform_active_tasks") == 1.0

        gate.apply(
            SiteAdmissionSnapshot(
                state=SiteState.DRAINING,
                reason="NORMAL_STOP",
                generation="drain-1",
                ready_until=None,
                observed_at=100.0,
            )
        )
        assert not harness.manager.accepting
        assert harness.manager.submit(_submit_request("known")).task == first
        assert (
            metrics.get(
                "command_platform_task_submissions_total",
                labels={"outcome": "duplicate"},
            )
            == 1.0
        )
        with pytest.raises(TaskControlError) as drained:
            harness.manager.submit(_submit_request("new-after-drain"))
        assert drained.value.reason is TaskControlReason.SERVER_CLOSING
        assert len(harness.client.send_calls) == 1


@pytest.mark.asyncio
async def test_capacity_counts_retained_records_and_replay_bypasses_limit() -> None:
    """Capacity checks new intents only, while replay still returns the original task."""
    async with _running_manager(max_tasks=2) as harness:
        first = harness.manager.submit(_submit_request("one")).task
        second = harness.manager.submit(_submit_request("two")).task
        assert first.summary.task_id != second.summary.task_id
        with pytest.raises(TaskControlError) as busy:
            harness.manager.submit(_submit_request("three"))
        assert busy.value.reason is TaskControlReason.BUSY
        assert harness.manager.submit(_submit_request("one")).task == first
        await harness.client.wait_for_send_call(1)
        assert len(harness.client.send_calls) == 2


@pytest.mark.asyncio
async def test_get_list_filters_order_limit_and_snapshot_presence() -> None:
    """Queries use reverse registration order, intersection filters, and defensive copies."""
    async with _running_manager() as harness:
        first = harness.manager.submit(_submit_request("first")).task
        second = harness.manager.submit(_submit_request("second", task_type="copy_move")).task
        third = harness.manager.submit(_submit_request("third")).task
        await harness.client.wait_for_send_call(2)
        first_record = _record(harness.manager, first.summary.task_id)
        second_record = _record(harness.manager, second.summary.task_id)
        first_record.started_at = timestamp_pb2.Timestamp(seconds=1_700_000_001)
        feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=2.5)
        result = navigation_pb2.NavigateResult(remaining_distance_m=0.0)
        assert _stop(
            harness.manager,
            first_record,
            task_pb2.TASK_STATUS_SUCCEEDED,
            reason="done",
            feedback=feedback,
            result=result,
        )
        assert _stop(
            harness.manager,
            second_record,
            task_pb2.TASK_STATUS_FAILED,
            reason="failed",
        )

        all_tasks = harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [item.task_id for item in all_tasks] == [
            third.summary.task_id,
            second.summary.task_id,
            first.summary.task_id,
        ]
        assert (
            harness.manager.list_tasks(
                task_control_pb2.ListTasksRequest(status=task_pb2.TASK_STATUS_PENDING)
            )
            .tasks[0]
            .task_id
            == third.summary.task_id
        )
        assert (
            harness.manager.list_tasks(task_control_pb2.ListTasksRequest(task_type="copy_move"))
            .tasks[0]
            .task_id
            == second.summary.task_id
        )
        assert (
            harness.manager.list_tasks(
                task_control_pb2.ListTasksRequest(
                    status=task_pb2.TASK_STATUS_FAILED,
                    task_type="move_to",
                )
            ).tasks
            == []
        )
        limited = harness.manager.list_tasks(task_control_pb2.ListTasksRequest(limit=2)).tasks
        assert [item.task_id for item in limited] == [
            third.summary.task_id,
            second.summary.task_id,
        ]
        assert all(
            task.task_id != first.summary.task_id
            for task in harness.manager.list_tasks(task_control_pb2.ListTasksRequest(limit=1)).tasks
        )

        detail = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=first.summary.task_id)
        ).task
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
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id="missing"))
        assert missing.value.reason is TaskControlReason.TASK_NOT_FOUND
        with pytest.raises(TaskControlError) as blank:
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=" "))
        assert blank.value.reason is TaskControlReason.INVALID_REQUEST
        with pytest.raises(TaskControlError) as cancel_blank:
            harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=" "))
        assert cancel_blank.value.reason is TaskControlReason.INVALID_REQUEST
        with pytest.raises(TaskControlError) as cancel_missing:
            harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id="missing"))
        assert cancel_missing.value.reason is TaskControlReason.TASK_NOT_FOUND

        types = harness.manager.list_task_types(task_control_pb2.ListTaskTypesRequest()).types
        assert [item.task_type for item in types] == ["copy_move", "move_to"]


@pytest.mark.asyncio
async def test_retention_uses_monotonic_stop_time_and_reclaims_unknown_terminals() -> None:
    """Active records never expire; terminal/UNKNOWN records expire at the exact boundary."""
    publisher = _Publisher()
    async with _running_manager(
        max_tasks=3,
        result_timeout_s=10.0,
        publisher=publisher,
    ) as harness:
        active = harness.manager.submit(_submit_request("active")).task
        unknown = harness.manager.submit(_submit_request("unknown")).task
        terminal = harness.manager.submit(_submit_request("terminal")).task
        await harness.client.wait_for_send_call(2)
        unknown_record = _record(harness.manager, unknown.summary.task_id)
        terminal_record = _record(harness.manager, terminal.summary.task_id)
        assert _stop(harness.manager, unknown_record, task_pb2.TASK_STATUS_UNKNOWN)
        assert _stop(harness.manager, terminal_record, task_pb2.TASK_STATUS_SUCCEEDED)
        assert unknown_record.finished_at is None
        assert terminal_record.finished_at is not None
        published_before_expiry = len(publisher.snapshots)

        harness.clock.wall_value += 1_000_000.0
        harness.clock.monotonic_value = 109.999
        retained = {
            summary.task_id: summary
            for summary in harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        }
        assert len(retained) == 3
        assert retained[unknown.summary.task_id].status == task_pb2.TASK_STATUS_UNKNOWN
        assert not retained[unknown.summary.task_id].HasField("finished_at")
        assert retained[terminal.summary.task_id].HasField("finished_at")
        assert not _stop(harness.manager, unknown_record, task_pb2.TASK_STATUS_SUCCEEDED)

        lookup = task_control_pb2.GetTaskRequest(request_id="unknown")
        assert harness.manager.get(lookup).task.summary == retained[unknown.summary.task_id]
        for invalid in (
            task_control_pb2.GetTaskRequest(request_id=" "),
            task_control_pb2.GetTaskRequest(request_id="active", task_id=active.summary.task_id),
            task_control_pb2.GetTaskRequest(request_id="unknown", refresh_result=True),
        ):
            with pytest.raises(TaskControlError) as rejected:
                harness.manager.get(invalid)
            assert rejected.value.reason is TaskControlReason.INVALID_REQUEST

        harness.clock.monotonic_value = 110.0
        with pytest.raises(TaskControlError) as missing:
            harness.manager.get(lookup)
        assert missing.value.reason is TaskControlReason.TASK_NOT_FOUND
        assert len(harness.client.send_calls) == 3
        assert [
            item.task_type
            for item in harness.manager.list_task_types(
                task_control_pb2.ListTaskTypesRequest()
            ).types
        ] == ["copy_move", "move_to"]
        remaining = harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
        assert [item.task_id for item in remaining] == [active.summary.task_id]
        assert len(publisher.snapshots) == published_before_expiry
        assert cast(dict[str, str], cast(Any, harness.manager)._requests) == {
            "active": active.summary.task_id
        }
        with pytest.raises(TaskControlError) as expired:
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=unknown.summary.task_id))
        assert expired.value.reason is TaskControlReason.TASK_NOT_FOUND
        assert not _stop(harness.manager, unknown_record, task_pb2.TASK_STATUS_FAILED)
        cast(Any, harness.manager)._remove_record(unknown_record)

        reused = harness.manager.submit(_submit_request("unknown")).task
        assert reused.summary.task_id != unknown.summary.task_id
        assert reused.summary.status == task_pb2.TASK_STATUS_PENDING


@pytest.mark.asyncio
async def test_commit_stop_rejects_nonstop_status_and_is_idempotent() -> None:
    """Invalid stop states fail; a second stop commit cannot change the first one."""
    async with _running_manager() as harness:
        task = harness.manager.submit(_submit_request("stop")).task
        record = _record(harness.manager, task.summary.task_id)
        await harness.client.wait_for_send_call(0)
        with pytest.raises(ValueError, match="terminal or UNKNOWN"):
            _stop(harness.manager, record, task_pb2.TASK_STATUS_RUNNING)
        assert _stop(
            harness.manager,
            record,
            task_pb2.TASK_STATUS_UNKNOWN,
            reason="lost",
            stop_reason="USER_CANCEL",
        )
        revision = record.revision
        assert record.stop_reason == "USER_CANCEL"
        assert not _stop(harness.manager, record, task_pb2.TASK_STATUS_SUCCEEDED)
        assert record.revision == revision
        assert record.reason == "lost"


@pytest.mark.asyncio
async def test_duplicate_generated_task_id_is_rejected_without_registration() -> None:
    """A UUID factory collision fails before a second task is registered."""
    fixed = UUID(int=1)
    async with _running_manager(uuids=cast(Any, lambda: fixed)) as harness:
        harness.manager.submit(_submit_request("one"))
        with pytest.raises(TaskControlError) as duplicate:
            harness.manager.submit(_submit_request("two"))
        assert duplicate.value.reason is TaskControlReason.INTERNAL_ERROR
        assert len(cast(dict[str, TaskRecord], cast(Any, harness.manager)._tasks)) == 1
        await harness.client.wait_for_send_call(0)
        assert len(harness.client.send_calls) == 1


@pytest.mark.asyncio
async def test_consistency_violations_are_detected_on_reads_and_cleanup() -> None:
    """Corrupted task/request indexes or stop timestamps fail loudly on access."""
    async with _running_manager() as harness:
        task = harness.manager.submit(_submit_request("corrupt")).task
        task_id = task.summary.task_id
        await harness.client.wait_for_send_call(0)
        state = cast(Any, harness.manager)
        state._requests["ghost"] = "ghost"
        with pytest.raises(RuntimeError, match="different sizes"):
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id))
        state._requests.pop("ghost")
        state._requests["corrupt"] = "other-task"
        with pytest.raises(RuntimeError, match="missing its request index entry"):
            harness.manager.list_tasks(task_control_pb2.ListTasksRequest())
        state._requests["corrupt"] = task_id
        record = _record(harness.manager, task_id)
        record.revision = 0
        with pytest.raises(RuntimeError, match="inconsistent record identity"):
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id))
        record.revision = 1
        record.status = task_pb2.TASK_STATUS_SUCCEEDED
        with pytest.raises(RuntimeError, match="without stopped_at"):
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id))


@pytest.mark.asyncio
async def test_invalid_clock_values_fail_without_registration() -> None:
    """Non-finite clock values are rejected rather than poisoning retention."""
    async with _running_manager(clock=_Clock(monotonic_value=math.nan)) as harness:
        with pytest.raises(ValueError, match="clock must return a finite"):
            harness.manager.get(task_control_pb2.GetTaskRequest(task_id="missing"))
    async with _running_manager(clock=_Clock(wall_value=math.inf)) as harness:
        with pytest.raises(ValueError, match="wall_clock must return a finite"):
            harness.manager.submit(_submit_request("bad-wall"))
        assert cast(dict[str, TaskRecord], cast(Any, harness.manager)._tasks) == {}


@pytest.mark.asyncio
async def test_root_action_success_feedback_result_and_cleanup() -> None:
    """One accepted root Goal emits feedback and one typed terminal result."""
    publisher = _Publisher()
    async with _running_manager(publisher=publisher) as harness:
        response = harness.manager.submit(_submit_request("success"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=500))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.revision == 2
        assert record.goal_handle is handle
        assert record.started_at is not None
        assert result_call.timeout == 3600.0

        feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=2.5)
        assert send_call.feedback is not None
        send_call.feedback(feedback)
        assert record.revision == 3
        assert record.feedback is not None
        assert record.feedback == feedback

        result_call.complete(_accepted_outcome())
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.reason == ""
        assert record.revision == 4
        assert record.finished_at is not None
        assert record.stopped_at == harness.clock.monotonic_value
        assert record.goal_handle is None
        assert record.execution_task is None
        assert record.result_wait_task is None
        assert record.cancel_task is None
        assert record.result is not None
        assert isinstance(record.result, navigation_pb2.NavigateResult)
        assert [snapshot.revision for snapshot in publisher.snapshots] == [1, 2, 3, 4]

        detail = harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task
        assert detail.summary.status == task_pb2.TASK_STATUS_SUCCEEDED
        decoded = navigation_pb2.NavigateResult()
        assert detail.result.Unpack(decoded)
        assert decoded.remaining_distance_m == 0.0

        send_call.feedback(navigation_pb2.NavigateFeedback(remaining_distance_m=9.0))
        assert record.revision == 4
        assert len(handle.result_calls) == 1
        assert len(handle.cancel_calls) == 0


@pytest.mark.asyncio
async def test_explicit_rejection_maps_to_failed_without_cancel() -> None:
    """A definitive rejection is FAILED with its real reason and no cancel attempt."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("rejected"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(
            accepted=False,
            decision=action_pb2.SUBMIT_DECISION_REJECTED,
            reason="UNSUPPORTED_FRAME",
        )
        send_call.complete(handle)
        await execution_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_FAILED
        assert record.reason == "UNSUPPORTED_FRAME"
        assert record.revision == 2
        assert record.started_at is None
        assert record.finished_at is not None
        assert record.goal_handle is None
        assert handle.result_calls == []
        assert handle.cancel_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        SubmissionUnknown(reason="TIMEOUT"),
        RuntimeError("transport failed after send"),
    ],
)
async def test_submission_unknown_stops_tracking_and_replay_never_resends(
    failure: BaseException,
) -> None:
    """Unconfirmed or unexpected send failure becomes UNKNOWN without retry or handle use."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("unknown-submit"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        send_call.fail(failure)
        await execution_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_UNKNOWN
        assert record.reason == "SUBMISSION_UNKNOWN"
        assert record.revision == 2
        assert record.finished_at is None
        assert record.stopped_at == harness.clock.monotonic_value
        assert record.goal_handle is None

        replay = harness.manager.submit(_submit_request("unknown-submit")).task
        assert replay.summary.task_id == task_id
        assert replay.summary.status == task_pb2.TASK_STATUS_UNKNOWN
        refreshed = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True)
        ).task
        assert refreshed == replay
        cancelled = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert cancelled == replay
        assert len(harness.client.send_calls) == 1
        assert record.revision == 2
        assert harness.manager.active_task_count == 0


@pytest.mark.asyncio
async def test_cancel_before_execution_starts_is_synchronous_canceled_without_send() -> None:
    """Cancellation before the execution coroutine begins commits CANCELED with zero sends."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("pre-cancel"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        cancel_response = harness.manager.cancel(
            task_control_pb2.CancelTaskRequest(task_id=task_id)
        )
        assert cancel_response.task.summary.status == task_pb2.TASK_STATUS_CANCELED
        assert cancel_response.task.summary.reason == "CANCELED_BEFORE_SUBMIT"
        assert cancel_response.task.summary.revision == 2
        assert cancel_response.task.summary.HasField("finished_at")
        assert harness.client.send_calls == []
        assert record.execution_task is None
        await harness.idle()
        assert harness.client.send_calls == []
        assert record.status == task_pb2.TASK_STATUS_CANCELED
        repeated = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert repeated.summary.revision == 2


@pytest.mark.asyncio
async def test_stopped_task_ignores_submit_handle_after_send_returns() -> None:
    """A record stopped while send_goal is pending never binds its late handle."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("stop-during-send"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        assert _stop(
            harness.manager,
            record,
            task_pb2.TASK_STATUS_FAILED,
            reason="STOPPED",
        )
        revision = record.revision
        handle = _FakeHandle(goal_id=UUID(int=513))
        send_call.complete(handle)
        await execution_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_FAILED
        assert record.reason == "STOPPED"
        assert record.revision == revision
        assert record.goal_handle is None
        assert handle.result_calls == []
        assert handle.cancel_calls == []


@pytest.mark.asyncio
async def test_cancel_during_submission_waits_for_handle_and_cancels_once() -> None:
    """In-flight submit records intent, then binds the accepted handle and cancels once."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("cancel-submit"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)

        canceling = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert canceling.summary.status == task_pb2.TASK_STATUS_CANCELING
        assert canceling.summary.revision == 2
        assert canceling.summary.reason == ""
        repeated = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert repeated.summary.revision == 2
        assert record.cancel_task is None
        assert record.cancel_attempted is False

        handle = _FakeHandle(goal_id=UUID(int=501))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        cancel_call = await handle.wait_for_cancel_call(0)
        wait_task = _require_task(record.result_wait_task)
        cancel_task = _require_task(record.cancel_task)
        assert record.goal_handle is handle
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.revision == 3
        assert record.started_at is not None
        assert record.cancel_requested is True
        assert record.cancel_attempted is True
        assert cancel_call.timeout == 2.0

        repeated = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert repeated.summary.revision == 3
        assert len(handle.cancel_calls) == 1

        cancel_call.complete(action_pb2.CancelReply(decision=action_pb2.CANCEL_DECISION_ACCEPTED))
        await cancel_task
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.revision == 3
        assert record.cancel_task is None
        assert record.cancel_attempted is True
        assert not wait_task.done()

        result_call.complete(_accepted_outcome())
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == 4
        assert record.cancel_task is None
        assert record.result_wait_task is None
        assert record.goal_handle is None
        assert send_call.feedback is not None
        send_call.feedback(navigation_pb2.NavigateFeedback(remaining_distance_m=2.0))
        assert record.revision == 4


@pytest.mark.asyncio
async def test_cancel_during_submission_keeps_explicit_rejection_failed() -> None:
    """A rejection that races with cancellation remains FAILED with zero cancel calls."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("reject-race"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        handle = _FakeHandle(
            accepted=False,
            decision=action_pb2.SUBMIT_DECISION_BUSY,
            reason="BUSY",
        )
        send_call.complete(handle)
        await execution_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_FAILED
        assert record.reason == "BUSY"
        assert record.revision == 3
        assert record.finished_at is not None
        assert record.cancel_requested is False
        assert handle.cancel_calls == []
        assert handle.result_calls == []


@pytest.mark.asyncio
async def test_cancel_denied_restores_running_and_allows_second_cancel() -> None:
    """Only a definitive DENIED reply clears intent and permits one later cancel."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("cancel-denied"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=502))
        send_call.complete(handle)
        await execution_task
        await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None

        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        first_cancel_task = record.cancel_task
        assert first_cancel_task is not None
        first_cancel_call = await handle.wait_for_cancel_call(0)
        first_cancel_call.complete(
            action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason="ALREADY_STOPPING",
            )
        )
        await first_cancel_task
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.revision == 4
        assert record.cancel_requested is False
        assert record.cancel_attempted is False
        assert record.cancel_task is None
        assert not wait_task.done()
        assert len(handle.result_calls) == 1

        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        second_cancel_task = _require_task(record.cancel_task)
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.revision == 5
        second_cancel_call = await handle.wait_for_cancel_call(1)
        second_cancel_call.complete(
            action_pb2.CancelReply(decision=action_pb2.CANCEL_DECISION_ACCEPTED)
        )
        await second_cancel_task
        repeated = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert repeated.summary.revision == 5
        assert len(handle.cancel_calls) == 2

        result_call = handle.result_calls[0]
        result_call.complete(Outcome.canceled("USER_CANCEL"))
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_CANCELED
        assert record.reason == "USER_CANCEL"
        assert record.revision == 6
        assert record.finished_at is not None
        assert [call.timeout for call in handle.cancel_calls] == [2.0, 2.0]


@pytest.mark.asyncio
async def test_cancel_timeout_keeps_canceling_without_retry() -> None:
    """An uncertain cancel reply remains CANCELING and repeated cancel does not resend."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("cancel-timeout"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=503))
        send_call.complete(handle)
        await execution_task
        await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None

        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        cancel_task = record.cancel_task
        assert cancel_task is not None
        cancel_call = await handle.wait_for_cancel_call(0)
        cancel_call.fail(ActionCancelTimeoutError(reason="TIMEOUT"))
        await cancel_task
        revision = record.revision
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.cancel_requested is True
        assert record.cancel_attempted is True
        assert record.cancel_task is None
        assert not wait_task.done()

        repeated = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert repeated.summary.revision == revision
        assert len(handle.cancel_calls) == 1
        handle.result_calls[0].complete(Outcome.canceled("USER_CANCEL"))
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_CANCELED


@pytest.mark.asyncio
async def test_natural_success_ignores_late_cancel_reply() -> None:
    """A committed result wins over a later cancel reply without changing revision."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("success-late-cancel"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=504))
        send_call.complete(handle)
        await execution_task
        await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None

        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        cancel_task = record.cancel_task
        assert cancel_task is not None
        cancel_call = await handle.wait_for_cancel_call(0)
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.revision == 3

        handle.result_calls[0].complete(_accepted_outcome())
        await wait_task
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == 4
        assert record.cancel_task is None
        cancel_call.complete(
            action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason="LATE",
            )
        )
        await cancel_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == 4
        assert record.goal_handle is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "late_result",
    [
        _accepted_outcome(),
        ActionResultTimeoutError(reason="TIMEOUT"),
    ],
)
async def test_stopped_task_ignores_late_result_and_cancel_task_start(
    late_result: Outcome[Any] | BaseException,
) -> None:
    """Stopped records ignore late result completions and cancel tasks never start calls."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("stopped-late"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=505))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None

        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        assert _stop(
            harness.manager,
            record,
            task_pb2.TASK_STATUS_FAILED,
            reason="STOPPED",
        )
        revision = record.revision
        if isinstance(late_result, BaseException):
            result_call.fail(late_result)
        else:
            result_call.complete(late_result)
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_FAILED
        assert record.revision == revision
        assert handle.cancel_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_result_timeout_keeps_active_and_explicit_refresh_is_single_flight(
    cancel_first: bool,
) -> None:
    """Timeout keeps RUNNING/CANCELING; only explicit refresh starts one new wait."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("refresh"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=506))
        send_call.complete(handle)
        await execution_task
        first_call = await handle.wait_for_result_call(0)
        first_wait = record.result_wait_task
        assert first_wait is not None

        expected_revision = 2
        if cancel_first:
            harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
            expected_revision = 3
            cancel_call = await handle.wait_for_cancel_call(0)
            cancel_task = record.cancel_task
            assert cancel_task is not None
            cancel_call.complete(
                action_pb2.CancelReply(decision=action_pb2.CANCEL_DECISION_ACCEPTED)
            )
            await cancel_task
        expected_status = (
            task_pb2.TASK_STATUS_CANCELING if cancel_first else task_pb2.TASK_STATUS_RUNNING
        )
        assert record.status == expected_status

        first_call.fail(ActionResultTimeoutError(reason="TIMEOUT"))
        await first_wait
        expected_revision += 1
        assert record.status == expected_status
        assert record.reason == "RESULT_TIMEOUT"
        assert record.revision == expected_revision
        assert record.goal_handle is handle
        assert record.result_wait_task is None
        assert len(handle.result_calls) == 1

        ordinary = harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task
        listed = harness.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks[0]
        replayed = harness.manager.submit(_submit_request("refresh")).task
        assert ordinary.summary.revision == expected_revision
        assert listed.revision == expected_revision
        assert replayed.summary.revision == expected_revision
        assert len(handle.result_calls) == 1
        assert record.result_wait_task is None

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        second_wait = _require_task(record.result_wait_task)
        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        second_call = await handle.wait_for_result_call(1)
        assert len(handle.result_calls) == 2
        assert record.result_wait_task is second_wait

        second_call.fail(ActionResultTimeoutError(reason="TIMEOUT"))
        await second_wait
        assert record.status == expected_status
        assert record.reason == "RESULT_TIMEOUT"
        assert record.revision == expected_revision
        assert record.result_wait_task is None
        assert len(handle.result_calls) == 2

        refreshed = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True)
        ).task
        assert refreshed.summary.revision == expected_revision
        third_wait = _require_task(record.result_wait_task)
        third_call = await handle.wait_for_result_call(2)
        third_call.complete(_accepted_outcome())
        await third_wait
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == expected_revision + 1
        assert len(handle.result_calls) == 3
        assert len(harness.client.send_calls) == 1
        assert len(handle.cancel_calls) == (1 if cancel_first else 0)

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        assert len(handle.result_calls) == 3


@pytest.mark.asyncio
async def test_result_unknown_goal_stops_tracking_and_blocks_further_refresh() -> None:
    """UNKNOWN_GOAL maps to UNKNOWN / RESULT_UNAVAILABLE without finished_at."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("result-unknown"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=507))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None
        result_call.fail(
            ActionUnknownGoalError(
                error_pb2.Error(
                    code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
                    reason="UNKNOWN_GOAL",
                    message="goal expired",
                )
            )
        )
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_UNKNOWN
        assert record.reason == "RESULT_UNAVAILABLE"
        assert record.revision == 3
        assert record.finished_at is None
        assert record.stopped_at is not None
        assert record.goal_handle is None
        assert record.result_wait_task is None

        refreshed = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True)
        ).task
        cancelled = harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id)).task
        assert refreshed.summary.revision == 3
        assert cancelled.summary.revision == 3
        assert len(handle.result_calls) == 1
        assert handle.cancel_calls == []
        assert send_call.feedback is not None
        send_call.feedback(navigation_pb2.NavigateFeedback(remaining_distance_m=3.0))
        assert record.revision == 3


@pytest.mark.asyncio
async def test_transient_result_errors_keep_handle_and_allow_explicit_refresh() -> None:
    """Non-UNKNOWN wait failures retain the handle and permit later explicit refresh."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("transient-result"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=508))
        send_call.complete(handle)
        await execution_task

        first_call = await handle.wait_for_result_call(0)
        first_wait = record.result_wait_task
        assert first_wait is not None
        first_call.fail(ActionUnavailableError())
        await first_wait
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.reason == "NO_MATCHING_ACTION"
        assert record.revision == 3
        assert record.goal_handle is handle
        assert record.result_wait_task is None

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        second_wait = _require_task(record.result_wait_task)
        second_call = await handle.wait_for_result_call(1)
        second_call.fail(ActionCallError("lost reply"))
        await second_wait
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.reason == "RESULT_WAIT_FAILED"
        assert record.revision == 4
        assert record.goal_handle is handle

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        third_wait = _require_task(record.result_wait_task)
        third_call = await handle.wait_for_result_call(2)
        third_call.fail(RuntimeError("unexpected wait failure"))
        await third_wait
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.reason == "RESULT_WAIT_FAILED"
        assert record.revision == 4
        assert record.goal_handle is handle

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        fourth_wait = _require_task(record.result_wait_task)
        fourth_call = await handle.wait_for_result_call(3)
        fourth_call.complete(_accepted_outcome())
        await fourth_wait
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == 5
        assert len(handle.result_calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_reason", "has_result", "expected_stop_reason"),
    [
        (
            cast(
                Outcome[navigation_pb2.NavigateResult],
                Outcome.aborted("CLAIM_UNKNOWN"),
            ),
            task_pb2.TASK_STATUS_FAILED,
            "CLAIM_UNKNOWN",
            False,
            None,
        ),
        (
            Outcome.aborted(
                "DEVICE_BUSY",
                result=navigation_pb2.NavigateResult(remaining_distance_m=4.0),
            ),
            task_pb2.TASK_STATUS_FAILED,
            "DEVICE_BUSY",
            True,
            None,
        ),
        (
            cast(
                Outcome[navigation_pb2.NavigateResult],
                Outcome.aborted("EXECUTION_ERROR", stop_reason="USER_CANCEL"),
            ),
            task_pb2.TASK_STATUS_FAILED,
            "EXECUTION_ERROR",
            False,
            "USER_CANCEL",
        ),
        (
            Outcome.canceled(
                "USER_CANCEL",
                result=navigation_pb2.NavigateResult(remaining_distance_m=5.0),
            ),
            task_pb2.TASK_STATUS_CANCELED,
            "USER_CANCEL",
            True,
            None,
        ),
    ],
)
async def test_outcomes_map_reason_result_and_stop_reason(
    outcome: Outcome[navigation_pb2.NavigateResult],
    expected_status: task_pb2.TaskStatus,
    expected_reason: str,
    *,
    has_result: bool,
    expected_stop_reason: str | None,
) -> None:
    """SUCCEEDED, CANCELED, and ABORTED map into the frozen TaskStatus values."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("outcome"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=509))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None
        result_call.complete(outcome)
        await wait_task
        await harness.idle()
        assert record.status == expected_status
        assert record.reason == expected_reason
        assert record.stop_reason == expected_stop_reason
        assert record.finished_at is not None
        assert (record.result is not None) is has_result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        Outcome[message.Message](
            status=action_pb2.GOAL_STATUS_SUCCEEDED,
            result=None,
            stop_reason="STOPPED",
        ),
        Outcome[message.Message](
            status=action_pb2.GOAL_STATUS_CANCELED,
            result=cast(message.Message, object()),
        ),
        Outcome[message.Message](status=action_pb2.GOAL_STATUS_EXECUTING),
    ],
)
async def test_invalid_outcomes_fail_with_execution_error(
    outcome: Outcome[message.Message],
) -> None:
    """A malformed success or non-terminal Outcome never masquerades as success."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("bad-outcome"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=510))
        send_call.complete(handle)
        await execution_task
        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None
        result_call.complete(outcome)
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_FAILED
        assert record.reason == "EXECUTION_ERROR"
        assert record.finished_at is not None
        assert record.result is None


@pytest.mark.asyncio
async def test_publisher_failure_does_not_rollback_and_snapshots_are_independent() -> None:
    """Publisher errors leave committed state intact and snapshots cannot mutate records."""
    publisher = _Publisher(fail_on_revisions={2})
    async with _running_manager(publisher=publisher) as harness:
        submitted = harness.manager.submit(_submit_request("published")).task
        task_id = submitted.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        handle = _FakeHandle(goal_id=UUID(int=511))
        send_call.complete(handle)
        await execution_task
        assert record.status == task_pb2.TASK_STATUS_RUNNING
        assert record.revision == 2
        assert [snapshot.revision for snapshot in publisher.snapshots] == [1, 2]

        result_call = await handle.wait_for_result_call(0)
        wait_task = record.result_wait_task
        assert wait_task is not None
        result_call.complete(_accepted_outcome())
        await wait_task
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert record.revision == 3
        assert [snapshot.revision for snapshot in publisher.snapshots] == [1, 2, 3]

        publisher.snapshots[-1].task_id = "mutated-snapshot"
        current = harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id)).task
        assert current.summary.task_id == task_id


@pytest.mark.asyncio
async def test_wait_and_cancel_scheduling_failures_leave_record_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local task scheduling failure keeps the handle and allows explicit retry."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("scheduling"))
        task_id = response.task.summary.task_id
        record = _record(harness.manager, task_id)
        execution_task = record.execution_task
        assert execution_task is not None
        send_call = await harness.client.wait_for_send_call(0)
        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        handle = _FakeHandle(goal_id=UUID(int=512))

        def failing_create_task(coro: Any, *args: Any, **kwargs: Any) -> asyncio.Task[None]:
            del coro, args, kwargs
            raise RuntimeError("cannot create task")

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", failing_create_task)
            send_call.complete(handle)
            await execution_task
        assert record.status == task_pb2.TASK_STATUS_CANCELING
        assert record.goal_handle is handle
        assert record.result_wait_task is None
        assert record.cancel_task is None
        assert record.cancel_attempted is False
        assert handle.result_calls == []
        assert handle.cancel_calls == []

        harness.manager.get(task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True))
        result_wait = _require_task(record.result_wait_task)
        harness.manager.cancel(task_control_pb2.CancelTaskRequest(task_id=task_id))
        cancel_task = _require_task(record.cancel_task)
        result_call = await handle.wait_for_result_call(0)
        cancel_call = await handle.wait_for_cancel_call(0)
        cancel_call.complete(action_pb2.CancelReply(decision=action_pb2.CANCEL_DECISION_ACCEPTED))
        await cancel_task
        result_call.complete(_accepted_outcome())
        await result_wait
        await harness.idle()
        assert record.status == task_pb2.TASK_STATUS_SUCCEEDED
        assert harness.background_tasks == set()


@pytest.mark.asyncio
async def test_pending_refresh_without_handle_is_noop() -> None:
    """Explicit refresh on PENDING never fabricates a handle or result wait."""
    async with _running_manager() as harness:
        response = harness.manager.submit(_submit_request("pending-refresh"))
        task_id = response.task.summary.task_id
        await harness.client.wait_for_send_call(0)
        current = harness.manager.get(
            task_control_pb2.GetTaskRequest(task_id=task_id, refresh_result=True)
        ).task
        assert current.summary.status == task_pb2.TASK_STATUS_PENDING
        assert current.summary.revision == 1
        assert _record(harness.manager, task_id).result_wait_task is None
        assert _record(harness.manager, task_id).goal_handle is None


@pytest.mark.asyncio
async def test_active_count_wait_and_background_drain_helpers() -> None:
    """Managers report active records and wait until stop and task cleanup finish."""
    async with _running_manager() as harness:
        await harness.manager.wait_until_no_active()
        response = harness.manager.submit(_submit_request("activity"))
        assert response.task.summary.task_id
        assert harness.manager.active_task_count == 1
        waiter = asyncio.create_task(harness.manager.wait_until_no_active())
        send_call = await harness.client.wait_for_send_call(0)
        assert not waiter.done()

        send_call.complete(
            _FakeHandle(
                accepted=False,
                decision=action_pb2.SUBMIT_DECISION_REJECTED,
                reason="DONE",
            )
        )
        await waiter
        assert harness.manager.active_task_count == 0

        second = harness.manager.submit(_submit_request("background"))
        harness.manager.cancel(
            task_control_pb2.CancelTaskRequest(task_id=second.task.summary.task_id)
        )
        assert harness.background_tasks
        await harness.manager.wait_for_background_tasks()
        assert harness.background_tasks == set()
