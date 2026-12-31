"""Entry-point discovery and validation for trusted task definition plugins."""

from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib import metadata
from types import MappingProxyType
from typing import Any, Protocol, Self, cast

from google.protobuf import descriptor as protobuf_descriptor
from google.protobuf import message

from command_platform.common.v1 import task_pb2
from command_platform.tasks.v1 import task_control_pb2
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import ActionSpec, InvalidUidError, action_endpoints, validate_uid
from task_devkit import TaskDefinition

TASK_PLUGIN_GROUP = "command_platform.tasks"
_TASK_CONTROL_UIDS = frozenset(
    {
        TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
        TASK_CONTROL_SERVICE_BINDINGS.get.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list.uid,
        TASK_CONTROL_SERVICE_BINDINGS.cancel.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list_types.uid,
        TASK_CONTROL_SERVICE_BINDINGS.state_uid,
    }
)
_TASK_HEADER_FULL_NAME = task_pb2.TaskHeader.DESCRIPTOR.full_name


class TaskRegistryError(ValueError):
    """Raised when task entry points are invalid, incompatible, or conflicting."""


class _EntryPointLike(Protocol):
    @property
    def name(self) -> str:
        """Return the entry-point name."""
        ...

    @property
    def value(self) -> str:
        """Return the import target."""
        ...

    def load(self) -> object:
        """Load the entry-point target."""
        ...


class _MessageClass(Protocol):
    DESCRIPTOR: protobuf_descriptor.Descriptor


@dataclass(frozen=True, slots=True)
class _PluginSource:
    entry_name: str
    package: str
    value: str

    def describe(self) -> str:
        return f"entry point {self.entry_name!r} from package {self.package!r} ({self.value})"


@dataclass(frozen=True, slots=True)
class _RegisteredDefinition:
    definition: TaskDefinition[Any, Any]
    source: _PluginSource
    type_info: task_control_pb2.TaskTypeInfo


@dataclass(frozen=True, slots=True)
class _ActionRegistration:
    spec: ActionSpec[Any, Any, Any]
    signature: tuple[str, str, str, str]
    source: _PluginSource


def _discover_entry_points() -> tuple[_EntryPointLike, ...]:
    entries = tuple(metadata.entry_points(group=TASK_PLUGIN_GROUP))
    return tuple(sorted(entries, key=lambda entry: (entry.name, entry.value)))


def _package_name(entry_point: _EntryPointLike) -> str:
    distribution: object = getattr(entry_point, "dist", None)
    name: object = getattr(distribution, "name", None)
    if isinstance(name, str) and name.strip():
        return name
    return "<unknown>"


def _source_for(entry_point: _EntryPointLike) -> _PluginSource:
    return _PluginSource(
        entry_name=entry_point.name,
        package=_package_name(entry_point),
        value=entry_point.value,
    )


