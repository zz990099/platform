"""Explicit Descriptor bindings for standard Action and Service nodes."""

from __future__ import annotations

# Binding tests inspect the public ActionNode activation snapshot.
# pyright: reportPrivateUsage=false
import asyncio
import inspect
from collections.abc import Callable, Mapping
from typing import Any, cast
from uuid import uuid4

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.devices.v1.bindings import (
    DEVICE_CATALOG_SERVICE_BINDINGS,
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
)
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    ActivationClosedError,
    ConstantBinding,
    ContractBindingError,
    ExecutionContext,
    NodeBuildContext,
    NodeCreationError,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    NodeRuntimeError,
    OutputBinding,
    PortBindings,
    PortDirection,
    PortSpec,
    ReferenceBinding,
    Scope,
    ScopeClosedError,
    bind_action,
    bind_service,
)
from command_platform_sdk import (
    ActionSpec,
    Node,
    ServiceCallError,
    ServiceMultipleRepliesError,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2, options_pb2

pytestmark = pytest.mark.unit

_PACKAGE = "stage2.phase3.bindingtest.v1"
_FILE_NAME = "stage2/phase3/binding_test.proto"


def _field(
    message_proto: descriptor_pb2.DescriptorProto,
    *,
    name: str,
    number: int,
    field_type: int,
    type_name: str | None = None,
    repeated: bool = False,
    oneof_index: int | None = None,
    proto3_optional: bool = False,
) -> None:
    value = message_proto.field.add()
    value.name = name
    value.number = number
    value.label = (
        descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
        if repeated
        else descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    )
    value.type = cast(Any, field_type)
    if type_name is not None:
        value.type_name = type_name
    if oneof_index is not None:
        value.oneof_index = oneof_index
    if proto3_optional:
        value.proto3_optional = True


def _build_dynamic_contracts() -> None:
    file_proto = descriptor_pb2.FileDescriptorProto(
        name=_FILE_NAME,
        package=_PACKAGE,
        syntax="proto3",
        dependency=["command_platform_sdk/platform/contract/v1/options.proto"],
    )

    mode = file_proto.enum_type.add()
    mode.name = "ProbeMode"
    for name, number in (("PROBE_MODE_UNSPECIFIED", 0), ("PROBE_MODE_ACTIVE", 1)):
        value = mode.value.add()
        value.name = name
        value.number = number

    payload = file_proto.message_type.add()
    payload.name = "ProbePayload"
    _field(
        payload,
        name="label",
        number=1,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )

    feedback = file_proto.message_type.add()
    feedback.name = "ProbeFeedback"
    _field(
        feedback,
        name="progress",
        number=1,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_UINT32,
    )

    result = file_proto.message_type.add()
    result.name = "ProbeResult"
    _field(
        result,
        name="summary",
        number=1,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )

    goal = file_proto.message_type.add()
    goal.name = "ProbeGoal"
    goal.oneof_decl.add().name = "choice"
    _field(
        goal,
        name="task_id",
        number=1,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )
    _field(
        goal,
        name="count",
        number=2,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_UINT32,
    )
    _field(
        goal,
        name="speed_mps",
        number=3,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_DOUBLE,
    )
    _field(
        goal,
        name="enabled",
        number=4,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_BOOL,
    )
    _field(
        goal,
        name="blob",
        number=5,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_BYTES,
    )
    _field(
        goal,
        name="mode",
        number=6,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
        type_name=f".{_PACKAGE}.ProbeMode",
    )
    _field(
        goal,
        name="payload",
        number=7,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=f".{_PACKAGE}.ProbePayload",
    )
    _field(
        goal,
        name="left",
        number=8,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        oneof_index=0,
    )
    _field(
        goal,
        name="right",
        number=9,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
        oneof_index=0,
    )
    goal.oneof_decl.add().name = "_note"
    _field(
        goal,
        name="note",
        number=10,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        oneof_index=1,
        proto3_optional=True,
    )
    _field(
        goal,
        name="tags",
        number=11,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        repeated=True,
    )
    scores_entry = goal.nested_type.add()
    scores_entry.name = "ScoresEntry"
    scores_entry.options.map_entry = True
    _field(
        scores_entry,
        name="key",
        number=1,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )
    _field(
        scores_entry,
        name="value",
        number=2,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
    )
    _field(
        goal,
        name="scores",
        number=12,
        field_type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=f".{_PACKAGE}.ProbeGoal.ScoresEntry",
        repeated=True,
    )

    service = file_proto.service.add()
    service.name = "ProbeActions"
    method = service.method.add()
    method.name = "Run"
    method.input_type = f".{_PACKAGE}.ProbeGoal"
    method.output_type = f".{_PACKAGE}.ProbeResult"
    method.options.Extensions[options_pb2.action].feedback_type = (  # pyright: ignore[reportArgumentType]
        f".{_PACKAGE}.ProbeFeedback"
    )

    service_api = file_proto.service.add()
    service_api.name = "ProbeServices"
    service_method = service_api.method.add()
    service_method.name = "Call"
    service_method.input_type = f".{_PACKAGE}.ProbeGoal"
    service_method.output_type = f".{_PACKAGE}.ProbeResult"

    descriptor_pool.Default().Add(file_proto)


_build_dynamic_contracts()
_POOL = descriptor_pool.Default()
_GOAL_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeGoal")
_PAYLOAD_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbePayload")
_FEEDBACK_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeFeedback")
_RESULT_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeResult")
_MODE_DESCRIPTOR = _POOL.FindEnumTypeByName(f"{_PACKAGE}.ProbeMode")
_METHOD_DESCRIPTOR = _POOL.FindServiceByName(f"{_PACKAGE}.ProbeActions").methods_by_name["Run"]
_SERVICE_METHOD_DESCRIPTOR = _POOL.FindServiceByName(f"{_PACKAGE}.ProbeServices").methods_by_name[
    "Call"
]
GOAL_CLASS: Any = message_factory.GetMessageClass(_GOAL_DESCRIPTOR)
PAYLOAD_CLASS: Any = message_factory.GetMessageClass(_PAYLOAD_DESCRIPTOR)
FEEDBACK_CLASS: Any = message_factory.GetMessageClass(_FEEDBACK_DESCRIPTOR)
RESULT_CLASS: Any = message_factory.GetMessageClass(_RESULT_DESCRIPTOR)
ACTION_SPEC: ActionSpec[Any, Any, Any] = ActionSpec(
    _METHOD_DESCRIPTOR,
    GOAL_CLASS,
    FEEDBACK_CLASS,
    RESULT_CLASS,
)
SERVICE_SPEC: ServiceSpec[Any, Any] = ServiceSpec(
    _SERVICE_METHOD_DESCRIPTOR,
    GOAL_CLASS,
    RESULT_CLASS,
)


def _context(*, dependencies: dict[str, object] | None = None) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        cleanup_timeout_s=1.0,
        dependencies=dependencies,
    )


