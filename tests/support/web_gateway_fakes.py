"""Controllable service and SDK fakes for Web Gateway tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from google.protobuf import message

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_pb2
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
    status: task_pb2.TaskStatus = task_pb2.TASK_STATUS_RUNNING,
    revision: int = 1,
) -> task_pb2.TaskSummary:
    """Build one deterministic TaskSummary for LIVE relay tests."""
    summary = task_pb2.TaskSummary(
        task_id=task_id,
        task_type="move_to",
        status=status,
        revision=revision,
    )
    summary.created_at.CopyFrom(rfc3339_to_timestamp("2026-12-26T10:00:00Z"))
    return summary


__all__ = [
    "FakeClient",
    "FakeDevicePlatform",
    "FakeNode",
    "FakeSession",
    "FakeSubscription",
    "make_device_info",
    "make_device_state",
    "make_task_summary",
]
