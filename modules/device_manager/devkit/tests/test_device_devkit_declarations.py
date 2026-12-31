"""Public DevKit declaration, routing, and validation tests (D03/D04)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message, message_factory

from command_platform.contracts.v1 import compute_pb2, ping_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActionSpec, GoalContext, Outcome, ServiceSpec
from device_devkit import (
    PLATFORM_RESERVED_UIDS,
    ActionDeclaration,
    AdapterContext,
    DeclarationError,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
    EventDeclaration,
    EventPublishError,
    InterfaceKind,
    ServiceDeclaration,
)

pytestmark = pytest.mark.unit

ACTION_UID = "navigation/navigate"
SERVICE_UID = "navigation/get_limits"
EVENT_UID = "mock/diagnostics"

NAVIGATE_METHOD = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name[
    "Navigate"
]
GET_LIMITS_METHOD = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name[
    "GetLimits"
]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    NAVIGATE_METHOD,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    GET_LIMITS_METHOD,
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)
COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]


def _dynamic_message(
    full_name: str,
    fields: tuple[tuple[str, str], ...],
    *,
    repeated: frozenset[str] = frozenset[str](),
) -> type[message.Message]:
    """Build one test-only generated message class in an isolated descriptor pool."""
    pool = descriptor_pool.DescriptorPool()
    needs_task_header = any(field_type == "TaskHeader" for _, field_type in fields)
    if needs_task_header:
        header_file = descriptor_pb2.FileDescriptorProto()
        header_file.name = "device_devkit_dynamic_task_header.proto"
        header_file.package = "command_platform.common.v1"
        header_file.syntax = "proto3"
        header_message = header_file.message_type.add()
        header_message.name = "TaskHeader"
        task_id = header_message.field.add()
        task_id.name = "task_id"
        task_id.number = 1
        task_id.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        task_id.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING
        pool.Add(header_file)

    package, _, message_name = full_name.rpartition(".")
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = f"{full_name.replace('.', '_')}.proto"
    file_proto.package = package
    file_proto.syntax = "proto3"
    if needs_task_header:
        file_proto.dependency.append("device_devkit_dynamic_task_header.proto")
    message_proto = file_proto.message_type.add()
    message_proto.name = message_name
    scalar_types = {
        "int32": descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
        "string": descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    }
    for number, (field_name, field_type) in enumerate(fields, start=1):
        field_proto = message_proto.field.add()
        field_proto.name = field_name
        field_proto.number = number
        field_proto.label = (
            descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
            if field_name in repeated
            else descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        )
        if field_type == "TaskHeader":
            field_proto.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
            field_proto.type_name = ".command_platform.common.v1.TaskHeader"
        else:
            field_proto.type = scalar_types[field_type]
    pool.Add(file_proto)
    descriptor = pool.FindMessageTypeByName(full_name)
    return message_factory.GetMessageClass(descriptor)


DIAGNOSTICS = _dynamic_message(
    "mock.contracts.v1.Diagnostics",
    (("device_id", "string"), ("message", "string")),
)


class _DiagnosticsMessage(Protocol):
    device_id: str
    message: str


@dataclass(frozen=True, slots=True)
class MockConfig:
    """One typed adapter configuration instance."""

    distance: float
    max_speed: float


class MockInstance(DeviceInstance):
    """Test fixture instance implementing the three declared interfaces."""

    def __init__(
        self,
        adapter: DeviceAdapter[MockConfig],
        device_id: str,
        distance: float,
        max_speed: float,
        *,
        supported_actions: Iterable[str] | None = None,
        supported_services: Iterable[str] | None = None,
        supported_events: Iterable[str] | None = None,
    ) -> None:
        super().__init__(
            adapter,
            device_id,
            supported_actions=supported_actions,
            supported_services=supported_services,
            supported_events=supported_events,
        )
        self.distance = distance
        self.max_speed = max_speed

    async def navigate(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=self.distance))

    async def get_limits(
        self,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        del request
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.0,
                max_speed_mps=self.max_speed,
            )
        )


class MockAdapter(DeviceAdapter[MockConfig]):
    """Same Mock adapter loaded under different configuration names."""

    def __init__(self, context: AdapterContext, config: MockConfig) -> None:
        super().__init__(context, config)
        self.register_action(ACTION_UID, NAVIGATE_SPEC, MockInstance.navigate)
        self.register_service(SERVICE_UID, LIMITS_SPEC, MockInstance.get_limits)
        self.register_event(EVENT_UID, DIAGNOSTICS)


class PlainAdapter(DeviceAdapter[MockConfig]):
    """Adapter with no declarations, used to bind an already-populated table."""


def _new_instances() -> dict[tuple[str, str], DeviceInstance]:
    return {}


def _new_events() -> list[tuple[DeviceInstance, str, message.Message]]:
    return []


def _new_states() -> list[tuple[DeviceInstance, device_pb2.DeviceState]]:
    return []


@dataclass(slots=True)
class RecordingHost:
    """Fake Core boundary recording only instances and events, with no Node."""

    instances: dict[tuple[str, str], DeviceInstance] = field(default_factory=_new_instances)
    events: list[tuple[DeviceInstance, str, message.Message]] = field(default_factory=_new_events)
    states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = field(default_factory=_new_states)
    get_calls: int = 0
    publish_calls: int = 0

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        self.get_calls += 1
        key = (adapter.config_name, device_id)
        instance = self.instances.get(key)
        if instance is None:
            instance = factory()
            self.instances[key] = instance
        return instance

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        self.publish_calls += 1
        self.events.append((instance, uid, payload))

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        self.states.append((instance, state))


@dataclass(frozen=True, slots=True)
class RecordingResources:
    """Minimal shared-resource lookup."""

    values: dict[str, object]

    def get(self, name: str) -> object:
        return self.values[name]


def _context(
    table: DeclarationTable,
    host: RecordingHost,
    config_name: str,
) -> AdapterContext:
    return AdapterContext(
        config_name=config_name,
        resources=RecordingResources({"bus": object()}),
        declarations=table,
        host=host,
    )


def _load_two_adapters() -> tuple[
    DeclarationTable,
    RecordingHost,
    MockAdapter,
    MockAdapter,
]:
    table = DeclarationTable()
    host = RecordingHost()
    adapter_a = MockAdapter(_context(table, host, "fleet_a"), MockConfig(1.5, 2.0))
    adapter_b = MockAdapter(_context(table, host, "fleet_b"), MockConfig(2.5, 3.0))
    return table, host, adapter_a, adapter_b


async def _first_handler(
    instance: MockInstance,
    context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
) -> Outcome[navigation_pb2.NavigateResult]:
    del context
    return Outcome.succeeded(
        navigation_pb2.NavigateResult(remaining_distance_m=instance.distance + 10.0)
    )


async def _second_handler(
    instance: MockInstance,
    context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
) -> Outcome[navigation_pb2.NavigateResult]:
    del context
    return Outcome.succeeded(
        navigation_pb2.NavigateResult(remaining_distance_m=instance.distance + 20.0)
    )


async def _compute_handler(
    instance: DeviceInstance,
    context: GoalContext[compute_pb2.ComputeGoal, compute_pb2.ComputeFeedback],
) -> Outcome[compute_pb2.ComputeResult]:
    del instance, context
    raise AssertionError("handler must not be invoked during registration")


async def _ping_handler(
    instance: DeviceInstance,
    request: ping_pb2.PingRequest,
) -> ping_pb2.PingReply:
    del instance, request
    raise AssertionError("handler must not be invoked during registration")


def _compute_spec() -> ActionSpec[
    message.Message,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
]:
    dynamic_goal = _dynamic_message(
        "command_platform.contracts.v1.ComputeGoal",
        (("header", "TaskHeader"), ("device_id", "string")),
    )
    return ActionSpec(
        COMPUTE_METHOD,
        dynamic_goal,
        compute_pb2.ComputeFeedback,
        compute_pb2.ComputeResult,
    )


def _ping_spec() -> ServiceSpec[message.Message, ping_pb2.PingReply]:
    dynamic_request = _dynamic_message(
        "command_platform.contracts.v1.PingRequest",
        (("device_id", "string"),),
    )
    return ServiceSpec(PING_METHOD, dynamic_request, ping_pb2.PingReply)


def test_d03_context_exposes_shared_resources() -> None:
    """Resources remain reachable through the narrow adapter context."""
    table = DeclarationTable()
    host = RecordingHost()
    resource = object()
    context = AdapterContext(
        config_name="fleet_a",
        resources=RecordingResources({"bus": resource}),
        declarations=table,
        host=host,
    )
    assert context.config_name == "fleet_a"
    assert context.resources.get("bus") is resource
    assert not hasattr(context, "register_action")
    assert not hasattr(context, "get_or_create_instance")
    assert not hasattr(context, "publish_event")


@pytest.mark.asyncio
async def test_d03_two_configs_merge_three_interfaces_and_route_by_config() -> None:
    """D03: same UID/contract merges, handlers route by config, and subsets show."""
    table, host, adapter_a, adapter_b = _load_two_adapters()
    assert {entry.uid for entry in table.entries} == {
        ACTION_UID,
        EVENT_UID,
        SERVICE_UID,
    }
    action_declaration = table.declaration(ACTION_UID)
    service_declaration = table.declaration(SERVICE_UID)
    event_declaration = table.declaration(EVENT_UID)
    assert isinstance(action_declaration, ActionDeclaration)
    assert isinstance(service_declaration, ServiceDeclaration)
    assert isinstance(event_declaration, EventDeclaration)
    assert action_declaration.config_names == ("fleet_a", "fleet_b")
    assert service_declaration.config_names == ("fleet_a", "fleet_b")
    assert event_declaration.publishers == frozenset({"fleet_a", "fleet_b"})
    assert table.action_handler(ACTION_UID, "fleet_a") is MockInstance.navigate
    assert table.action_handler(ACTION_UID, "fleet_b") is MockInstance.navigate
    assert table.service_handler(SERVICE_UID, "fleet_b") is MockInstance.get_limits
    assert table.event_type(EVENT_UID) is DIAGNOSTICS
    assert table.registered_uids("fleet_a", InterfaceKind.ACTION) == (ACTION_UID,)
    assert table.registered_uids("fleet_b", InterfaceKind.SERVICE) == (SERVICE_UID,)
    assert table.registered_uids("unknown", InterfaceKind.EVENT) == ()
    assert adapter_a.config == MockConfig(1.5, 2.0)

    instance_a = adapter_a.get_or_create_instance(
        "UAV-001",
        lambda: MockInstance(adapter_a, "UAV-001", 1.5, 2.0),
    )
    assert (
        adapter_a.get_or_create_instance(
            "UAV-001",
            lambda: cast(DeviceInstance, object()),
        )
        is instance_a
    )
    instance_b_all = adapter_b.get_or_create_instance(
        "UAV-002",
        lambda: MockInstance(adapter_b, "UAV-002", 2.5, 3.0),
    )
    instance_b_actions = adapter_b.get_or_create_instance(
        "UAV-003",
        lambda: MockInstance(
            adapter_b,
            "UAV-003",
            3.5,
            4.0,
            supported_actions=(ACTION_UID,),
            supported_services=(),
            supported_events=(),
        ),
    )

    assert instance_a.supported_actions == (ACTION_UID,)
    assert instance_a.supported_services == (SERVICE_UID,)
    assert instance_a.supported_events == (EVENT_UID,)
    assert instance_b_all.supported_actions == (ACTION_UID,)
    assert instance_b_all.supported_services == (SERVICE_UID,)
    assert instance_b_all.supported_events == (EVENT_UID,)
    assert instance_b_actions.supported_actions == (ACTION_UID,)
    assert instance_b_actions.supported_services == ()
    assert instance_b_actions.supported_events == ()
    assert instance_a.action_spec(ACTION_UID) == NAVIGATE_SPEC
    assert instance_a.service_spec(SERVICE_UID) == LIMITS_SPEC
    assert instance_a.event_type(EVENT_UID) is DIAGNOSTICS

    goal_context = cast(
        GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
        object(),
    )
    outcome_a = await instance_a.action_handler(ACTION_UID)(instance_a, goal_context)
    outcome_b = await instance_b_all.action_handler(ACTION_UID)(
        instance_b_all,
        goal_context,
    )
    assert outcome_a.result == navigation_pb2.NavigateResult(remaining_distance_m=1.5)
    assert outcome_b.result == navigation_pb2.NavigateResult(remaining_distance_m=2.5)
    limits_a = await instance_a.service_handler(SERVICE_UID)(
        instance_a,
        navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
    )
    limits_b = await instance_b_all.service_handler(SERVICE_UID)(
        instance_b_all,
        navigation_pb2.GetLimitsRequest(device_id="UAV-002"),
    )
    assert limits_a.limits.max_speed_mps == 2.0
    assert limits_b.limits.max_speed_mps == 3.0

    payload = DIAGNOSTICS()
    diagnostics = cast(_DiagnosticsMessage, payload)
    diagnostics.message = "ready"
    instance_a.publish_event(EVENT_UID, payload)
    assert diagnostics.device_id == "UAV-001"
    assert host.publish_calls == 1
    assert host.events[0] == (instance_a, EVENT_UID, payload)

    explicit = DIAGNOSTICS()
    explicit_payload = cast(_DiagnosticsMessage, explicit)
    explicit_payload.device_id = "UAV-001"
    explicit_payload.message = "explicit"
    instance_a.publish_event(EVENT_UID, explicit)
    assert host.publish_calls == 2

    spoofed = DIAGNOSTICS()
    cast(_DiagnosticsMessage, spoofed).device_id = "UAV-002"
    with pytest.raises(EventPublishError, match="does not match source device"):
        instance_a.publish_event(EVENT_UID, spoofed)
    with pytest.raises(TypeError, match=r"expects mock\.contracts\.v1\.Diagnostics"):
        instance_a.publish_event(
            EVENT_UID,
            device_pb2.DeviceState(device_id="UAV-001"),
        )
    with pytest.raises(EventPublishError, match="cannot publish undeclared"):
        instance_b_actions.publish_event(EVENT_UID, DIAGNOSTICS())
    with pytest.raises(EventPublishError, match="cannot publish undeclared"):
        instance_a.publish_event("mock/unknown", DIAGNOSTICS())
    assert host.publish_calls == 2

    with pytest.raises(DeclarationError, match="does not support Service"):
        instance_b_actions.service_spec(SERVICE_UID)
    with pytest.raises(DeclarationError, match="does not support Service"):
        instance_b_actions.service_handler(SERVICE_UID)
    with pytest.raises(DeclarationError, match="does not support Event"):
        instance_b_actions.event_type(EVENT_UID)
    with pytest.raises(DeclarationError, match="does not support Action"):
        instance_a.action_spec("mock/unknown")
    with pytest.raises(DeclarationError, match="does not support Action"):
        instance_b_actions.action_handler(SERVICE_UID)
    with pytest.raises(DeclarationError, match="not registered by config"):
        table.action_handler(ACTION_UID, "fleet_c")
    assert len(table.entries) == 3


@pytest.mark.asyncio
async def test_d03_same_contract_keeps_config_specific_handlers() -> None:
    """Different plugins may share one UID/contract while routing by config."""
    table = DeclarationTable()
    table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, _first_handler)
    table.register_action("fleet_b", ACTION_UID, NAVIGATE_SPEC, _second_handler)
    assert table.action_handler(ACTION_UID, "fleet_a") is _first_handler
    assert table.action_handler(ACTION_UID, "fleet_b") is _second_handler
    host = RecordingHost()
    adapter_a = PlainAdapter(_context(table, host, "fleet_a"), MockConfig(1.0, 2.0))
    adapter_b = PlainAdapter(_context(table, host, "fleet_b"), MockConfig(1.0, 2.0))
    assert adapter_a.config_name == "fleet_a"
    assert adapter_b.config_name == "fleet_b"
    instance_a = MockInstance(adapter_a, "UAV-001", 1.0, 2.0)
    instance_b = MockInstance(adapter_b, "UAV-002", 1.0, 2.0)
    goal_context = cast(
        GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
        object(),
    )
    outcome_a = await table.action_handler(ACTION_UID, "fleet_a")(instance_a, goal_context)
    outcome_b = await table.action_handler(ACTION_UID, "fleet_b")(instance_b, goal_context)
    assert outcome_a.result == navigation_pb2.NavigateResult(remaining_distance_m=11.0)
    assert outcome_b.result == navigation_pb2.NavigateResult(remaining_distance_m=21.0)


def test_d04_duplicate_cross_kind_and_incompatible_contracts() -> None:
    """D04: duplicate, mixed-kind, and incompatible declarations report both configs."""
    table = DeclarationTable()
    table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, MockInstance.navigate)
    with pytest.raises(DeclarationError, match="more than once") as duplicate:
        table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, MockInstance.navigate)
    assert ACTION_UID in str(duplicate.value)
    assert "fleet_a" in str(duplicate.value)
    assert len(table.entries) == 1

    with pytest.raises(DeclarationError, match="existing kind is action") as cross_kind:
        table.register_service(
            "fleet_b",
            ACTION_UID,
            LIMITS_SPEC,
            MockInstance.get_limits,
        )
    assert "fleet_a" in str(cross_kind.value)
    assert "fleet_b" in str(cross_kind.value)
    assert "new kind is service" in str(cross_kind.value)
    assert len(table.entries) == 1

    incompatible = DeclarationTable()
    incompatible.register_action(
        "fleet_a",
        ACTION_UID,
        NAVIGATE_SPEC,
        MockInstance.navigate,
    )
    with pytest.raises(DeclarationError, match="existing contract") as action_mismatch:
        incompatible.register_action(
            "fleet_b",
            ACTION_UID,
            _compute_spec(),
            cast(Any, _compute_handler),
        )
    assert "fleet_a" in str(action_mismatch.value)
    assert "fleet_b" in str(action_mismatch.value)
    assert len(incompatible.entries) == 1

    incompatible.register_service(
        "fleet_a",
        SERVICE_UID,
        LIMITS_SPEC,
        MockInstance.get_limits,
    )
    with pytest.raises(DeclarationError, match="existing contract") as service_mismatch:
        incompatible.register_service(
            "fleet_b",
            SERVICE_UID,
            _ping_spec(),
            cast(Any, _ping_handler),
        )
    assert SERVICE_UID in str(service_mismatch.value)
    assert len(incompatible.entries) == 2

    incompatible.register_event("fleet_a", EVENT_UID, DIAGNOSTICS)
    with pytest.raises(DeclarationError, match="existing contract") as event_mismatch:
        incompatible.register_event("fleet_b", EVENT_UID, device_pb2.DeviceState)
    assert EVENT_UID in str(event_mismatch.value)
    assert len(incompatible.entries) == 3


@pytest.mark.parametrize("reserved_uid", sorted(PLATFORM_RESERVED_UIDS))
def test_d04_platform_reserved_uids_are_rejected(reserved_uid: str) -> None:
    """D04: the host-owned device catalog endpoints cannot be declared."""
    table = DeclarationTable()
    with pytest.raises(DeclarationError, match="platform-reserved UID"):
        table.register_event("fleet_a", reserved_uid, DIAGNOSTICS)
    assert table.entries == ()


def test_d04_action_service_and_event_share_reserved_uid_check() -> None:
    """The same reserved-endpoint rule applies to every interface kind."""
    table = DeclarationTable()
    with pytest.raises(DeclarationError, match="platform-reserved UID"):
        table.register_action("fleet_a", "devices/list", NAVIGATE_SPEC, MockInstance.navigate)
    with pytest.raises(DeclarationError, match="platform-reserved UID"):
        table.register_service("fleet_b", "devices/get", LIMITS_SPEC, MockInstance.get_limits)
    assert table.entries == ()


@pytest.mark.parametrize("suffix", ["submit", "cancel", "get_result", "feedback", "status"])
def test_d04_action_derived_endpoint_collision_when_action_exists(suffix: str) -> None:
    """D04: another declaration cannot occupy any Action-derived endpoint."""
    table = DeclarationTable()
    table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, MockInstance.navigate)
    derived_uid = f"{ACTION_UID}/{suffix}"
    with pytest.raises(DeclarationError, match="derived endpoint") as conflict:
        table.register_event("fleet_b", derived_uid, DIAGNOSTICS)
    message_text = str(conflict.value)
    assert derived_uid in message_text
    assert "fleet_a" in message_text
    assert "fleet_b" in message_text
    assert {entry.uid for entry in table.entries} == {ACTION_UID}


def test_d04_action_derived_endpoint_collision_when_other_uid_exists() -> None:
    """D04: adding an Action fails if one of its five endpoints already exists."""
    table = DeclarationTable()
    derived_uid = f"{ACTION_UID}/submit"
    table.register_event("fleet_a", derived_uid, DIAGNOSTICS)
    with pytest.raises(DeclarationError, match="already declared") as conflict:
        table.register_action("fleet_b", ACTION_UID, NAVIGATE_SPEC, MockInstance.navigate)
    message_text = str(conflict.value)
    assert ACTION_UID in message_text
    assert "fleet_a" in message_text
    assert "fleet_b" in message_text
    assert {entry.uid for entry in table.entries} == {derived_uid}


@pytest.mark.parametrize(
    ("fields", "repeated", "fragment"),
    [
        ((("device_id", "string"),), frozenset[str](), "missing required TaskHeader"),
        (
            (("header", "string"), ("device_id", "string")),
            frozenset[str](),
            "must be singular command_platform.common.v1.TaskHeader",
        ),
        (
            (("header", "TaskHeader"),),
            frozenset[str](),
            "missing required field 'device_id'",
        ),
        (
            (("header", "TaskHeader"), ("device_id", "int32")),
            frozenset[str](),
            "must be a singular string",
        ),
        (
            (("header", "TaskHeader"), ("device_id", "string")),
            frozenset({"device_id"}),
            "must be a singular string",
        ),
        (
            (("header", "TaskHeader"), ("device_id", "string")),
            frozenset({"header"}),
            "must be singular command_platform.common.v1.TaskHeader",
        ),
    ],
)
def test_d04_action_goal_fields_are_validated(
    fields: tuple[tuple[str, str], ...],
    repeated: frozenset[str],
    fragment: str,
) -> None:
    """D04: Action Goals require a TaskHeader and singular string device_id."""
    dynamic_goal = _dynamic_message(
        "command_platform.devices.v1.NavigateGoal",
        fields,
        repeated=repeated,
    )
    dynamic_spec = ActionSpec(
        NAVIGATE_METHOD,
        dynamic_goal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    )
    table = DeclarationTable()
    with pytest.raises(DeclarationError, match=fragment) as error:
        table.register_action(
            "fleet_a",
            ACTION_UID,
            dynamic_spec,
            cast(Any, MockInstance.navigate),
        )
    assert "fleet_a" in str(error.value)
    assert ACTION_UID in str(error.value)
    assert table.entries == ()


def test_d04_valid_dynamic_action_goal_fields_are_accepted() -> None:
    """A matching TaskHeader and singular string device_id pass field validation."""
    dynamic_goal = _dynamic_message(
        "command_platform.devices.v1.NavigateGoal",
        (("header", "TaskHeader"), ("device_id", "string")),
    )
    dynamic_spec = ActionSpec(
        NAVIGATE_METHOD,
        dynamic_goal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    )
    table = DeclarationTable()
    table.register_action(
        "fleet_a",
        ACTION_UID,
        dynamic_spec,
        cast(Any, MockInstance.navigate),
    )
    assert len(table.entries) == 1


@pytest.mark.parametrize(
    ("fields", "repeated"),
    [
        ((), frozenset[str]()),
        ((("device_id", "int32"),), frozenset[str]()),
        ((("device_id", "string"),), frozenset({"device_id"})),
    ],
)
def test_d04_service_request_and_event_require_string_device_id(
    fields: tuple[tuple[str, str], ...],
    repeated: frozenset[str],
) -> None:
    """D04: Service requests and Event messages require singular string device_id."""
    dynamic_request = _dynamic_message(
        "command_platform.devices.v1.GetLimitsRequest",
        fields,
        repeated=repeated,
    )
    dynamic_spec = ServiceSpec(
        GET_LIMITS_METHOD,
        dynamic_request,
        navigation_pb2.GetLimitsReply,
    )
    table = DeclarationTable()
    with pytest.raises(DeclarationError, match="device_id") as service_error:
        table.register_service(
            "fleet_a",
            SERVICE_UID,
            dynamic_spec,
            cast(Any, MockInstance.get_limits),
        )
    assert "fleet_a" in str(service_error.value)
    assert SERVICE_UID in str(service_error.value)
    dynamic_event = _dynamic_message(
        "mock.contracts.v1.BadDiagnostics",
        fields,
        repeated=repeated,
    )
    with pytest.raises(DeclarationError, match="device_id") as event_error:
        table.register_event("fleet_b", EVENT_UID, dynamic_event)
    assert "fleet_b" in str(event_error.value)
    assert EVENT_UID in str(event_error.value)
    assert table.entries == ()


def test_d04_event_type_must_be_a_generated_message_class() -> None:
    """D04: abstract or non-message Event types are rejected before registration."""

    class MissingDescriptor(message.Message):
        pass

    table = DeclarationTable()
    with pytest.raises(DeclarationError, match="generated Protobuf message class"):
        table.register_event("fleet_a", EVENT_UID, cast(Any, int))
    with pytest.raises(DeclarationError, match="generated Protobuf message class"):
        table.register_event("fleet_a", EVENT_UID, message.Message)
    with pytest.raises(DeclarationError, match="missing a Protobuf message descriptor"):
        table.register_event(
            "fleet_a",
            EVENT_UID,
            cast(type[message.Message], MissingDescriptor),
        )
    assert table.entries == ()


def test_d04_wrong_spec_types_and_invalid_uids_are_rejected() -> None:
    """D04: wrong binding objects and invalid Zenoh UIDs stop registration."""
    table = DeclarationTable()
    with pytest.raises(TypeError, match="requires an ActionSpec"):
        table.register_action(
            "fleet_a",
            ACTION_UID,
            cast(Any, LIMITS_SPEC),
            MockInstance.navigate,
        )
    with pytest.raises(TypeError, match="requires a ServiceSpec"):
        table.register_service(
            "fleet_a",
            SERVICE_UID,
            cast(Any, NAVIGATE_SPEC),
            MockInstance.get_limits,
        )
    with pytest.raises(DeclarationError, match="invalid UID") as invalid:
        table.register_event("fleet_a", "mock/*", DIAGNOSTICS)
    assert "fleet_a" in str(invalid.value)
    assert table.entries == ()


class AsyncActionCallable:
    """Asynchronous callable object accepted by the SDK/DevKit callback check."""

    async def __call__(
        self,
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(remaining_distance_m=instance.distance)
        )


def test_d04_async_callable_objects_are_accepted() -> None:
    """The async callback check matches SDK support for async callable objects."""
    handler = AsyncActionCallable()
    table = DeclarationTable()
    table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, handler)
    assert table.action_handler(ACTION_UID, "fleet_a") is handler


def test_d04_sync_handlers_and_bad_factories_are_rejected() -> None:
    """D04: handlers must be asynchronous and instance factories synchronous."""

    def sync_handler(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del instance, context
        raise AssertionError("must not run")

    table, host, adapter, _adapter_b = _load_two_adapters()
    table = DeclarationTable()
    with pytest.raises(TypeError, match="asynchronous callable"):
        table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, cast(Any, None))
    with pytest.raises(TypeError, match="asynchronous callable"):
        table.register_action("fleet_a", ACTION_UID, NAVIGATE_SPEC, cast(Any, sync_handler))
    with pytest.raises(TypeError, match="asynchronous callable"):
        table.register_service(
            "fleet_a",
            SERVICE_UID,
            LIMITS_SPEC,
            cast(Any, sync_handler),
        )
    with pytest.raises(TypeError, match="synchronous callable"):
        adapter.get_or_create_instance(
            "UAV-001",
            cast(Any, None),
        )

    async def async_factory() -> DeviceInstance:
        return MockInstance(adapter, "UAV-001", 1.0, 2.0)

    with pytest.raises(TypeError, match="synchronous callable"):
        adapter.get_or_create_instance("UAV-001", cast(Any, async_factory))
    with pytest.raises(TypeError, match="factory result must be a DeviceInstance"):
        adapter.get_or_create_instance(
            "UAV-001",
            cast(Any, lambda: None),
        )
    with pytest.raises(ValueError, match="device_id must be a non-empty string"):
        adapter.get_or_create_instance("   ", lambda: MockInstance(adapter, "x", 1.0, 2.0))
    assert host.get_calls == 1


def test_d04_instance_factory_must_match_owner_device_and_base_init() -> None:
    """D04: the host registration seam checks owner and stable device identity."""
    table = DeclarationTable()
    host = RecordingHost()
    adapter_a = MockAdapter(_context(table, host, "fleet_a"), MockConfig(1.0, 2.0))
    adapter_b = MockAdapter(_context(table, host, "fleet_b"), MockConfig(1.0, 2.0))
    wrong_owner = MockInstance(adapter_b, "UAV-001", 1.0, 2.0)
    with pytest.raises(DeclarationError, match="different adapter"):
        adapter_a.get_or_create_instance("UAV-001", lambda: wrong_owner)
    wrong_device = MockInstance(adapter_a, "UAV-999", 1.0, 2.0)
    with pytest.raises(DeclarationError, match="does not match registration"):
        adapter_a.get_or_create_instance("UAV-001", lambda: wrong_device)

    class UninitializedInstance(DeviceInstance):
        def __init__(self) -> None:
            pass

    with pytest.raises(DeclarationError, match="must initialize DeviceInstance"):
        adapter_a.get_or_create_instance("UAV-001", UninitializedInstance)
    assert host.instances == {}


def test_d04_instance_rejects_invalid_interface_subsets() -> None:
    """Subset overrides must reference declared UIDs without duplicates."""
    table, _host, adapter, _adapter_b = _load_two_adapters()
    with pytest.raises(TypeError, match="not a string"):
        MockInstance(
            adapter,
            "UAV-001",
            1.0,
            2.0,
            supported_actions="navigation/navigate",
        )
    with pytest.raises(DeclarationError, match="duplicate action UID"):
        MockInstance(
            adapter,
            "UAV-001",
            1.0,
            2.0,
            supported_actions=(ACTION_UID, ACTION_UID),
        )
    with pytest.raises(DeclarationError, match="undeclared action UID"):
        MockInstance(
            adapter,
            "UAV-001",
            1.0,
            2.0,
            supported_actions=("mock/unknown",),
        )
    with pytest.raises(ValueError, match="device_id must be a non-empty string"):
        MockInstance(adapter, "", 1.0, 2.0)
    assert len(table.entries) == 3


def test_d04_declaration_lookup_errors_are_explicit() -> None:
    """Unknown kinds or configs fail with clear declaration errors."""
    table, _host, adapter_a, _adapter_b = _load_two_adapters()
    with pytest.raises(DeclarationError, match="not a registered Action"):
        table.action_handler(SERVICE_UID, "fleet_a")
    with pytest.raises(DeclarationError, match="not a registered Service"):
        table.service_handler(ACTION_UID, "fleet_a")
    with pytest.raises(DeclarationError, match="not a registered Event"):
        table.event_type(ACTION_UID)
    with pytest.raises(ValueError, match="config_name must be a non-empty string"):
        table.registered_uids(" ", InterfaceKind.ACTION)
    with pytest.raises(DeclarationError, match="not registered by config"):
        table.service_handler(SERVICE_UID, "fleet_missing")
    assert table.declaration("mock/missing") is None
    assert adapter_a.config_name == "fleet_a"


def test_device_instance_updates_state_and_exposes_default_catalog_view() -> None:
    """DeviceInstance fills owned state IDs and delegates snapshot publication to Core."""
    _table, host, adapter, _adapter_b = _load_two_adapters()
    instance = MockInstance(adapter, "UAV-001", 1.0, 2.0)
    info = instance.to_device_info()
    assert info.device_id == "UAV-001"
    assert info.adapter_name == "fleet_a"
    assert list(info.supported_actions) == [ACTION_UID]
    assert list(info.supported_services) == [SERVICE_UID]
    assert list(info.supported_events) == [EVENT_UID]

    state = device_pb2.DeviceState(connected=True, battery_percent=50.0)
    instance.update_state(state)
    assert state.device_id == "UAV-001"
    assert host.states == [(instance, state)]

    with pytest.raises(TypeError, match="DeviceState"):
        instance.update_state(cast(Any, object()))
    with pytest.raises(ValueError, match="does not match source"):
        instance.update_state(device_pb2.DeviceState(device_id="UAV-002"))
    assert len(host.states) == 1
