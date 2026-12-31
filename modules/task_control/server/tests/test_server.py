"""TaskControlServer assembly, structured errors, and shutdown tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, cast
from uuid import UUID

import pytest
from google.protobuf import message

import task_control.server as server_module
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_sdk import ActionSpec, Outcome, ServiceHandlerError, SubmissionUnknown
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from task_control import (
    ActiveTasksError,
    TaskControlConfig,
    TaskControlError,
    TaskControlReason,
    TaskControlServer,
    TaskRegistry,
)
from task_control.models import GoalHandleLike
from task_devkit import TaskDefinition

pytestmark = pytest.mark.unit

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
_NAVIGATE_SPEC = ActionSpec(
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
    action_spec = _NAVIGATE_SPEC

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        goal = navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal


@dataclass(frozen=True, slots=True)
class _EntryPoint:
    name: str
    value: str
    target: type[TaskDefinition[Any, Any]]

    def load(self) -> object:
        return self.target


class _RejectedHandle:
    accepted = False
    decision = action_pb2.SUBMIT_DECISION_REJECTED
    reason = "TEST_REJECT"
    goal_id = UUID(int=1)

    async def result(self, *, timeout: float) -> Outcome[message.Message]:
        del timeout
        raise AssertionError("rejected handle cannot wait for result")

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        del timeout
        raise AssertionError("rejected handle cannot cancel")


class _FakeClient:
    def __init__(self, uid: str, spec: ActionSpec[Any, Any, Any]) -> None:
        self.uid = uid
        self.spec = spec
        self.send_calls = 0
        self.send_started = asyncio.Event()
        self.release = asyncio.Event()
        self.raise_unknown = False
        if not _FakeNode.block_clients:
            self.release.set()

    async def send_goal(
        self,
        goal: message.Message,
        *,
        feedback: Callable[[message.Message], None] | None = None,
        timeout: float,
    ) -> GoalHandleLike:
        del goal, feedback, timeout
        self.send_calls += 1
        self.send_started.set()
        await self.release.wait()
        if self.raise_unknown:
            raise SubmissionUnknown(reason="TIMEOUT")
        return _RejectedHandle()


class _FakePublisher:
    def __init__(self, uid: str, message_type: type[message.Message]) -> None:
        self.uid = uid
        self.message_type = message_type
        self.messages: list[message.Message] = []

    def publish(self, message_value: message.Message) -> None:
        self.messages.append(message_value)


class _FakeNode:
    instances: ClassVar[list[_FakeNode]] = []
    fail_on: ClassVar[str | None] = None
    fail_at: ClassVar[int] = 0
    block_clients: ClassVar[bool] = False

    def __init__(self, name: str, session: object) -> None:
        self.name = name
        self.session = session
        self.clients: dict[str, _FakeClient] = {}
        self.publisher: _FakePublisher | None = None
        self.services: dict[str, Callable[[Any], Any]] = {}
        self.closed = False
        self.close_calls = 0
        self.instances.append(self)

    @classmethod
    def reset(cls, *, block_clients: bool = False) -> None:
        cls.instances.clear()
        cls.fail_on = None
        cls.fail_at = 0
        cls.block_clients = block_clients

    def create_action_client(
        self,
        uid: str,
        spec: ActionSpec[Any, Any, Any],
    ) -> _FakeClient:
        if self.fail_on == "client":
            raise RuntimeError("client creation failed")
        client = _FakeClient(uid, spec)
        self.clients[uid] = client
        return client

    def create_publisher(
        self,
        uid: str,
        message_type: type[message.Message],
    ) -> _FakePublisher:
        if self.fail_on == "publisher":
            raise RuntimeError("publisher creation failed")
        publisher = _FakePublisher(uid, message_type)
        self.publisher = publisher
        return publisher

    def create_service(
        self,
        uid: str,
        spec: object,
        handler: Callable[[Any], Any],
    ) -> None:
        del spec
        if self.fail_on == "service" and len(self.services) == self.fail_at:
            raise RuntimeError("service registration failed")
        self.services[uid] = handler

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


def _registry() -> TaskRegistry:
    return TaskRegistry.load(
        entry_points=(
            _EntryPoint(
                name="move_to",
                value="test_server:_MoveTask",
                target=_MoveTask,
            ),
        )
    )


def _config(*, max_tasks: int = 8) -> TaskControlConfig:
    return TaskControlConfig(
        max_tasks=max_tasks,
        result_timeout_s=10.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )


def _submit_request(
    request_id: str,
    *,
    task_type: str = "move_to",
    target_x: float = 1.0,
    include_params: bool = True,
) -> task_control_pb2.SubmitTaskRequest:
    request = task_control_pb2.SubmitTaskRequest(
        request_id=request_id,
        task_type=task_type,
    )
    if include_params:
        params = move_to_pb2.MoveToParams(
            device_id="UAV-001",
            target=geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(
                    frame_id="map",
                    x=target_x,
                    y=0.0,
                    z=0.0,
                )
            ),
            speed_mps=1.0,
        )
        request.params.Pack(params)
    return request


async def _start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: TaskControlConfig | None = None,
    use_default_registry: bool = False,
    block_clients: bool = False,
) -> tuple[TaskControlServer, _FakeNode]:
    _FakeNode.reset(block_clients=block_clients)
    monkeypatch.setattr(server_module, "Node", _FakeNode)
    server = await TaskControlServer.start(
        config or _config(),
        session=cast(Any, object()),
        registry=None if use_default_registry else _registry(),
    )
    return server, _FakeNode.instances[-1]


def _assert_service_error(error: ServiceHandlerError) -> ServiceHandlerError:
    assert isinstance(error, ServiceHandlerError)
    return error


@pytest.mark.asyncio
async def test_start_assembles_all_endpoints_and_publishes_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One client per UID, one publisher, five Services, and shared snapshots."""
    server, node = await _start(monkeypatch)
    async with server as entered:
        assert entered is server
        assert server.config.max_tasks == 8
        assert server.session is not None
        assert server.node is node
        assert server.active_task_count == 0
        assert node.name == "task-control"
        assert list(node.clients) == ["navigation/navigate"]
        assert node.publisher is not None
        assert node.publisher.uid == "tasks/state"
        assert node.publisher.message_type is task_pb2.TaskSummary
        assert set(node.services) == {
            "tasks/submit",
            "tasks/get",
            "tasks/list",
            "tasks/cancel",
            "tasks/list_types",
        }

        types = await node.services["tasks/list_types"](task_control_pb2.ListTaskTypesRequest())
        assert [item.task_type for item in types.types] == ["move_to"]

        submitted = await node.services["tasks/submit"](_submit_request("req-one"))
        task_id = submitted.task.summary.task_id
        assert submitted.task.summary.status == task_pb2.TASK_STATUS_PENDING
        assert len(node.publisher.messages) == 1
        assert cast(task_pb2.TaskSummary, node.publisher.messages[0]).task_id == task_id

        fetched = await node.services["tasks/get"](task_control_pb2.GetTaskRequest(task_id=task_id))
        listed = await node.services["tasks/list"](task_control_pb2.ListTasksRequest())
        assert fetched.task.summary.task_id == task_id
        assert [summary.task_id for summary in listed.tasks] == [task_id]
        await server.manager.wait_until_no_active()
        assert [
            cast(task_pb2.TaskSummary, message).revision for message in node.publisher.messages
        ] == [1, 2]
        terminal = await node.services["tasks/get"](
            task_control_pb2.GetTaskRequest(task_id=task_id)
        )
        assert terminal.task.summary.status == task_pb2.TASK_STATUS_FAILED
        assert terminal.task.summary.revision == 2
    assert node.closed
    assert server.is_closed


