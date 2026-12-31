"""Task plugin entry-point discovery, declaration, and conflict tests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message, message_factory

from builtin_tasks import MoveToTask
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.examples.v1 import compute_pb2
from command_platform_sdk import ActionSpec
from command_platform_sdk.platform.contract.v1 import options_pb2
from task_control import TASK_PLUGIN_GROUP, TaskRegistry, TaskRegistryError
from task_devkit import TaskDefinition

pytestmark = pytest.mark.unit

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
_COMPUTE_SERVICE = compute_pb2.DESCRIPTOR.services_by_name["Calculator"]
COMPUTE_SPEC = ActionSpec(
    _COMPUTE_SERVICE.methods_by_name["Compute"],
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)


@dataclass(frozen=True, slots=True)
class _FakeDistribution:
    name: str


@dataclass(frozen=True, slots=True)
class _FakeEntryPoint:
    name: str
    value: str
    loader: Callable[[], object]
    dist: _FakeDistribution | None

    def load(self) -> object:
        return self.loader()


@dataclass(frozen=True, slots=True)
class _DynamicAction:
    goal_type: type[message.Message]
    feedback_type: type[message.Message]
    result_type: type[message.Message]
    spec: ActionSpec[Any, Any, Any]


def _entry(
    name: str,
    target: object,
    *,
    package: str | None = "test-plugin",
) -> _FakeEntryPoint:
    distribution = None if package is None else _FakeDistribution(package)
    return _FakeEntryPoint(
        name=name,
        value=f"{package or '<unknown>'}:{name}",
        loader=lambda: target,
        dist=distribution,
    )


def _definition_class(
    *,
    task_type: object = "dynamic_task",
    action_uid: object = "test/dynamic",
    action_spec: object = NAVIGATE_SPEC,
) -> type[TaskDefinition[Any, Any]]:
    task_type_value = cast(Any, task_type)
    action_uid_value = cast(Any, action_uid)
    action_spec_value = cast(Any, action_spec)

    class DynamicTask(TaskDefinition[Any, Any]):
        display_name = "Dynamic task"
        description = "Dynamic test task"
        params_type = move_to_pb2.MoveToParams
        task_type = task_type_value
        action_uid = action_uid_value
        action_spec = action_spec_value

        def build_goal(self, params: Any) -> Any:
            return params

    return cast(type[TaskDefinition[Any, Any]], DynamicTask)


def _dynamic_action(
    name: str,
    *,
    header_kind: Literal[
        "valid",
        "missing",
        "string",
        "repeated",
        "foreign",
    ] = "valid",
) -> _DynamicAction:
    """Build one valid ActionSpec whose Goal header can be varied for negative tests."""
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(descriptor_pb2.DESCRIPTOR.serialized_pb)
    pool.AddSerializedFile(options_pb2.DESCRIPTOR.serialized_pb)

    if header_kind in {"valid", "repeated"}:
        header_file = descriptor_pb2.FileDescriptorProto()
        header_file.name = f"dynamic_header_{name}.proto"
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

    package = f"test.dynamic_{name}"
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = f"dynamic_action_{name}.proto"
    file_proto.package = package
    file_proto.syntax = "proto3"
    file_proto.dependency.extend(
        [
            "command_platform_sdk/platform/contract/v1/options.proto",
            *([f"dynamic_header_{name}.proto"] if header_kind in {"valid", "repeated"} else []),
        ]
    )

    if header_kind == "foreign":
        foreign = file_proto.message_type.add()
        foreign.name = "ForeignHeader"
        foreign_id = foreign.field.add()
        foreign_id.name = "task_id"
        foreign_id.number = 1
        foreign_id.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        foreign_id.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    goal = file_proto.message_type.add()
    goal.name = "Goal"
    if header_kind != "missing":
        header_field = goal.field.add()
        header_field.name = "header"
        header_field.number = 1
        header_field.label = (
            descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
            if header_kind == "repeated"
            else descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        )
        if header_kind in {"valid", "repeated"}:
            header_field.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
            header_field.type_name = ".command_platform.common.v1.TaskHeader"
        elif header_kind == "foreign":
            header_field.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
            header_field.type_name = f".{package}.ForeignHeader"
        else:
            header_field.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    file_proto.message_type.add().name = "Feedback"
    file_proto.message_type.add().name = "Result"
    service = file_proto.service.add()
    service.name = "Service"
    method = service.method.add()
    method.name = "Run"
    method.input_type = f".{package}.Goal"
    method.output_type = f".{package}.Result"
    method_options = descriptor_pb2.MethodOptions()
    action_extension = cast(Any, options_pb2.action)
    method_options.Extensions[action_extension].feedback_type = f".{package}.Feedback"
    method.options.CopyFrom(method_options)
    pool.Add(file_proto)

    goal_descriptor = pool.FindMessageTypeByName(f"{package}.Goal")
    feedback_descriptor = pool.FindMessageTypeByName(f"{package}.Feedback")
    result_descriptor = pool.FindMessageTypeByName(f"{package}.Result")
    goal_type = message_factory.GetMessageClass(goal_descriptor)
    feedback_type = message_factory.GetMessageClass(feedback_descriptor)
    result_type = message_factory.GetMessageClass(result_descriptor)
    service_descriptor = pool.FindServiceByName(f"{package}.Service")
    spec = ActionSpec(
        service_descriptor.methods_by_name["Run"],
        goal_type,
        feedback_type,
        result_type,
    )
    return _DynamicAction(
        goal_type=goal_type,
        feedback_type=feedback_type,
        result_type=result_type,
        spec=cast(ActionSpec[Any, Any, Any], spec),
    )


def _raise_error(error: Exception) -> object:
    raise error


def test_registry_loads_installed_builtin_move_to_through_entry_points() -> None:
    """Default discovery loads the installed built-in definition and type metadata."""
    registry = TaskRegistry.load()

    assert TASK_PLUGIN_GROUP == "command_platform.tasks"
    assert registry.task_types == ("move_to",)
    assert isinstance(registry.get("move_to"), MoveToTask)
    assert registry.get("missing") is None
    assert len(registry.definitions) == 1
    assert isinstance(registry.definitions[0], MoveToTask)
    assert list(registry.action_specs) == ["navigation/navigate"]
    assert registry.action_specs["navigation/navigate"].contract == (
        "command_platform.devices.v1.Navigation.Navigate"
    )

    infos = registry.task_type_infos()
    assert len(infos) == 1
    info = infos[0]
    assert info.task_type == "move_to"
    assert info.display_name == "前往目标位置"
    assert info.description == "控制指定设备前往给定坐标"
    assert info.params_type == "command_platform.builtin_tasks.v1.MoveToParams"
    assert info.feedback_type == "command_platform.devices.v1.NavigateFeedback"
    assert info.result_type == "command_platform.devices.v1.NavigateResult"

    info.display_name = "mutated"
    assert registry.task_type_infos()[0].display_name == "前往目标位置"


def test_registry_allows_shared_action_uid_when_contracts_match() -> None:
    """Multiple business types may share one UID only with one exact contract."""
    first = _definition_class(task_type="zeta_task", action_uid="shared/action")
    second = _definition_class(task_type="alpha_task", action_uid="shared/action")
    registry = TaskRegistry.load(
        entry_points=[
            _entry("zeta", first, package="plugin-zeta"),
            _entry("alpha", second, package="plugin-alpha"),
        ]
    )

    assert registry.task_types == ("alpha_task", "zeta_task")
    assert len(registry.definitions) == 2
    assert list(registry.action_specs) == ["shared/action"]
    assert registry.action_specs["shared/action"] is NAVIGATE_SPEC


def test_empty_registry_is_valid_and_read_only() -> None:
    """A host with no installed task plugins gets an empty immutable registry."""
    registry = TaskRegistry.load(entry_points=[])
    assert registry.task_types == ()
    assert registry.definitions == ()
    assert dict(registry.action_specs) == {}
    assert registry.get("move_to") is None
    assert registry.task_type_infos() == ()


def test_registry_rejects_duplicate_task_type_with_entry_and_package_details() -> None:
    """Duplicate business keys fail startup and identify both providers."""
    first = _definition_class(task_type="duplicate", action_uid="test/first")
    second = _definition_class(task_type="duplicate", action_uid="test/second")
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(
            entry_points=[
                _entry("first", first, package="plugin-one"),
                _entry("second", second, package="plugin-two"),
            ]
        )

    message_text = str(captured.value)
    assert "entry point 'second'" in message_text
    assert "package 'plugin-two'" in message_text
    assert "entry point 'first'" in message_text
    assert "package 'plugin-one'" in message_text
    assert "duplicate task_type 'duplicate'" in message_text


def test_registry_rejects_conflicting_action_contract_for_same_uid() -> None:
    """Two definitions sharing a UID must use the same Goal/Feedback/Result contract."""
    first_action = _dynamic_action("contract_first")
    second_action = _dynamic_action("contract_second")
    first = _definition_class(
        task_type="first_contract",
        action_uid="shared/conflict",
        action_spec=first_action.spec,
    )
    second = _definition_class(
        task_type="second_contract",
        action_uid="shared/conflict",
        action_spec=second_action.spec,
    )
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(
            entry_points=[
                _entry("first", first, package="plugin-first"),
                _entry("second", second, package="plugin-second"),
            ]
        )

    message_text = str(captured.value)
    assert "entry point 'second'" in message_text
    assert "package 'plugin-second'" in message_text
    assert "action_uid 'shared/conflict'" in message_text
    assert "test.dynamic_contract_first.Service.Run" in message_text
    assert "test.dynamic_contract_second.Service.Run" in message_text


def test_registry_rejects_distinct_generated_classes_for_same_action_uid() -> None:
    """Same-name descriptors from separate pools cannot share one ActionClient safely."""
    first_action = _dynamic_action("duplicate_classes")
    second_action = _dynamic_action("duplicate_classes")
    assert first_action.goal_type is not second_action.goal_type
    assert first_action.spec.contract == second_action.spec.contract

    first = _definition_class(
        task_type="first_classes",
        action_uid="shared/classes",
        action_spec=first_action.spec,
    )
    second = _definition_class(
        task_type="second_classes",
        action_uid="shared/classes",
        action_spec=second_action.spec,
    )
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(
            entry_points=[
                _entry("first", first, package="plugin-first"),
                _entry("second", second, package="plugin-second"),
            ]
        )

    message_text = str(captured.value)
    assert "entry point 'second'" in message_text
    assert "package 'plugin-second'" in message_text
    assert "action_uid 'shared/classes'" in message_text
    assert "must reuse the exact generated Goal/Feedback/Result classes" in message_text


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("task_type", "", "field 'task_type' must be a non-empty string"),
        ("task_type", None, "field 'task_type' must be a non-empty string"),
        ("display_name", " ", "field 'display_name' must be a non-empty string"),
        ("description", object(), "field 'description' must be a non-empty string"),
        ("params_type", object(), "field 'params_type' must be a generated Protobuf message class"),
        ("params_type", str, "field 'params_type' must be a generated Protobuf message class"),
        (
            "params_type",
            message.Message,
            "field 'params_type' must be a generated Protobuf message class",
        ),
        ("action_uid", None, "field 'action_uid' must be a string"),
        ("action_uid", "test/*", "field 'action_uid' is invalid"),
        ("action_spec", object(), "field 'action_spec' must be a validated ActionSpec"),
    ],
)
def test_registry_rejects_invalid_declaration_fields(
    field: str,
    value: object,
    expected: str,
) -> None:
    """Every declaration field is checked before the registry becomes available."""
    definition = _definition_class()
    setattr(definition, field, value)

    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(entry_points=[_entry("invalid", definition, package="invalid-plugin")])

    message_text = str(captured.value)
    assert "entry point 'invalid'" in message_text
    assert "package 'invalid-plugin'" in message_text
    assert expected in message_text


def test_registry_rejects_message_class_without_descriptor() -> None:
    """A forged Message subclass without generated descriptor metadata fails closed."""

    class UndescribedMessage(message.Message):
        pass

    definition = _definition_class()
    cast(Any, definition).params_type = UndescribedMessage
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(
            entry_points=[_entry("undescribed", definition, package="invalid-plugin")]
        )

    assert "field 'params_type' is missing a Protobuf message descriptor" in str(captured.value)


def test_registry_rejects_missing_foreign_and_non_singular_task_headers() -> None:
    """Goals must contain one singular field of the exact public TaskHeader type."""
    cases: list[tuple[str, ActionSpec[Any, Any, Any], str]] = [
        (
            "missing",
            cast(ActionSpec[Any, Any, Any], COMPUTE_SPEC),
            "missing required TaskHeader field 'header'",
        ),
        (
            "string",
            _dynamic_action("string_header", header_kind="string").spec,
            ".header must be singular command_platform.common.v1.TaskHeader",
        ),
        (
            "repeated",
            _dynamic_action("repeated_header", header_kind="repeated").spec,
            ".header must be singular command_platform.common.v1.TaskHeader",
        ),
        (
            "foreign",
            _dynamic_action("foreign_header", header_kind="foreign").spec,
            ".header must be singular command_platform.common.v1.TaskHeader",
        ),
    ]
    for label, spec, expected in cases:
        definition = _definition_class(
            task_type=f"bad_{label}",
            action_uid=f"test/{label}",
            action_spec=spec,
        )
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(
                entry_points=[_entry(f"bad_{label}", definition, package="invalid-plugin")]
            )
        assert expected in str(captured.value)


def test_registry_rejects_action_derived_endpoints_that_conflict_with_task_control() -> None:
    """Derived Action endpoints cannot collide with the six Task Control UIDs."""
    definition = _definition_class(task_type="endpoint_conflict", action_uid="tasks")
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(entry_points=[_entry("endpoint", definition, package="invalid-plugin")])

    message_text = str(captured.value)
    assert "Action UID 'tasks' derived endpoints" in message_text
    assert "'tasks/cancel'" in message_text
    assert "'tasks/submit'" in message_text
    assert "conflict with Task Control UIDs" in message_text


def test_registry_requires_callable_synchronous_build_goal() -> None:
    """The declared construction method must be synchronous and present."""
    non_callable = _definition_class(task_type="non_callable")
    cast(Any, non_callable).build_goal = None
    with pytest.raises(TaskRegistryError, match="field 'build_goal' must be callable"):
        TaskRegistry.load(entry_points=[_entry("non_callable", non_callable)])

    asynchronous = _definition_class(task_type="asynchronous")

    async def async_build_goal(params: Any) -> Any:
        return params

    cast(Any, asynchronous).build_goal = async_build_goal
    with pytest.raises(TaskRegistryError, match="field 'build_goal' must be synchronous"):
        TaskRegistry.load(entry_points=[_entry("asynchronous", asynchronous)])


def test_registry_reports_load_construction_and_target_failures() -> None:
    """Entry-point load and construction failures identify the provider."""
    failing_load = _FakeEntryPoint(
        name="load_failure",
        value="broken.module:Plugin",
        loader=lambda: _raise_error(RuntimeError("import boom")),
        dist=_FakeDistribution("broken-package"),
    )
    with pytest.raises(TaskRegistryError) as captured_load:
        TaskRegistry.load(entry_points=[failing_load])
    load_message = str(captured_load.value)
    assert "entry point 'load_failure'" in load_message
    assert "package 'broken-package'" in load_message
    assert "failed to load: RuntimeError: import boom" in load_message

    with pytest.raises(TaskRegistryError, match="must load a TaskDefinition class"):
        TaskRegistry.load(entry_points=[_entry("not_class", object(), package="broken-package")])
    with pytest.raises(TaskRegistryError, match="must load a TaskDefinition class"):
        TaskRegistry.load(entry_points=[_entry("not_task", dict, package="broken-package")])

    class ConstructionFailure(TaskDefinition[Any, Any]):
        task_type = "construction_failure"
        display_name = "Construction failure"
        description = "Raises during construction"
        params_type = move_to_pb2.MoveToParams
        action_uid = "test/construction_failure"
        action_spec = NAVIGATE_SPEC

        def __init__(self) -> None:
            raise RuntimeError("constructor boom")

        def build_goal(self, params: Any) -> Any:
            return params

    with pytest.raises(TaskRegistryError) as captured_construction:
        TaskRegistry.load(
            entry_points=[
                _entry("construct_failure", ConstructionFailure, package="broken-package")
            ]
        )
    construction_message = str(captured_construction.value)
    assert "entry point 'construct_failure'" in construction_message
    assert "failed to construct definition: RuntimeError: constructor boom" in construction_message


def test_registry_reports_unknown_package_for_entries_without_distribution() -> None:
    """An unattached metadata entry still reports its name and value."""
    definition = _definition_class(task_type="")
    with pytest.raises(TaskRegistryError) as captured:
        TaskRegistry.load(entry_points=[_entry("orphan", definition, package=None)])
    message_text = str(captured.value)
    assert "entry point 'orphan'" in message_text
    assert "package '<unknown>'" in message_text
    assert "<unknown>:orphan" in message_text


def test_registry_rejects_entry_point_that_returns_non_instance_task() -> None:
    """A TaskDefinition subclass whose allocation returns another object fails closed."""

    class WrongAllocation(TaskDefinition[Any, Any]):
        task_type = "wrong_allocation"
        display_name = "Wrong allocation"
        description = "Returns a non-task object"
        params_type = move_to_pb2.MoveToParams
        action_uid = "test/wrong_allocation"
        action_spec = NAVIGATE_SPEC

        def __new__(cls) -> object:
            return object()

        def build_goal(self, params: Any) -> Any:
            return params

    with pytest.raises(TaskRegistryError, match="constructed object must be a TaskDefinition"):
        TaskRegistry.load(entry_points=[_entry("wrong_allocation", WrongAllocation)])
