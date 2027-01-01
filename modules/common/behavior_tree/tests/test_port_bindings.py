"""Typed port declarations, bindings, defaults, and Protobuf field paths."""

from __future__ import annotations

import math
from typing import Any, cast

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, wrappers_pb2
from google.protobuf.internal.enum_type_wrapper import EnumTypeWrapper
from google.protobuf.message import Message

from command_platform_behavior_tree import (
    NO_PORT_VALUE,
    Blackboard,
    ConstantBinding,
    OutputBinding,
    PortBindingError,
    PortBindings,
    PortDirection,
    PortMissingError,
    PortSpec,
    PortSpecError,
    PortTypeError,
    ReferenceBinding,
    UnknownPortError,
    parse_input_binding,
    parse_output_binding,
    validate_port_type,
    validate_protobuf_field_path,
)
from command_platform_behavior_tree.ports import compile_input_binding
from command_platform_sdk.platform.contract.v1 import action_pb2

pytestmark = pytest.mark.unit


def test_compile_input_binding_normalizes_constants_and_checks_direction() -> None:
    """Shared XML/code input compilation rejects wrong port shapes."""
    binding = compile_input_binding(PortSpec("value", int), "7")
    assert binding == ConstantBinding(7)
    reference = compile_input_binding(
        PortSpec("value", int),
        "{key.field}",
    )
    assert reference == ReferenceBinding("key", ("field",))
    with pytest.raises(PortSpecError):
        compile_input_binding(cast(Any, object()), 1)
    with pytest.raises(PortBindingError, match="not an input"):
        compile_input_binding(
            PortSpec("result", int, direction=PortDirection.OUT),
            "1",
        )


def _build_dynamic_proto() -> tuple[type[Message], type[Message], object]:
    file_proto = descriptor_pb2.FileDescriptorProto(
        name="command_platform_behavior_tree_port_test.proto",
        package="bt_ports_test",
        syntax="proto3",
    )
    enum_proto = file_proto.enum_type.add()
    enum_proto.name = "Mode"
    enum_proto.value.add(name="MODE_UNKNOWN", number=0)
    enum_proto.value.add(name="MODE_ACTIVE", number=1)

    inner_proto = file_proto.message_type.add()
    inner_proto.name = "Inner"
    label = inner_proto.field.add(
        name="label",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )
    assert label.name == "label"
    inner_proto.field.add(
        name="mode",
        number=2,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
        type_name=".bt_ports_test.Mode",
    )

    outer_proto = file_proto.message_type.add()
    outer_proto.name = "Outer"
    outer_proto.oneof_decl.add().name = "choice"
    outer_proto.oneof_decl.add().name = "_optional_note"
    outer_proto.field.add(
        name="inner",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".bt_ports_test.Inner",
    )
    outer_proto.field.add(
        name="count",
        number=2,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
    )
    outer_proto.field.add(
        name="choice_text",
        number=3,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        oneof_index=0,
    )
    outer_proto.field.add(
        name="choice_num",
        number=4,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
        oneof_index=0,
    )
    outer_proto.field.add(
        name="items",
        number=5,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED,
    )
    outer_proto.field.add(
        name="attrs",
        number=6,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".bt_ports_test.Outer.AttrsEntry",
        label=descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED,
    )
    optional_note = outer_proto.field.add(
        name="optional_note",
        number=7,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        oneof_index=1,
    )
    optional_note.proto3_optional = True
    outer_proto.field.add(
        name="flag",
        number=8,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_BOOL,
    )
    outer_proto.field.add(
        name="ratio",
        number=9,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_DOUBLE,
    )
    outer_proto.field.add(
        name="blob",
        number=10,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_BYTES,
    )

    entry_proto = outer_proto.nested_type.add()
    entry_proto.name = "AttrsEntry"
    entry_proto.options.map_entry = True
    entry_proto.field.add(
        name="key",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )
    entry_proto.field.add(
        name="value",
        number=2,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    )

    pool = descriptor_pool.DescriptorPool()
    file_descriptor = pool.Add(file_proto)
    assert file_descriptor is not None
    outer_type = message_factory.GetMessageClass(file_descriptor.message_types_by_name["Outer"])
    inner_type = message_factory.GetMessageClass(file_descriptor.message_types_by_name["Inner"])
    mode_type = EnumTypeWrapper(file_descriptor.enum_types_by_name["Mode"])
    return outer_type, inner_type, mode_type


_OUTER_TYPE, _INNER_TYPE, _MODE_TYPE = _build_dynamic_proto()