@pytest.mark.asyncio
async def test_default_start_uses_installed_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting a registry loads installed task plugins before binding Services."""
    server, node = await _start(monkeypatch, use_default_registry=True)
    assert server.registry.task_types == ("move_to",)
    assert list(node.clients) == ["navigation/navigate"]
    await server.close()
    assert node.closed


@pytest.mark.asyncio
async def test_handlers_preserve_structured_task_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All business failures map to explicit Platform Errors with stable reasons."""
    expected_codes: dict[TaskControlReason, error_pb2.ErrorCode] = {
        TaskControlReason.INVALID_REQUEST: error_pb2.ERROR_CODE_INVALID_REQUEST,
        TaskControlReason.UNKNOWN_TASK_TYPE: error_pb2.ERROR_CODE_INVALID_REQUEST,
        TaskControlReason.INVALID_TASK_PARAMS: error_pb2.ERROR_CODE_INVALID_REQUEST,
        TaskControlReason.REQUEST_CONFLICT: error_pb2.ERROR_CODE_REJECTED,
        TaskControlReason.BUSY: error_pb2.ERROR_CODE_BUSY,
        TaskControlReason.SERVER_CLOSING: error_pb2.ERROR_CODE_SERVER_CLOSING,
        TaskControlReason.TASK_NOT_FOUND: error_pb2.ERROR_CODE_REJECTED,
        TaskControlReason.INTERNAL_ERROR: error_pb2.ERROR_CODE_INTERNAL,
    }
    for reason, code in expected_codes.items():
        converted = server_module._service_error(  # pyright: ignore[reportPrivateUsage]
            TaskControlError(reason, "detail")
        )
        assert converted.error.code == code
        assert converted.error.reason == reason.value
        assert converted.error.message == "detail"

    server, node = await _start(monkeypatch, config=_config(max_tasks=1))
    submit = node.services["tasks/submit"]
    get = node.services["tasks/get"]
    cancel = node.services["tasks/cancel"]
    try:
        with pytest.raises(ServiceHandlerError) as invalid:
            await submit(_submit_request(" ", include_params=False))
        assert _assert_service_error(invalid.value).error.reason == "INVALID_REQUEST"
        with pytest.raises(ServiceHandlerError) as unknown:
            await submit(_submit_request("req-unknown", task_type="missing"))
        assert _assert_service_error(unknown.value).error.reason == "UNKNOWN_TASK_TYPE"
        with pytest.raises(ServiceHandlerError) as invalid_params:
            await submit(_submit_request("req-params", include_params=False))
        assert _assert_service_error(invalid_params.value).error.reason == "INVALID_TASK_PARAMS"
        with pytest.raises(ServiceHandlerError) as missing:
            await get(task_control_pb2.GetTaskRequest(task_id="missing"))
        assert _assert_service_error(missing.value).error.reason == "TASK_NOT_FOUND"
        with pytest.raises(ServiceHandlerError) as missing_cancel:
            await cancel(task_control_pb2.CancelTaskRequest(task_id="missing"))
        assert _assert_service_error(missing_cancel.value).error.reason == "TASK_NOT_FOUND"

        first = await submit(_submit_request("req-valid"))
        with pytest.raises(ServiceHandlerError) as conflict:
            await submit(_submit_request("req-valid", target_x=2.0))
        assert _assert_service_error(conflict.value).error.reason == "REQUEST_CONFLICT"
        with pytest.raises(ServiceHandlerError) as busy:
            await submit(_submit_request("req-over-capacity"))
        assert _assert_service_error(busy.value).error.reason == "BUSY"

        server.stop_accepting()
        with pytest.raises(ServiceHandlerError) as closing:
            await submit(_submit_request("req-new"))
        assert _assert_service_error(closing.value).error.reason == "SERVER_CLOSING"
        replay = await submit(_submit_request("req-valid"))
        assert replay.task.summary.task_id == first.task.summary.task_id
        await server.manager.wait_until_no_active()
    finally:
        await server.close()
    assert node.closed