def _root(
    context: ExecutionContext,
    node_spec: Any,
    *,
    inputs: Mapping[str, object],
    outputs: Mapping[str, object] | None = None,
) -> Behaviour:
    registry = NodeRegistry()
    registry.register(node_spec)
    registry.freeze()
    plan = NodePlan(node_spec.node_id, inputs=inputs, outputs=outputs or {})
    root = registry.make_tree_factory(plan)(context, context.blackboard)
    return root


def _tick(node: Behaviour) -> Status:
    for _ in node.tick():
        pass
    return node.status


def _probe_spec(
    *,
    name: str = "Probe",
    inputs: Mapping[str, str | PortSpec] | list[str] | object = None,
    outputs: Mapping[str, str] | None = None,
    uid: str = "stage2/phase3/probe-api",
    spec: object = ACTION_SPEC,
    submit_timeout_s: float = 5.0,
    result_timeout_s: float = 10.0,
    readiness_poll_s: float = 0.01,
) -> Any:
    return bind_action(
        name=name,
        uid=uid,
        spec=cast(Any, spec),
        inputs=cast(Any, inputs),
        outputs=outputs,
        submit_timeout_s=submit_timeout_s,
        result_timeout_s=result_timeout_s,
        readiness_poll_s=readiness_poll_s,
    )


def test_bind_action_declares_only_explicit_ports_with_descriptor_types() -> None:
    node_spec = _probe_spec(
        inputs={
            "task_id": PortSpec("request_id", str),
            "count": "count",
            "speed_mps": PortSpec("speed", float, default=1.5),
            "enabled": "enabled",
            "blob": "blob",
            "mode": "mode",
            "payload": "payload",
            "note": PortSpec("optional_note", str, required=False),
            "left": PortSpec("choice_left", str, required=False),
            "right": PortSpec("choice_right", int, required=False),
        },
        outputs={"feedback": "progress", "result": "summary"},
    )
    inputs = {port.name: port for port in node_spec.inputs}
    outputs = {port.name: port for port in node_spec.outputs}

    assert node_spec.node_id == "Probe"
    assert node_spec.dependencies == ("node",)
    assert set(inputs) == {
        "request_id",
        "count",
        "speed",
        "enabled",
        "blob",
        "mode",
        "payload",
        "optional_note",
        "choice_left",
        "choice_right",
    }
    assert inputs["request_id"].value_type is str
    assert inputs["request_id"].required is True
    assert inputs["count"].value_type is int
    assert inputs["speed"].value_type is float
    assert inputs["speed"].required is False
    assert inputs["speed"].default == 1.5
    assert inputs["enabled"].value_type is bool
    assert inputs["blob"].value_type is bytes
    assert inputs["mode"].value_type.DESCRIPTOR is _MODE_DESCRIPTOR
    assert inputs["payload"].value_type is PAYLOAD_CLASS
    assert inputs["optional_note"].required is False
    assert set(outputs) == {"progress", "summary"}
    assert outputs["progress"].direction is PortDirection.OUT
    assert outputs["progress"].value_type is FEEDBACK_CLASS
    assert outputs["summary"].value_type is RESULT_CLASS


def test_bind_action_defaults_to_no_ports() -> None:
    node_spec = _probe_spec()
    assert node_spec.ports == ()
    assert node_spec.dependencies == ("node",)


