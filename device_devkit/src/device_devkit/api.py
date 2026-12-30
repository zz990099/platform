"""Public device adapter development kit."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, cast

from google.protobuf import descriptor as protobuf_descriptor
from google.protobuf import message

from command_platform.common.v1 import task_pb2
from command_platform.devices.v1 import device_pb2
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    InvalidUidError,
    Outcome,
    ServiceSpec,
    action_endpoints,
    validate_uid,
)

PLATFORM_RESERVED_UIDS = frozenset({"devices/get", "devices/list", "devices/state"})
_TASK_HEADER_FULL_NAME = task_pb2.TaskHeader.DESCRIPTOR.full_name
type StoredActionHandler = Callable[
    [DeviceInstance, GoalContext[Any, Any]],
    Awaitable[Outcome[Any]],
]
type StoredServiceHandler = Callable[[DeviceInstance, Any], Awaitable[Any]]


class _MessageClass(Protocol):
    DESCRIPTOR: protobuf_descriptor.Descriptor


class _DeviceIdMessage(Protocol):
    device_id: str


class InterfaceKind(StrEnum):
    """The three public kinds of device interface declaration."""

    ACTION = "action"
    SERVICE = "service"
    EVENT = "event"


class DeclarationError(ValueError):
    """Raised when a plugin interface declaration is invalid or conflicts."""


class EventPublishError(ValueError):
    """Raised when an instance attempts an invalid event publication."""


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _is_async_callable(callback: object) -> bool:
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _require_async_callable(callback: object, *, label: str) -> None:
    if not _is_async_callable(callback):
        raise TypeError(f"{label} must be an asynchronous callable")


def _require_message_type(value: object, *, label: str) -> type[message.Message]:
    if (
        not isinstance(value, type)
        or not issubclass(value, message.Message)
        or value is message.Message
    ):
        raise DeclarationError(f"{label} must be a generated Protobuf message class")
    descriptor_value = cast(object, getattr(value, "DESCRIPTOR", None))
    if not isinstance(descriptor_value, protobuf_descriptor.Descriptor):
        raise DeclarationError(f"{label} is missing a Protobuf message descriptor")
    return value


def _require_action_spec(
    value: object,
    *,
    config_name: str,
    uid: str,
) -> ActionSpec[Any, Any, Any]:
    if not isinstance(value, ActionSpec):
        raise TypeError(f"config {config_name!r} Action {uid!r} requires an ActionSpec")
    return cast(ActionSpec[Any, Any, Any], value)


def _require_service_spec(
    value: object,
    *,
    config_name: str,
    uid: str,
) -> ServiceSpec[Any, Any]:
    if not isinstance(value, ServiceSpec):
        raise TypeError(f"config {config_name!r} Service {uid!r} requires a ServiceSpec")
    return cast(ServiceSpec[Any, Any], value)


def _descriptor_for(message_type: type[message.Message]) -> protobuf_descriptor.Descriptor:
    return cast(_MessageClass, message_type).DESCRIPTOR


def _validate_singular_string_field(
    message_type: type[message.Message],
    field_name: str,
    *,
    label: str,
    prefix: str = "",
) -> None:
    message_descriptor = _descriptor_for(message_type)
    field = message_descriptor.fields_by_name.get(field_name)
    if field is None:
        raise DeclarationError(
            f"{prefix}{label} {message_descriptor.full_name} is missing required field "
            f"{field_name!r}"
        )
    if field.is_repeated or field.type != protobuf_descriptor.FieldDescriptor.TYPE_STRING:
        raise DeclarationError(
            f"{prefix}{label} {message_descriptor.full_name}.{field_name} must be a singular string"
        )


def _validate_action_goal(goal_type: type[message.Message], *, prefix: str) -> None:
    goal_descriptor = _descriptor_for(goal_type)
    header_field = goal_descriptor.fields_by_name.get("header")
    if header_field is None:
        raise DeclarationError(
            f"{prefix}Action Goal {goal_descriptor.full_name} is missing required "
            "TaskHeader field 'header'"
        )
    if (
        header_field.is_repeated
        or header_field.type != protobuf_descriptor.FieldDescriptor.TYPE_MESSAGE
        or header_field.message_type is None
        or header_field.message_type.full_name != _TASK_HEADER_FULL_NAME
    ):
        raise DeclarationError(
            f"{prefix}Action Goal {goal_descriptor.full_name}.header must be singular "
            f"{_TASK_HEADER_FULL_NAME}"
        )
    _validate_singular_string_field(
        goal_type,
        "device_id",
        label="Action Goal",
        prefix=prefix,
    )


class DeviceInstance:
    """Base class for one stable device instance managed by a Host."""

    __slots__ = (
        "_adapter",
        "_device_id",
        "_session_generation",
        "_supported_actions",
        "_supported_events",
        "_supported_services",
    )

    def __init__(
        self,
        adapter: DeviceAdapter[Any],
        device_id: str,
        *,
        supported_actions: Iterable[str] | None = None,
        supported_services: Iterable[str] | None = None,
        supported_events: Iterable[str] | None = None,
    ) -> None:
        self._adapter = adapter
        self._device_id = _require_non_blank(device_id, label="device_id")
        self._session_generation = 0
        self._supported_actions = _resolve_subset(
            adapter,
            InterfaceKind.ACTION,
            supported_actions,
            device_id=self._device_id,
        )
        self._supported_services = _resolve_subset(
            adapter,
            InterfaceKind.SERVICE,
            supported_services,
            device_id=self._device_id,
        )
        self._supported_events = _resolve_subset(
            adapter,
            InterfaceKind.EVENT,
            supported_events,
            device_id=self._device_id,
        )

    @property
    def session_generation(self) -> int:
        """Identify this instance's current protocol session for action routing."""
        return self._session_generation

    def advance_session_generation(self) -> None:
        """Invalidate outstanding routes synchronously on session detach or replacement."""
        self._session_generation += 1

    @property
    def adapter(self) -> DeviceAdapter[Any]:
        return self._adapter

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def supported_actions(self) -> tuple[str, ...]:
        if self._supported_actions is not None:
            return self._supported_actions
        return _services_for(self._adapter.context).declarations.registered_uids(
            self._adapter.config_name,
            InterfaceKind.ACTION,
        )

    @property
    def supported_services(self) -> tuple[str, ...]:
        if self._supported_services is not None:
            return self._supported_services
        return _services_for(self._adapter.context).declarations.registered_uids(
            self._adapter.config_name,
            InterfaceKind.SERVICE,
        )

    @property
    def supported_events(self) -> tuple[str, ...]:
        if self._supported_events is not None:
            return self._supported_events
        return _services_for(self._adapter.context).declarations.registered_uids(
            self._adapter.config_name,
            InterfaceKind.EVENT,
        )

    def action_spec(self, uid: str) -> ActionSpec[Any, Any, Any]:
        if uid not in self.supported_actions:
            raise DeclarationError(
                f"device {self._device_id!r} does not support Action UID {uid!r}"
            )
        declaration = cast(
            ActionDeclaration,
            _services_for(self._adapter.context).declarations.declaration(uid),
        )
        return declaration.spec

    def action_handler(self, uid: str) -> StoredActionHandler:
        if uid not in self.supported_actions:
            raise DeclarationError(
                f"device {self._device_id!r} does not support Action UID {uid!r}"
            )
        return _services_for(self._adapter.context).declarations.action_handler(
            uid,
            self._adapter.config_name,
        )

    def service_spec(self, uid: str) -> ServiceSpec[Any, Any]:
        if uid not in self.supported_services:
            raise DeclarationError(
                f"device {self._device_id!r} does not support Service UID {uid!r}"
            )
        declaration = cast(
            ServiceDeclaration,
            _services_for(self._adapter.context).declarations.declaration(uid),
        )
        return declaration.spec

    def service_handler(self, uid: str) -> StoredServiceHandler:
        if uid not in self.supported_services:
            raise DeclarationError(
                f"device {self._device_id!r} does not support Service UID {uid!r}"
            )
        return _services_for(self._adapter.context).declarations.service_handler(
            uid,
            self._adapter.config_name,
        )

    def event_type(self, uid: str) -> type[message.Message]:
        if uid not in self.supported_events:
            raise DeclarationError(f"device {self._device_id!r} does not support Event UID {uid!r}")
        declaration = cast(
            EventDeclaration,
            _services_for(self._adapter.context).declarations.declaration(uid),
        )
        return declaration.message_type

    def publish_event(self, uid: str, payload: message.Message) -> None:
        if uid not in self.supported_events:
            raise EventPublishError(
                f"device {self._device_id!r} cannot publish undeclared Event UID {uid!r}"
            )
        services = _services_for(self._adapter.context)
        declaration = cast(EventDeclaration, services.declarations.declaration(uid))
        event_type = declaration.message_type
        if not isinstance(payload, event_type):
            raise TypeError(
                f"event {uid!r} expects {_descriptor_for(event_type).full_name}, "
                f"got {type(payload).__name__}"
            )
        event_payload = cast(_DeviceIdMessage, payload)
        current_device_id = event_payload.device_id
        if current_device_id == "":
            event_payload.device_id = self._device_id
        elif current_device_id != self._device_id:
            raise EventPublishError(
                f"event {uid!r} device_id {current_device_id!r} does not match "
                f"source device {self._device_id!r}"
            )
        services.host.publish_event(instance=self, uid=uid, payload=payload)

    def to_device_info(self) -> device_pb2.DeviceInfo:
        """Build a catalog view; implementations may override name and type fields."""
        return device_pb2.DeviceInfo(
            device_id=self.device_id,
            adapter_name=self.adapter.config_name,
            supported_actions=list(self.supported_actions),
            supported_services=list(self.supported_services),
            supported_events=list(self.supported_events),
        )

    def update_state(self, state: device_pb2.DeviceState) -> None:
        """Update this device's Core snapshot and publish devices/state LIVE."""
        if not isinstance(state, device_pb2.DeviceState):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("state must be a DeviceState message")
        if state.device_id == "":
            state.device_id = self.device_id
        elif state.device_id != self.device_id:
            raise ValueError(
                f"state device_id {state.device_id!r} does not match "
                f"source device {self.device_id!r}"
            )
        _services_for(self._adapter.context).host.update_state(
            instance=self,
            state=state,
        )


