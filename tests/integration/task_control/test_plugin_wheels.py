"""External task-plugin wheel discovery and startup-failure tests."""

from __future__ import annotations

import base64
import hashlib
import importlib
import shutil
import sys
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Literal

import pytest
from google.protobuf import descriptor_pb2

from command_platform_sdk.platform.contract.v1 import options_pb2
from task_control import TASK_PLUGIN_GROUP, TaskRegistry, TaskRegistryError

pytestmark = pytest.mark.integration

_PUBLIC_DEPENDENCIES = (
    "command-platform-builtin-task-contracts==0.1.0",
    "command-platform-device-contracts==0.1.0",
    "command-platform-sdk==0.1.0",
    "command-platform-task-devkit==0.1.0",
)


@dataclass(frozen=True, slots=True)
class _EmbeddedAction:
    """Files needed to build one ActionSpec inside an imported wheel module."""

    serialized_files: tuple[bytes, ...]
    package: str
    service_full_name: str
    goal_full_name: str
    feedback_full_name: str
    result_full_name: str


def _embedded_action(
    package_suffix: str,
    *,
    header_kind: Literal["valid", "string"] = "valid",
) -> _EmbeddedAction:
    files: list[bytes] = [
        descriptor_pb2.DESCRIPTOR.serialized_pb,
        options_pb2.DESCRIPTOR.serialized_pb,
    ]
    package = f"external_contract_{package_suffix}"

    if header_kind == "valid":
        header_file = descriptor_pb2.FileDescriptorProto()
        header_file.name = f"external_header_{package_suffix}.proto"
        header_file.package = "command_platform.common.v1"
        header_file.syntax = "proto3"
        header_message = header_file.message_type.add()
        header_message.name = "TaskHeader"
        task_id = header_message.field.add()
        task_id.name = "task_id"
        task_id.number = 1
        task_id.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        task_id.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING
        files.append(header_file.SerializeToString())

    action_file = descriptor_pb2.FileDescriptorProto()
    action_file.name = f"external_action_{package_suffix}.proto"
    action_file.package = package
    action_file.syntax = "proto3"
    action_file.dependency.append("command_platform_sdk/platform/contract/v1/options.proto")
    if header_kind == "valid":
        action_file.dependency.append(f"external_header_{package_suffix}.proto")

    goal = action_file.message_type.add()
    goal.name = "Goal"
    header = goal.field.add()
    header.name = "header"
    header.number = 1
    header.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    if header_kind == "valid":
        header.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
        header.type_name = ".command_platform.common.v1.TaskHeader"
    else:
        header.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    action_file.message_type.add().name = "Feedback"
    action_file.message_type.add().name = "Result"
    service = action_file.service.add()
    service.name = "Service"
    method = service.method.add()
    method.name = "Run"
    method.input_type = f".{package}.Goal"
    method.output_type = f".{package}.Result"
    method_options = descriptor_pb2.MethodOptions()
    # The generated extension handle works at runtime but its stub uses a generic descriptor.
    method_options.Extensions[options_pb2.action].feedback_type = f".{package}.Feedback"  # pyright: ignore[reportArgumentType]
    method.options.CopyFrom(method_options)
    files.append(action_file.SerializeToString())
    return _EmbeddedAction(
        serialized_files=tuple(files),
        package=package,
        service_full_name=f"{package}.Service",
        goal_full_name=f"{package}.Goal",
        feedback_full_name=f"{package}.Feedback",
        result_full_name=f"{package}.Result",
    )