def test_bind_action_accepts_sequence_port_specs() -> None:
    node_spec = _probe_spec(
        inputs=[
            "task_id",
            PortSpec("speed_mps", float, default=2.0),
        ]
    )
    inputs = {port.name: port for port in node_spec.inputs}
    assert set(inputs) == {"task_id", "speed_mps"}
    assert inputs["speed_mps"].default == 2.0


_STATIC_REJECTION_CASES: tuple[tuple[object, str], ...] = (
    ({"inputs": ["missing"]}, "unknown Goal field"),
    ({"inputs": ["task_id", "task_id"]}, "duplicate Goal field"),
    (
        {"inputs": {"task_id": "same", "count": "same"}},
        "duplicate input port",
    ),
    (
        {"inputs": {"count": PortSpec("count", str)}},
        "requires",
    ),
    (
        {"inputs": {"payload": PortSpec("payload", str)}},
        "requires exact message",
    ),
    (
        {"inputs": {"mode": PortSpec("mode", str)}},
        "requires enum",
    ),
    (
        {"inputs": {"task_id": "bad name"}},
        "invalid port",
    ),
    (
        {"inputs": {"task_id": 1}},
        "must map",
    ),
    (
        {"inputs": {1: "task_id"}},
        "field names must be strings",
    ),
    (
        {"inputs": [1]},
        "input declarations",
    ),
    (
        {"inputs": object()},
        "field-name sequence",
    ),
    (
        {"inputs": {"count": PortSpec("count", int, default=-1)}},
        "rejects",
    ),
    ({"inputs": ["tags"]}, "repeated/map"),
    ({"inputs": ["scores"]}, "repeated/map"),
    (
        {"inputs": PortSpec("whole", GOAL_CLASS)},
        "whole-request binding",
    ),
    (
        {"inputs": {"task_id": PortSpec("task_id", str, direction=PortDirection.OUT)}},
        "must be IN",
    ),
    (
        {"inputs": ["task_id"], "outputs": {"unknown": "value"}},
        "unknown Action output roles",
    ),
    (
        {"inputs": ["task_id"], "outputs": ["feedback"]},
        "outputs must map",
    ),
    (
        {"inputs": ["task_id"], "outputs": {"feedback": 1}},
        "port name must be a string",
    ),
    (
        {"inputs": ["task_id"], "outputs": {"feedback": "bad name"}},
        "invalid feedback output port",
    ),
    (
        {"inputs": ["task_id"], "outputs": {"feedback": "same", "result": "same"}},
        "duplicate port name",
    ),
    (
        {"inputs": ["task_id"], "outputs": {"feedback": "task_id"}},
        "duplicate port name",
    ),
    ({"inputs": ["task_id"], "uid": "bad/"}, "UID"),
    (
        {"inputs": ["task_id"], "spec": DEVICE_CATALOG_SERVICE_BINDINGS.list.spec},
        "ActionSpec",
    ),
    (
        {"inputs": ["task_id"], "name": ""},
        "node_id",
    ),
    ({"inputs": ["task_id"], "submit_timeout_s": 0.0}, "positive finite"),
    ({"inputs": ["task_id"], "result_timeout_s": float("inf")}, "positive finite"),
    ({"inputs": ["task_id"], "readiness_poll_s": True}, "positive finite"),
)


@pytest.mark.parametrize(("kwargs", "expected_message"), _STATIC_REJECTION_CASES)
def test_bind_action_rejects_invalid_static_declarations(
    kwargs: object,
    expected_message: str,
) -> None:
    values: dict[str, object] = {
        "inputs": ["task_id"],
        **cast(dict[str, object], kwargs),
    }
    with pytest.raises(ContractBindingError, match=expected_message):
        _probe_spec(**cast(dict[str, Any], values))


def _snapshot_spec() -> Any:
    return _probe_spec(
        inputs={
            "task_id": "task_id",
            "count": PortSpec("count", int, required=False),
            "speed_mps": PortSpec("speed_mps", float, default=1.25),
            "mode": "mode",
            "payload": "payload",
            "note": PortSpec("note", str, required=False),
            "left": PortSpec("left", str, required=False),
            "right": PortSpec("right", int, required=False),
        }
    )


def _snapshot_inputs() -> dict[str, object]:
    return {
        "task_id": ReferenceBinding("task_id", shared=True),
        "count": ReferenceBinding("count", shared=True),
        "mode": ConstantBinding("PROBE_MODE_ACTIVE"),
        "payload": ReferenceBinding("payload", shared=True),
        "left": ReferenceBinding("left", shared=True),
        "right": ReferenceBinding("right", shared=True),
    }