def _require_device_instance(value: object, *, label: str) -> DeviceInstance:
    if not isinstance(value, DeviceInstance):
        raise TypeError(f"{label} must be a DeviceInstance")
    return value


type DeviceActionHandler[
    InstanceT: DeviceInstance,
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[
    [InstanceT, GoalContext[GoalT, FeedbackT]],
    Awaitable[Outcome[ResultT]],
]
type DeviceServiceHandler[
    InstanceT: DeviceInstance,
    RequestT: message.Message,
    ResponseT: message.Message,
] = Callable[[InstanceT, RequestT], Awaitable[ResponseT]]


@dataclass(frozen=True, slots=True)
class ActionDeclaration:
    uid: str
    spec: ActionSpec[Any, Any, Any]
    handlers: Mapping[str, StoredActionHandler]

    @property
    def config_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.handlers))


@dataclass(frozen=True, slots=True)
class ServiceDeclaration:
    uid: str
    spec: ServiceSpec[Any, Any]
    handlers: Mapping[str, StoredServiceHandler]

    @property
    def config_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.handlers))


@dataclass(frozen=True, slots=True)
class EventDeclaration:
    uid: str
    message_type: type[message.Message]
    publishers: frozenset[str]


@dataclass(slots=True)
class _ActionEntry:
    uid: str
    spec: ActionSpec[Any, Any, Any]
    handlers: dict[str, StoredActionHandler]


