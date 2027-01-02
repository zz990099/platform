"""Explicit Protobuf Descriptor bindings for standard asynchronous BT nodes."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

from google.protobuf import descriptor, message, message_factory
from google.protobuf.descriptor import EnumDescriptor, FieldDescriptor
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree.action import (
    DEFAULT_ACTION_READINESS_POLL_S,
    DEFAULT_ACTION_RESULT_TIMEOUT_S,
    DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
    ActionNode,
)
from command_platform_behavior_tree.context import ExecutionContext
from command_platform_behavior_tree.lifecycle import (
    Activation,
    ActivationClosedError,
    DispatchClosedError,
    Operation,
    ScopeClosedError,
)
from command_platform_behavior_tree.ports import (
    NO_PORT_VALUE,
    PortBindingError,
    PortBindings,
    PortDirection,
    PortNode,
    PortSpec,
)
from command_platform_behavior_tree.registry import (
    NodeBuildContext,
    NodeCategory,
    NodeFactory,
    NodeSpec,
    NodeSpecError,
)
from command_platform_behavior_tree.runtime import NODE_RUNTIME_DEPENDENCY
from command_platform_sdk import (
    ActionSpec,
    InvalidUidError,
    ServiceCallError,
    ServiceClient,
    ServiceMultipleRepliesError,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
    validate_uid,
)

_OUTPUT_ROLES = ("feedback", "result")


class ContractBindingError(NodeSpecError):
    """Raised when an explicit contract-field binding is invalid."""


@dataclass(frozen=True, slots=True)
class _BoundInput:
    field: Any
    port_name: str


class _ServiceClientProvider(Protocol):
    def service_client[
        RequestT: message.Message,
        ResponseT: message.Message,
    ](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
    ) -> ServiceClient[RequestT, ResponseT]: ...


def _is_async_callable(callback: object) -> bool:
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractBindingError(f"{label} must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0:
        raise ContractBindingError(f"{label} must be a positive finite number")
    return converted


def _message_class(descriptor_value: descriptor.Descriptor) -> type[message.Message]:
    return message_factory.GetMessageClass(descriptor_value)


def _enum_port_type(descriptor_value: EnumDescriptor) -> object:
    return type("_BoundEnumPortType", (), {"DESCRIPTOR": descriptor_value})


def _field_port_type(field: Any, *, message_label: str) -> object:
    if field.is_repeated:
        raise ContractBindingError(
            f"{message_label} field {field.full_name!r} is repeated/map and cannot be an input port"
        )
    if field.type == FieldDescriptor.TYPE_GROUP:
        raise ContractBindingError(
            f"{message_label} field {field.full_name!r} uses unsupported Protobuf group type"
        )
    if field.message_type is not None:
        return _message_class(field.message_type)
    if field.enum_type is not None:
        return _enum_port_type(field.enum_type)
    if field.type == FieldDescriptor.TYPE_BOOL:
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
    raise ContractBindingError(
        f"{message_label} field {field.full_name!r} has unsupported Protobuf type {field.type}"
    )


def _validate_port_type(
    field: Any,
    expected: object,
    port: PortSpec,
    *,
    message_label: str,
) -> None:
    if port.direction is not PortDirection.IN:
        raise ContractBindingError(
            f"{message_label} field {field.full_name!r} binding port {port.name!r} must be IN"
        )
    actual = port.value_type
    if field.message_type is not None:
        if (
            not isinstance(actual, type)
            or not issubclass(actual, message.Message)
            or actual.DESCRIPTOR is not field.message_type
        ):
            raise ContractBindingError(
                f"{message_label} field {field.full_name!r} requires exact message type "
                f"{field.message_type.full_name}, got {actual!r}"
            )
        return
    if field.enum_type is not None:
        actual_enum = getattr(actual, "DESCRIPTOR", None)
        if not isinstance(actual_enum, EnumDescriptor) or actual_enum is not field.enum_type:
            raise ContractBindingError(
                f"{message_label} field {field.full_name!r} requires enum "
                f"{field.enum_type.full_name}, got {actual!r}"
            )
        return
    if actual is not expected:
        raise ContractBindingError(
            f"{message_label} field {field.full_name!r} requires {expected!r}, got {actual!r}"
        )


def _field_attribute(
    message_value: message.Message,
    field: Any,
    *,
    message_label: str,
) -> str:
    for candidate in (field.name, f"{field.name}_"):
        if hasattr(message_value, candidate):
            return candidate
    raise ContractBindingError(
        f"generated message {type(message_value).__name__} has no attribute for "
        f"{message_label} field {field.full_name!r}"
    )


def _assign_field(
    message_value: message.Message,
    field: Any,
    value: object,
    *,
    message_label: str,
) -> None:
    attribute = _field_attribute(message_value, field, message_label=message_label)
    if field.message_type is not None:
        expected = _message_class(field.message_type)
        if not isinstance(value, expected):
            raise PortBindingError(
                f"{message_label} field {field.full_name!r} must be {expected.__name__}"
            )
        cast_target = getattr(message_value, attribute)
        if not isinstance(cast_target, message.Message):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContractBindingError(
                f"generated {message_label} field {field.full_name!r} is not a Protobuf message"
            )
        cast_target.CopyFrom(value)
        return
    try:
        setattr(message_value, attribute, value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PortBindingError(
            f"{message_label} field {field.full_name!r} rejects {value!r}"
        ) from exc


def _collect_declarations(
    inputs: object,
) -> list[tuple[str, str | PortSpec]]:
    if inputs is None:
        return []
    if isinstance(inputs, (str, bytes, PortSpec)):
        raise ContractBindingError(
            "inputs must explicitly name fields; whole-request binding is unsupported"
        )
    if isinstance(inputs, Mapping):
        declarations: list[tuple[str, str | PortSpec]] = []
        raw_mapping = cast(Mapping[object, object], inputs)
        for field_name, declaration in raw_mapping.items():
            if not isinstance(field_name, str):
                raise ContractBindingError("input field names must be strings")
            if not isinstance(declaration, (str, PortSpec)):
                raise ContractBindingError(
                    f"input field {field_name!r} must map to a port name or PortSpec"
                )
            declarations.append((field_name, declaration))
        return declarations
    if isinstance(inputs, Sequence):
        declarations = []
        raw_sequence = cast(Sequence[object], inputs)
        for declaration in raw_sequence:
            if isinstance(declaration, str):
                declarations.append((declaration, declaration))
            elif isinstance(declaration, PortSpec):
                declarations.append((declaration.name, declaration))
            else:
                raise ContractBindingError(
                    "input declarations must be field names or PortSpec instances"
                )
        return declarations
    raise ContractBindingError("inputs must be a field-name sequence or field-to-port mapping")


def _bind_inputs(
    message_type: type[message.Message],
    inputs: object,
    *,
    message_label: str,
) -> tuple[tuple[_BoundInput, ...], tuple[PortSpec, ...]]:
    message_descriptor = message_type.DESCRIPTOR
    declarations = _collect_declarations(inputs)
    seen_fields: set[str] = set()
    seen_ports: set[str] = set()
    bound_inputs: list[_BoundInput] = []
    ports: list[PortSpec] = []
    for field_name, declaration in declarations:
        if field_name in seen_fields:
            raise ContractBindingError(f"duplicate {message_label} field binding {field_name!r}")
        seen_fields.add(field_name)
        field = message_descriptor.fields_by_name.get(field_name)
        if field is None:
            raise ContractBindingError(
                f"unknown {message_label} field {field_name!r} on {message_descriptor.full_name}"
            )
        expected = _field_port_type(field, message_label=message_label)
        if isinstance(declaration, PortSpec):
            port = declaration
            _validate_port_type(
                field,
                expected,
                port,
                message_label=message_label,
            )
        else:
            try:
                port = PortSpec(declaration, expected)
            except Exception as exc:
                raise ContractBindingError(
                    f"invalid port {declaration!r} for {message_label} field "
                    f"{field.full_name!r}: {exc}"
                ) from exc
        if port.name in seen_ports:
            raise ContractBindingError(f"duplicate input port name {port.name!r}")
        seen_ports.add(port.name)
        if port.has_default:
            probe = message_type()
            _assign_field(
                probe,
                field,
                port.default,
                message_label=message_label,
            )
        bound_inputs.append(_BoundInput(field=field, port_name=port.name))
        ports.append(port)
    return tuple(bound_inputs), tuple(ports)


def _build_bound_message[MessageT: message.Message](
    message_type: type[MessageT],
    ports: PortBindings,
    bound_inputs: tuple[_BoundInput, ...],
    *,
    message_label: str,
) -> MessageT:
    value = message_type()
    occupied_oneofs: dict[str, str] = {}
    for binding in bound_inputs:
        port_value = ports.read_input(binding.port_name)
        if port_value is NO_PORT_VALUE:
            continue
        field = binding.field
        oneof = field.containing_oneof
        if oneof is not None:
            previous = occupied_oneofs.get(oneof.full_name)
            if previous is not None:
                raise PortBindingError(
                    f"input ports for oneof {oneof.full_name!r} conflict: "
                    f"{previous!r} and {field.name!r}"
                )
            occupied_oneofs[oneof.full_name] = field.name
        _assign_field(
            value,
            field,
            port_value,
            message_label=message_label,
        )
    return value


def _bind_outputs[
    FeedbackT: message.Message,
    ResultT: message.Message,
](
    *,
    feedback_type: type[FeedbackT],
    result_type: type[ResultT],
    outputs: object,
    input_port_names: set[str],
) -> tuple[str | None, str | None, tuple[PortSpec, ...]]:
    if outputs is None:
        return None, None, ()
    if not isinstance(outputs, Mapping):
        raise ContractBindingError("outputs must map feedback/result roles to port names")
    raw_outputs = cast(Mapping[object, object], outputs)
    unknown = sorted(str(key) for key in raw_outputs if key not in _OUTPUT_ROLES)
    if unknown:
        raise ContractBindingError(f"unknown Action output roles {unknown!r}")
    resolved: dict[str, str] = {}
    ports: list[PortSpec] = []
    seen_ports = set(input_port_names)
    for role in _OUTPUT_ROLES:
        if role not in raw_outputs:
            continue
        raw_port_name = raw_outputs[role]
        if not isinstance(raw_port_name, str):
            raise ContractBindingError(f"{role} output port name must be a string")
        try:
            port = PortSpec(
                raw_port_name,
                feedback_type if role == "feedback" else result_type,
                direction=PortDirection.OUT,
            )
        except Exception as exc:
            raise ContractBindingError(f"invalid {role} output port: {exc}") from exc
        if port.name in seen_ports:
            raise ContractBindingError(f"duplicate port name {port.name!r}")
        seen_ports.add(port.name)
        resolved[role] = port.name
        ports.append(port)
    return resolved.get("feedback"), resolved.get("result"), tuple(ports)


def _bind_response_output[ResponseT: message.Message](
    *,
    response_type: type[ResponseT],
    outputs: object,
    input_port_names: set[str],
) -> tuple[str | None, tuple[PortSpec, ...]]:
    if outputs is None:
        return None, ()
    if not isinstance(outputs, Mapping):
        raise ContractBindingError("outputs must map response to a port name")
    raw_outputs = cast(Mapping[object, object], outputs)
    unknown = sorted(str(key) for key in raw_outputs if key != "response")
    if unknown:
        raise ContractBindingError(f"unknown Service output roles {unknown!r}")
    if "response" not in raw_outputs:
        return None, ()
    raw_port_name = raw_outputs["response"]
    if not isinstance(raw_port_name, str):
        raise ContractBindingError("response output port name must be a string")
    try:
        port = PortSpec(
            raw_port_name,
            response_type,
            direction=PortDirection.OUT,
        )
    except Exception as exc:
        raise ContractBindingError(f"invalid response output port: {exc}") from exc
    if port.name in input_port_names:
        raise ContractBindingError(f"duplicate port name {port.name!r}")
    return port.name, (port,)


class _BoundActionNode[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](ActionNode[GoalT, FeedbackT, ResultT]):
    """ActionNode whose Goal inputs and Feedback/Result outputs use PortBindings."""

    def __init__(
        self,
        build: NodeBuildContext,
        *,
        action_spec: ActionSpec[GoalT, FeedbackT, ResultT],
        action_uid: str,
        bound_inputs: tuple[_BoundInput, ...],
        feedback_port: str | None,
        result_port: str | None,
        submit_timeout_s: float,
        result_timeout_s: float,
        readiness_poll_s: float,
    ) -> None:
        self._bound_spec = action_spec
        self._bound_ports = build.ports
        self._bound_inputs = bound_inputs
        self._feedback_port = feedback_port
        self._result_port = result_port
        self._has_feedback_output = feedback_port is not None and build.ports.has_output_binding(
            feedback_port
        )
        super().__init__(
            build.spec.node_id,
            context=build.execution,
            spec=action_spec,
            goal=self._build_goal,
            action_uid=action_uid,
            feedback_key=None,
            result_key=None,
            blackboard=build.blackboard,
            submit_timeout_s=submit_timeout_s,
            result_timeout_s=result_timeout_s,
            readiness_poll_s=readiness_poll_s,
        )

    def _build_goal(self, _context: ExecutionContext) -> GoalT:
        return _build_bound_message(
            self._bound_spec.goal_type,
            self._bound_ports,
            self._bound_inputs,
            message_label="Goal",
        )

    def _captures_feedback(self) -> bool:
        return self._has_feedback_output

    def _write_feedback_output(
        self,
        activation: Activation,
        feedback: FeedbackT,
    ) -> None:
        port = self._feedback_port
        if port is not None:
            self._bound_ports.write_output(port, feedback, activation=activation)

    def _write_result_output(
        self,
        activation: Activation,
        result: ResultT,
    ) -> None:
        port = self._result_port
        if port is not None:
            self._bound_ports.write_output(port, result, activation=activation)


def _make_factory[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](
    *,
    action_spec: ActionSpec[GoalT, FeedbackT, ResultT],
    action_uid: str,
    bound_inputs: tuple[_BoundInput, ...],
    feedback_port: str | None,
    result_port: str | None,
    submit_timeout_s: float,
    result_timeout_s: float,
    readiness_poll_s: float,
) -> NodeFactory:
    def factory(build: NodeBuildContext) -> Behaviour:
        return _BoundActionNode(
            build,
            action_spec=action_spec,
            action_uid=action_uid,
            bound_inputs=bound_inputs,
            feedback_port=feedback_port,
            result_port=result_port,
            submit_timeout_s=submit_timeout_s,
            result_timeout_s=result_timeout_s,
            readiness_poll_s=readiness_poll_s,
        )

    return factory


def _service_error_reason(error: Exception) -> str:
    if isinstance(error, ServiceTimeoutError):
        return "SERVICE_TIMEOUT"
    if isinstance(error, ServiceUnavailableError):
        return "SERVICE_UNAVAILABLE"
    if isinstance(error, ServiceMultipleRepliesError):
        return "SERVICE_MULTIPLE_REPLIES"
    if isinstance(error, ServiceRejectedError):
        return f"SERVICE_REJECTED:{error.reason or error.code}"
    if isinstance(error, ServiceProtocolError):
        return f"SERVICE_PROTOCOL:{error.reason}"
    if isinstance(error, ServiceCallError):
        return f"SERVICE_CALL:{error.reason or error.code}"
    return f"SERVICE_ERROR:{type(error).__name__}"


class _BoundServiceNode[
    RequestT: message.Message,
    ResponseT: message.Message,
](PortNode):
    """One-shot Service call using an activation-snapshotted Request and bound Response."""

    def __init__(
        self,
        build: NodeBuildContext,
        *,
        service_spec: ServiceSpec[RequestT, ResponseT],
        service_uid: str,
        bound_inputs: tuple[_BoundInput, ...],
        response_port: str | None,
        is_success: Callable[[ResponseT], bool],
        timeout_s: float,
    ) -> None:
        runtime = build.dependencies.get(NODE_RUNTIME_DEPENDENCY)
        if runtime is None or not callable(getattr(runtime, "service_client", None)):
            raise TypeError(
                f"{build.spec.node_id} requires a server-scoped node_runtime dependency"
            )
        super().__init__(build.spec.node_id, build)
        self._service_spec = service_spec
        self._service_uid = service_uid
        self._bound_inputs = bound_inputs
        self._response_port = response_port
        self._is_success = is_success
        self._timeout_s = timeout_s
        self._runtime = cast(_ServiceClientProvider, runtime)
        self._operation: Operation | None = None
        self._call_task: asyncio.Task[None] | None = None
        self._completion: Status | None = None
        self._last_failure_reason: str | None = None

    @property
    def last_failure_reason(self) -> str | None:
        """Return the current or most recent local failure diagnostic."""
        return self._last_failure_reason or self.last_port_error

    def on_start(self) -> None:
        """Reset local state for one fresh Service activation."""
        previous_operation = self._operation
        if previous_operation is not None:
            previous_operation.stop()
        previous_task = self._call_task
        if previous_task is not None and not previous_task.done():
            previous_task.cancel()
        self._operation = None
        self._call_task = None
        self._completion = None
        self._last_failure_reason = None

    def on_stop(self, new_status: Status) -> None:
        """Cancel only this activation's local call; never close the shared Client."""
        _ = new_status
        operation = self._operation
        if operation is not None:
            operation.stop()
        task = self._call_task
        if task is not None and not task.done():
            task.cancel()

    def execute(self) -> Status:
        """Start one async call or observe its already-running activation."""
        if self._completion is not None:
            return self._completion
        task = self._call_task
        if task is None:
            try:
                request = _build_bound_message(
                    self._service_spec.request_type,
                    self._ports,
                    self._bound_inputs,
                    message_label="Request",
                )
            except PortBindingError as exc:
                self._mark_failure(f"INPUT_ERROR:{type(exc).__name__}")
                raise
            token = self.activation
            if token is None or self._dispatch_closed(token):
                return self._fail("DISPATCH_CLOSED")
            try:
                operation = self._scope.open_operation(label=f"service:{self.name}")
                self._operation = operation
                self._call_task = operation.spawn(self._run_call(request, token))
            except (ActivationClosedError, DispatchClosedError, ScopeClosedError):
                return self._fail("DISPATCH_CLOSED")
            return Status.RUNNING
        if not task.done():
            return Status.RUNNING
        if task.cancelled():
            return self._fail(self._last_failure_reason or "CANCELED")
        error = task.exception()
        if error is not None:
            return self._fail(f"SERVICE_ERROR:{type(error).__name__}")
        return self._completion or self._fail("MISSING_SERVICE_RESULT")

    async def _run_call(self, request: RequestT, activation: Activation) -> None:
        try:
            if self._dispatch_closed(activation):
                self._mark_failure("DISPATCH_CLOSED")
                return
            client = self._runtime.service_client(self._service_uid, self._service_spec)
            if self._dispatch_closed(activation):
                self._mark_failure("DISPATCH_CLOSED")
                return
            response = await client.call(request, timeout=self._timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mark_failure(_service_error_reason(exc))
            return

        if self._dispatch_closed(activation):
            self._mark_failure("DISPATCH_CLOSED")
            return
        if not isinstance(response, self._service_spec.response_type):
            self._mark_failure("INVALID_SERVICE_RESPONSE")
            return
        response_port = self._response_port
        if response_port is not None:
            try:
                self._ports.write_output(
                    response_port,
                    response,
                    activation=activation,
                )
            except ActivationClosedError:
                self._mark_failure("DISPATCH_CLOSED")
                return
            except Exception as exc:
                self._mark_failure(f"RESPONSE_OUTPUT_ERROR:{type(exc).__name__}")
                return
        try:
            raw_success: Any = self._is_success(response)
        except Exception as exc:
            self._mark_failure(f"SUCCESS_PREDICATE_ERROR:{type(exc).__name__}")
            return
        if inspect.isawaitable(raw_success):
            if inspect.iscoroutine(raw_success):
                raw_success.close()
            self._mark_failure("ASYNC_SUCCESS_PREDICATE")
            return
        if not isinstance(raw_success, bool):
            self._mark_failure("INVALID_SUCCESS_PREDICATE")
            return
        if raw_success:
            self._completion = Status.SUCCESS
            self._last_failure_reason = None
        else:
            self._mark_failure("BUSINESS_FAILURE")

    def _dispatch_closed(self, activation: Activation) -> bool:
        return self._execution.stop_requested or not self._scope.is_open or not activation.is_active

    def _fail(self, reason: str) -> Status:
        self._mark_failure(reason)
        return Status.FAILURE

    def _mark_failure(self, reason: str) -> None:
        self._last_failure_reason = reason
        self._completion = Status.FAILURE


def _make_service_factory[
    RequestT: message.Message,
    ResponseT: message.Message,
](
    *,
    service_spec: ServiceSpec[RequestT, ResponseT],
    service_uid: str,
    bound_inputs: tuple[_BoundInput, ...],
    response_port: str | None,
    is_success: Callable[[ResponseT], bool],
    timeout_s: float,
) -> NodeFactory:
    def factory(build: NodeBuildContext) -> Behaviour:
        return _BoundServiceNode(
            build,
            service_spec=service_spec,
            service_uid=service_uid,
            bound_inputs=bound_inputs,
            response_port=response_port,
            is_success=is_success,
            timeout_s=timeout_s,
        )

    return factory


def bind_action[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](
    *,
    name: str,
    uid: str,
    spec: ActionSpec[GoalT, FeedbackT, ResultT],
    inputs: Mapping[str, str | PortSpec] | Sequence[str | PortSpec] | None = None,
    outputs: Mapping[str, str] | None = None,
    submit_timeout_s: float = DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
    result_timeout_s: float = DEFAULT_ACTION_RESULT_TIMEOUT_S,
    readiness_poll_s: float = DEFAULT_ACTION_READINESS_POLL_S,
) -> NodeSpec:
    """Bind one ActionSpec to explicit Goal input fields and full Result outputs.

    ``inputs`` may be a sequence of field names (or ``PortSpec`` whose name is
    the Goal field) or a mapping of Goal field name to port name/``PortSpec``.
    ``outputs`` maps the standard ``feedback`` and ``result`` roles to explicit
    output port names. No unreferenced Goal field is exposed automatically.
    """
    if not isinstance(spec, ActionSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ContractBindingError("spec must be an ActionSpec")
    try:
        validated_uid = validate_uid(uid)
    except InvalidUidError as exc:
        raise ContractBindingError(str(exc)) from exc
    validated_submit = _positive_finite(submit_timeout_s, label="submit_timeout_s")
    validated_result = _positive_finite(result_timeout_s, label="result_timeout_s")
    validated_poll = _positive_finite(readiness_poll_s, label="readiness_poll_s")

    try:
        bound_inputs, input_ports = _bind_inputs(
            spec.goal_type,
            inputs,
            message_label="Goal",
        )
        feedback_port, result_port, output_ports = _bind_outputs(
            feedback_type=spec.feedback_type,
            result_type=spec.result_type,
            outputs=outputs,
            input_port_names={port.name for port in input_ports},
        )
        factory = _make_factory(
            action_spec=spec,
            action_uid=validated_uid,
            bound_inputs=bound_inputs,
            feedback_port=feedback_port,
            result_port=result_port,
            submit_timeout_s=validated_submit,
            result_timeout_s=validated_result,
            readiness_poll_s=validated_poll,
        )
        return NodeSpec(
            node_id=name,
            category=NodeCategory.ACTION,
            factory=factory,
            ports=(*input_ports, *output_ports),
            dependencies=("node",),
        )
    except ContractBindingError:
        raise
    except Exception as exc:
        raise ContractBindingError(str(exc)) from exc


def bind_service[
    RequestT: message.Message,
    ResponseT: message.Message,
](
    *,
    name: str,
    uid: str,
    spec: ServiceSpec[RequestT, ResponseT],
    inputs: Mapping[str, str | PortSpec] | Sequence[str | PortSpec] | None = None,
    outputs: Mapping[str, str] | None = None,
    is_success: Callable[[ResponseT], bool],
    timeout_s: float,
) -> NodeSpec:
    """Bind one unary ServiceSpec to explicit Request inputs and full Response output.

    ``is_success`` is required and must be synchronous. It runs only after a
    unique typed Response has been written to the declared output binding.
    ``BtActionServer`` automatically supplies the server-scoped ``NodeRuntime``
    used to reuse fixed-UID Service clients across Goals.
    """
    if not isinstance(spec, ServiceSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ContractBindingError("spec must be a ServiceSpec")
    if _is_async_callable(is_success) or not callable(is_success):
        raise ContractBindingError("is_success must be a synchronous callable")
    try:
        validated_uid = validate_uid(uid)
    except InvalidUidError as exc:
        raise ContractBindingError(str(exc)) from exc
    validated_timeout = _positive_finite(timeout_s, label="timeout_s")

    try:
        bound_inputs, input_ports = _bind_inputs(
            spec.request_type,
            inputs,
            message_label="Request",
        )
        response_port, output_ports = _bind_response_output(
            response_type=spec.response_type,
            outputs=outputs,
            input_port_names={port.name for port in input_ports},
        )
        factory = _make_service_factory(
            service_spec=spec,
            service_uid=validated_uid,
            bound_inputs=bound_inputs,
            response_port=response_port,
            is_success=is_success,
            timeout_s=validated_timeout,
        )
        return NodeSpec(
            node_id=name,
            category=NodeCategory.SERVICE,
            factory=factory,
            ports=(*input_ports, *output_ports),
            dependencies=(NODE_RUNTIME_DEPENDENCY,),
        )
    except ContractBindingError:
        raise
    except Exception as exc:
        raise ContractBindingError(str(exc)) from exc


__all__ = [
    "ContractBindingError",
    "bind_action",
    "bind_service",
]
