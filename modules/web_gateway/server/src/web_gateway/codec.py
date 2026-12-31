"""Strict Protobuf JSON codec and browser contract converters for Web Gateway."""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, TypeVar, cast

from google.protobuf import any_pb2, message, timestamp_pb2
from google.protobuf import descriptor as protobuf_descriptor

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    ResourceValidationError,
    validate_get_resource_response,
)
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from web_gateway.models import (
    DeviceJson,
    DeviceStateJson,
    ErrorDetail,
    GeoPositionJson,
    JsonObject,
    JsonValue,
    LocalPositionJson,
    PayloadErrorDetail,
    PoseJson,
    PositionGeoJson,
    PositionJson,
    PositionLocalJson,
    QuaternionJson,
    ResourceJson,
    SubmitTaskRequestJson,
    TaskInfoJson,
    TaskListResponse,
    TaskStatusName,
    TaskSummaryJson,
    TaskTypeJson,
    TaskTypesResponse,
)
from web_gateway.values import (
    UINT64_MAX,
    format_revision,
    normalize_quaternion_message,
    require_finite_float,
    rfc3339_to_timestamp,
    timestamp_to_rfc3339,
    validate_frame_id,
    validate_identifier,
)

MessageT = TypeVar("MessageT", bound=message.Message)
_JSON_DECIMAL_PATTERN = re.compile(r"^(0|[1-9][0-9]*)$")

_TASK_STATUS_NAMES: dict[int, TaskStatusName] = {
    task_pb2.TASK_STATUS_PENDING: "PENDING",
    task_pb2.TASK_STATUS_RUNNING: "RUNNING",
    task_pb2.TASK_STATUS_CANCELING: "CANCELING",
    task_pb2.TASK_STATUS_SUCCEEDED: "SUCCEEDED",
    task_pb2.TASK_STATUS_FAILED: "FAILED",
    task_pb2.TASK_STATUS_CANCELED: "CANCELED",
    task_pb2.TASK_STATUS_UNKNOWN: "UNKNOWN",
}

_INT32_TYPES = frozenset(
    {
        protobuf_descriptor.FieldDescriptor.TYPE_INT32,
        protobuf_descriptor.FieldDescriptor.TYPE_SINT32,
        protobuf_descriptor.FieldDescriptor.TYPE_SFIXED32,
    }
)
_UINT32_TYPES = frozenset(
    {
        protobuf_descriptor.FieldDescriptor.TYPE_UINT32,
        protobuf_descriptor.FieldDescriptor.TYPE_FIXED32,
    }
)
_INT64_TYPES = frozenset(
    {
        protobuf_descriptor.FieldDescriptor.TYPE_INT64,
        protobuf_descriptor.FieldDescriptor.TYPE_SINT64,
        protobuf_descriptor.FieldDescriptor.TYPE_SFIXED64,
    }
)
_UINT64_TYPES = frozenset(
    {
        protobuf_descriptor.FieldDescriptor.TYPE_UINT64,
        protobuf_descriptor.FieldDescriptor.TYPE_FIXED64,
    }
)
_FLOAT_TYPES = frozenset(
    {
        protobuf_descriptor.FieldDescriptor.TYPE_DOUBLE,
        protobuf_descriptor.FieldDescriptor.TYPE_FLOAT,
    }
)