def _outer(*, populated: bool) -> Message:
    outer: Any = _OUTER_TYPE()
    if populated:
        inner: Any = _INNER_TYPE()
        inner.label = "hello"
        inner.mode = cast(EnumTypeWrapper, _MODE_TYPE).Value("MODE_ACTIVE")
        outer.inner.CopyFrom(inner)
        outer.choice_num = 3
        outer.optional_note = ""
        outer.flag = True
        outer.ratio = 1.5
        outer.blob = b"bytes"
    return cast(Message, outer)


def test_port_spec_defaults_and_validation() -> None:
    """Port declarations enforce direction, defaults, and supported types."""
    required = PortSpec("required", int)
    assert required.required is True
    assert required.has_default is False

    defaulted = PortSpec("defaulted", int, default="42")
    assert defaulted.required is False
    assert defaulted.has_default is True
    assert defaulted.default == 42

    output = PortSpec("out", float, direction=PortDirection.OUT)
    assert output.required is False
    assert output.has_default is False
    optional = PortSpec("optional", str, required=False)
    assert optional.required is False
    assert PortSpec("bool_false", bool, default="false").default is False
    assert PortSpec("bool_native", bool, default=True).default is True
    assert PortSpec("float_native", float, default=2).default == 2.0
    assert PortSpec("text_native", str, default="text").default == "text"
    assert PortSpec("bytes_native", bytes, default=b"bytes").default == b"bytes"
    assert (
        PortSpec(
            "enum_number",
            action_pb2.GoalStatus,
            default=action_pb2.GOAL_STATUS_SUCCEEDED,
        ).default
        == action_pb2.GOAL_STATUS_SUCCEEDED
    )

    for name, value_type in (
        ("bool", bool),
        ("int", int),
        ("float", float),
        ("str", str),
        ("bytes", bytes),
        ("message", wrappers_pb2.StringValue),
        ("enum", action_pb2.GoalStatus),
    ):
        PortSpec(name, value_type)
        validate_port_type(value_type)

    with pytest.raises(PortSpecError, match="identifier"):
        PortSpec("bad name", int)
    with pytest.raises(PortSpecError, match="identifier"):
        PortSpec("", int)
    with pytest.raises(PortSpecError, match="string"):
        PortSpec(cast(Any, 1), int)
    with pytest.raises(PortSpecError, match="port type"):
        PortSpec("bad", list)
    with pytest.raises(PortSpecError, match="direction"):
        PortSpec("bad", int, direction=cast(Any, "IN"))
    with pytest.raises(PortSpecError, match="required"):
        PortSpec("bad", int, required=cast(Any, "yes"))
    with pytest.raises(PortSpecError, match="required input"):
        PortSpec("bad", int, required=True, default=1)
    with pytest.raises(PortSpecError, match="output ports"):
        PortSpec("bad", int, direction=PortDirection.OUT, default=1)
    with pytest.raises(PortTypeError, match="Blackboard"):
        PortSpec("message", wrappers_pb2.StringValue, default=wrappers_pb2.StringValue())


@pytest.mark.parametrize(
    ("value_type", "value"),
    (
        (bool, 1),
        (bool, "yes"),
        (int, True),
        (int, "1.0"),
        (int, "0x10"),
        (float, True),
        (float, "nan"),
        (float, float("nan")),
        (float, math.inf),
        (float, "not-a-number"),
        (float, object()),
        (str, 1),
        (bytes, "text"),
        (action_pb2.GoalStatus, "UNKNOWN"),
        (action_pb2.GoalStatus, 999),
    ),
)
def test_port_defaults_reject_invalid_scalars(value_type: object, value: object) -> None:
    """Defaults strictly parse booleans, finite numbers, strings, and enums."""
    with pytest.raises(PortTypeError):
        PortSpec("bad", value_type, default=value)