@pytest.mark.asyncio
async def test_start_rolls_back_node_on_registration_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial registration failure closes the owned Node before re-raising."""
    _FakeNode.reset()
    _FakeNode.fail_on = "service"
    _FakeNode.fail_at = 2
    monkeypatch.setattr(server_module, "Node", _FakeNode)
    with pytest.raises(RuntimeError, match="service registration failed"):
        await TaskControlServer.start(
            _config(),
            session=cast(Any, object()),
            registry=_registry(),
        )
    assert len(_FakeNode.instances) == 1
    assert _FakeNode.instances[0].closed


@pytest.mark.asyncio
async def test_close_refuses_active_tasks_and_remains_usable_until_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing stops admission, preserves existing operations, then closes cleanly."""
    server, node = await _start(monkeypatch, block_clients=True)
    client = node.clients["navigation/navigate"]
    submit = node.services["tasks/submit"]
    first = await submit(_submit_request("active"))
    task_id = first.task.summary.task_id
    await client.send_started.wait()

    with pytest.raises(ActiveTasksError) as active:
        await server.close()
    assert active.value.active_count == 1
    assert not node.closed
    assert not server.manager.accepting

    with pytest.raises(ServiceHandlerError) as closing:
        await submit(_submit_request("new-while-closing"))
    assert _assert_service_error(closing.value).error.reason == "SERVER_CLOSING"
    replay = await submit(_submit_request("active"))
    fetched = await node.services["tasks/get"](task_control_pb2.GetTaskRequest(task_id=task_id))
    cancelled = await node.services["tasks/cancel"](
        task_control_pb2.CancelTaskRequest(task_id=task_id)
    )
    assert replay.task.summary.task_id == task_id
    assert fetched.task.summary.task_id == task_id
    assert cancelled.task.summary.status == task_pb2.TASK_STATUS_CANCELING

    client.release.set()
    await server.wait_until_no_active()
    await server.close()
    assert node.closed
    assert node.close_calls == 1
    await server.close()
    assert node.close_calls == 1


@pytest.mark.asyncio
async def test_close_allows_records_that_stopped_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UNKNOWN stops tracking and therefore no longer blocks clean Node shutdown."""
    server, node = await _start(monkeypatch)
    client = node.clients["navigation/navigate"]
    client.raise_unknown = True
    submitted = await node.services["tasks/submit"](_submit_request("unknown-close"))
    await server.manager.wait_until_no_active()
    fetched = await node.services["tasks/get"](
        task_control_pb2.GetTaskRequest(task_id=submitted.task.summary.task_id)
    )
    assert fetched.task.summary.status == task_pb2.TASK_STATUS_UNKNOWN
    await server.close()
    assert node.closed