class CodecError(ValueError):
    """Raised when JSON or a Protobuf payload violates the gateway contract."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


class UnknownTaskTypeError(CodecError):
    """Raised when a submit request names a task type absent from list_types."""

    def __init__(self, task_type: str) -> None:
        super().__init__("UNKNOWN_TASK_TYPE", f"task type {task_type!r} is not registered")
        self.task_type = task_type


class UnsupportedTaskTypeError(CodecError):
    """Raised when a registered task type has no locally usable params contract."""

    def __init__(self, task_type: str, params_type: str) -> None:
        super().__init__(
            "UNSUPPORTED_TASK_TYPE_PARAMS",
            f"task type {task_type!r} params_type {params_type!r} is not installed by the gateway",
        )
        self.task_type = task_type
        self.params_type = params_type


class InvalidTaskParamsError(CodecError):
    """Raised when business JSON cannot construct the registered params message."""

    def __init__(self, detail: str) -> None:
        super().__init__("INVALID_TASK_PARAMS", detail)


def task_status_value(name: TaskStatusName) -> task_pb2.TaskStatus:
    """Resolve one canonical browser task status name to its Protobuf enum value."""
    for value, candidate in _TASK_STATUS_NAMES.items():
        if candidate == name:
            return cast(task_pb2.TaskStatus, value)
    raise CodecError("INVALID_TASK_STATUS", f"task status {name!r} is not supported")


_BUILTIN_MESSAGE_TYPES: tuple[type[message.Message], ...] = (
    cast(type[message.Message], move_to_pb2.MoveToParams),
    cast(type[message.Message], navigation_pb2.NavigateFeedback),
    cast(type[message.Message], navigation_pb2.NavigateResult),
)


def _reject_json_constant(token: str) -> object:
    raise CodecError("INVALID_JSON", f"non-finite JSON number {token!r} is not allowed")


def _unique_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CodecError("INVALID_JSON", f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _ensure_finite_json(value: object) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CodecError("INVALID_JSON", "JSON numbers must be finite")
    elif isinstance(value, list):
        for item in cast(list[object], value):
            _ensure_finite_json(item)
    elif isinstance(value, dict):
        for item in cast(dict[str, object], value).values():
            _ensure_finite_json(item)


def parse_json_document(text: str) -> JsonValue:
    """Parse strict JSON while rejecting duplicate keys and non-finite numbers."""
    try:
        parsed: object = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_object_pairs,
        )
    except json.JSONDecodeError as exc:
        raise CodecError("INVALID_JSON", f"invalid JSON: {exc.msg}") from None
    _ensure_finite_json(parsed)
    return cast(JsonValue, parsed)


def parse_json_object(text: str) -> JsonObject:
    """Parse one strict JSON document and require a top-level object."""
    parsed = parse_json_document(text)
    if not isinstance(parsed, dict):
        raise CodecError("INVALID_JSON", "JSON document must be an object")
    return parsed


class MessageRegistry:
    """Fixed registry of locally installed business payload message classes."""

    def __init__(
        self,
        message_types: Iterable[type[message.Message]] | None = None,
    ) -> None:
        candidates = _BUILTIN_MESSAGE_TYPES if message_types is None else tuple(message_types)
        by_name: dict[str, type[message.Message]] = {}
        for candidate in candidates:
            full_name = cast(Any, candidate).DESCRIPTOR.full_name
            if full_name in by_name:
                raise ValueError(f"duplicate registered message type {full_name!r}")
            by_name[full_name] = candidate
        self._by_name = MappingProxyType(by_name)

    def resolve(self, full_name: str) -> type[message.Message] | None:
        """Return the fixed message class for one full name, if installed."""
        return self._by_name.get(full_name)


class TaskTypeCatalog:
    """Validated list_types view that distinguishes unknown and unusable task types."""

    def __init__(
        self,
        task_types: Iterable[task_control_pb2.TaskTypeInfo],
        *,
        registry: MessageRegistry,
    ) -> None:
        self._registry = registry
        by_name: dict[str, task_control_pb2.TaskTypeInfo] = {}
        for raw_info in task_types:
            try:
                task_type = validate_identifier(raw_info.task_type)
            except ValueError as exc:
                raise CodecError("INVALID_TASK_TYPE", f"task_type: {exc}") from None
            if task_type in by_name:
                raise CodecError(
                    "DUPLICATE_TASK_TYPE",
                    f"task type {task_type!r} is declared more than once",
                )
            info = task_control_pb2.TaskTypeInfo()
            info.CopyFrom(raw_info)
            by_name[task_type] = info
        self._by_name = MappingProxyType(by_name)

    @property
    def task_types(self) -> tuple[task_control_pb2.TaskTypeInfo, ...]:
        """Return registered task descriptions in server order."""
        return tuple(self._by_name.values())

    def resolve_params_type(self, task_type: str) -> type[message.Message]:
        """Resolve one registered params message or explain the missing capability."""
        info = self._by_name.get(task_type)
        if info is None:
            raise UnknownTaskTypeError(task_type)
        params_type = info.params_type
        if not params_type.strip():
            raise UnsupportedTaskTypeError(task_type, params_type)
        message_type = self._registry.resolve(params_type)
        if message_type is None:
            raise UnsupportedTaskTypeError(task_type, params_type)
        return message_type


def _enum_prefix(enum_descriptor: Any) -> str:
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", enum_descriptor.name).upper()
    return f"{snake}_"


def _enum_business_name(
    enum_descriptor: Any,
    raw_name: str,
) -> str:
    prefix = _enum_prefix(enum_descriptor)
    return raw_name.removeprefix(prefix) if raw_name.startswith(prefix) else raw_name


def _enum_to_business_name(
    field: Any,
    number: int,
) -> str:
    enum_descriptor = field.enum_type
    if enum_descriptor is None:
        raise CodecError(
            "UNSUPPORTED_FIELD_TYPE",
            f"field {field.full_name} has no enum descriptor",
        )
    enum_value = enum_descriptor.values_by_number.get(number)
    if enum_value is None:
        raise CodecError(
            "INVALID_MESSAGE_VALUE",
            f"field {field.full_name} has unknown enum value {number}",
        )
    return _enum_business_name(enum_descriptor, enum_value.name)


def _enum_from_business_name(
    field: Any,
    name: str,
) -> int:
    enum_descriptor = field.enum_type
    if enum_descriptor is None:
        raise CodecError(
            "UNSUPPORTED_FIELD_TYPE",
            f"field {field.full_name} has no enum descriptor",
        )
    for enum_value in enum_descriptor.values:
        if _enum_business_name(enum_descriptor, enum_value.name) == name:
            return enum_value.number
    raise CodecError(
        "INVALID_MESSAGE_JSON",
        f"field {field.full_name} has unknown enum value {name!r}",
    )


def _int_bounds(field_type: int) -> tuple[int, int]:
    if field_type in _INT32_TYPES:
        return (-(2**31), 2**31 - 1)
    if field_type in _UINT32_TYPES:
        return (0, 2**32 - 1)
    if field_type in _INT64_TYPES:
        return (-(2**63), 2**63 - 1)
    if field_type in _UINT64_TYPES:
        return (0, UINT64_MAX)
    raise CodecError("UNSUPPORTED_FIELD_TYPE", f"unsupported integer type {field_type}")


def _scalar_to_json(
    field: Any,
    value: object,
) -> JsonValue:
    if field.type in _FLOAT_TYPES:
        try:
            return require_finite_float(value, label=field.full_name)
        except ValueError as exc:
            raise CodecError("INVALID_MESSAGE_VALUE", str(exc)) from None
    if field.type in _INT64_TYPES or field.type in _UINT64_TYPES:
        return str(cast(int, value))
    if field.type in _INT32_TYPES or field.type in _UINT32_TYPES:
        return cast(int, value)
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_BOOL:
        return cast(bool, value)
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_STRING:
        return cast(str, value)
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_BYTES:
        return base64.b64encode(cast(bytes, value)).decode("ascii")
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_ENUM:
        return _enum_to_business_name(field, cast(int, value))
    raise CodecError(
        "UNSUPPORTED_FIELD_TYPE",
        f"field {field.full_name} uses unsupported protobuf type {field.type}",
    )


def _scalar_from_json(
    field: Any,
    value: object,
) -> object:
    if field.type in _FLOAT_TYPES:
        try:
            return require_finite_float(value, label=field.full_name)
        except ValueError as exc:
            raise CodecError("INVALID_MESSAGE_JSON", str(exc)) from None
    integer_types = _INT32_TYPES | _UINT32_TYPES | _INT64_TYPES | _UINT64_TYPES
    if field.type in integer_types:
        bounds = _int_bounds(field.type)
        if isinstance(value, bool):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be an integer",
            )
        if isinstance(value, str) and field.type in (_INT64_TYPES | _UINT64_TYPES):
            if _JSON_DECIMAL_PATTERN.fullmatch(value) is None:
                raise CodecError(
                    "INVALID_MESSAGE_JSON",
                    f"field {field.full_name} must be a canonical decimal string",
                )
            parsed = int(value)
        elif isinstance(value, int):
            parsed = value
        else:
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be an integer",
            )
        lower, upper = bounds
        if not lower <= parsed <= upper:
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} is outside its protobuf integer range",
            )
        return parsed
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_BOOL:
        if not isinstance(value, bool):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be a boolean",
            )
        return value
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_STRING:
        if not isinstance(value, str):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be a string",
            )
        if (
            field.containing_type is not None
            and field.containing_type.full_name == "command_platform.common.v1.LocalPosition"
            and field.name == "frame_id"
        ):
            try:
                return validate_frame_id(value)
            except ValueError as exc:
                raise CodecError(
                    "INVALID_MESSAGE_JSON",
                    f"field {field.full_name}: {exc}",
                ) from None
        return value
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_BYTES:
        if not isinstance(value, str):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be a base64 string",
            )
        try:
            return base64.b64decode(value, validate=True)
        except binascii.Error:
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be valid base64",
            ) from None
    if field.type == protobuf_descriptor.FieldDescriptor.TYPE_ENUM:
        if not isinstance(value, str):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be a business enum name",
            )
        return _enum_from_business_name(field, value)
    raise CodecError(
        "UNSUPPORTED_FIELD_TYPE",
        f"field {field.full_name} uses unsupported protobuf type {field.type}",
    )


def _message_to_json(value: message.Message) -> JsonObject:
    result: JsonObject = {}
    descriptor: Any = value.DESCRIPTOR
    for field in descriptor.fields:
        if field.is_repeated:
            raw_values = cast(Sequence[object], getattr(value, field.name))
            if (
                len(raw_values) > 0
                and field.message_type is not None
                and field.message_type.full_name == "google.protobuf.Any"
            ):
                raise CodecError(
                    "ANY_REQUIRES_DOMAIN_CODEC",
                    f"field {field.full_name} requires domain-specific Any handling",
                )
            items: list[JsonValue] = []
            for item in raw_values:
                if field.message_type is None:
                    items.append(_scalar_to_json(field, item))
                else:
                    items.append(_message_to_json(cast(message.Message, item)))
            result[field.name] = items
            continue
        if field.message_type is not None:
            if not value.HasField(field.name):
                continue
            if field.message_type.full_name == "google.protobuf.Any":
                raise CodecError(
                    "ANY_REQUIRES_DOMAIN_CODEC",
                    f"field {field.full_name} requires domain-specific Any handling",
                )
            nested = cast(message.Message, getattr(value, field.name))
            if field.message_type.full_name == "google.protobuf.Timestamp":
                try:
                    result[field.name] = timestamp_to_rfc3339(cast(timestamp_pb2.Timestamp, nested))
                except ValueError as exc:
                    raise CodecError(
                        "INVALID_TIMESTAMP",
                        f"field {field.full_name}: {exc}",
                    ) from None
            else:
                result[field.name] = _message_to_json(nested)
            continue
        if field.has_presence and not value.HasField(field.name):
            continue
        result[field.name] = _scalar_to_json(field, getattr(value, field.name))
    return result


def _populate_message(value: message.Message, payload: Mapping[str, object]) -> None:
    descriptor: Any = value.DESCRIPTOR
    raw = cast(Mapping[object, object], payload)
    if not all(isinstance(key, str) for key in raw):
        raise CodecError("INVALID_MESSAGE_JSON", f"{descriptor.full_name} keys must be strings")
    mapping = payload
    unknown = sorted(set(mapping) - set(descriptor.fields_by_name))
    if unknown:
        raise CodecError(
            "INVALID_MESSAGE_JSON",
            f"{descriptor.full_name} contains unknown fields: {', '.join(unknown)}",
        )
    for oneof in descriptor.oneofs:
        # proto3 optional scalars are exposed as synthetic oneofs named _<field>.
        if len(oneof.fields) == 1 and oneof.name == f"_{oneof.fields[0].name}":
            continue
        selected = [field.name for field in oneof.fields if field.name in mapping]
        if len(selected) != 1:
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"{descriptor.full_name}.{oneof.name} must select exactly one branch",
            )

    for field in descriptor.fields:
        if field.name not in mapping:
            continue
        raw_value = mapping[field.name]
        if field.is_repeated:
            if not isinstance(raw_value, list):
                raise CodecError(
                    "INVALID_MESSAGE_JSON",
                    f"field {field.full_name} must be an array",
                )
            values = cast(list[object], raw_value)
            container = getattr(value, field.name)
            if field.message_type is None:
                for item in values:
                    container.append(_scalar_from_json(field, item))
                continue
            if field.message_type.full_name in (
                "google.protobuf.Any",
                "google.protobuf.Timestamp",
            ):
                raise CodecError(
                    "FORBIDDEN_MESSAGE_FIELD",
                    f"repeated field {field.full_name} is not allowed",
                )
            for item in values:
                if not isinstance(item, Mapping):
                    raise CodecError(
                        "INVALID_MESSAGE_JSON",
                        f"field {field.full_name} items must be objects",
                    )
                element = container.add()
                _populate_message(
                    cast(message.Message, element),
                    cast(Mapping[str, object], item),
                )
            continue
        if field.message_type is None:
            setattr(value, field.name, _scalar_from_json(field, raw_value))
            continue
        if field.message_type.full_name == "google.protobuf.Any":
            raise CodecError(
                "FORBIDDEN_MESSAGE_FIELD",
                f"field {field.full_name} cannot be supplied by a browser",
            )
        if field.message_type.full_name == "google.protobuf.Timestamp":
            if not isinstance(raw_value, str):
                raise CodecError(
                    "INVALID_MESSAGE_JSON",
                    f"field {field.full_name} must be a UTC RFC 3339 string",
                )
            try:
                parsed_timestamp = rfc3339_to_timestamp(raw_value)
            except ValueError as exc:
                raise CodecError(
                    "INVALID_MESSAGE_JSON",
                    f"field {field.full_name}: {exc}",
                ) from None
            nested_timestamp = cast(timestamp_pb2.Timestamp, getattr(value, field.name))
            nested_timestamp.seconds = parsed_timestamp.seconds
            nested_timestamp.nanos = parsed_timestamp.nanos
            continue
        nested = getattr(value, field.name)
        if not isinstance(raw_value, Mapping):
            raise CodecError(
                "INVALID_MESSAGE_JSON",
                f"field {field.full_name} must be an object",
            )
        nested.SetInParent()
        _populate_message(
            cast(message.Message, nested),
            cast(Mapping[str, object], raw_value),
        )


def _optional_timestamp(
    source: message.Message,
    field_name: str,
) -> str | None:
    if not source.HasField(field_name):
        return None
    value = cast(timestamp_pb2.Timestamp, getattr(source, field_name))
    try:
        return timestamp_to_rfc3339(value)
    except ValueError as exc:
        raise CodecError(
            "INVALID_TIMESTAMP",
            f"{source.DESCRIPTOR.full_name}.{field_name}: {exc}",
        ) from None


class MessageCodec:
    """Strict JSON and Protobuf conversion shared by Web Gateway HTTP and WebSocket routes."""

    def __init__(self, registry: MessageRegistry | None = None) -> None:
        self._registry = registry if registry is not None else MessageRegistry()

    @property
    def registry(self) -> MessageRegistry:
        """Return the fixed locally installed message type registry."""
        return self._registry

    def message_from_json(
        self,
        message_type: type[MessageT],
        payload: Mapping[str, object],
    ) -> MessageT:
        """Construct one message directly from strict snake_case business JSON."""
        result = message_type()
        _populate_message(result, payload)
        return result

    def message_to_json(self, value: message.Message) -> JsonObject:
        """Render one Protobuf message into canonical browser JSON."""
        return _message_to_json(value)

    def task_type_catalog(
        self,
        task_types: Iterable[task_control_pb2.TaskTypeInfo],
    ) -> TaskTypeCatalog:
        """Build a catalog view over one tasks/list_types result."""
        return TaskTypeCatalog(task_types, registry=self._registry)

    def encode_submit_request(
        self,
        request: SubmitTaskRequestJson,
        catalog: TaskTypeCatalog,
    ) -> task_control_pb2.SubmitTaskRequest:
        """Strictly encode one browser intent into the public SubmitTaskRequest message."""
        params_type = catalog.resolve_params_type(request.task_type)
        try:
            params = self.message_from_json(params_type, request.params)
        except CodecError as exc:
            raise InvalidTaskParamsError(str(exc)) from None
        packed = any_pb2.Any()
        packed.Pack(params)
        return task_control_pb2.SubmitTaskRequest(
            request_id=request.request_id,
            task_type=request.task_type,
            params=packed,
        )

    def decode_any(self, value: any_pb2.Any) -> JsonObject:
        """Decode one Any or raise a stable payload codec error."""
        payload, error = self._decode_any_safely(value)
        if error is not None or payload is None:
            raise CodecError(
                error.code if error is not None else "PAYLOAD_DECODE_FAILED",
                error.message if error is not None else "protobuf Any could not be decoded",
            )
        return payload

    def _decode_any_safely(
        self,
        value: any_pb2.Any,
    ) -> tuple[JsonObject | None, PayloadErrorDetail | None]:
        if not value.type_url:
            return None, PayloadErrorDetail(
                code="PAYLOAD_TYPE_MISSING",
                message="protobuf Any has no type URL",
            )
        type_name = value.TypeName()
        message_type = self._registry.resolve(type_name)
        if message_type is None:
            return None, PayloadErrorDetail(
                code="PAYLOAD_TYPE_UNAVAILABLE",
                message=f"payload type {type_name!r} is not installed by the gateway",
                type_name=type_name,
            )
        decoded = message_type()
        try:
            unpacked = value.Unpack(decoded)
        except message.DecodeError:
            return None, PayloadErrorDetail(
                code="PAYLOAD_DECODE_FAILED",
                message="protobuf Any payload bytes could not be decoded",
                type_name=type_name,
            )
        if not unpacked:
            return None, PayloadErrorDetail(
                code="PAYLOAD_DECODE_FAILED",
                message=f"protobuf Any payload is not {type_name!r}",
                type_name=type_name,
            )
        try:
            payload = _message_to_json(decoded)
        except CodecError as exc:
            return None, PayloadErrorDetail(
                code="PAYLOAD_DECODE_FAILED",
                message=str(exc),
                type_name=type_name,
            )
        return payload, None

    def encode_device_state(self, state: device_pb2.DeviceState) -> DeviceStateJson:
        """Encode one device snapshot while preserving missing/invalid orientation semantics."""
        try:
            device_id = validate_identifier(state.device_id)
        except ValueError as exc:
            raise CodecError("INVALID_DEVICE_STATE", f"device_id: {exc}") from None
        observed_at = _optional_timestamp(state, "observed_at")
        battery_percent: float | None = None
        if state.HasField("battery_percent"):
            try:
                battery_percent = require_finite_float(
                    state.battery_percent,
                    label="DeviceState.battery_percent",
                )
            except ValueError as exc:
                raise CodecError("INVALID_DEVICE_STATE", str(exc)) from None
        pose: PoseJson | None = None
        if state.HasField("pose"):
            pose = self._encode_pose(state.pose)
        return DeviceStateJson(
            device_id=device_id,
            connected=state.connected,
            observed_at=observed_at,
            pose=pose,
            battery_percent=battery_percent,
        )

    @staticmethod
    def _encode_pose(pose: geometry_pb2.Pose) -> PoseJson:
        position = MessageCodec._encode_position(pose.position)
        orientation: QuaternionJson | None = None
        orientation_error: ErrorDetail | None = None
        if pose.HasField("orientation"):
            try:
                normalized = normalize_quaternion_message(pose.orientation)
            except ValueError as exc:
                orientation_error = ErrorDetail(
                    code="INVALID_ORIENTATION",
                    message=str(exc),
                    field="pose.orientation",
                )
            else:
                orientation = QuaternionJson(
                    x=normalized.x,
                    y=normalized.y,
                    z=normalized.z,
                    w=normalized.w,
                )
        return PoseJson(
            position=position,
            orientation=orientation,
            orientation_error=orientation_error,
        )

    @staticmethod
    def _encode_position(position: geometry_pb2.Position) -> PositionJson:
        branch = position.WhichOneof("value")
        if branch == "local":
            local = position.local
            try:
                frame_id = validate_frame_id(local.frame_id)
                x = require_finite_float(local.x, label="pose.position.local.x")
                y = require_finite_float(local.y, label="pose.position.local.y")
                z = require_finite_float(local.z, label="pose.position.local.z")
            except ValueError as exc:
                raise CodecError("INVALID_DEVICE_STATE", str(exc)) from None
            return PositionLocalJson(local=LocalPositionJson(frame_id=frame_id, x=x, y=y, z=z))
        if branch == "geo":
            geo = position.geo
            try:
                latitude = require_finite_float(geo.latitude, label="pose.position.geo.latitude")
                longitude = require_finite_float(geo.longitude, label="pose.position.geo.longitude")
                altitude = require_finite_float(geo.altitude, label="pose.position.geo.altitude")
            except ValueError as exc:
                raise CodecError("INVALID_DEVICE_STATE", str(exc)) from None
            return PositionGeoJson(
                geo=GeoPositionJson(
                    latitude=latitude,
                    longitude=longitude,
                    altitude=altitude,
                )
            )
        raise CodecError(
            "INVALID_DEVICE_STATE",
            "device pose position must select the local or geo branch",
        )

    @staticmethod
    def encode_resource_summary(response: resource_pb2.GetResponse) -> ResourceJson:
        """Validate one resources/get reply and convert only its summary branches."""
        try:
            validated = validate_get_resource_response(response)
        except ResourceValidationError as exc:
            raise CodecError(exc.reason.value, str(exc)) from None
        status = "FREE" if validated.status == resource_pb2.GetResponse.STATUS_FREE else "OCCUPIED"
        owner_task_id = validated.owner_task_id if validated.HasField("owner_task_id") else None
        ref_count = validated.ref_count if validated.HasField("ref_count") else None
        return ResourceJson(
            status=status,
            owner_task_id=owner_task_id,
            ref_count=ref_count,
        )

    @staticmethod
    def encode_device_record(
        info: device_pb2.DeviceInfo,
        *,
        resource: ResourceJson,
        state: DeviceStateJson | None = None,
        state_error: ErrorDetail | None = None,
        resource_error: ErrorDetail | None = None,
    ) -> DeviceJson:
        """Combine validated device description, optional state, and resource summary."""
        try:
            device_id = validate_identifier(info.device_id)
        except ValueError as exc:
            raise CodecError("INVALID_DEVICE_INFO", f"device_id: {exc}") from None
        return DeviceJson(
            device_id=device_id,
            name=info.name,
            device_type=info.device_type,
            adapter_name=info.adapter_name,
            supported_actions=list(info.supported_actions),
            supported_services=list(info.supported_services),
            supported_events=list(info.supported_events),
            state=state,
            state_error=state_error,
            resource=resource,
            resource_error=resource_error,
        )

    def encode_task_summary(self, summary: task_pb2.TaskSummary) -> TaskSummaryJson:
        """Encode one TaskSummary without losing revision precision or bad Any diagnostics."""
        status = _TASK_STATUS_NAMES.get(cast(int, summary.status))
        if status is None:
            raise CodecError(
                "INVALID_TASK_STATUS",
                f"task summary has unsupported status {summary.status}",
            )
        revision = format_revision(summary.revision)
        feedback: JsonObject | None = None
        feedback_error: PayloadErrorDetail | None = None
        if summary.HasField("feedback"):
            feedback, feedback_error = self._decode_any_safely(summary.feedback)
        return TaskSummaryJson(
            task_id=summary.task_id,
            task_type=summary.task_type,
            status=status,
            revision=revision,
            reason=summary.reason or None,
            feedback=feedback,
            feedback_error=feedback_error,
            created_at=_optional_timestamp(summary, "created_at"),
            started_at=_optional_timestamp(summary, "started_at"),
            finished_at=_optional_timestamp(summary, "finished_at"),
        )

    def encode_task_info(self, info: task_pb2.TaskInfo) -> TaskInfoJson:
        """Encode one TaskInfo while isolating undecodable params or result payloads."""
        if not info.HasField("summary"):
            raise CodecError("INVALID_TASK_INFO", "TaskInfo.summary is required")
        params: JsonObject | None = None
        params_error: PayloadErrorDetail | None = None
        if info.HasField("params"):
            params, params_error = self._decode_any_safely(info.params)
        else:
            params_error = PayloadErrorDetail(
                code="PAYLOAD_MISSING",
                message="TaskInfo.params is required",
            )
        result: JsonObject | None = None
        result_error: PayloadErrorDetail | None = None
        if info.HasField("result"):
            result, result_error = self._decode_any_safely(info.result)
        return TaskInfoJson(
            summary=self.encode_task_summary(info.summary),
            params=params,
            params_error=params_error,
            result=result,
            result_error=result_error,
        )

    @staticmethod
    def encode_task_type(info: task_control_pb2.TaskTypeInfo) -> TaskTypeJson:
        """Encode one TaskTypeInfo without rejecting incomplete optional payload names."""
        return TaskTypeJson(
            task_type=info.task_type,
            display_name=info.display_name,
            description=info.description,
            params_type=info.params_type,
            feedback_type=info.feedback_type,
            result_type=info.result_type,
        )

    def encode_task_types(
        self,
        response: task_control_pb2.ListTaskTypesResponse,
    ) -> TaskTypesResponse:
        """Encode the full tasks/list_types response in server order."""
        return TaskTypesResponse(types=[self.encode_task_type(info) for info in response.types])

    def encode_task_list(
        self,
        response: task_control_pb2.ListTasksResponse,
    ) -> TaskListResponse:
        """Encode every task summary without letting one bad Any fail the list."""
        return TaskListResponse(
            tasks=[self.encode_task_summary(summary) for summary in response.tasks]
        )


__all__ = [
    "CodecError",
    "InvalidTaskParamsError",
    "MessageCodec",
    "MessageRegistry",
    "TaskTypeCatalog",
    "UnknownTaskTypeError",
    "UnsupportedTaskTypeError",
    "parse_json_document",
    "parse_json_object",
    "task_status_value",
]
