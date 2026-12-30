"""SDK Node runtime exposing the Device Manager read-only catalog and plugin endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Protocol, Self, cast

import zenoh
from google.protobuf import descriptor as protobuf_descriptor
from google.protobuf import message

from command_platform.devices.v1 import device_pb2
from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_runtime import PROCESS_METRICS
from command_platform_sdk import ActionServer, ActiveGoalsError, Node, Publisher
from command_platform_sdk.platform.contract.v1 import error_pb2
from device_devkit import (
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
    EventDeclaration,
    EventPublishError,
    ServiceDeclaration,
)
from device_manager.actions import bind_action_servers
from device_manager.config import DeviceManagerConfig
from device_manager.errors import (
    DeviceManagerCloseError,
    DeviceManagerError,
)
from device_manager.execution import ClaimedActionExecutor, ZenohResourceClaimService
from device_manager.index import DeviceIndex
from device_manager.manager import DeviceManager

LIST_DEVICES_SPEC = DEVICE_CATALOG_SERVICE_BINDINGS.list.spec
GET_DEVICE_SPEC = DEVICE_CATALOG_SERVICE_BINDINGS.get.spec
_ERROR_FIELD_TYPE = error_pb2.Error.DESCRIPTOR.full_name


class _ErrorCarryingResponse(Protocol):
    error: error_pb2.Error


class _MessageType(Protocol):
    DESCRIPTOR: protobuf_descriptor.Descriptor


class _ServiceRoutingError(RuntimeError):
    """Raised when a response contract cannot represent a structured routing error."""


def _new_event_publishers() -> dict[str, Publisher[message.Message]]:
    return {}


@dataclass(slots=True)
class _RuntimeBindings:
    declarations: DeclarationTable = field(default_factory=DeclarationTable)
    event_publishers: dict[str, Publisher[message.Message]] = field(
        default_factory=_new_event_publishers
    )


class _GoalAdmissionGate:
    """Synchronous Goal admission switch owned by the Device Manager event loop."""

    def __init__(self) -> None:
        self._accepting = True

    @property
    def accepting(self) -> bool:
        """Return whether new Action Goals may enter ordinary ActionServers."""
        return self._accepting

    def stop_accepting(self) -> None:
        """Atomically stop admitting new Goals while preserving accepted work."""
        self._accepting = False


def _typed_message_class(value: type[message.Message]) -> type[_MessageType]:
    return cast(type[_MessageType], value)


def _service_error_response(
    response_type: type[message.Message],
    *,
    code: error_pb2.ErrorCode,
    reason: str,
    detail: str,
) -> message.Message:
    """Return a typed error response or fail so the SDK emits a native rejection."""
    descriptor = _typed_message_class(response_type).DESCRIPTOR
    error_field = descriptor.fields_by_name.get("error")
    if (
        error_field is None
        or error_field.is_repeated
        or error_field.type != protobuf_descriptor.FieldDescriptor.TYPE_MESSAGE
        or error_field.message_type is None
        or error_field.message_type.full_name != _ERROR_FIELD_TYPE
    ):
        raise _ServiceRoutingError(
            f"response {descriptor.full_name} cannot carry {_ERROR_FIELD_TYPE}"
        )
    response = cast(_ErrorCarryingResponse, response_type())
    response.error.CopyFrom(
        error_pb2.Error(
            code=code,
            reason=reason,
            message=detail,
        )
    )
    return cast(message.Message, response)


def _device_info(instance: DeviceInstance) -> device_pb2.DeviceInfo:
    """Build a directory entry while deriving capability lists from declarations."""
    supplied = instance.to_device_info()
    return device_pb2.DeviceInfo(
        device_id=instance.device_id,
        name=supplied.name,
        device_type=supplied.device_type,
        adapter_name=instance.adapter.config_name,
        supported_actions=list(instance.supported_actions),
        supported_services=list(instance.supported_services),
        supported_events=list(instance.supported_events),
    )


def _list_devices(
    index: DeviceIndex,
    _request: device_pb2.ListDevicesRequest,
) -> device_pb2.ListDevicesReply:
    return device_pb2.ListDevicesReply(
        devices=[_device_info(instance) for instance in index.devices]
    )


def _get_device(
    index: DeviceIndex,
    request: device_pb2.GetDeviceRequest,
) -> device_pb2.GetDeviceReply:
    instance = index.get(request.device_id)
    if instance is None:
        return device_pb2.GetDeviceReply(
            error=error_pb2.Error(
                code=error_pb2.ERROR_CODE_UNSPECIFIED,
                reason="DEVICE_NOT_FOUND",
                message=f"device {request.device_id!r} was not found",
            )
        )
    record = device_pb2.DeviceRecord(info=_device_info(instance))
    state = index.get_state(request.device_id)
    if state is not None:
        record.state.CopyFrom(state)
    return device_pb2.GetDeviceReply(device=record)


def _plugin_service_handler(
    *,
    uid: str,
    response_type: type[message.Message],
    index: DeviceIndex,
    declarations: DeclarationTable,
) -> Callable[[Any], Awaitable[Any]]:
    async def handler(request: Any) -> Any:
        device_id = request.device_id
        if not isinstance(device_id, str) or not device_id.strip():
            return _service_error_response(
                response_type,
                code=error_pb2.ERROR_CODE_UNSPECIFIED,
                reason="DEVICE_NOT_FOUND",
                detail="service request requires a non-empty device_id",
            )
        instance = index.get(device_id)
        if instance is None:
            return _service_error_response(
                response_type,
                code=error_pb2.ERROR_CODE_UNSPECIFIED,
                reason="DEVICE_NOT_FOUND",
                detail=f"device {device_id!r} was not found",
            )
        state = index.get_state(device_id)
        if state is None or not state.connected:
            return _service_error_response(
                response_type,
                code=error_pb2.ERROR_CODE_UNAVAILABLE,
                reason="DEVICE_OFFLINE",
                detail=f"device {device_id!r} is offline",
            )
        if uid not in instance.supported_services:
            return _service_error_response(
                response_type,
                code=error_pb2.ERROR_CODE_UNAVAILABLE,
                reason="UNSUPPORTED_SERVICE",
                detail=f"device {device_id!r} does not support service {uid!r}",
            )
        stored_handler = declarations.service_handler(uid, instance.adapter.config_name)
        return await stored_handler(instance, request)

    return handler


def _publish_plugin_event(
    bindings: _RuntimeBindings,
    instance: DeviceInstance,
    uid: str,
    payload: message.Message,
) -> None:
    declaration = bindings.declarations.declaration(uid)
    if not isinstance(declaration, EventDeclaration):
        raise EventPublishError(f"UID {uid!r} is not a registered device Event")
    if uid not in instance.supported_events:
        raise EventPublishError(
            f"device {instance.device_id!r} is not authorized to publish Event {uid!r}"
        )
    if type(payload) is not declaration.message_type:
        raise TypeError(
            f"event {uid!r} expects {declaration.message_type.__name__}, "
            f"got {type(payload).__name__}"
        )
    payload_device_id = cast(Any, payload).device_id
    if payload_device_id != instance.device_id:
        raise EventPublishError(
            f"event {uid!r} device_id {payload_device_id!r} does not match "
            f"source device {instance.device_id!r}"
        )
    publisher = bindings.event_publishers.get(uid)
    if publisher is None:
        raise EventPublishError(f"Event {uid!r} has no host publisher")
    publisher.publish(payload)


def _create_runtime_entities(
    *,
    node: Node,
    index: DeviceIndex,
    bindings: _RuntimeBindings,
    declarations: DeclarationTable,
) -> None:
    bindings.declarations = declarations

    for declaration in declarations.entries:
        if isinstance(declaration, EventDeclaration):
            publisher = node.create_publisher(
                declaration.uid,
                declaration.message_type,
            )
            bindings.event_publishers[declaration.uid] = publisher
        elif isinstance(declaration, ServiceDeclaration):
            handler = _plugin_service_handler(
                uid=declaration.uid,
                response_type=cast(type[message.Message], declaration.spec.response_type),
                index=index,
                declarations=declarations,
            )
            node.create_service(declaration.uid, declaration.spec, handler)

    async def list_devices(
        request: device_pb2.ListDevicesRequest,
    ) -> device_pb2.ListDevicesReply:
        return _list_devices(index, request)

    async def get_device(
        request: device_pb2.GetDeviceRequest,
    ) -> device_pb2.GetDeviceReply:
        return _get_device(index, request)

    node.create_service(
        DEVICE_CATALOG_SERVICE_BINDINGS.list.uid,
        LIST_DEVICES_SPEC,
        list_devices,
    )
    node.create_service(
        DEVICE_CATALOG_SERVICE_BINDINGS.get.uid,
        GET_DEVICE_SPEC,
        get_device,
    )


class DeviceManagerRuntime:
    """Own the Device Manager Node and coordinate Adapter/Node/resource cleanup."""

    def __init__(
        self,
        *,
        config: DeviceManagerConfig,
        session: zenoh.Session,
        node: Node,
        state_publisher: Publisher[device_pb2.DeviceState],
        index: DeviceIndex,
        manager: DeviceManager,
        action_servers: dict[str, ActionServer[Any, Any, Any]],
        goal_gate: _GoalAdmissionGate | None = None,
        action_executor: ClaimedActionExecutor | None = None,
    ) -> None:
        self._config = config
        self._session = session
        self._node = node
        self._state_publisher = state_publisher
        self._index = index
        self._manager = manager
        self._action_servers = dict(action_servers)
        self._goal_gate = goal_gate
        self._action_executor = action_executor
        self._closed = False

    @classmethod
    async def start(
        cls,
        config: DeviceManagerConfig,
        *,
        session: zenoh.Session,
        site_id: str | None = None,
    ) -> Self:
        """Assemble Adapters and Node endpoints on the caller-owned Session.

        Supplying ``site_id`` enables the production arbitration path by creating
        real Resource Service clients and binding one ordinary ActionServer for
        every merged Action declaration. Omitting it preserves the Phase 2
        read-only runtime.
        """
        node = Node("device-manager", session)
        bindings = _RuntimeBindings()
        action_servers: dict[str, ActionServer[Any, Any, Any]] = {}
        action_executor: ClaimedActionExecutor | None = None
        goal_gate = _GoalAdmissionGate()
        try:
            state_publisher = node.create_publisher(
                "devices/state",
                device_pb2.DeviceState,
            )

            def publish_event(
                instance: DeviceInstance,
                uid: str,
                payload: message.Message,
            ) -> None:
                _publish_plugin_event(bindings, instance, uid, payload)

            def publish_state(
                _instance: DeviceInstance,
                state: device_pb2.DeviceState,
            ) -> None:
                state_publisher.publish(state)

            index = DeviceIndex(
                event_publisher=publish_event,
                state_publisher=publish_state,
                metrics=PROCESS_METRICS if site_id is not None else None,
            )
            if site_id is not None:
                resource_claims = ZenohResourceClaimService.from_node(node)
                action_executor = ClaimedActionExecutor(
                    site_id=site_id,
                    index=index,
                    resources=resource_claims,
                    metrics=PROCESS_METRICS,
                )

            async def startup_hook(
                declarations: DeclarationTable,
                _adapters: tuple[DeviceAdapter[Any], ...],
            ) -> None:
                _create_runtime_entities(
                    node=node,
                    index=index,
                    bindings=bindings,
                    declarations=declarations,
                )
                if action_executor is not None:
                    action_servers.update(
                        bind_action_servers(
                            node=node,
                            index=index,
                            declarations=declarations,
                            executor=action_executor,
                            max_goals=config.action_max_goals,
                            result_timeout=config.action_result_timeout_s,
                            accepting=lambda: goal_gate.accepting,
                        )
                    )

            manager = await DeviceManager.start(
                config,
                host=index,
                startup_hook=startup_hook,
            )
        except Exception as primary:
            try:
                await node.close()
            except Exception as cleanup:
                raise DeviceManagerError(
                    f"runtime startup failed: {primary}; "
                    f"node cleanup failed: {type(cleanup).__name__}: {cleanup}"
                ) from primary
            raise

        return cls(
            config=config,
            session=session,
            node=node,
            state_publisher=state_publisher,
            index=index,
            manager=manager,
            action_servers=action_servers,
            goal_gate=goal_gate,
            action_executor=action_executor,
        )

    @property
    def config(self) -> DeviceManagerConfig:
        """Return the validated Device Manager configuration."""
        return self._config

    @property
    def session(self) -> zenoh.Session:
        """Return the caller-owned shared Zenoh Session."""
        return self._session

    @property
    def node(self) -> Node:
        """Return the Device Manager SDK Node."""
        return self._node

    @property
    def state_publisher(self) -> Publisher[device_pb2.DeviceState]:
        """Return the global devices/state LIVE publisher."""
        return self._state_publisher

    @property
    def index(self) -> DeviceIndex:
        """Return the Core-owned site device index and snapshot store."""
        return self._index

    @property
    def manager(self) -> DeviceManager:
        """Return the loaded Adapter and resource manager."""
        return self._manager

    @property
    def is_closed(self) -> bool:
        """Return whether runtime cleanup has started."""
        return self._closed

    @property
    def accepting_goals(self) -> bool:
        """Return whether ordinary ActionServers still admit new Goals."""
        return self._goal_gate.accepting if self._goal_gate is not None else True

    @property
    def active_goal_counts(self) -> dict[str, int]:
        """Return non-zero unfinished Goal counts by Action UID."""
        counts: dict[str, int] = {}
        for uid, server in self._action_servers.items():
            unfinished = server.unfinished_goal_count
            if unfinished:
                counts[uid] = unfinished
        return counts

    @property
    def pending_claim_count(self) -> int:
        """Return exact claims retained for explicit cleanup verification."""
        executor = self._action_executor
        return 0 if executor is None else len(executor.pending_claims)

    def stop_accepting_goals(self) -> None:
        """Stop admitting new Goals without disturbing accepted operations."""
        if self._goal_gate is not None:
            self._goal_gate.stop_accepting()

    async def close(self) -> None:
        """Refuse active Goals, then stop Adapters, Node, and resources; keep Session open."""
        if self._closed:
            return
        self.stop_accepting_goals()
        active_goals = self.active_goal_counts
        if active_goals:
            raise ActiveGoalsError(active_goals)
        self._closed = True
        errors: list[tuple[str, Exception]] = []
        try:
            await self._manager.stop_adapters()
        except DeviceManagerCloseError as close_error:
            errors.extend(close_error.errors)
        except Exception as exc:
            errors.append(("adapters", exc))
        try:
            await self._node.close()
        except Exception as exc:
            errors.append(("node", exc))
        try:
            await self._manager.close_resources()
        except DeviceManagerCloseError as close_error:
            errors.extend(close_error.errors)
        except Exception as exc:
            errors.append(("resources", exc))
        if errors:
            raise DeviceManagerCloseError(tuple(errors))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()


__all__ = [
    "GET_DEVICE_SPEC",
    "LIST_DEVICES_SPEC",
    "DeviceManagerRuntime",
]