@dataclass(slots=True)
class _ServiceEntry:
    uid: str
    spec: ServiceSpec[Any, Any]
    handlers: dict[str, StoredServiceHandler]


@dataclass(slots=True)
class _EventEntry:
    uid: str
    message_type: type[message.Message]
    publishers: set[str]


type _Entry = _ActionEntry | _ServiceEntry | _EventEntry


def _entry_kind(entry: _Entry) -> InterfaceKind:
    if isinstance(entry, _ActionEntry):
        return InterfaceKind.ACTION
    if isinstance(entry, _ServiceEntry):
        return InterfaceKind.SERVICE
    return InterfaceKind.EVENT


def _entry_config_names(entry: _Entry) -> frozenset[str]:
    if isinstance(entry, _EventEntry):
        return frozenset(entry.publishers)
    return frozenset(entry.handlers)


def _action_signature(spec: ActionSpec[Any, Any, Any]) -> tuple[str, ...]:
    return (
        spec.contract,
        _descriptor_for(spec.goal_type).full_name,
        _descriptor_for(spec.feedback_type).full_name,
        _descriptor_for(spec.result_type).full_name,
    )


def _service_signature(spec: ServiceSpec[Any, Any]) -> tuple[str, ...]:
    return (
        spec.contract,
        _descriptor_for(spec.request_type).full_name,
        _descriptor_for(spec.response_type).full_name,
    )