@pytest.mark.asyncio
async def test_bound_action_snapshots_explicit_fields_defaults_enum_and_presence() -> None:
    context = _context(dependencies={"node": object()})
    payload = PAYLOAD_CLASS(label="lane-a")
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", payload)
    context.blackboard.set_shared("left", "rendezvous")
    node = _root(
        context,
        _snapshot_spec(),
        inputs=_snapshot_inputs(),
    )

    assert _tick(node) is Status.RUNNING
    activation = cast(Any, node)._activation
    assert activation is not None
    goal = activation.goal
    manual = GOAL_CLASS(
        task_id="task-17",
        count=7,
        speed_mps=1.25,
        mode=1,
        payload=PAYLOAD_CLASS(label="lane-a"),
        left="rendezvous",
    )
    assert goal == manual
    assert goal.SerializeToString(deterministic=True) == manual.SerializeToString(
        deterministic=True
    )
    assert not goal.HasField("note")
    assert goal.WhichOneof("choice") == "left"

    payload.label = "mutated-after-snapshot"
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="replacement"))
    context.blackboard.set_shared("right", 99)
    assert goal.payload.label == "lane-a"
    assert goal.WhichOneof("choice") == "left"

    node.stop(Status.INVALID)
    await asyncio.sleep(0)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value", "reason"),
    (
        (None, None, "INPUT_ERROR:PortMissingError"),
        ("payload", "not-a-message", "INPUT_ERROR:PortTypeError"),
        ("count", -1, "INPUT_ERROR:PortBindingError"),
    ),
)
async def test_bound_action_dynamic_bad_inputs_fail_before_activation(
    key: str | None,
    value: object,
    reason: str,
) -> None:
    context = _context(dependencies={"node": object()})
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="lane-a"))
    context.blackboard.set_shared("left", "rendezvous")
    if key is None:
        context.blackboard.delete_shared("task_id")
    else:
        context.blackboard.set_shared(key, value)
    node = _root(context, _snapshot_spec(), inputs=_snapshot_inputs())

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node)._activation is None
    assert cast(Any, node).last_failure_reason == reason
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_action_rejects_multiple_oneof_values_without_dispatch() -> None:
    context = _context(dependencies={"node": object()})
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="lane-a"))
    context.blackboard.set_shared("left", "rendezvous")
    context.blackboard.set_shared("right", 99)
    node = _root(context, _snapshot_spec(), inputs=_snapshot_inputs())

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node)._activation is None
    assert cast(Any, node).last_failure_reason == "INPUT_ERROR:PortBindingError"
    assert context.scope.pending_task_count == 0


def _always_success(_response: object) -> bool:
    return True


def _service_probe_spec(
    *,
    name: str = "ProbeService",
    inputs: object = None,
    outputs: Mapping[str, str] | None = None,
    uid: str = "stage2/phase3/probe-service",
    spec: object = SERVICE_SPEC,
    is_success: object = _always_success,
    timeout_s: float = 1.0,
) -> Any:
    return bind_service(
        name=name,
        uid=uid,
        spec=cast(Any, spec),
        inputs=cast(Any, inputs),
        outputs=outputs,
        is_success=cast(Any, is_success),
        timeout_s=timeout_s,
    )


class _FakeServiceClient:
    def __init__(
        self,
        *,
        response: object = None,
        error: BaseException | None = None,
        behavior: Callable[[Any, float], object] | None = None,
    ) -> None:
        self.response = response
        self.error = error
        self.behavior = behavior
        self.call_count = 0
        self.requests: list[Any] = []
        self.timeouts: list[float] = []
        self.close_calls = 0
        self.cancelled_count = 0
        self.is_closed = False

    async def call(self, request: Any, *, timeout: float) -> Any:
        self.call_count += 1
        snapshot = type(request)()
        snapshot.CopyFrom(request)
        self.requests.append(snapshot)
        self.timeouts.append(timeout)
        try:
            raw: object
            if self.behavior is not None:
                raw = self.behavior(snapshot, timeout)
            elif self.error is not None:
                raise self.error
            else:
                raw = self.response
            if inspect.isawaitable(raw):
                return await cast(Any, raw)
            return raw
        except asyncio.CancelledError:
            self.cancelled_count += 1
            raise

    async def close(self) -> None:
        self.close_calls += 1
        self.is_closed = True


class _FakeServiceRuntime:
    def __init__(self, client: _FakeServiceClient) -> None:
        self.client = client
        self.calls: list[tuple[str, object]] = []

    def service_client(self, uid: str, spec: object) -> _FakeServiceClient:
        self.calls.append((uid, spec))
        return self.client


def _service_context(runtime: object) -> ExecutionContext:
    return _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})


def _service_snapshot_spec(*, predicate: object = _always_success) -> Any:
    return _service_probe_spec(
        inputs={
            "task_id": "task_id",
            "count": PortSpec("count", int, required=False),
            "speed_mps": PortSpec("speed_mps", float, default=1.25),
            "mode": "mode",
            "payload": "payload",
            "note": PortSpec("note", str, required=False),
            "left": PortSpec("left", str, required=False),
            "right": PortSpec("right", int, required=False),
        },
        outputs={"response": "reply"},
        is_success=predicate,
        timeout_s=0.75,
    )


def _service_snapshot_inputs() -> dict[str, object]:
    return {
        "task_id": ReferenceBinding("task_id", shared=True),
        "count": ReferenceBinding("count", shared=True),
        "mode": ConstantBinding("PROBE_MODE_ACTIVE"),
        "payload": ReferenceBinding("payload", shared=True),
        "left": ReferenceBinding("left", shared=True),
        "right": ReferenceBinding("right", shared=True),
    }


def _service_outputs() -> dict[str, object]:
    return {"reply": OutputBinding("reply", shared=True)}


