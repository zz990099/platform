"""Typed behavior-tree ports, value bindings, and Protobuf field access."""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Protocol, cast

from google.protobuf.descriptor import EnumDescriptor, FieldDescriptor
from google.protobuf.message import Message
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree.blackboard import (
    Blackboard,
    BlackboardPathError,
)
from command_platform_behavior_tree.context import ExecutionContext
from command_platform_behavior_tree.field_path import (
    PROTOBUF_PATH_ABSENT,
    FieldPathError,
    read_protobuf_field_path,
)
from command_platform_behavior_tree.lifecycle import (
    Activation,
    ActivationClosedError,
    Scope,
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INTEGER = re.compile(r"^[+-]?[0-9]+$")
_REFERENCE = re.compile(r"^\{(@)?([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z_][A-Za-z0-9_]*)*)\}$")
_OUTPUT_REFERENCE = re.compile(r"^\{(@)?([A-Za-z_][A-Za-z0-9_]*)\}$")
_NO_DEFAULT = object()
NO_PORT_VALUE = object()

_SCALAR_TYPES = (bool, int, float, str, bytes)


class PortError(RuntimeError):
    """Base error for typed port declarations and bindings."""


class PortSpecError(PortError):
    """Raised when a port declaration is invalid."""


class UnknownPortError(PortError):
    """Raised when a binding names no declared port."""


class PortBindingError(PortError):
    """Raised when a port binding or runtime value is invalid."""


class PortMissingError(PortBindingError):
    """Raised when a required input has no value."""


class PortTypeError(PortBindingError):
    """Raised when a constant or dynamic value does not match its port type."""


class PortDirection(Enum):
    """Direction of one node port."""

    IN = "IN"
    OUT = "OUT"


def _require_identifier(
    value: object,
    *,
    label: str,
    error_type: type[PortError] = PortSpecError,
) -> str:
    if not isinstance(value, str):
        raise error_type(f"{label} must be a string")
    if not _IDENTIFIER.fullmatch(value):
        raise error_type(f"{label} must be an identifier")
    return value


def _is_message_type(value_type: object) -> bool:
    return isinstance(value_type, type) and issubclass(value_type, Message)


def _enum_descriptor(value_type: object) -> EnumDescriptor | None:
    descriptor = getattr(value_type, "DESCRIPTOR", None)
    return descriptor if isinstance(descriptor, EnumDescriptor) else None


def validate_port_type(value_type: object) -> None:
    """Require one supported scalar, Protobuf message, or Protobuf enum type."""
    if _is_message_type(value_type):
        return
    if _enum_descriptor(value_type) is not None:
        return
    if any(value_type is scalar for scalar in _SCALAR_TYPES):
        return
    raise PortSpecError(
        "port type must be bool, int, float, str, bytes, a Protobuf message, or a Protobuf enum"
    )


def port_type_descriptor(value_type: object) -> tuple[str, str] | None:
    """Return a stable descriptor key for Protobuf message or enum types."""
    validate_port_type(value_type)
    enum_descriptor = _enum_descriptor(value_type)
    if enum_descriptor is not None:
        return ("enum", enum_descriptor.full_name)
    if _is_message_type(value_type):
        message_type = cast(type[Message], value_type)
        return ("message", message_type.DESCRIPTOR.full_name)
    return None


def _clone_port_value(value: object) -> object:
    if isinstance(value, Message):
        clone: Message = type(value)()
        clone.CopyFrom(value)
        return clone
    return copy.deepcopy(value)


def _enum_number(value_type: object, value: object, *, label: str) -> int:
    descriptor = _enum_descriptor(value_type)
    if descriptor is None:
        raise PortTypeError(f"{label} is not a Protobuf enum type")
    if isinstance(value, str):
        enum_value = descriptor.values_by_name.get(value)
        if enum_value is None:
            raise PortTypeError(f"{label} has unknown enum name {value!r}")
        return enum_value.number
    if isinstance(value, int) and not isinstance(value, bool):
        if value not in descriptor.values_by_number:
            raise PortTypeError(f"{label} has unknown enum number {value}")
        return value
    raise PortTypeError(f"{label} must be an enum name or valid enum number")


def _normalize_constant(value: object, value_type: object, *, label: str) -> object:
    if _is_message_type(value_type):
        raise PortTypeError(f"{label} message values must come from the Blackboard")
    if _enum_descriptor(value_type) is not None:
        return _enum_number(value_type, value, label=label)
    if value_type is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            if value == "true":
                return True
            if value == "false":
                return False
        raise PortTypeError(f"{label} must be a strict bool")
    if value_type is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and _INTEGER.fullmatch(value):
            return int(value)
        raise PortTypeError(f"{label} must be a decimal integer")
    if value_type is float:
        if isinstance(value, bool):
            raise PortTypeError(f"{label} must be a finite number")
        if isinstance(value, (int, float)):
            converted = float(value)
        elif isinstance(value, str) and value == value.strip() and value:
            try:
                converted = float(value)
            except ValueError as exc:
                raise PortTypeError(f"{label} must be a finite number") from exc
        else:
            raise PortTypeError(f"{label} must be a finite number")
        if not math.isfinite(converted):
            raise PortTypeError(f"{label} must be a finite number")
        return converted
    if value_type is str:
        if isinstance(value, str):
            return value
        raise PortTypeError(f"{label} must be a string")
    if value_type is bytes:
        if isinstance(value, bytes):
            return value
        raise PortTypeError(f"{label} must be bytes")
    raise PortTypeError(f"{label} uses an unsupported port type")


def _validate_dynamic(value: object, value_type: object, *, label: str) -> object:
    if _is_message_type(value_type):
        message_type = cast(type[Message], value_type)
        if not isinstance(value, message_type):
            raise PortTypeError(f"{label} must be {message_type.__name__}")
        return value
    if _enum_descriptor(value_type) is not None:
        return _enum_number(value_type, value, label=label)
    if value_type is bool:
        if isinstance(value, bool):
            return value
        raise PortTypeError(f"{label} must be a bool")
    if value_type is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise PortTypeError(f"{label} must be an int")
    if value_type is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PortTypeError(f"{label} must be a finite number")
        converted = float(value)
        if not math.isfinite(converted):
            raise PortTypeError(f"{label} must be a finite number")
        return converted
    if value_type is str:
        if isinstance(value, str):
            return value
        raise PortTypeError(f"{label} must be a string")
    if value_type is bytes:
        if isinstance(value, bytes):
            return value
        raise PortTypeError(f"{label} must be bytes")
    raise PortTypeError(f"{label} uses an unsupported port type")


@dataclass(frozen=True, slots=True)
class PortSpec:
    """Typed input or output declaration for one node."""

    name: str
    value_type: object
    direction: PortDirection = PortDirection.IN
    required: bool | None = None
    default: object = _NO_DEFAULT

    def __post_init__(self) -> None:
        _require_identifier(self.name, label="port name")
        validate_port_type(self.value_type)
        if not isinstance(self.direction, PortDirection):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortSpecError("port direction must be PortDirection")
        if self.required is not None and not isinstance(
            cast(object, self.required),
            bool,
        ):
            raise PortSpecError("port required must be a bool when supplied")
        has_default = self.default is not _NO_DEFAULT
        if self.direction is PortDirection.OUT and has_default:
            raise PortSpecError("output ports cannot declare defaults")
        if has_default and self.required is True:
            raise PortSpecError("required input ports cannot declare defaults")
        if self.required is None:
            effective_required = self.direction is PortDirection.IN and not has_default
        else:
            effective_required = self.required
        if has_default:
            normalized = _normalize_constant(
                self.default,
                self.value_type,
                label=f"default for port {self.name!r}",
            )
            object.__setattr__(self, "default", normalized)
        object.__setattr__(self, "required", effective_required)

    @property
    def has_default(self) -> bool:
        """Return whether this port declares a default constant."""
        return self.default is not _NO_DEFAULT


@dataclass(frozen=True, slots=True)
class ConstantBinding:
    """One explicit constant input; avoids reference parsing for brace strings."""

    value: object


@dataclass(frozen=True, slots=True)
class ReferenceBinding:
    """Read-only input reference to a local/shared key or message field path."""

    key: str
    path: tuple[str, ...] = ()
    shared: bool = False

    def __post_init__(self) -> None:
        _require_identifier(
            self.key,
            label="reference key",
            error_type=PortBindingError,
        )
        if not isinstance(self.shared, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortBindingError("reference shared must be a bool")
        if not isinstance(self.path, tuple):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortBindingError("reference path must be a tuple")
        for field_name in self.path:
            _require_identifier(
                field_name,
                label="field path segment",
                error_type=PortBindingError,
            )

    @classmethod
    def parse(cls, expression: str) -> ReferenceBinding:
        """Parse a complete ``{key}``, ``{@key}``, or field-path expression."""
        if not isinstance(expression, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortBindingError("binding reference must be a string")
        match = _REFERENCE.fullmatch(expression)
        if match is None:
            raise PortBindingError(f"invalid binding reference {expression!r}")
        shared = match.group(1) is not None
        key = match.group(2)
        suffix = match.group(3)
        path = tuple(part for part in suffix.split(".") if part)
        return cls(key=key, path=path, shared=shared)


@dataclass(frozen=True, slots=True)
class OutputBinding:
    """Complete local/shared key target for one output port."""

    key: str
    shared: bool = False

    def __post_init__(self) -> None:
        _require_identifier(
            self.key,
            label="output key",
            error_type=PortBindingError,
        )
        if not isinstance(self.shared, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortBindingError("output shared must be a bool")

    @classmethod
    def parse(cls, expression: str) -> OutputBinding:
        """Parse one complete ``{key}`` or ``{@key}`` output mapping."""
        if not isinstance(expression, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortBindingError("output binding must be a string")
        match = _OUTPUT_REFERENCE.fullmatch(expression)
        if match is None:
            raise PortBindingError(
                f"output binding must be a complete key reference, got {expression!r}"
            )
        return cls(key=match.group(2), shared=match.group(1) is not None)


type InputBinding = ConstantBinding | ReferenceBinding


def parse_input_binding(expression: object) -> InputBinding:
    """Parse a binding object, brace reference, or literal constant."""
    if isinstance(expression, (ConstantBinding, ReferenceBinding)):
        return expression
    if isinstance(expression, OutputBinding):
        raise PortBindingError("output bindings cannot be used as inputs")
    if isinstance(expression, str) and (expression.startswith("{") or expression.endswith("}")):
        return ReferenceBinding.parse(expression)
    return ConstantBinding(expression)


def parse_output_binding(expression: object) -> OutputBinding:
    """Parse an output target, which cannot be a constant or field path."""
    if isinstance(expression, OutputBinding):
        return expression
    if isinstance(expression, (ConstantBinding, ReferenceBinding)):
        raise PortBindingError("input bindings cannot be used as outputs")
    if isinstance(expression, str):
        return OutputBinding.parse(expression)
    raise PortBindingError("output binding must be a {key} or {@key} expression")


def _validate_ports(ports: Sequence[PortSpec]) -> tuple[PortSpec, ...]:
    validated = tuple(ports)
    names: set[str] = set()
    for port in validated:
        if not isinstance(port, PortSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PortSpecError("ports must contain PortSpec instances")
        if port.name in names:
            raise PortSpecError(f"duplicate port name {port.name!r}")
        names.add(port.name)
    return validated


def validate_port_declarations(
    ports: Sequence[PortSpec],
) -> tuple[PortSpec, ...]:
    """Validate a port declaration sequence and return its immutable tuple."""
    return _validate_ports(ports)


def compile_input_binding(port: PortSpec, expression: object) -> InputBinding:
    """Parse one input and normalize constants against its declared type."""
    if not isinstance(port, PortSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise PortSpecError("port must be a PortSpec")
    if port.direction is not PortDirection.IN:
        raise PortBindingError(f"port {port.name!r} is not an input")
    binding = parse_input_binding(expression)
    if isinstance(binding, ConstantBinding):
        return ConstantBinding(
            _normalize_constant(
                binding.value,
                port.value_type,
                label=f"input port {port.name!r}",
            )
        )
    return binding


def _compile_bindings(
    ports: tuple[PortSpec, ...],
    inputs: Mapping[str, object] | None,
    outputs: Mapping[str, object] | None,
) -> tuple[dict[str, InputBinding], dict[str, OutputBinding]]:
    input_values = {} if inputs is None else dict(inputs)
    output_values = {} if outputs is None else dict(outputs)
    by_name = {port.name: port for port in ports}

    for name in input_values:
        port = by_name.get(name)
        if port is None:
            raise UnknownPortError(f"unknown input port {name!r}")
        if port.direction is not PortDirection.IN:
            raise PortBindingError(f"port {name!r} is not an input")
    for name in output_values:
        port = by_name.get(name)
        if port is None:
            raise UnknownPortError(f"unknown output port {name!r}")
        if port.direction is not PortDirection.OUT:
            raise PortBindingError(f"port {name!r} is not an output")

    compiled_inputs: dict[str, InputBinding] = {}
    compiled_outputs: dict[str, OutputBinding] = {}
    for port in ports:
        if port.direction is PortDirection.IN:
            if port.name not in input_values:
                if port.required:
                    raise PortMissingError(f"required input port {port.name!r} is not bound")
                continue
            compiled_inputs[port.name] = compile_input_binding(
                port,
                input_values[port.name],
            )
        elif port.name not in output_values:
            if port.required:
                raise PortMissingError(f"required output port {port.name!r} is not bound")
        else:
            compiled_outputs[port.name] = parse_output_binding(output_values[port.name])
    return compiled_inputs, compiled_outputs


def validate_port_bindings(
    ports: Sequence[PortSpec],
    inputs: Mapping[str, object] | None = None,
    outputs: Mapping[str, object] | None = None,
) -> None:
    """Validate declarations, names, constants, defaults, and required bindings."""
    validated_ports = _validate_ports(ports)
    _compile_bindings(validated_ports, inputs, outputs)


class _FieldTypeCarrier(Protocol):
    full_name: str
    type: int


def _scalar_type_for_field(field: _FieldTypeCarrier) -> object:
    if field.type in (FieldDescriptor.TYPE_BOOL,):
        return bool
    if field.type in (
        FieldDescriptor.TYPE_INT32,
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_UINT32,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_SINT32,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_FIXED32,
        FieldDescriptor.TYPE_FIXED64,
        FieldDescriptor.TYPE_SFIXED32,
        FieldDescriptor.TYPE_SFIXED64,
    ):
        return int
    if field.type in (FieldDescriptor.TYPE_FLOAT, FieldDescriptor.TYPE_DOUBLE):
        return float
    if field.type == FieldDescriptor.TYPE_STRING:
        return str
    if field.type == FieldDescriptor.TYPE_BYTES:
        return bytes
    raise PortTypeError(f"unsupported field type for {field.full_name}")


def validate_protobuf_field_path(
    message_type: object,
    path: Sequence[str],
    expected_type: object,
) -> None:
    """Validate one static field path against a known message descriptor."""
    if not _is_message_type(message_type):
        raise PortTypeError("field path root must be a Protobuf message type")
    validate_port_type(expected_type)
    segments = tuple(path)
    if not segments:
        raise PortBindingError("field path must contain at least one segment")
    descriptor = cast(type[Message], message_type).DESCRIPTOR
    last_index = len(segments) - 1
    for index, segment in enumerate(segments):
        _require_identifier(
            segment,
            label="field path segment",
            error_type=PortBindingError,
        )
        field = descriptor.fields_by_name.get(segment)
        if field is None:
            raise PortBindingError(f"unknown field {segment!r} on {descriptor.full_name}")
        if field.is_repeated:
            raise PortBindingError(f"repeated or map field {segment!r} is not readable")
        if index != last_index:
            if field.message_type is None:
                raise PortBindingError(
                    f"field {segment!r} on {descriptor.full_name} is not a message"
                )
            descriptor = field.message_type
            continue

        if _is_message_type(expected_type):
            expected = cast(type[Message], expected_type).DESCRIPTOR
            if field.message_type is None or (field.message_type.full_name != expected.full_name):
                raise PortTypeError(f"field {field.full_name} is not {expected.full_name}")
            return
        expected_enum = _enum_descriptor(expected_type)
        if expected_enum is not None:
            if field.enum_type is None or (field.enum_type.full_name != expected_enum.full_name):
                raise PortTypeError(
                    f"field {field.full_name} is not enum {expected_enum.full_name}"
                )
            return
        if field.enum_type is not None:
            raise PortTypeError(
                f"field {field.full_name} is enum {field.enum_type.full_name}, "
                f"not {expected_type!r}"
            )
        if field.message_type is not None:
            raise PortTypeError(
                f"field {field.full_name} is message {field.message_type.full_name}, "
                f"not {expected_type!r}"
            )
        actual_scalar = _scalar_type_for_field(field)
        if actual_scalar is not expected_type:
            raise PortTypeError(
                f"field {field.full_name} expects {expected_type!r}, not {actual_scalar!r}"
            )
        return


class PortBindings:
    """Compiled bindings for one freshly constructed node instance."""

    __slots__ = ("_blackboard", "_inputs", "_outputs", "_ports")

    def __init__(
        self,
        ports: Sequence[PortSpec],
        blackboard: Blackboard,
        *,
        inputs: Mapping[str, object] | None = None,
        outputs: Mapping[str, object] | None = None,
    ) -> None:
        if not isinstance(blackboard, Blackboard):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("blackboard must be a Blackboard")
        validated_ports = _validate_ports(ports)
        compiled_inputs, compiled_outputs = _compile_bindings(
            validated_ports,
            inputs,
            outputs,
        )
        self._ports = {port.name: port for port in validated_ports}
        self._blackboard = blackboard
        self._inputs = MappingProxyType(compiled_inputs)
        self._outputs = MappingProxyType(compiled_outputs)

    def _port(self, name: str, direction: PortDirection) -> PortSpec:
        port = self._ports.get(name)
        if port is None:
            raise UnknownPortError(f"unknown port {name!r}")
        if port.direction is not direction:
            expected = "input" if direction is PortDirection.IN else "output"
            raise PortBindingError(f"port {name!r} is not an {expected}")
        return port

    def _read_reference(self, port: PortSpec, binding: ReferenceBinding) -> object:
        try:
            raw = (
                self._blackboard.get_shared(binding.key)
                if binding.shared
                else self._blackboard.get(binding.key)
            )
        except KeyError as exc:
            raise PortMissingError(
                f"input port {port.name!r} references missing key {binding.key!r}"
            ) from exc
        except BlackboardPathError as exc:
            raise PortBindingError(str(exc)) from exc
        if binding.path:
            try:
                raw = read_protobuf_field_path(raw, binding.path)
            except FieldPathError as exc:
                raise PortBindingError(str(exc)) from exc
            if raw is PROTOBUF_PATH_ABSENT:
                raise PortMissingError(f"input port {port.name!r} path is absent")
        validated = _validate_dynamic(
            raw,
            port.value_type,
            label=f"input port {port.name!r}",
        )
        return _clone_port_value(validated)

    def read_input(self, name: str) -> object:
        """Read one required/optional input, preserving explicit missing values."""
        port = self._port(name, PortDirection.IN)
        binding = self._inputs.get(name)
        if binding is None:
            if port.has_default:
                return _clone_port_value(port.default)
            return NO_PORT_VALUE
        try:
            if isinstance(binding, ConstantBinding):
                return _clone_port_value(binding.value)
            return self._read_reference(port, binding)
        except PortMissingError:
            if port.required:
                raise
            return NO_PORT_VALUE

    def write_output(
        self,
        name: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> bool:
        """Validate and write one optional/required output using activation protection."""
        port = self._port(name, PortDirection.OUT)
        binding = self._outputs.get(name)
        if binding is None:
            return False
        validated = _validate_dynamic(
            value,
            port.value_type,
            label=f"output port {name!r}",
        )
        if binding.shared:
            self._blackboard.set_shared(binding.key, validated, activation=activation)
        else:
            self._blackboard.set(binding.key, validated, activation=activation)
        return True

    def has_output_binding(self, name: str) -> bool:
        """Return whether one declared output port has an explicit destination."""
        self._port(name, PortDirection.OUT)
        return name in self._outputs


class PortNodeEnvironment(Protocol):
    """Construction environment structurally provided by the node registry."""

    @property
    def execution(self) -> ExecutionContext: ...

    @property
    def scope(self) -> Scope: ...

    @property
    def blackboard(self) -> Blackboard: ...

    @property
    def ports(self) -> PortBindings: ...


class PortNode(Behaviour):
    """Base node that maps port errors to FAILURE and tracks one live activation."""

    def __init__(self, name: str, environment: PortNodeEnvironment) -> None:
        super().__init__(name=name)
        self._execution = environment.execution
        self._scope = environment.scope
        self._blackboard = environment.blackboard
        self._ports = environment.ports
        self._activation: Activation | None = None
        self.last_port_error: str | None = None

    @property
    def execution(self) -> ExecutionContext:
        """Return the Goal execution context injected into this node."""
        return self._execution

    @property
    def scope(self) -> Scope:
        """Return this node's construction scope."""
        return self._scope

    @property
    def blackboard(self) -> Blackboard:
        """Return this node's explicit Blackboard view."""
        return self._blackboard

    @property
    def ports(self) -> PortBindings:
        """Return this node's typed port bindings."""
        return self._ports

    @property
    def activation(self) -> Activation | None:
        """Return the generation collected for the current activation."""
        return self._activation

    def initialise(self) -> None:
        """Create one isolated activation generation before business work."""
        super().initialise()
        self._scope = self._execution.current_scope
        if self._activation is not None:
            self._activation.invalidate()
        self._activation = self._scope.new_activation(label=f"node:{self.name}")
        self.last_port_error = None
        self.on_start()

    def terminate(self, new_status: Status) -> None:
        """Allow cleanup, then invalidate writes from this activation."""
        self.on_stop(new_status)
        activation = self._activation
        self._activation = None
        if activation is not None:
            activation.invalidate()
        super().terminate(new_status)

    def update(self) -> Status:
        """Run node logic and turn typed input/output failures into FAILURE."""
        try:
            return self.execute()
        except PortBindingError as exc:
            self.last_port_error = str(exc)
            return Status.FAILURE

    def execute(self) -> Status:
        """Implement one short node update using typed port methods."""
        raise NotImplementedError

    def on_start(self) -> None:
        """Hook for activation-local reset before the first tick."""

    def on_stop(self, new_status: Status) -> None:
        """Hook for cleanup before the current activation is invalidated."""
        del new_status

    def read_input(self, name: str) -> object:
        """Read one current typed input."""
        return self._ports.read_input(name)

    def write_output(
        self,
        name: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> bool:
        """Write one output using this activation unless a late callback supplies one."""
        token = self._activation if activation is None else activation
        if token is None:
            raise ActivationClosedError(f"node {self.name!r} has no active generation")
        return self._ports.write_output(name, value, activation=token)