def _dynamic_action_source(
    action: _EmbeddedAction,
    *,
    class_name: str,
    task_type: str,
    action_uid: str,
) -> str:
    serialized = ", ".join(repr(blob) for blob in action.serialized_files)
    return f"""\
from google.protobuf import descriptor_pool, message_factory
from command_platform_sdk import ActionSpec
from task_devkit import TaskDefinition

_POOL = descriptor_pool.DescriptorPool()
for _blob in ({serialized},):
    _POOL.AddSerializedFile(_blob)
_GOAL = message_factory.GetMessageClass(_POOL.FindMessageTypeByName({action.goal_full_name!r}))
_FEEDBACK = message_factory.GetMessageClass(
    _POOL.FindMessageTypeByName({action.feedback_full_name!r})
)
_RESULT = message_factory.GetMessageClass(
    _POOL.FindMessageTypeByName({action.result_full_name!r})
)
_SPEC = ActionSpec(
    _POOL.FindServiceByName({action.service_full_name!r}).methods_by_name["Run"],
    _GOAL,
    _FEEDBACK,
    _RESULT,
)


class {class_name}(TaskDefinition):
    task_type = {task_type!r}
    display_name = "External dynamic task"
    description = "External dynamic task"
    params_type = _GOAL
    action_uid = {action_uid!r}
    action_spec = _SPEC

    def build_goal(self, params):
        return _GOAL()
"""