def _entry_signature(entry: _Entry) -> tuple[str, ...]:
    if isinstance(entry, _ActionEntry):
        return _action_signature(entry.spec)
    if isinstance(entry, _ServiceEntry):
        return _service_signature(entry.spec)
    return (_descriptor_for(entry.message_type).full_name,)


def _conflict_detail(
    *,
    uid: str,
    new_config: str,
    existing_configs: frozenset[str],
) -> str:
    existing = ", ".join(sorted(existing_configs))
    return f"UID {uid!r} from config {new_config!r} conflicts with config(s) {existing}"


class DeclarationTable:
    """One host-owned table that merges declarations by UID."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    @property
    def entries(self) -> tuple[ActionDeclaration | ServiceDeclaration | EventDeclaration, ...]:
        return tuple(self._snapshot(self._entries[uid]) for uid in sorted(self._entries))

    def declaration(
        self, uid: str
    ) -> ActionDeclaration | ServiceDeclaration | EventDeclaration | None:
        entry = self._entries.get(uid)
        return None if entry is None else self._snapshot(entry)

    def registered_uids(self, config_name: str, kind: InterfaceKind) -> tuple[str, ...]:
        config = _require_non_blank(config_name, label="config_name")
        return tuple(
            sorted(
                uid
                for uid, entry in self._entries.items()
                if _entry_kind(entry) is kind and config in _entry_config_names(entry)
            )
        )

    def register_action[
        InstanceT: DeviceInstance,
        GoalT: message.Message,
        FeedbackT: message.Message,
        ResultT: message.Message,
    ](
        self,
        config_name: str,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        handler: DeviceActionHandler[InstanceT, GoalT, FeedbackT, ResultT],
    ) -> None:
        config = _require_non_blank(config_name, label="config_name")
        validated_uid = self._validate_uid(config, uid, InterfaceKind.ACTION)
        _require_async_callable(handler, label=f"Action {validated_uid!r} handler")
        validated_spec = _require_action_spec(spec, config_name=config, uid=validated_uid)
        _validate_action_goal(
            validated_spec.goal_type,
            prefix=f"config {config!r} UID {validated_uid!r}: ",
        )
        stored = cast(StoredActionHandler, handler)
        entry = self._prepare_entry(
            config_name=config,
            uid=validated_uid,
            kind=InterfaceKind.ACTION,
            signature=_action_signature(validated_spec),
        )
        if entry is None:
            self._entries[validated_uid] = _ActionEntry(
                uid=validated_uid,
                spec=validated_spec,
                handlers={config: stored},
            )
            return
        cast(_ActionEntry, entry).handlers[config] = stored

    def register_service[
        InstanceT: DeviceInstance,
        RequestT: message.Message,
        ResponseT: message.Message,
    ](
        self,
        config_name: str,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
        handler: DeviceServiceHandler[InstanceT, RequestT, ResponseT],
    ) -> None:
        config = _require_non_blank(config_name, label="config_name")
        validated_uid = self._validate_uid(config, uid, InterfaceKind.SERVICE)
        _require_async_callable(handler, label=f"Service {validated_uid!r} handler")
        validated_spec = _require_service_spec(spec, config_name=config, uid=validated_uid)
        _validate_singular_string_field(
            cast(type[message.Message], validated_spec.request_type),
            "device_id",
            label="Service Request",
            prefix=f"config {config!r} UID {validated_uid!r}: ",
        )
        stored = cast(StoredServiceHandler, handler)
        entry = self._prepare_entry(
            config_name=config,
            uid=validated_uid,
            kind=InterfaceKind.SERVICE,
            signature=_service_signature(validated_spec),
        )
        if entry is None:
            self._entries[validated_uid] = _ServiceEntry(
                uid=validated_uid,
                spec=validated_spec,
                handlers={config: stored},
            )
            return
        cast(_ServiceEntry, entry).handlers[config] = stored

    def register_event(
        self,
        config_name: str,
        uid: str,
        message_type: type[message.Message],
    ) -> None:
        config = _require_non_blank(config_name, label="config_name")
        validated_uid = self._validate_uid(config, uid, InterfaceKind.EVENT)
        event_type = _require_message_type(
            message_type,
            label=f"Event {validated_uid!r} from config {config!r}",
        )
        _validate_singular_string_field(
            event_type,
            "device_id",
            label="Event",
            prefix=f"config {config!r} UID {validated_uid!r}: ",
        )
        signature = (_descriptor_for(event_type).full_name,)
        entry = self._prepare_entry(
            config_name=config,
            uid=validated_uid,
            kind=InterfaceKind.EVENT,
            signature=signature,
        )
        if entry is None:
            self._entries[validated_uid] = _EventEntry(
                uid=validated_uid,
                message_type=event_type,
                publishers={config},
            )
            return
        cast(_EventEntry, entry).publishers.add(config)

    def action_handler(self, uid: str, config_name: str) -> StoredActionHandler:
        config = _require_non_blank(config_name, label="config_name")
        entry = self._entries.get(uid)
        if not isinstance(entry, _ActionEntry):
            raise DeclarationError(f"UID {uid!r} is not a registered Action")
        try:
            return entry.handlers[config]
        except KeyError:
            raise DeclarationError(
                f"Action {uid!r} is not registered by config {config!r}"
            ) from None

    def service_handler(self, uid: str, config_name: str) -> StoredServiceHandler:
        config = _require_non_blank(config_name, label="config_name")
        entry = self._entries.get(uid)
        if not isinstance(entry, _ServiceEntry):
            raise DeclarationError(f"UID {uid!r} is not a registered Service")
        try:
            return entry.handlers[config]
        except KeyError:
            raise DeclarationError(
                f"Service {uid!r} is not registered by config {config!r}"
            ) from None

    def event_type(self, uid: str) -> type[message.Message]:
        entry = self._entries.get(uid)
        if not isinstance(entry, _EventEntry):
            raise DeclarationError(f"UID {uid!r} is not a registered Event")
        return entry.message_type

    def _validate_uid(self, config_name: str, uid: str, kind: InterfaceKind) -> str:
        try:
            validated = validate_uid(uid)
        except InvalidUidError as exc:
            raise DeclarationError(
                f"config {config_name!r} has invalid UID {uid!r}: {exc}"
            ) from None
        if validated in PLATFORM_RESERVED_UIDS:
            raise DeclarationError(
                f"config {config_name!r} cannot declare platform-reserved UID {validated!r}"
            )
        for existing_uid, entry in self._entries.items():
            if isinstance(entry, _ActionEntry):
                endpoints = action_endpoints(existing_uid)
                if validated in endpoints.endpoints:
                    configs = _entry_config_names(entry)
                    detail = _conflict_detail(
                        uid=validated,
                        new_config=config_name,
                        existing_configs=configs,
                    )
                    raise DeclarationError(
                        f"{detail}: it is a derived endpoint of Action {existing_uid!r}"
                    )
        if kind is InterfaceKind.ACTION:
            for endpoint in action_endpoints(validated).endpoints:
                existing = self._entries.get(endpoint)
                if existing is not None:
                    configs = _entry_config_names(existing)
                    detail = _conflict_detail(
                        uid=validated,
                        new_config=config_name,
                        existing_configs=configs,
                    )
                    raise DeclarationError(
                        f"{detail}: Action derived endpoint {endpoint!r} is already declared"
                    )
        return validated

    def _prepare_entry(
        self,
        *,
        config_name: str,
        uid: str,
        kind: InterfaceKind,
        signature: tuple[str, ...],
    ) -> _Entry | None:
        existing = self._entries.get(uid)
        if existing is None:
            return None
        existing_kind = _entry_kind(existing)
        configurations = _entry_config_names(existing)
        detail = _conflict_detail(
            uid=uid,
            new_config=config_name,
            existing_configs=configurations,
        )
        if existing_kind is not kind:
            raise DeclarationError(
                f"{detail}: existing kind is {existing_kind.value}, new kind is {kind.value}"
            )
        if config_name in configurations:
            raise DeclarationError(
                f"{detail}: config {config_name!r} registered UID {uid!r} more than once"
            )
        existing_signature = _entry_signature(existing)
        if existing_signature != signature:
            raise DeclarationError(
                f"{detail}: existing contract {existing_signature!r} differs from "
                f"new contract {signature!r}"
            )
        return existing

    @staticmethod
    def _snapshot(
        entry: _Entry,
    ) -> ActionDeclaration | ServiceDeclaration | EventDeclaration:
        if isinstance(entry, _ActionEntry):
            return ActionDeclaration(
                uid=entry.uid,
                spec=entry.spec,
                handlers=MappingProxyType(dict(entry.handlers)),
            )
        if isinstance(entry, _ServiceEntry):
            return ServiceDeclaration(
                uid=entry.uid,
                spec=entry.spec,
                handlers=MappingProxyType(dict(entry.handlers)),
            )
        return EventDeclaration(
            uid=entry.uid,
            message_type=entry.message_type,
            publishers=frozenset(entry.publishers),
        )


def _resolve_subset(
    adapter: DeviceAdapter[Any],
    kind: InterfaceKind,
    overrides: Iterable[str] | None,
    *,
    device_id: str,
) -> tuple[str, ...] | None:
    if overrides is None:
        return None
    if isinstance(overrides, str):
        raise TypeError("supported interface subset must be an iterable of UIDs, not a string")
    declared = set(
        _services_for(adapter.context).declarations.registered_uids(
            adapter.config_name,
            kind,
        )
    )
    selected: list[str] = []
    seen: set[str] = set()
    for uid in overrides:
        if uid in seen:
            raise DeclarationError(
                f"device {device_id!r} contains duplicate {kind.value} UID {uid!r}"
            )
        if uid not in declared:
            raise DeclarationError(
                f"device {device_id!r} cannot enable undeclared {kind.value} UID {uid!r}"
            )
        seen.add(uid)
        selected.append(uid)
    return tuple(sorted(selected))


class DeviceAdapter[ConfigT]:
    """One configured adapter instance; Core merges its interface declarations."""

    def __init__(self, context: AdapterContext, config: ConfigT) -> None:
        self._context = context
        self._config = config

    @property
    def context(self) -> AdapterContext:
        return self._context

    @property
    def config(self) -> ConfigT:
        return self._config

    @property
    def config_name(self) -> str:
        return self._context.config_name

    def register_action[
        InstanceT: DeviceInstance,
        GoalT: message.Message,
        FeedbackT: message.Message,
        ResultT: message.Message,
    ](
        self,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        handler: DeviceActionHandler[InstanceT, GoalT, FeedbackT, ResultT],
    ) -> None:
        _services_for(self._context).declarations.register_action(
            self.config_name,
            uid,
            spec,
            handler,
        )

    def register_service[
        InstanceT: DeviceInstance,
        RequestT: message.Message,
        ResponseT: message.Message,
    ](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
        handler: DeviceServiceHandler[InstanceT, RequestT, ResponseT],
    ) -> None:
        _services_for(self._context).declarations.register_service(
            self.config_name,
            uid,
            spec,
            handler,
        )

    def register_event(self, uid: str, message_type: type[message.Message]) -> None:
        _services_for(self._context).declarations.register_event(
            self.config_name,
            uid,
            message_type,
        )

    def report_metric(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        """Report one bounded adapter metric when the Host exposes a recorder."""
        validated_name = _require_non_blank(name, label="metric name")
        host = _services_for(self._context).host
        raw_recorder: object = getattr(host, "record_metric", None)
        if not callable(raw_recorder):
            return
        recorder = cast(Callable[[str, Mapping[str, str] | None], None], raw_recorder)
        recorder(validated_name, labels)

    def get_or_create_instance(
        self,
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        resolved_device_id = _require_non_blank(device_id, label="device_id")
        if not callable(factory) or _is_async_callable(factory):
            raise TypeError("instance factory must be a synchronous callable")

        def checked_factory() -> DeviceInstance:
            instance = _require_device_instance(
                factory(),
                label="instance factory result",
            )
            try:
                actual_adapter = instance.adapter
                actual_device_id = instance.device_id
            except AttributeError:
                raise DeclarationError(
                    "device instance must initialize DeviceInstance before registration"
                ) from None
            if actual_adapter is not self:
                raise DeclarationError(
                    f"device {actual_device_id!r} belongs to a different adapter instance"
                )
            if actual_device_id != resolved_device_id:
                raise DeclarationError(
                    f"instance device_id {actual_device_id!r} does not match "
                    f"registration device_id {resolved_device_id!r}"
                )
            return instance

        raw_instance: object = _services_for(self._context).host.get_or_create_instance(
            adapter=self,
            device_id=resolved_device_id,
            factory=checked_factory,
        )
        return _require_device_instance(raw_instance, label="device host result")


class ResourceProvider(Protocol):
    """Host-provided lookup for shared resource instances by config name."""

    def get(self, name: str) -> object:
        """Return one shared resource created before adapters."""
        ...


class DeviceHost(Protocol):
    """Core-owned device index and event-publication boundary."""

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        """Return the site device instance, constructing it once when needed."""
        ...

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        """Verify host registration/source and publish one typed event."""
        ...

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        """Verify source, retain the latest snapshot, and publish one LIVE update."""
        ...


@dataclass(frozen=True, slots=True)
class _ContextServices:
    declarations: DeclarationTable
    host: DeviceHost


def _services_for(context: AdapterContext) -> _ContextServices:
    # Same-module DevKit entities share the host bridge without widening AdapterContext.
    return context._services  # pyright: ignore[reportPrivateUsage]


class AdapterContext:
    """Narrow host context exposed to one configured adapter instance."""

    def __init__(
        self,
        *,
        config_name: str,
        resources: ResourceProvider,
        declarations: DeclarationTable,
        host: DeviceHost,
    ) -> None:
        self._config_name = _require_non_blank(config_name, label="config_name")
        self._resources = resources
        self._services = _ContextServices(declarations=declarations, host=host)

    @property
    def config_name(self) -> str:
        return self._config_name

    @property
    def resources(self) -> ResourceProvider:
        return self._resources