def test_binding_parsing_distinguishes_constants_references_and_outputs() -> None:
    """Brace references are explicit; constants can preserve literal braces."""
    assert parse_input_binding("plain") == ConstantBinding("plain")
    assert parse_input_binding("42") == ConstantBinding("42")
    literal = ConstantBinding("{literal}")
    assert parse_input_binding(literal) is literal
    assert parse_input_binding("{key}") == ReferenceBinding("key")
    assert parse_input_binding("{@key}") == ReferenceBinding("key", shared=True)
    assert parse_input_binding("{goal.header.task_id}") == ReferenceBinding(
        "goal",
        path=("header", "task_id"),
    )
    assert parse_input_binding("{@goal.target.local.frame_id}") == ReferenceBinding(
        "goal",
        path=("target", "local", "frame_id"),
        shared=True,
    )

    assert parse_output_binding("{result}") == OutputBinding("result")
    assert parse_output_binding("{@result}") == OutputBinding("result", shared=True)
    output = OutputBinding("direct")
    assert parse_output_binding(output) is output

    for expression in (
        "{}",
        "{@}",
        "{goal.}",
        "{goal..field}",
        "{goal[0]}",
        "{goal.method()}",
        "{goal + 1}",
        "{unterminated",
        "unterminated}",
        "{@goal[0]}",
    ):
        with pytest.raises(PortBindingError, match="invalid binding reference"):
            parse_input_binding(expression)

    for expression in ("{key.field}", "constant", "{@key.field}"):
        with pytest.raises(PortBindingError):
            parse_output_binding(expression)
    with pytest.raises(PortBindingError, match="input bindings"):
        parse_output_binding(ConstantBinding("x"))
    with pytest.raises(PortBindingError, match="output bindings"):
        parse_input_binding(OutputBinding("x"))
    with pytest.raises(PortBindingError, match="string"):
        ReferenceBinding(cast(Any, 1))
    with pytest.raises(PortBindingError, match="shared"):
        ReferenceBinding("key", shared=cast(Any, 1))
    with pytest.raises(PortBindingError, match="path"):
        ReferenceBinding("key", path=cast(Any, ["field"]))
    with pytest.raises(PortBindingError, match="shared"):
        OutputBinding("key", shared=cast(Any, 1))
    with pytest.raises(PortBindingError, match="string"):
        ReferenceBinding.parse(cast(Any, 1))
    with pytest.raises(PortBindingError, match="string"):
        OutputBinding.parse(cast(Any, 1))
    with pytest.raises(PortBindingError, match="output binding"):
        parse_output_binding(cast(Any, 1))


def test_port_bindings_parse_constants_and_enforce_required_membership() -> None:
    """Constants parse strictly and optional versus required bindings stay distinct."""
    board = Blackboard()
    ports = (
        PortSpec("boolean", bool),
        PortSpec("integer", int),
        PortSpec("number", float),
        PortSpec("text", str),
        PortSpec("blob", bytes),
        PortSpec("status", action_pb2.GoalStatus),
        PortSpec("optional", int, required=False),
        PortSpec("defaulted", int, default="7"),
        PortSpec("bound_default", int, default=9),
        PortSpec("missing_optional", int, required=False),
    )
    bindings = PortBindings(
        ports,
        board,
        inputs={
            "boolean": "true",
            "integer": "-12",
            "number": "1.5e2",
            "text": "text",
            "blob": b"data",
            "status": "GOAL_STATUS_SUCCEEDED",
            "bound_default": "{missing}",
        },
    )
    assert bindings.read_input("boolean") is True
    assert bindings.read_input("integer") == -12
    assert bindings.read_input("number") == 150.0
    assert bindings.read_input("text") == "text"
    assert bindings.read_input("blob") == b"data"
    assert bindings.read_input("status") == action_pb2.GOAL_STATUS_SUCCEEDED
    assert bindings.read_input("optional") is NO_PORT_VALUE
    assert bindings.read_input("defaulted") == 7
    assert bindings.read_input("bound_default") is NO_PORT_VALUE
    assert bindings.read_input("missing_optional") is NO_PORT_VALUE

    board.set("wrong", "not-an-int")
    wrong = PortBindings(
        (PortSpec("required", int),),
        board,
        inputs={"required": "{wrong}"},
    )
    with pytest.raises(PortTypeError, match="input port"):
        wrong.read_input("required")

    missing = PortBindings(
        (PortSpec("required", int),),
        board,
        inputs={"required": "{absent}"},
    )
    with pytest.raises(PortMissingError, match="absent"):
        missing.read_input("required")

    with pytest.raises(PortMissingError, match="required input"):
        PortBindings((PortSpec("required", int),), board)
    with pytest.raises(UnknownPortError, match="unknown input"):
        PortBindings((), board, inputs={"extra": 1})
    with pytest.raises(PortBindingError, match="not an input"):
        PortBindings(
            (PortSpec("out", int, direction=PortDirection.OUT),),
            board,
            inputs={"out": 1},
        )
    with pytest.raises(PortBindingError, match="not an output"):
        PortBindings(
            (PortSpec("incoming", int),),
            board,
            outputs={"incoming": "{target}"},
        )
    with pytest.raises(UnknownPortError, match="unknown output"):
        PortBindings((), board, outputs={"extra": "{target}"})
    with pytest.raises(TypeError, match="Blackboard"):
        PortBindings((), cast(Any, object()))
    with pytest.raises(PortSpecError, match="PortSpec"):
        PortBindings((cast(Any, object()),), board)

    for port, value in (
        (PortSpec("constant_bool", bool), "True"),
        (PortSpec("constant_int", int), "1.2"),
        (PortSpec("constant_float", float), "inf"),
        (PortSpec("constant_text", str), 1),
        (
            PortSpec("constant_message", wrappers_pb2.StringValue),
            wrappers_pb2.StringValue(value="constant"),
        ),
    ):
        with pytest.raises(PortTypeError):
            PortBindings((port,), board, inputs={port.name: value})


