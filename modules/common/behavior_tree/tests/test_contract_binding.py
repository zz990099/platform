"""Explicit Descriptor bindings for standard Action behavior-tree nodes."""

from __future__ import annotations

# Binding tests inspect the public ActionNode activation snapshot.
# pyright: reportPrivateUsage=false
import asyncio
from collections.abc import Mapping
from typing import Any, cast
from uuid import uuid4

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_behavior_tree import (
    ConstantBinding,
    ContractBindingError,
    ExecutionContext,
    NodePlan,
    NodeRegistry,
    PortDirection,
    PortSpec,
    ReferenceBinding,
    bind_action,
)
from command_platform_sdk import ActionSpec
from command_platform_sdk.platform.contract.v1 import options_pb2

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

    descriptor_pool.Default().Add(file_proto)


_build_dynamic_contracts()
_POOL = descriptor_pool.Default()
_GOAL_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeGoal")
_PAYLOAD_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbePayload")
_FEEDBACK_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeFeedback")
_RESULT_DESCRIPTOR = _POOL.FindMessageTypeByName(f"{_PACKAGE}.ProbeResult")
_MODE_DESCRIPTOR = _POOL.FindEnumTypeByName(f"{_PACKAGE}.ProbeMode")
_METHOD_DESCRIPTOR = _POOL.FindServiceByName(f"{_PACKAGE}.ProbeActions").methods_by_name["Run"]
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