async def _drive_service(node: Behaviour, *, timeout_s: float = 1.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("bound Service node did not reach a terminal status")
        await asyncio.sleep(0)


def test_bind_service_declares_only_explicit_request_response_ports() -> None:
    node_spec = _service_probe_spec(
        inputs={
            "task_id": PortSpec("request_id", str),
            "count": "count",
            "speed_mps": PortSpec("speed", float, default=1.5),
            "payload": "payload",
            "mode": "mode",
            "left": PortSpec("choice_left", str, required=False),
        },
        outputs={"response": "reply"},
    )
    inputs = {port.name: port for port in node_spec.inputs}
    outputs = {port.name: port for port in node_spec.outputs}

    assert node_spec.node_id == "ProbeService"
    assert node_spec.dependencies == (NODE_RUNTIME_DEPENDENCY,)
    assert set(inputs) == {
        "request_id",
        "count",
        "speed",
        "payload",
        "mode",
        "choice_left",
    }
    assert inputs["request_id"].value_type is str
    assert inputs["request_id"].required is True
    assert inputs["count"].value_type is int
    assert inputs["speed"].value_type is float
    assert inputs["speed"].required is False
    assert inputs["speed"].default == 1.5
    assert inputs["mode"].value_type.DESCRIPTOR is _MODE_DESCRIPTOR
    assert inputs["payload"].value_type is PAYLOAD_CLASS
    assert inputs["choice_left"].required is False
    assert set(outputs) == {"reply"}
    assert outputs["reply"].direction is PortDirection.OUT
    assert outputs["reply"].value_type is RESULT_CLASS


def test_bind_service_accepts_empty_ports_and_sequence_specs() -> None:
    assert _service_probe_spec().ports == ()
    sequence = _service_probe_spec(
        inputs=[
            "task_id",
            PortSpec("count", int, default=2),
        ],
        outputs={},
    )
    assert tuple(port.name for port in sequence.inputs) == ("task_id", "count")
    assert sequence.inputs[1].default == 2
    assert sequence.outputs == ()


_SERVICE_STATIC_REJECTION_CASES: tuple[tuple[object, str], ...] = (
    ({"spec": ACTION_SPEC}, "ServiceSpec"),
    ({"uid": "bad/"}, "UID"),
    ({"timeout_s": 0.0}, "positive finite"),
    ({"timeout_s": float("inf")}, "positive finite"),
    ({"timeout_s": True}, "positive finite"),
    ({"is_success": None}, "synchronous callable"),
    ({"is_success": 7}, "synchronous callable"),
    ({"inputs": ["missing"]}, "unknown Request field"),
    ({"inputs": ["task_id", "task_id"]}, "duplicate Request field"),
    ({"inputs": {"task_id": "same", "count": "same"}}, "duplicate input port"),
    (
        {"inputs": {"payload": PortSpec("payload", str)}},
        "requires exact message",
    ),
    (
        {"inputs": {"mode": PortSpec("mode", str)}},
        "requires enum",
    ),
    ({"inputs": ["tags"]}, "repeated/map"),
    ({"inputs": PortSpec("whole", GOAL_CLASS)}, "whole-request binding"),
    (
        {"inputs": {"task_id": PortSpec("task_id", str, direction=PortDirection.OUT)}},
        "must be IN",
    ),
    ({"outputs": {"unknown": "reply"}}, "unknown Service output roles"),
    ({"outputs": ["response"]}, "outputs must map response"),
    ({"outputs": {"response": 1}}, "response output port name"),
    ({"outputs": {"response": "bad name"}}, "invalid response output port"),
    (
        {"inputs": ["task_id"], "outputs": {"response": "task_id"}},
        "duplicate port name",
    ),
    ({"name": ""}, "node_id"),
)


@pytest.mark.parametrize(("kwargs", "expected_message"), _SERVICE_STATIC_REJECTION_CASES)
def test_bind_service_rejects_invalid_static_declarations(
    kwargs: object,
    expected_message: str,
) -> None:
    values: dict[str, object] = {
        "inputs": ["task_id"],
        **cast(dict[str, object], kwargs),
    }
    with pytest.raises(ContractBindingError, match=expected_message):
        _service_probe_spec(**cast(dict[str, Any], values))


def test_bind_service_rejects_async_success_predicates_at_registration() -> None:
    async def async_predicate(_response: object) -> bool:
        return True

    class AsyncPredicate:
        async def __call__(self, _response: object) -> bool:
            return True

    with pytest.raises(ContractBindingError, match="synchronous callable"):
        _service_probe_spec(is_success=async_predicate)
    with pytest.raises(ContractBindingError, match="synchronous callable"):
        _service_probe_spec(is_success=AsyncPredicate())
    with pytest.raises(TypeError, match="is_success"):
        bind_service(  # pyright: ignore[reportCallIssue]
            name="MissingPredicate",
            uid="stage2/phase3/missing-predicate",
            spec=SERVICE_SPEC,
            inputs=["task_id"],
            outputs=None,
            timeout_s=1.0,
        )


@pytest.mark.asyncio
async def test_bound_service_requires_runtime_dependency_at_construction() -> None:
    context = _context()
    with pytest.raises(NodeCreationError, match="missing execution dependency 'node_runtime'"):
        _root(
            context,
            _service_probe_spec(),
            inputs={},
        )
    node_spec = _service_probe_spec()
    direct_build = NodeBuildContext(
        spec=node_spec,
        execution=context,
        scope=context.scope,
        blackboard=context.blackboard,
        ports=PortBindings(node_spec.ports, context.blackboard),
        dependencies={},
        children=(),
    )
    with pytest.raises(TypeError, match="requires a server-scoped node_runtime"):
        node_spec.factory(direct_build)


@pytest.mark.asyncio
async def test_bound_service_without_output_binding_still_judges_response() -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    seen: list[Any] = []

    def predicate(response: Any) -> bool:
        seen.append(response)
        return True

    node = _root(
        context,
        _service_probe_spec(
            inputs=["task_id"],
            outputs=None,
            is_success=predicate,
        ),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs={},
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.SUCCESS
    assert seen == [RESULT_CLASS(summary="valid")]
    assert context.blackboard.get_shared("reply", None) is None
    assert context.scope.pending_task_count == 0


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    (
        (None, None, "INPUT_ERROR:PortMissingError"),
        ("payload", "not-a-message", "INPUT_ERROR:PortTypeError"),
        ("count", -1, "INPUT_ERROR:PortBindingError"),
    ),
)
@pytest.mark.asyncio
async def test_bound_service_bad_inputs_fail_before_client_acquisition(
    key: str | None,
    value: object,
    reason: str,
) -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="unused"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="lane-a"))
    context.blackboard.set_shared("left", "rendezvous")
    if key is None:
        context.blackboard.delete_shared("task_id")
    else:
        context.blackboard.set_shared(key, value)
    node = _root(
        context,
        _service_snapshot_spec(),
        inputs=_service_snapshot_inputs(),
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == reason
    assert context.scope.pending_task_count == 0
    assert runtime.calls == []
    assert client.call_count == 0


@pytest.mark.asyncio
async def test_bound_service_rejects_multiple_oneof_inputs_without_dispatch() -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="unused"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="lane-a"))
    context.blackboard.set_shared("left", "rendezvous")
    context.blackboard.set_shared("right", 99)
    node = _root(
        context,
        _service_snapshot_spec(),
        inputs=_service_snapshot_inputs(),
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "INPUT_ERROR:PortBindingError"
    assert runtime.calls == []
    assert client.call_count == 0
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_service_snapshots_request_writes_response_then_reenters() -> None:
    call_started = asyncio.Event()
    release = asyncio.Event()
    predicate_seen: list[object] = []
    payload = PAYLOAD_CLASS(label="lane-a")

    def predicate(reply: Any) -> bool:
        predicate_seen.append(context.blackboard.get_shared("reply"))
        return reply.summary != "business-failure"

    async def behavior(request: Any, _timeout: float) -> Any:
        if request.task_id == "task-17":
            call_started.set()
            await release.wait()
            return RESULT_CLASS(summary="first")
        return RESULT_CLASS(summary="second")

    client = _FakeServiceClient(behavior=behavior)
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    node = _root(
        context,
        _service_snapshot_spec(predicate=predicate),
        inputs=_service_snapshot_inputs(),
        outputs=_service_outputs(),
    )
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("count", 7)
    context.blackboard.set_shared("payload", payload)
    context.blackboard.set_shared("left", "rendezvous")

    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(call_started.wait(), timeout=1.0)
    assert client.call_count == 1
    expected = GOAL_CLASS(
        task_id="task-17",
        count=7,
        speed_mps=1.25,
        mode=1,
        payload=PAYLOAD_CLASS(label="lane-a"),
        left="rendezvous",
    )
    assert client.requests[0] == expected
    assert client.requests[0].SerializeToString(deterministic=True) == expected.SerializeToString(
        deterministic=True
    )
    assert client.timeouts == [0.75]

    payload.label = "mutated-after-snapshot"
    context.blackboard.set_shared("payload", PAYLOAD_CLASS(label="replacement"))
    context.blackboard.set_shared("right", 99)
    assert _tick(node) is Status.RUNNING
    assert client.call_count == 1
    assert client.requests[0] == expected

    release.set()
    assert await _drive_service(node) is Status.SUCCESS
    assert client.call_count == 1
    assert len(predicate_seen) == 1
    assert predicate_seen[0] == RESULT_CLASS(summary="first")
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="first")

    context.blackboard.delete_shared("right")
    context.blackboard.set_shared("task_id", "task-18")
    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.SUCCESS
    assert client.call_count == 2
    assert client.requests[1].task_id == "task-18"
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="second")
    assert len(runtime.calls) == 2
    assert all(uid == "stage2/phase3/probe-service" for uid, _spec in runtime.calls)
    assert context.scope.pending_task_count == 0
    assert client.close_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("business-failure", "BUSINESS_FAILURE"),
        ("raises", "SUCCESS_PREDICATE_ERROR:RuntimeError"),
        ("invalid", "INVALID_SUCCESS_PREDICATE"),
        ("async-result", "ASYNC_SUCCESS_PREDICATE"),
        ("awaitable", "ASYNC_SUCCESS_PREDICATE"),
    ),
)
async def test_bound_service_valid_response_is_written_before_predicate_failure(
    mode: str,
    expected_reason: str,
) -> None:
    closed_coroutines: list[Any] = []

    async def never_awaited() -> bool:
        return True

    def predicate(reply: Any) -> Any:
        if mode == "business-failure":
            assert reply.summary == "valid"
            return False
        if mode == "raises":
            raise RuntimeError("predicate failed")
        if mode == "invalid":
            return 1
        if mode == "awaitable":
            return asyncio.get_running_loop().create_future()
        coroutine = never_awaited()
        closed_coroutines.append(coroutine)
        return coroutine

    client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    node = _root(
        context,
        _service_probe_spec(
            inputs=["task_id"],
            outputs={"response": "reply"},
            is_success=predicate,
        ),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="valid")
    assert client.call_count == 1
    assert client.close_calls == 0
    if mode == "async-result":
        assert inspect.iscoroutine(closed_coroutines[0])
        assert closed_coroutines[0].cr_frame is None