def test_output_bindings_validate_type_and_preserve_activation_checks() -> None:
    """Output ports write full keys, reject wrong types, and keep optional absence."""
    board = Blackboard()
    ports = (
        PortSpec("local", int, direction=PortDirection.OUT),
        PortSpec("shared", float, direction=PortDirection.OUT),
        PortSpec("optional", str, direction=PortDirection.OUT, required=False),
    )
    bindings = PortBindings(
        ports,
        board,
        outputs={
            "local": "{local_value}",
            "shared": "{@shared_value}",
        },
    )
    assert bindings.write_output("local", 3) is True
    assert bindings.write_output("shared", 2) is True
    assert board.get("local_value") == 3
    assert board.get_shared("shared_value") == 2.0
    assert bindings.write_output("optional", "ignored") is False

    with pytest.raises(PortTypeError, match="output port"):
        bindings.write_output("local", "wrong")
    assert board.get("local_value") == 3
    with pytest.raises(UnknownPortError, match="unknown port"):
        bindings.write_output("missing", 1)

    input_bindings = PortBindings(
        (PortSpec("incoming", int),),
        board,
        inputs={"incoming": 1},
    )
    with pytest.raises(PortBindingError, match="not an output"):
        input_bindings.write_output("incoming", 1)


def test_dynamic_values_validate_all_supported_port_types() -> None:
    """Runtime values require exact scalar types, valid enums, and exact messages."""
    board = Blackboard()
    ports = (
        PortSpec("flag", bool, direction=PortDirection.OUT),
        PortSpec("integer", int, direction=PortDirection.OUT),
        PortSpec("number", float, direction=PortDirection.OUT),
        PortSpec("text", str, direction=PortDirection.OUT),
        PortSpec("blob", bytes, direction=PortDirection.OUT),
        PortSpec("status", action_pb2.GoalStatus, direction=PortDirection.OUT),
        PortSpec(
            "message",
            wrappers_pb2.StringValue,
            direction=PortDirection.OUT,
        ),
    )
    bindings = PortBindings(
        ports,
        board,
        outputs={
            "flag": "{flag}",
            "integer": "{integer}",
            "number": "{number}",
            "text": "{text}",
            "blob": "{blob}",
            "status": "{status}",
            "message": "{message}",
        },
    )
    assert bindings.write_output("flag", True)
    assert bindings.write_output("integer", 3)
    assert bindings.write_output("number", 2)
    assert bindings.write_output("text", "value")
    assert bindings.write_output("blob", b"value")
    assert bindings.write_output("status", "GOAL_STATUS_SUCCEEDED")
    message = wrappers_pb2.StringValue(value="message")
    assert bindings.write_output("message", message)
    message.value = "mutated"
    assert cast(wrappers_pb2.StringValue, board.get("message")).value == "message"

    invalid_values: tuple[tuple[str, object], ...] = (
        ("flag", 1),
        ("integer", True),
        ("number", True),
        ("number", float("nan")),
        ("text", 1),
        ("blob", "bytes"),
        ("status", "UNKNOWN"),
        ("status", True),
        ("message", wrappers_pb2.BytesValue(value=b"wrong")),
    )
    for name, value in invalid_values:
        with pytest.raises(PortTypeError):
            bindings.write_output(name, value)