def _require_non_empty_text(
    value: object,
    *,
    field: str,
    source: _PluginSource,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaskRegistryError(f"{source.describe()}: field {field!r} must be a non-empty string")
    return value


def _require_message_class(
    value: object,
    *,
    field: str,
    source: _PluginSource,
) -> protobuf_descriptor.Descriptor:
    if (
        not isinstance(value, type)
        or not issubclass(value, message.Message)
        or value is message.Message
    ):
        raise TaskRegistryError(
            f"{source.describe()}: field {field!r} must be a generated Protobuf message class"
        )
    descriptor_value: object = getattr(value, "DESCRIPTOR", None)
    if not isinstance(descriptor_value, protobuf_descriptor.Descriptor):
        raise TaskRegistryError(
            f"{source.describe()}: field {field!r} is missing a Protobuf message descriptor"
        )
    return descriptor_value


def _require_action_uid(value: object, *, source: _PluginSource) -> str:
    if not isinstance(value, str):
        raise TaskRegistryError(f"{source.describe()}: field 'action_uid' must be a string")
    try:
        return validate_uid(value)
    except InvalidUidError as exc:
        raise TaskRegistryError(
            f"{source.describe()}: field 'action_uid' is invalid: {exc}"
        ) from None


def _require_action_spec(
    value: object,
    *,
    source: _PluginSource,
) -> ActionSpec[Any, Any, Any]:
    if not isinstance(value, ActionSpec):
        raise TaskRegistryError(
            f"{source.describe()}: field 'action_spec' must be a validated ActionSpec"
        )
    return cast(ActionSpec[Any, Any, Any], value)


def _descriptor_of(message_type: type[Any]) -> protobuf_descriptor.Descriptor:
    return cast(_MessageClass, message_type).DESCRIPTOR


def _action_signature(spec: ActionSpec[Any, Any, Any]) -> tuple[str, str, str, str]:
    return (
        spec.contract,
        _descriptor_of(spec.goal_type).full_name,
        _descriptor_of(spec.feedback_type).full_name,
        _descriptor_of(spec.result_type).full_name,
    )


def _validate_shared_action_types(
    spec: ActionSpec[Any, Any, Any],
    *,
    previous: _ActionRegistration,
    action_uid: str,
    source: _PluginSource,
) -> None:
    if (
        spec.goal_type is not previous.spec.goal_type
        or spec.feedback_type is not previous.spec.feedback_type
        or spec.result_type is not previous.spec.result_type
    ):
        raise TaskRegistryError(
            f"{source.describe()}: action_uid {action_uid!r} must reuse the exact generated "
            f"Goal/Feedback/Result classes from {previous.source.describe()}"
        )


def _validate_action_goal(
    spec: ActionSpec[Any, Any, Any],
    *,
    source: _PluginSource,
) -> None:
    goal_descriptor = _descriptor_of(spec.goal_type)
    header_field = goal_descriptor.fields_by_name.get("header")
    if header_field is None:
        raise TaskRegistryError(
            f"{source.describe()}: Action Goal {goal_descriptor.full_name} is missing "
            "required TaskHeader field 'header'"
        )
    if (
        header_field.is_repeated
        or header_field.type != protobuf_descriptor.FieldDescriptor.TYPE_MESSAGE
        or header_field.message_type is None
        or header_field.message_type.full_name != _TASK_HEADER_FULL_NAME
    ):
        raise TaskRegistryError(
            f"{source.describe()}: Action Goal {goal_descriptor.full_name}.header must be "
            f"singular {_TASK_HEADER_FULL_NAME}"
        )


def _validate_derived_endpoints(action_uid: str, *, source: _PluginSource) -> None:
    conflicts = sorted(set(action_endpoints(action_uid).endpoints) & _TASK_CONTROL_UIDS)
    if conflicts:
        raise TaskRegistryError(
            f"{source.describe()}: Action UID {action_uid!r} derived endpoints {conflicts!r} "
            "conflict with Task Control UIDs"
        )


def _validate_build_goal(definition: TaskDefinition[Any, Any], *, source: _PluginSource) -> None:
    build_goal: object = getattr(definition, "build_goal", None)
    if not callable(build_goal):
        raise TaskRegistryError(f"{source.describe()}: field 'build_goal' must be callable")
    if inspect.iscoroutinefunction(build_goal):
        raise TaskRegistryError(f"{source.describe()}: field 'build_goal' must be synchronous")


def _load_definition(
    entry_point: _EntryPointLike,
    *,
    source: _PluginSource,
) -> TaskDefinition[Any, Any]:
    try:
        loaded: object = entry_point.load()
    except Exception as exc:
        raise TaskRegistryError(
            f"{source.describe()}: failed to load: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(loaded, type) or not issubclass(loaded, TaskDefinition):
        raise TaskRegistryError(
            f"{source.describe()}: entry point must load a TaskDefinition class"
        )
    definition_class = cast(type[TaskDefinition[Any, Any]], loaded)
    try:
        constructed: object = cast(object, definition_class())
    except Exception as exc:
        raise TaskRegistryError(
            f"{source.describe()}: failed to construct definition: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(constructed, TaskDefinition):
        raise TaskRegistryError(f"{source.describe()}: constructed object must be a TaskDefinition")
    return cast(TaskDefinition[Any, Any], constructed)


class TaskRegistry:
    """Read-only task-type and unique Action-contract registry."""

    def __init__(
        self,
        *,
        _definitions: tuple[_RegisteredDefinition, ...],
        _action_specs: Mapping[str, ActionSpec[Any, Any, Any]],
    ) -> None:
        self._definitions = _definitions
        self._definitions_by_type = {record.type_info.task_type: record for record in _definitions}
        self._action_specs = MappingProxyType(dict(_action_specs))

    @classmethod
    def load(
        cls,
        *,
        entry_points: Iterable[_EntryPointLike] | None = None,
    ) -> Self:
        """Load and validate every entry point before returning a registry."""
        selected = (
            _discover_entry_points()
            if entry_points is None
            else tuple(sorted(entry_points, key=lambda entry: (entry.name, entry.value)))
        )
        definitions: dict[str, _RegisteredDefinition] = {}
        actions: dict[str, _ActionRegistration] = {}

        for entry_point in selected:
            source = _source_for(entry_point)
            definition = _load_definition(entry_point, source=source)
            task_type = _require_non_empty_text(
                getattr(definition, "task_type", None),
                field="task_type",
                source=source,
            )
            display_name = _require_non_empty_text(
                getattr(definition, "display_name", None),
                field="display_name",
                source=source,
            )
            description = _require_non_empty_text(
                getattr(definition, "description", None),
                field="description",
                source=source,
            )
            params_descriptor = _require_message_class(
                getattr(definition, "params_type", None),
                field="params_type",
                source=source,
            )
            action_uid = _require_action_uid(
                getattr(definition, "action_uid", None),
                source=source,
            )
            action_spec = _require_action_spec(
                getattr(definition, "action_spec", None),
                source=source,
            )
            _validate_action_goal(action_spec, source=source)
            _validate_derived_endpoints(action_uid, source=source)
            _validate_build_goal(definition, source=source)

            previous_definition = definitions.get(task_type)
            if previous_definition is not None:
                raise TaskRegistryError(
                    f"{source.describe()}: duplicate task_type {task_type!r} conflicts with "
                    f"{previous_definition.source.describe()}"
                )

            signature = _action_signature(action_spec)
            previous_action = actions.get(action_uid)
            if previous_action is not None and previous_action.signature != signature:
                raise TaskRegistryError(
                    f"{source.describe()}: action_uid {action_uid!r} contract {signature!r} "
                    f"conflicts with {previous_action.source.describe()} contract "
                    f"{previous_action.signature!r}"
                )
            if previous_action is not None:
                _validate_shared_action_types(
                    action_spec,
                    previous=previous_action,
                    action_uid=action_uid,
                    source=source,
                )
            if previous_action is None:
                actions[action_uid] = _ActionRegistration(
                    spec=action_spec,
                    signature=signature,
                    source=source,
                )

            type_info = task_control_pb2.TaskTypeInfo(
                task_type=task_type,
                display_name=display_name,
                description=description,
                params_type=params_descriptor.full_name,
                feedback_type=_descriptor_of(action_spec.feedback_type).full_name,
                result_type=_descriptor_of(action_spec.result_type).full_name,
            )
            definitions[task_type] = _RegisteredDefinition(
                definition=definition,
                source=source,
                type_info=type_info,
            )

        ordered_definitions = tuple(definitions[key] for key in sorted(definitions))
        ordered_action_specs = {key: actions[key].spec for key in sorted(actions)}
        return cls(
            _definitions=ordered_definitions,
            _action_specs=ordered_action_specs,
        )

    @property
    def task_types(self) -> tuple[str, ...]:
        """Return registered task types in stable order."""
        return tuple(record.type_info.task_type for record in self._definitions)

    @property
    def definitions(self) -> tuple[TaskDefinition[Any, Any], ...]:
        """Return registered stateless definitions in stable task-type order."""
        return tuple(record.definition for record in self._definitions)

    @property
    def action_specs(self) -> Mapping[str, ActionSpec[Any, Any, Any]]:
        """Return the single validated Action contract for each Action UID."""
        return self._action_specs

    def get(self, task_type: str) -> TaskDefinition[Any, Any] | None:
        """Return the definition registered for one business task type."""
        record = self._definitions_by_type.get(task_type)
        return None if record is None else record.definition

    def task_type_infos(self) -> tuple[task_control_pb2.TaskTypeInfo, ...]:
        """Return defensive copies of public type descriptions in stable order."""
        infos: list[task_control_pb2.TaskTypeInfo] = []
        for record in self._definitions:
            info = task_control_pb2.TaskTypeInfo()
            info.CopyFrom(record.type_info)
            infos.append(info)
        return tuple(infos)


__all__ = [
    "TASK_PLUGIN_GROUP",
    "TaskRegistry",
    "TaskRegistryError",
]