_COMMUNICATION_ERROR_CASES: tuple[tuple[Exception, str], ...] = (
    (ServiceTimeoutError(visible_replies=0), "SERVICE_TIMEOUT"),
    (ServiceUnavailableError(), "SERVICE_UNAVAILABLE"),
    (ServiceMultipleRepliesError(visible_replies=2), "SERVICE_MULTIPLE_REPLIES"),
    (
        ServiceRejectedError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_REJECTED,
                reason="DENIED",
            ),
            visible_replies=1,
        ),
        "SERVICE_REJECTED:DENIED",
    ),
    (
        ServiceProtocolError("CONTRACT_MISMATCH", visible_replies=1),
        "SERVICE_PROTOCOL:CONTRACT_MISMATCH",
    ),
    (
        ServiceCallError("reply lost", reason="QUERY_ERROR", result_unknown=True),
        "SERVICE_CALL:QUERY_ERROR",
    ),
    (RuntimeError("unexpected"), "SERVICE_ERROR:RuntimeError"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "expected_reason"), _COMMUNICATION_ERROR_CASES)
async def test_bound_service_communication_failures_preserve_history_and_do_not_retry(
    error: Exception,
    expected_reason: str,
) -> None:
    sentinel = RESULT_CLASS(summary="previous-validated-response")
    client = _FakeServiceClient(error=error)
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", sentinel)
    node = _root(
        context,
        _service_probe_spec(
            inputs=["task_id"],
            outputs={"response": "reply"},
        ),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert client.call_count == 1
    assert context.blackboard.get_shared("reply") == sentinel
    assert context.scope.pending_task_count == 0
    assert client.close_calls == 0


@pytest.mark.asyncio
async def test_bound_service_rejects_wrong_response_and_output_write_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeServiceClient(response=object())
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", RESULT_CLASS(summary="sentinel"))
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "INVALID_SERVICE_RESPONSE"
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="sentinel")

    def fail_write(
        _self: PortBindings,
        _name: str,
        _value: object,
        *,
        activation: object = None,
    ) -> bool:
        _ = activation
        raise RuntimeError("blackboard write rejected")

    monkeypatch.setattr(PortBindings, "write_output", fail_write)
    second_context = _service_context(
        _FakeServiceRuntime(_FakeServiceClient(response=RESULT_CLASS(summary="valid")))
    )
    second_context.blackboard.set_shared("task_id", "task-17")
    second_context.blackboard.set_shared("reply", RESULT_CLASS(summary="sentinel"))
    second_node = _root(
        second_context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )
    assert _tick(second_node) is Status.RUNNING
    assert await _drive_service(second_node) is Status.FAILURE
    assert cast(Any, second_node).last_failure_reason == "RESPONSE_OUTPUT_ERROR:RuntimeError"
    assert second_context.blackboard.get_shared("reply") == RESULT_CLASS(summary="sentinel")


