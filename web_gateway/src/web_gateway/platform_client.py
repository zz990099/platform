"""Lifespan-scoped SDK entities used by the Web Gateway."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

import zenoh

from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceClient, Subscription, open_session
from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig
from web_gateway.events import PublishedEvent
from web_gateway.models import DeviceStateEvent, TaskStateEvent

type EventConsumer = Callable[[PublishedEvent], None]

_LOGGER = logging.getLogger(__name__)


def _client_config(endpoint: str) -> zenoh.Config:
    """Connect directly to the configured Router without scouting."""
    return zenoh.Config.from_json5(
        json.dumps(
            {
                "mode": "client",
                "connect": {"endpoints": [endpoint]},
                "scouting": {
                    "multicast": {"enabled": False},
                    "gossip": {"enabled": False},
                },
            },
            sort_keys=True,
        )
    )


@dataclass(frozen=True, slots=True)
class _Clients:
    """The eight fixed Service clients owned by one Gateway process."""

    devices_list: ServiceClient[
        device_pb2.ListDevicesRequest,
        device_pb2.ListDevicesReply,
    ]
    devices_get: ServiceClient[
        device_pb2.GetDeviceRequest,
        device_pb2.GetDeviceReply,
    ]
    resources_get: ServiceClient[
        resource_pb2.GetRequest,
        resource_pb2.GetResponse,
    ]
    tasks_submit: ServiceClient[
        task_control_pb2.SubmitTaskRequest,
        task_control_pb2.SubmitTaskResponse,
    ]
    tasks_get: ServiceClient[
        task_control_pb2.GetTaskRequest,
        task_control_pb2.GetTaskResponse,
    ]
    tasks_list: ServiceClient[
        task_control_pb2.ListTasksRequest,
        task_control_pb2.ListTasksResponse,
    ]
    tasks_cancel: ServiceClient[
        task_control_pb2.CancelTaskRequest,
        task_control_pb2.CancelTaskResponse,
    ]
    tasks_list_types: ServiceClient[
        task_control_pb2.ListTaskTypesRequest,
        task_control_pb2.ListTaskTypesResponse,
    ]

    def uids(self) -> tuple[str, ...]:
        """Return the fixed Service UID order."""
        return (
            DEVICE_CATALOG_SERVICE_BINDINGS.list.uid,
            DEVICE_CATALOG_SERVICE_BINDINGS.get.uid,
            RESOURCE_SERVICE_BINDINGS.get.uid,
            TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
            TASK_CONTROL_SERVICE_BINDINGS.get.uid,
            TASK_CONTROL_SERVICE_BINDINGS.list.uid,
            TASK_CONTROL_SERVICE_BINDINGS.cancel.uid,
            TASK_CONTROL_SERVICE_BINDINGS.list_types.uid,
        )


@dataclass(slots=True)
class _EventRelay:
    """Convert LIVE messages into strict browser events and forward to one consumer."""

    codec: MessageCodec
    consumer: EventConsumer | None
    closed: bool = False

    def on_device_state(self, message: device_pb2.DeviceState) -> None:
        """Encode one copied DeviceState without retaining history."""
        if self.closed or self.consumer is None:
            return
        copied = device_pb2.DeviceState()
        copied.CopyFrom(message)
        try:
            data = self.codec.encode_device_state(copied)
        except ValueError as exc:
            _LOGGER.warning(
                "dropping invalid device.state event for %s: %s",
                copied.device_id or "<empty>",
                exc,
            )
            return
        self.consumer(DeviceStateEvent(type="device.state", data=data))

    def on_task_state(self, message: task_pb2.TaskSummary) -> None:
        """Encode one copied TaskSummary without retaining history."""
        if self.closed or self.consumer is None:
            return
        copied = task_pb2.TaskSummary()
        copied.CopyFrom(message)
        try:
            data = self.codec.encode_task_summary(copied)
        except ValueError as exc:
            _LOGGER.warning(
                "dropping invalid task.state event for %s: %s",
                copied.task_id or "<empty>",
                exc,
            )
            return
        self.consumer(TaskStateEvent(type="task.state", data=data))


class PlatformClient:
    """Own one Gateway Node with fixed clients, subscriptions, and cleanup."""

    def __init__(
        self,
        *,
        session: zenoh.Session,
        node: Node,
        clients: _Clients,
        subscriptions: tuple[
            Subscription[device_pb2.DeviceState],
            Subscription[task_pb2.TaskSummary],
        ],
        relay: _EventRelay,
        owns_session: bool,
    ) -> None:
        self._session = session
        self._node = node
        self._clients = clients
        self._subscriptions = subscriptions
        self._relay = relay
        self._owns_session = owns_session
        self._closed = False

    @classmethod
    async def start(
        cls,
        config: GatewayConfig,
        *,
        session: zenoh.Session | None = None,
        codec: MessageCodec | None = None,
        event_consumer: EventConsumer | None = None,
    ) -> Self:
        """Open one Session/Node and create exactly 8 clients and 2 subscriptions."""
        active_codec = codec if codec is not None else MessageCodec()
        owns_session = session is None
        active_session = (
            await open_session(_client_config(config.router_endpoint))
            if session is None
            else session
        )
        node: Node | None = None
        try:
            node = Node("web-gateway", active_session)
            clients = _create_clients(node)
            relay = _EventRelay(codec=active_codec, consumer=event_consumer)
            device_subscription = node.create_subscription(
                DEVICE_CATALOG_SERVICE_BINDINGS.state_uid,
                device_pb2.DeviceState,
                relay.on_device_state,
            )
            task_subscription = node.create_subscription(
                TASK_CONTROL_SERVICE_BINDINGS.state_uid,
                task_pb2.TaskSummary,
                relay.on_task_state,
            )
        except BaseException:
            if node is not None:
                await node.close()
            if owns_session:
                active_session.close()  # pyright: ignore[reportUnknownMemberType]
            raise
        return cls(
            session=active_session,
            node=node,
            clients=clients,
            subscriptions=(device_subscription, task_subscription),
            relay=relay,
            owns_session=owns_session,
        )

    @property
    def client_uids(self) -> tuple[str, ...]:
        """Return the eight Service UIDs created for this Gateway."""
        return self._clients.uids()

    @property
    def subscription_uids(self) -> tuple[str, ...]:
        """Return the two LIVE Subscription UIDs created for this Gateway."""
        return tuple(subscription.uid for subscription in self._subscriptions)

    @property
    def is_closed(self) -> bool:
        """Return whether this Gateway platform client has closed."""
        return self._closed

    async def list_devices(
        self,
        *,
        timeout: float,
    ) -> device_pb2.ListDevicesReply:
        """Read the Device Manager directory."""
        return await self._clients.devices_list.call(
            device_pb2.ListDevicesRequest(),
            timeout=timeout,
        )

    async def get_device(
        self,
        device_id: str,
        *,
        timeout: float,
    ) -> device_pb2.GetDeviceReply:
        """Read one Device Manager record including its optional snapshot."""
        return await self._clients.devices_get.call(
            device_pb2.GetDeviceRequest(device_id=device_id),
            timeout=timeout,
        )

    async def get_resource(
        self,
        resource: resource_pb2.ResourceKey,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        """Read the Resource Manager read-only summary branch."""
        return await self._clients.resources_get.call(
            resource_pb2.GetRequest(resource=resource),
            timeout=timeout,
        )

    async def list_task_types(
        self,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTaskTypesResponse:
        """Read the Task Control registry without caching it in the Gateway."""
        return await self._clients.tasks_list_types.call(
            task_control_pb2.ListTaskTypesRequest(),
            timeout=timeout,
        )

    async def submit_task(
        self,
        request: task_control_pb2.SubmitTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.SubmitTaskResponse:
        """Submit one already-validated browser intent exactly once."""
        return await self._clients.tasks_submit.call(request, timeout=timeout)

    async def get_task(
        self,
        request: task_control_pb2.GetTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.GetTaskResponse:
        """Read one task snapshot or explicitly request one result-wait refresh."""
        return await self._clients.tasks_get.call(request, timeout=timeout)

    async def list_tasks(
        self,
        request: task_control_pb2.ListTasksRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.ListTasksResponse:
        """Read filtered Task Control summaries in server order."""
        return await self._clients.tasks_list.call(request, timeout=timeout)

    async def cancel_task(
        self,
        request: task_control_pb2.CancelTaskRequest,
        *,
        timeout: float,
    ) -> task_control_pb2.CancelTaskResponse:
        """Request one task cancellation without waiting for device stop."""
        return await self._clients.tasks_cancel.call(request, timeout=timeout)

    async def close(self) -> None:
        """Stop event relay, close the Node-owned entities, then an owned Session."""
        if self._closed:
            return
        self._closed = True
        self._relay.closed = True
        try:
            await self._node.close()
        finally:
            if self._owns_session:
                self._session.close()  # pyright: ignore[reportUnknownMemberType]


def _create_clients(node: Node) -> _Clients:
    """Create the fixed eight Service clients in deterministic order."""
    devices_list = node.create_client(
        DEVICE_CATALOG_SERVICE_BINDINGS.list.uid,
        DEVICE_CATALOG_SERVICE_BINDINGS.list.spec,
    )
    devices_get = node.create_client(
        DEVICE_CATALOG_SERVICE_BINDINGS.get.uid,
        DEVICE_CATALOG_SERVICE_BINDINGS.get.spec,
    )
    resources_get = node.create_client(
        RESOURCE_SERVICE_BINDINGS.get.uid,
        RESOURCE_SERVICE_BINDINGS.get.spec,
    )
    tasks_submit = node.create_client(
        TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
        TASK_CONTROL_SERVICE_BINDINGS.submit.spec,
    )
    tasks_get = node.create_client(
        TASK_CONTROL_SERVICE_BINDINGS.get.uid,
        TASK_CONTROL_SERVICE_BINDINGS.get.spec,
    )
    tasks_list = node.create_client(
        TASK_CONTROL_SERVICE_BINDINGS.list.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list.spec,
    )
    tasks_cancel = node.create_client(
        TASK_CONTROL_SERVICE_BINDINGS.cancel.uid,
        TASK_CONTROL_SERVICE_BINDINGS.cancel.spec,
    )
    tasks_list_types = node.create_client(
        TASK_CONTROL_SERVICE_BINDINGS.list_types.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list_types.spec,
    )
    return _Clients(
        devices_list=devices_list,
        devices_get=devices_get,
        resources_get=resources_get,
        tasks_submit=tasks_submit,
        tasks_get=tasks_get,
        tasks_list=tasks_list,
        tasks_cancel=tasks_cancel,
        tasks_list_types=tasks_list_types,
    )


__all__ = ["EventConsumer", "PlatformClient"]