def _build_wheel(
    root: Path,
    *,
    distribution: str,
    package: str,
    source: str,
    entry_points: tuple[tuple[str, str], ...],
) -> tuple[Path, Path]:
    normalized_distribution = distribution.replace("-", "_")
    dist_info = f"{normalized_distribution}-0.1.0.dist-info"
    module_path = f"{package.replace('.', '/')}/__init__.py"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {distribution}",
        "Version: 0.1.0",
        "Requires-Python: >=3.12,<3.13",
        *(f"Requires-Dist: {dependency}" for dependency in _PUBLIC_DEPENDENCIES),
    ]
    entry_point_lines = [
        f"[{TASK_PLUGIN_GROUP}]",
        *(f"{name} = {value}" for name, value in entry_points),
    ]
    files: dict[str, bytes] = {
        module_path: source.encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(metadata_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": (
            b"Wheel-Version: 1.0\n"
            b"Generator: command-platform-test\n"
            b"Root-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        ),
        f"{dist_info}/entry_points.txt": ("\n".join(entry_point_lines) + "\n").encode("utf-8"),
    }
    record_lines: list[str] = []
    for member, content in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
        record_lines.append(f"{member},sha256={digest.decode('ascii')},{len(content)}")
    record_name = f"{dist_info}/RECORD"
    files[record_name] = ("\n".join(record_lines) + f"\n{record_name},,\n").encode("utf-8")

    wheel_path = root / f"{normalized_distribution}-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for member, content in sorted(files.items()):
            archive.writestr(member, content)

    site_root = root / f"{distribution}-site"
    with zipfile.ZipFile(wheel_path) as archive:
        archive.extractall(site_root)
    return wheel_path, site_root


def _entry_points(site_root: Path, distribution: str) -> tuple[metadata.EntryPoint, ...]:
    matches = [
        found
        for found in metadata.distributions(path=[str(site_root)])
        if found.name == distribution
    ]
    assert len(matches) == 1
    return tuple(matches[0].entry_points.select(group=TASK_PLUGIN_GROUP))


@contextmanager
def _wheel_on_path(site_root: Path) -> Generator[None]:
    site_text = str(site_root)
    sys.path.insert(0, site_text)
    importlib.invalidate_caches()
    try:
        yield
    finally:
        sys.path.remove(site_text)
        importlib.invalidate_caches()


_NAVIGATE_IMPORTS = """\
from command_platform.devices.v1 import navigation_pb2
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform_sdk import ActionSpec
from task_devkit import TaskDefinition

_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC = ActionSpec(
    _SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
"""


def test_external_wheel_duplicate_task_type_fails_with_provider_details(
    tmp_path: Path,
) -> None:
    """A wheel with two definitions for one task_type is rejected at startup."""
    source = (
        _NAVIGATE_IMPORTS
        + """

class First(TaskDefinition):
    task_type = "duplicate_external"
    display_name = "First"
    description = "First duplicate"
    params_type = move_to_pb2.MoveToParams
    action_uid = "external/first"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params):
        return navigation_pb2.NavigateGoal(device_id=params.device_id)


class Second(TaskDefinition):
    task_type = "duplicate_external"
    display_name = "Second"
    description = "Second duplicate"
    params_type = move_to_pb2.MoveToParams
    action_uid = "external/second"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params):
        return navigation_pb2.NavigateGoal(device_id=params.device_id)
"""
    )
    _, site_root = _build_wheel(
        tmp_path,
        distribution="external-duplicate-plugin",
        package="external_duplicate_plugin",
        source=source,
        entry_points=(
            ("first", "external_duplicate_plugin:First"),
            ("second", "external_duplicate_plugin:Second"),
        ),
    )
    with _wheel_on_path(site_root):
        entries = _entry_points(site_root, "external-duplicate-plugin")
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(entry_points=entries)

    message_text = str(captured.value)
    assert "entry point 'second'" in message_text
    assert "package 'external-duplicate-plugin'" in message_text
    assert "duplicate task_type 'duplicate_external'" in message_text


def test_external_wheel_missing_task_header_fails_startup(
    tmp_path: Path,
) -> None:
    """An external Goal without the standard TaskHeader field is rejected."""
    source = """\
from command_platform.examples.v1 import compute_pb2
from command_platform_sdk import ActionSpec
from task_devkit import TaskDefinition

_SERVICE = compute_pb2.DESCRIPTOR.services_by_name["Calculator"]
COMPUTE_SPEC = ActionSpec(
    _SERVICE.methods_by_name["Compute"],
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)


class MissingHeader(TaskDefinition):
    task_type = "external_missing_header"
    display_name = "Missing header"
    description = "Missing TaskHeader"
    params_type = compute_pb2.ComputeGoal
    action_uid = "external/missing_header"
    action_spec = COMPUTE_SPEC

    def build_goal(self, params):
        return compute_pb2.ComputeGoal(steps=params.steps)
"""
    _, site_root = _build_wheel(
        tmp_path,
        distribution="external-header-plugin",
        package="external_header_plugin",
        source=source,
        entry_points=(("missing_header", "external_header_plugin:MissingHeader"),),
    )
    with _wheel_on_path(site_root):
        entries = _entry_points(site_root, "external-header-plugin")
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(entry_points=entries)

    message_text = str(captured.value)
    assert "entry point 'missing_header'" in message_text
    assert "package 'external-header-plugin'" in message_text
    assert "is missing required TaskHeader field 'header'" in message_text


def test_external_wheel_wrong_header_field_type_fails_startup(
    tmp_path: Path,
) -> None:
    """A field merely named header is insufficient when its type is not TaskHeader."""
    action = _embedded_action("wrong_header", header_kind="string")
    source = _dynamic_action_source(
        action,
        class_name="WrongHeaderTask",
        task_type="external_wrong_header",
        action_uid="external/wrong_header",
    )
    _, site_root = _build_wheel(
        tmp_path,
        distribution="external-wrong-header-plugin",
        package="external_wrong_header_plugin",
        source=source,
        entry_points=(("wrong_header", "external_wrong_header_plugin:WrongHeaderTask"),),
    )
    with _wheel_on_path(site_root):
        entries = _entry_points(site_root, "external-wrong-header-plugin")
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(entry_points=entries)

    message_text = str(captured.value)
    assert "entry point 'wrong_header'" in message_text
    assert "package 'external-wrong-header-plugin'" in message_text
    assert ".header must be singular command_platform.common.v1.TaskHeader" in message_text


def test_external_wheel_action_contract_conflict_fails_startup(
    tmp_path: Path,
) -> None:
    """Two external definitions sharing a UID with different contracts are rejected."""
    dynamic_action = _embedded_action("conflict", header_kind="valid")
    dynamic_source = _dynamic_action_source(
        dynamic_action,
        class_name="DynamicTask",
        task_type="external_dynamic",
        action_uid="external/shared",
    )
    source = (
        _NAVIGATE_IMPORTS
        + "\n"
        + dynamic_source
        + """


class NavigationTask(TaskDefinition):
    task_type = "external_navigation"
    display_name = "Navigation"
    description = "Navigation task"
    params_type = move_to_pb2.MoveToParams
    action_uid = "external/shared"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params):
        return navigation_pb2.NavigateGoal(device_id=params.device_id)
"""
    )
    _, site_root = _build_wheel(
        tmp_path,
        distribution="external-contract-plugin",
        package="external_contract_plugin",
        source=source,
        entry_points=(
            ("dynamic", "external_contract_plugin:DynamicTask"),
            ("navigation", "external_contract_plugin:NavigationTask"),
        ),
    )
    with _wheel_on_path(site_root):
        entries = _entry_points(site_root, "external-contract-plugin")
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(entry_points=entries)

    message_text = str(captured.value)
    assert "entry point 'navigation'" in message_text
    assert "package 'external-contract-plugin'" in message_text
    assert "action_uid 'external/shared'" in message_text
    assert "conflicts with" in message_text


def test_external_wheel_constructor_failure_fails_startup(
    tmp_path: Path,
) -> None:
    """An entry point class that cannot be constructed reports its provider."""
    source = (
        _NAVIGATE_IMPORTS
        + """

class ConstructionFailure(TaskDefinition):
    task_type = "external_construction_failure"
    display_name = "Construction failure"
    description = "Fails during construction"
    params_type = move_to_pb2.MoveToParams
    action_uid = "external/construction_failure"
    action_spec = NAVIGATE_SPEC

    def __init__(self):
        raise RuntimeError("external constructor failure")

    def build_goal(self, params):
        return navigation_pb2.NavigateGoal(device_id=params.device_id)
"""
    )
    _, site_root = _build_wheel(
        tmp_path,
        distribution="external-construction-plugin",
        package="external_construction_plugin",
        source=source,
        entry_points=(
            (
                "construction_failure",
                "external_construction_plugin:ConstructionFailure",
            ),
        ),
    )
    with _wheel_on_path(site_root):
        entries = _entry_points(site_root, "external-construction-plugin")
        with pytest.raises(TaskRegistryError) as captured:
            TaskRegistry.load(entry_points=entries)

    message_text = str(captured.value)
    assert "entry point 'construction_failure'" in message_text
    assert "package 'external-construction-plugin'" in message_text
    assert "failed to construct definition: RuntimeError: external constructor failure" in (
        message_text
    )


def test_external_wheel_has_public_dependencies_and_is_removable(
    tmp_path: Path,
) -> None:
    """An external wheel shares the built-in Action UID, then disappears cleanly."""
    source = (
        _NAVIGATE_IMPORTS
        + """

class ExternalMoveTo(TaskDefinition):
    task_type = "external_move_to"
    display_name = "External move"
    description = "External test task"
    params_type = move_to_pb2.MoveToParams
    action_uid = "navigation/navigate"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params):
        return navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
"""
    )
    wheel_path, site_root = _build_wheel(
        tmp_path,
        distribution="external-removable-plugin",
        package="external_removable_plugin",
        source=source,
        entry_points=(("external_move_to", "external_removable_plugin:ExternalMoveTo"),),
    )
    with zipfile.ZipFile(wheel_path) as archive:
        metadata_member = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata_text = archive.read(metadata_member).decode("utf-8")
    assert "Requires-Dist: command-platform-task-devkit==0.1.0" in metadata_text
    assert "command-platform-task-control" not in metadata_text

    sys.path.insert(0, str(site_root))
    try:
        importlib.invalidate_caches()
        both_registry = TaskRegistry.load()
        assert both_registry.task_types == ("external_move_to", "move_to")
        assert list(both_registry.action_specs) == ["navigation/navigate"]
        assert both_registry.get("external_move_to") is not None
        assert both_registry.get("move_to") is not None
    finally:
        sys.path.remove(str(site_root))
        shutil.rmtree(site_root)
        sys.modules.pop("external_removable_plugin", None)
        importlib.invalidate_caches()

    builtin_registry = TaskRegistry.load()
    assert builtin_registry.task_types == ("move_to",)
    assert builtin_registry.get("external_move_to") is None