@pytest.mark.asyncio
async def test_bound_service_activation_closed_during_output_write_fails_without_predicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    predicate_calls = 0

    def predicate(_response: Any) -> bool:
        nonlocal predicate_calls
        predicate_calls += 1
        return True

    def reject_write(
        _self: PortBindings,
        _name: str,
        _value: object,
        *,
        activation: object = None,
    ) -> bool:
        _ = activation
        raise ActivationClosedError("activation closed during output commit")

    monkeypatch.setattr(PortBindings, "write_output", reject_write)
    sentinel = RESULT_CLASS(summary="sentinel")
    client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", sentinel)
    node = _root(
        context,
        _service_probe_spec(
            inputs=["task_id"],
            outputs={"response": "reply"},
            is_success=predicate,
        ),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert predicate_calls == 0
    assert context.blackboard.get_shared("reply") == sentinel


@pytest.mark.asyncio
async def test_bound_service_dispatch_checks_before_scope_open_and_client_call() -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert cast(Any, node).execute() is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert runtime.calls == []
    assert client.call_count == 0

    second_client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    second_runtime = _FakeServiceRuntime(second_client)
    second_context = _service_context(second_runtime)
    second_context.blackboard.set_shared("task_id", "task-17")
    second_node = _root(
        second_context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )
    assert _tick(second_node) is Status.RUNNING
    second_context.request_stop()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert second_runtime.calls == []
    assert second_client.call_count == 0
    assert cast(Any, second_node)._completion is Status.FAILURE
    second_node.stop(Status.INVALID)

    third_client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    stop_during_lookup: list[ExecutionContext] = []

    class StoppingRuntime(_FakeServiceRuntime):
        def service_client(self, uid: str, spec: object) -> _FakeServiceClient:
            result = super().service_client(uid, spec)
            stop_during_lookup[0].request_stop()
            return result

    third_runtime = StoppingRuntime(third_client)
    third_context = _service_context(third_runtime)
    stop_during_lookup.append(third_context)
    third_context.blackboard.set_shared("task_id", "task-17")
    third_node = _root(
        third_context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )
    assert _tick(third_node) is Status.RUNNING
    for _ in range(3):
        await asyncio.sleep(0)
    assert len(third_runtime.calls) == 1
    assert third_client.call_count == 0
    assert cast(Any, third_node)._completion is Status.FAILURE
    third_node.stop(Status.INVALID)


@pytest.mark.asyncio
async def test_bound_service_scope_closing_during_operation_registration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="valid"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    def reject_open(_scope: Scope, *, label: str = "") -> object:
        _ = label
        raise ScopeClosedError("scope closed during operation registration")

    monkeypatch.setattr(Scope, "open_operation", reject_open)
    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert runtime.calls == []
    assert client.call_count == 0
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("cancel", "CANCELED"),
        ("fatal", "SERVICE_ERROR:_FatalServiceError"),
    ),
)
async def test_bound_service_external_task_cancel_and_base_exception_fail(
    mode: str,
    expected_reason: str,
) -> None:
    class _FatalServiceError(BaseException):
        pass

    async def behavior(_request: Any, _timeout: float) -> Any:
        if mode == "cancel":
            raise asyncio.CancelledError()
        raise _FatalServiceError("fatal")

    sentinel = RESULT_CLASS(summary="sentinel")
    client = _FakeServiceClient(behavior=behavior)
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", sentinel)
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_service(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert client.call_count == 1
    assert context.blackboard.get_shared("reply") == sentinel
    assert context.scope.pending_task_count == 0
    assert client.close_calls == 0


@pytest.mark.asyncio
async def test_bound_service_stop_before_send_makes_zero_client_calls() -> None:
    client = _FakeServiceClient(response=RESULT_CLASS(summary="late"))
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", RESULT_CLASS(summary="sentinel"))
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    node.stop(Status.INVALID)
    await asyncio.sleep(0)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert runtime.calls == []
    assert client.call_count == 0
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="sentinel")
    assert client.close_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("late_response", (False, True))
