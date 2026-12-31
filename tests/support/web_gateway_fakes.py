"""Controllable service and SDK fakes for Web Gateway tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from google.protobuf import any_pb2, message

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_sdk import ServiceSpec
from command_platform_sdk.platform.contract.v1 import error_pb2
from web_gateway.values import rfc3339_to_timestamp


def _string_list() -> list[str]:
    return []


def _device_info_list() -> list[device_pb2.DeviceInfo]:
    return []


def _device_states() -> dict[str, device_pb2.DeviceState | BaseException]:
    return {}


def _device_replies() -> dict[str, device_pb2.GetDeviceReply | BaseException]:
    return {}


def _resource_responses() -> dict[str, resource_pb2.GetResponse | BaseException]:
    return {}


def _calls() -> list[tuple[str, str]]:
    return []


def _resource_requests() -> list[resource_pb2.GetRequest]:
    return []


def _call_requests() -> list[tuple[message.Message, float]]:
    return []


def _task_type_infos() -> list[task_control_pb2.TaskTypeInfo]:
    return [
        task_control_pb2.TaskTypeInfo(
            task_type="move_to",
            display_name="前往目标位置",
            description="控制指定设备前往给定坐标",
            params_type="command_platform.builtin_tasks.v1.MoveToParams",
            feedback_type="command_platform.devices.v1.NavigateFeedback",
            result_type="command_platform.devices.v1.NavigateResult",
        )
    ]


def _task_summaries() -> list[task_pb2.TaskSummary]:
    return []


def _task_info_map() -> dict[str, task_pb2.TaskInfo | BaseException]:
    return {}


def _submit_requests() -> list[task_control_pb2.SubmitTaskRequest]:
    return []


def _get_requests() -> list[task_control_pb2.GetTaskRequest]:
    return []


def _list_task_requests() -> list[task_control_pb2.ListTasksRequest]:
    return []


def _cancel_requests() -> list[task_control_pb2.CancelTaskRequest]:
    return []


def _task_timeouts() -> list[tuple[str, float]]:
    return []


@dataclass(slots=True)
class FakeSession:
    """Track Session closure when the Gateway owns it."""

    events: list[str] = field(default_factory=_string_list)
    closed: bool = False
    close_count: int = 0

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.close_count += 1
        self.events.append("session.close")

    def is_closed(self) -> bool:
        return self.closed


class FakeWebSocket:
    """In-memory WebSocket test double with optional sender pause and close tracking."""

    def __init__(
        self,
        *,
        pause_after: int | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.pause_after = pause_after
        self.events = [] if events is None else events
        self.accepted = False
        self.sent: list[str] = []
        self.close_codes: list[int] = []
        self.send_calls = 0
        self.send_gate: asyncio.Event = asyncio.Event()
        self.paused_started: asyncio.Event = asyncio.Event()
        self.disconnect: asyncio.Event = asyncio.Event()

    async def accept(self) -> None:
        self.accepted = True
        self.events.append("websocket.accept")

    async def send_text(self, data: str) -> None:
        self.send_calls += 1
        if self.pause_after is not None and self.send_calls > self.pause_after:
            self.paused_started.set()
            await self.send_gate.wait()
        self.sent.append(data)

    async def receive(self) -> object:
        await self.disconnect.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        del reason
        self.close_codes.append(code)
        self.events.append(f"websocket.close:{code}")
        self.disconnect.set()


@dataclass(slots=True)
class FakeClient:
    uid: str
    spec: object
    events: list[str]
    call_result: object | None = None
    call_requests: list[tuple[message.Message, float]] = field(default_factory=_call_requests)
    closed: bool = False

    async def call(
        self,
        request: message.Message,
        *,
        timeout: float,
    ) -> object:
        self.call_requests.append((request, timeout))
        if isinstance(self.call_result, BaseException):
            raise self.call_result
        if self.call_result is None:
            raise AssertionError(f"no call result configured for {self.uid}")
        return self.call_result

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.events.append(f"client.close:{self.uid}")


@dataclass(slots=True)
class FakeSubscription:
    uid: str
    message_type: type[message.Message]
    callback: Callable[[Any], None]
    events: list[str]
    closed: bool = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.events.append(f"subscription.close:{self.uid}")


class FakeNode:
    """Fake SDK Node counting clients, subscriptions, and reverse cleanup."""

    def __init__(
        self,
        name: str,
        session: object,
        *,
        events: list[str] | None = None,
        fail_on_client_uid: str | None = None,
        fail_on_subscription_uid: str | None = None,
    ) -> None:
        self.name = name
        self.session = session
        self.events = [] if events is None else events
        self.fail_on_client_uid = fail_on_client_uid
        self.fail_on_subscription_uid = fail_on_subscription_uid
        self.clients: list[FakeClient] = []
        self.subscriptions: list[FakeSubscription] = []
        self.action_client_count = 0
        self.closed = False
        self.close_count = 0

    def create_client(
        self,
        uid: str,
        spec: ServiceSpec[Any, Any],
    ) -> FakeClient:
        if uid == self.fail_on_client_uid:
            raise RuntimeError(f"injected client creation failure for {uid}")
        client = FakeClient(uid=uid, spec=spec, events=self.events)
        self.clients.append(client)
        self.events.append(f"client.create:{uid}")
        return client

    def create_subscription(
        self,
        uid: str,
        message_type: type[message.Message],
        callback: Callable[[Any], None],
    ) -> FakeSubscription:
        if uid == self.fail_on_subscription_uid:
            raise RuntimeError(f"injected subscription creation failure for {uid}")
        subscription = FakeSubscription(
            uid=uid,
            message_type=message_type,
            callback=callback,
            events=self.events,
        )
        self.subscriptions.append(subscription)
        self.events.append(f"subscription.create:{uid}")
        return subscription

    def create_action_client(self, *_args: object, **_kwargs: object) -> object:
        self.action_client_count += 1
        raise AssertionError("Web Gateway must not create ActionClient")

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.close_count += 1
        self.events.append("node.close")
        for subscription in reversed(self.subscriptions):
            subscription.close()
        for client in reversed(self.clients):
            client.close()


@dataclass(slots=True)
class FakeDevicePlatform:
    """Controllable async platform used by Gateway aggregation and app tests."""

    directory: list[device_pb2.DeviceInfo] = field(default_factory=_device_info_list)
    states: dict[str, device_pb2.DeviceState | BaseException] = field(
        default_factory=_device_states
    )
    device_replies: dict[str, device_pb2.GetDeviceReply | BaseException] = field(
        default_factory=_device_replies
    )
    resources: dict[str, resource_pb2.GetResponse | BaseException] = field(
        default_factory=_resource_responses
    )
    directory_error: BaseException | None = None
    directory_reply_error: error_pb2.Error | None = None
    block_directory: bool = False
    block_queries: bool = False
    saturated_at: int | None = None
    events: list[str] = field(default_factory=_string_list)
    calls: list[tuple[str, str]] = field(default_factory=_calls)
    resource_requests: list[resource_pb2.GetRequest] = field(default_factory=_resource_requests)
    active_total: int = 0
    peak_total: int = 0
    active_children: int = 0
    peak_children: int = 0
    cancelled_children: int = 0
    closed: bool = False
    _release: asyncio.Event = field(default_factory=asyncio.Event)
    query_started: asyncio.Event = field(default_factory=asyncio.Event)
    saturated: asyncio.Event = field(default_factory=asyncio.Event)

    def release(self) -> None:
        self._release.set()

    async def list_devices(
        self,
        *,
        timeout: float,
    ) -> device_pb2.ListDevicesReply:
        del timeout
        self._enter_total()
        self.calls.append(("list", ""))
        try:
            if self.block_directory:
                await self._release.wait()
            if self.directory_error is not None:
                raise self.directory_error
            reply = device_pb2.ListDevicesReply(devices=self.directory)
            if self.directory_reply_error is not None:
                reply.error.CopyFrom(self.directory_reply_error)
            return reply
        finally:
            self._leave_total()

    async def get_device(
        self,
        device_id: str,
        *,
        timeout: float,
    ) -> device_pb2.GetDeviceReply:
        del timeout
        self._enter_total()
        self._enter_child()
        self.calls.append(("get", device_id))
        try:
            await self._wait_for_children()
            reply = self.device_replies.get(device_id)
            if isinstance(reply, BaseException):
                raise reply
            if reply is not None:
                return reply
            value = self.states.get(device_id)
            if isinstance(value, BaseException):
                raise value
            info = self._info(device_id)
            record = device_pb2.DeviceRecord(info=info)
            if value is not None:
                record.state.CopyFrom(value)
            return device_pb2.GetDeviceReply(device=record)
        finally:
            self._leave_child()
            self._leave_total()

    async def get_resource(
        self,
        resource: resource_pb2.ResourceKey,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        del timeout
        self._enter_total()
        self._enter_child()
        request = resource_pb2.GetRequest(resource=resource)
        self.resource_requests.append(request)
        self.calls.append(("resource", resource.resource_id))
        try:
            await self._wait_for_children()
            value = self.resources.get(resource.resource_id)
            if isinstance(value, BaseException):
                raise value
            if value is not None:
                return value
            return resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
        finally:
            self._leave_child()
            self._leave_total()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.events.append("platform.close")

    def _info(self, device_id: str) -> device_pb2.DeviceInfo:
        for info in self.directory:
            if info.device_id == device_id:
                return info
        return device_pb2.DeviceInfo(device_id=device_id)

    def _enter_total(self) -> None:
        self.active_total += 1
        self.peak_total = max(self.peak_total, self.active_total)

    def _leave_total(self) -> None:
        self.active_total -= 1

    def _enter_child(self) -> None:
        self.active_children += 1
        self.peak_children = max(self.peak_children, self.active_children)

    def _leave_child(self) -> None:
        self.active_children -= 1

    async def _wait_for_children(self) -> None:
        if not self.block_queries:
            return
        self.query_started.set()
        if self.saturated_at is not None and self.active_children >= self.saturated_at:
            self.saturated.set()
        try:
            await self._release.wait()
        except asyncio.CancelledError:
            self.cancelled_children += 1
            self.events.append("query.cancelled")
            raise


def make_device_info(
    device_id: str,
    *,
    name: str | None = None,
    actions: list[str] | None = None,
    services: list[str] | None = None,
    events: list[str] | None = None,
) -> device_pb2.DeviceInfo:
    """Build one deterministic DeviceInfo for tests."""
    return device_pb2.DeviceInfo(
        device_id=device_id,
        name=device_id if name is None else name,
        device_type="mock",
        adapter_name="fleet_a",
        supported_actions=[] if actions is None else actions,
        supported_services=[] if services is None else services,
        supported_events=[] if events is None else events,
    )


def make_device_state(
    device_id: str,
    *,
    connected: bool = True,
    frame_id: str = "map2",
    x: float = 10.0,
    y: float = 5.0,
    z: float = 0.0,
    with_orientation: bool = True,
    observed_at: str = "2026-12-26T10:00:00Z",
) -> device_pb2.DeviceState:
    """Build one deterministic DeviceState with an optional orientation."""
    state = device_pb2.DeviceState(device_id=device_id, connected=connected)
    state.observed_at.CopyFrom(rfc3339_to_timestamp(observed_at))
    state.pose.position.local.CopyFrom(geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z))
    if with_orientation:
        state.pose.orientation.w = 1.0
    return state


def make_task_summary(
    *,
    task_id: str = "008e305f-858a-40ff-97ca-367535e997e0",
    task_type: str = "move_to",
    status: task_pb2.TaskStatus = task_pb2.TASK_STATUS_RUNNING,
    revision: int = 1,
) -> task_pb2.TaskSummary:
    """Build one deterministic TaskSummary for LIVE relay tests."""
    summary = task_pb2.TaskSummary(
        task_id=task_id,
        task_type=task_type,
        status=status,
        revision=revision,
    )
    summary.created_at.CopyFrom(rfc3339_to_timestamp("2026-12-26T10:00:00Z"))
    return summary


def make_task_info(
    *,
    task_id: str = "008e305f-858a-40ff-97ca-367535e997e0",
    task_type: str = "move_to",
    status: task_pb2.TaskStatus = task_pb2.TASK_STATUS_RUNNING,
    revision: int = 1,
    with_params: bool = True,
) -> task_pb2.TaskInfo:
    """Build one deterministic TaskInfo with a packed move_to params payload."""
    info = task_pb2.TaskInfo(
        summary=make_task_summary(
            task_id=task_id,
            task_type=task_type,
            status=status,
            revision=revision,
        )
    )
    if with_params:
        params = any_pb2.Any()
        params.Pack(
            move_to_pb2.MoveToParams(
                device_id="UAV-001",
                target=geometry_pb2.Position(
                    local=geometry_pb2.LocalPosition(
                        frame_id="map2",
                        x=20.0,
                        y=35.0,
                        z=0.0,
                    )
                ),
                speed_mps=1.0,
            )
        )
        info.params.CopyFrom(params)
    return info


@dataclass(slots=True)
class FakeGatewayPlatform(FakeDevicePlatform):
    """Device and Task Control fakes sharing one lifespan-scoped platform object."""

    task_type_infos: list[task_control_pb2.TaskTypeInfo] = field(default_factory=_task_type_infos)
    task_summaries: list[task_pb2.TaskSummary] = field(default_factory=_task_summaries)
    get_task_infos: dict[str, task_pb2.TaskInfo | BaseException] = field(
        default_factory=_task_info_map
    )
    cancel_task_infos: dict[str, task_pb2.TaskInfo | BaseException] = field(
        default_factory=_task_info_map
    )
    list_types_error: BaseException | None = None
    submit_error: BaseException | None = None
    get_task_error: BaseException | None = None
    list_task_error: BaseException | None = None
    cancel_task_error: BaseException | None = None
    submit_response: task_control_pb2.SubmitTaskResponse | None = None
    list_task_response: task_control_pb2.ListTasksResponse | None = None
    block_task_operation: str | None = None
    task_release: asyncio.Event = field(default_factory=asyncio.Event)
    task_started: asyncio.Event = field(default_factory=asyncio.Event)
    active_task_calls: int = 0
    cancelled_task_calls: int = 0
    submit_requests: list[task_control_pb2.SubmitTaskRequest] = field(
        default_factory=_submit_requests
    )
    get_requests: list[task_control_pb2.GetTaskRequest] = field(default_factory=_get_requests)
    list_task_requests: list[task_control_pb2.ListTasksRequest] = field(
        default_factory=_list_task_requests
    )
    cancel_requests: list[task_control_pb2.CancelTaskRequest] = field(
        default_factory=_cancel_requests
    )
    task_timeouts: list[tuple[str, float]] = field(default_factory=_task_timeouts)

    async def list_task_types(
        self,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTaskTypesResponse:
        self.task_timeouts.append(("list_types", timeout))
        await self._task_barrier("list_types")
        if self.list_types_error is not None:
            raise self.list_types_error
        return task_control_pb2.ListTaskTypesResponse(types=self.task_type_infos)

    async def submit_task(
        self,
        request: task_control_pb2.SubmitTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.SubmitTaskResponse:
        self.task_timeouts.append(("submit", timeout))
        self.submit_requests.append(request)
        await self._task_barrier("submit")
        if self.submit_error is not None:
            raise self.submit_error
        if self.submit_response is not None:
            return self.submit_response
        summary = make_task_summary(
            task_type=request.task_type,
            status=task_pb2.TASK_STATUS_PENDING,
        )
        return task_control_pb2.SubmitTaskResponse(
            task=task_pb2.TaskInfo(summary=summary, params=request.params)
        )

    async def get_task(
        self,
        request: task_control_pb2.GetTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.GetTaskResponse:
        self.task_timeouts.append(("get", timeout))
        self.get_requests.append(request)
        await self._task_barrier("get")
        if self.get_task_error is not None:
            raise self.get_task_error
        configured = self.get_task_infos.get(request.task_id or request.request_id)
        if isinstance(configured, BaseException):
            raise configured
        if configured is not None:
            return task_control_pb2.GetTaskResponse(task=configured)
        status = (
            task_pb2.TASK_STATUS_CANCELING
            if request.refresh_result
            else task_pb2.TASK_STATUS_RUNNING
        )
        return task_control_pb2.GetTaskResponse(
            task=make_task_info(task_id=request.task_id, status=status)
        )

    async def list_tasks(
        self,
        request: task_control_pb2.ListTasksRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTasksResponse:
        self.task_timeouts.append(("list", timeout))
        self.list_task_requests.append(request)
        await self._task_barrier("list")
        if self.list_task_error is not None:
            raise self.list_task_error
        if self.list_task_response is not None:
            return self.list_task_response
        return task_control_pb2.ListTasksResponse(tasks=self.task_summaries)

    async def cancel_task(
        self,
        request: task_control_pb2.CancelTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.CancelTaskResponse:
        self.task_timeouts.append(("cancel", timeout))
        self.cancel_requests.append(request)
        await self._task_barrier("cancel")
        if self.cancel_task_error is not None:
            raise self.cancel_task_error
        configured = self.cancel_task_infos.get(request.task_id)
        if isinstance(configured, BaseException):
            raise configured
        if configured is not None:
            return task_control_pb2.CancelTaskResponse(task=configured)
        return task_control_pb2.CancelTaskResponse(
            task=make_task_info(
                task_id=request.task_id,
                status=task_pb2.TASK_STATUS_CANCELING,
                revision=2,
            )
        )

    async def _task_barrier(self, operation: str) -> None:
        self.active_task_calls += 1
        try:
            if self.block_task_operation != operation:
                return
            self.task_started.set()
            try:
                await self.task_release.wait()
            except asyncio.CancelledError:
                self.cancelled_task_calls += 1
                self.events.append(f"task.cancelled:{operation}")
                raise
        finally:
            self.active_task_calls -= 1


__all__ = [
    "FakeClient",
    "FakeDevicePlatform",
    "FakeGatewayPlatform",
    "FakeNode",
    "FakeSession",
    "FakeSubscription",
    "FakeWebSocket",
    "make_device_info",
    "make_device_state",
    "make_task_info",
    "make_task_summary",
]