def test_protobuf_field_paths_presence_shared_and_negative_cases() -> None:
    """Field paths copy messages, honor presence, and reject unsupported access."""
    board = Blackboard()
    populated = _outer(populated=True)
    empty = _outer(populated=False)
    board.set("msg", populated)
    board.set_shared("shared_msg", populated)
    ports = (
        PortSpec("label", str),
        PortSpec("inner_value", _INNER_TYPE),
        PortSpec("choice", int),
        PortSpec("count", int),
        PortSpec("note", str, required=False),
        PortSpec("note_required", str),
        PortSpec("shared_label", str),
        PortSpec("absent_inner", _INNER_TYPE, required=False),
        PortSpec("absent_choice", str, required=False),
    )
    bindings = PortBindings(
        ports,
        board,
        inputs={
            "label": "{msg.inner.label}",
            "inner_value": "{msg.inner}",
            "choice": "{msg.choice_num}",
            "count": "{msg.count}",
            "note": "{msg.optional_note}",
            "note_required": "{msg.optional_note}",
            "shared_label": "{@shared_msg.inner.label}",
            "absent_inner": "{msg.inner}",
            "absent_choice": "{msg.choice_text}",
        },
    )
    assert bindings.read_input("label") == "hello"
    inner_value = cast(Message, bindings.read_input("inner_value"))
    assert cast(Any, inner_value).label == "hello"
    cast(Any, inner_value).label = "caller-mutated"
    assert cast(Any, bindings.read_input("inner_value")).label == "hello"
    assert bindings.read_input("choice") == 3
    assert bindings.read_input("count") == 0
    assert bindings.read_input("note") == ""
    assert bindings.read_input("note_required") == ""
    assert bindings.read_input("shared_label") == "hello"
    assert bindings.read_input("absent_choice") is NO_PORT_VALUE

    board.set("msg", empty)
    board.set_shared("shared_msg", empty)
    assert bindings.read_input("note") is NO_PORT_VALUE
    with pytest.raises(PortMissingError, match="path is absent"):
        bindings.read_input("note_required")
    assert bindings.read_input("absent_inner") is NO_PORT_VALUE

    for expression in ("{msg.items}", "{msg.attrs}", "{msg.missing}", "{msg.count.value}"):
        invalid = PortBindings(
            (PortSpec("value", str, required=False),),
            board,
            inputs={"value": expression},
        )
        with pytest.raises(PortBindingError):
            invalid.read_input("value")

    board.set("not_message", 5)
    not_message = PortBindings(
        (PortSpec("value", str, required=False),),
        board,
        inputs={"value": "{not_message.field}"},
    )
    with pytest.raises(PortBindingError, match="non-message"):
        not_message.read_input("value")

    validate_protobuf_field_path(_OUTER_TYPE, ("inner", "label"), str)
    validate_protobuf_field_path(_OUTER_TYPE, ("inner",), _INNER_TYPE)
    validate_protobuf_field_path(_OUTER_TYPE, ("inner", "mode"), _MODE_TYPE)
    validate_protobuf_field_path(_OUTER_TYPE, ("count",), int)
    validate_protobuf_field_path(_OUTER_TYPE, ("optional_note",), str)
    validate_protobuf_field_path(_OUTER_TYPE, ("flag",), bool)
    validate_protobuf_field_path(_OUTER_TYPE, ("ratio",), float)
    validate_protobuf_field_path(_OUTER_TYPE, ("blob",), bytes)

    with pytest.raises(PortBindingError, match="at least one"):
        validate_protobuf_field_path(_OUTER_TYPE, (), str)
    with pytest.raises(PortBindingError, match="unknown field"):
        validate_protobuf_field_path(_OUTER_TYPE, ("missing",), str)
    with pytest.raises(PortBindingError, match="repeated or map"):
        validate_protobuf_field_path(_OUTER_TYPE, ("items",), str)
    with pytest.raises(PortBindingError, match="not a message"):
        validate_protobuf_field_path(_OUTER_TYPE, ("count", "field"), int)
    with pytest.raises(PortTypeError, match="not"):
        validate_protobuf_field_path(_OUTER_TYPE, ("count",), float)
    with pytest.raises(PortTypeError, match="not"):
        validate_protobuf_field_path(_OUTER_TYPE, ("inner",), wrappers_pb2.StringValue)
    with pytest.raises(PortTypeError, match="enum"):
        validate_protobuf_field_path(_OUTER_TYPE, ("inner", "mode"), int)
    with pytest.raises(PortTypeError, match="enum"):
        validate_protobuf_field_path(_OUTER_TYPE, ("inner", "label"), _MODE_TYPE)
    with pytest.raises(PortTypeError, match="message"):
        validate_protobuf_field_path(_OUTER_TYPE, ("inner",), str)
    with pytest.raises(PortTypeError, match="root"):
        validate_protobuf_field_path(object(), ("field",), str)