async def test_bound_service_stop_cancels_inflight_and_ignores_late_response(
    late_response: bool,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def behavior(_request: Any, _timeout: float) -> Any:
        started.set()
        if late_response:
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
        else:
            await release.wait()
        return RESULT_CLASS(summary="late")

    client = _FakeServiceClient(behavior=behavior)
    runtime = _FakeServiceRuntime(client)
    context = _service_context(runtime)
    context.blackboard.set_shared("task_id", "task-17")
    context.blackboard.set_shared("reply", RESULT_CLASS(summary="sentinel"))
    node = _root(
        context,
        _service_probe_spec(inputs=["task_id"], outputs={"response": "reply"}),
        inputs={"task_id": ReferenceBinding("task_id", shared=True)},
        outputs=_service_outputs(),
    )

    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(started.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    if late_response:
        await asyncio.sleep(0)
        release.set()
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert client.call_count == 1
    assert client.cancelled_count == (0 if late_response else 1)
    assert context.blackboard.get_shared("reply") == RESULT_CLASS(summary="sentinel")
    assert client.close_calls == 0
    assert not client.is_closed


class _RuntimeNativeQuerier:
    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.undeclared = False

    def undeclare(self) -> None:
        self.undeclared = True


class _RuntimeSession:
    def __init__(self) -> None:
        self.declarations: list[tuple[str, dict[str, object]]] = []
        self.queriers: list[_RuntimeNativeQuerier] = []

    def is_closed(self) -> bool:
        return False

    def declare_querier(self, uid: str, **options: object) -> _RuntimeNativeQuerier:
        querier = _RuntimeNativeQuerier(uid)
        self.declarations.append((uid, options))
        self.queriers.append(querier)
        return querier


@pytest.mark.asyncio
async def test_node_runtime_reuses_fixed_uid_client_and_rejects_conflicting_spec() -> None:
    session = _RuntimeSession()
    node = Node("node-runtime-test", cast(Any, session))
    try:
        runtime = NodeRuntime(node)
        first = runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        second = runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        assert second is first
        assert len(session.queriers) == 1
        assert session.declarations[0][0] == GET_LIMITS_UID

        with pytest.raises(NodeRuntimeError, match="already bound"):
            runtime.service_client(
                GET_LIMITS_UID,
                DEVICE_CATALOG_SERVICE_BINDINGS.list.spec,
            )
        with pytest.raises(TypeError, match="ServiceSpec"):
            runtime.service_client(GET_LIMITS_UID, cast(Any, object()))
        invalid_runtime = NodeRuntime(cast(Any, object()))
        with pytest.raises(TypeError, match="node must provide create_client"):
            invalid_runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        assert len(session.queriers) == 1
    finally:
        await node.close()
    assert session.queriers[0].undeclared
