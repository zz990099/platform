#!/usr/bin/env python3
"""Verify Phase 5 task plugin delivery in isolated plugin and host environments."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_contract_install import (  # noqa: E402
    EXPECTED_VERSION,
    FORBIDDEN_ARCHIVE_SUFFIXES,
    Artifact,
    archive_members,
    build_distributions,
    create_venv,
    find_one,
    git_source_identity,
    install_files,
    require_installed_workspace,
    require_mapping,
    require_pip_check,
    require_str,
    require_success,
    run,
    run_json_program,
    sha256_file,
    temporary_workspace,
    uninstall_distributions,
)

PLUGIN_DISTRIBUTIONS = (
    "command_platform_sdk",
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_builtin_task_contracts",
    "command_platform_task_devkit",
    "command_platform_builtin_tasks",
)
HOST_DISTRIBUTIONS = (
    *PLUGIN_DISTRIBUTIONS,
    "command_platform_runtime",
    "command_platform_task_contracts",
    "command_platform_task_control",
)
THIRD_PARTY_DISTRIBUTIONS = tuple(
    distribution
    for distribution in PLUGIN_DISTRIBUTIONS
    if distribution != "command_platform_builtin_tasks"
)
EXAMPLE_PLUGIN_DISTRIBUTION = "command_platform_example_task_plugin"
EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION = "command-platform-example-task-plugin"
REQUIRED_WHEEL_MEMBERS: dict[str, tuple[str, ...]] = {
    "command_platform_sdk": ("command_platform_sdk/py.typed",),
    "command_platform_common_contracts": (
        "command_platform/common/py.typed",
        "command_platform/common/v1/geometry_pb2.pyi",
        "command_platform/common/v1/task_pb2.pyi",
    ),
    "command_platform_device_contracts": (
        "command_platform/devices/py.typed",
        "command_platform/devices/v1/device_pb2.pyi",
        "command_platform/devices/v1/navigation_pb2.pyi",
    ),
    "command_platform_builtin_task_contracts": (
        "command_platform/builtin_tasks/py.typed",
        "command_platform/builtin_tasks/v1/move_to_pb2.pyi",
    ),
    "command_platform_task_devkit": (
        "task_devkit/py.typed",
        "task_devkit/definition.py",
    ),
    "command_platform_builtin_tasks": (
        "builtin_tasks/py.typed",
        "builtin_tasks/move_to.py",
    ),
    "command_platform_runtime": (
        "command_platform_runtime/py.typed",
        "command_platform_runtime/site_control.py",
    ),
    "command_platform_task_contracts": (
        "command_platform/tasks/py.typed",
        "command_platform/tasks/v1/bindings.py",
    ),
    "command_platform_task_control": (
        "task_control/py.typed",
        "task_control/registry.py",
    ),
}
EXPECTED_PLUGIN_ENTRY_POINTS = {
    "example_move_to": "example_task_plugin.example_move_to:ExampleMoveToTask",
    "move_to": "builtin_tasks.move_to:MoveToTask",
}

THIRD_PARTY_PROGRAM = r"""
import json
import platform
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import example_task_plugin
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from task_devkit import TaskDefinition

for forbidden in (
    "builtin_tasks",
    "task_control",
    "device_manager",
    "device_devkit",
    "resource_manager",
    "mock_adapter",
    "command_platform_action_utils",
    "command_platform.examples",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform_runtime",
    "command_platform_spatial",
):
    assert find_spec(forbidden) is None, forbidden


def site_relative(module_path):
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


entries = {
    entry.name: entry.value
    for entry in metadata.entry_points(group="command_platform.tasks")
}
assert entries == {
    "example_move_to": "example_task_plugin.example_move_to:ExampleMoveToTask"
}, entries
entry = metadata.entry_points(
    group="command_platform.tasks",
    name="example_move_to",
)
definition_class = next(iter(entry)).load()
assert issubclass(definition_class, TaskDefinition)
definition = definition_class()
params = move_to_pb2.MoveToParams(
    device_id="UAV-001",
    target=geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map2", x=10.0, y=12.0, z=0.0)
    ),
    speed_mps=1.5,
)
goal = definition.build_goal(params)
assert isinstance(goal, navigation_pb2.NavigateGoal)
assert goal.device_id == "UAV-001"
assert goal.speed_mps == 1.5
assert goal.target == params.target
assert not goal.HasField("header")

print(
    json.dumps(
        {
            "action_uid": definition.action_uid,
            "entry_points": entries,
            "goal_built": True,
            "module_origins": {
                "example_task_plugin": site_relative(
                    Path(example_task_plugin.__file__)
                ),
                "move_to_pb2": site_relative(Path(move_to_pb2.__file__)),
            },
            "python_version": platform.python_version(),
        },
        sort_keys=True,
    )
)
"""

HOST_WITHOUT_EXTERNAL_PROGRAM = r"""
import json
import platform
from importlib import metadata
from importlib.util import find_spec

import builtin_tasks
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.tasks.v1 import task_control_pb2
from task_control import TaskRegistry

assert find_spec("example_task_plugin") is None
entries = {
    entry.name: entry.value
    for entry in metadata.entry_points(group="command_platform.tasks")
}
assert entries == {
    "move_to": "builtin_tasks.move_to:MoveToTask",
}, entries
registry = TaskRegistry.load()
assert registry.task_types == ("move_to",)
assert list(registry.action_specs) == ["navigation/navigate"]
assert registry.get("example_move_to") is None
info = registry.task_type_infos()[0]
assert info.task_type == "move_to"
assert info.params_type == "command_platform.builtin_tasks.v1.MoveToParams"
assert info.feedback_type == "command_platform.devices.v1.NavigateFeedback"
assert info.result_type == "command_platform.devices.v1.NavigateResult"

print(
    json.dumps(
        {
            "entry_points": entries,
            "external_removed": True,
            "task_types": list(registry.task_types),
            "python_version": platform.python_version(),
        },
        sort_keys=True,
    )
)
"""

PLUGIN_ONLY_PROGRAM = r"""
import json
import platform
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import builtin_tasks
import command_platform_sdk
import example_task_plugin
import task_devkit
from command_platform.devices.v1 import device_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.builtin_tasks.v1 import move_to_pb2
from task_devkit import InvalidTaskParams


def site_relative(module_path):
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert task_devkit.__version__ == "0.1.0"
assert builtin_tasks.__version__ == "0.1.0"
assert example_task_plugin.__version__ == "0.1.0"
assert metadata.version("command-platform-sdk") == "0.1.0"
assert metadata.version("command-platform-common-contracts") == "0.1.0"
assert metadata.version("command-platform-device-contracts") == "0.1.0"
assert metadata.version("command-platform-builtin-task-contracts") == "0.1.0"
assert metadata.version("command-platform-task-devkit") == "0.1.0"
assert metadata.version("command-platform-builtin-tasks") == "0.1.0"
assert metadata.version("command-platform-example-task-plugin") == "0.1.0"

forbidden = ("task_control", "device_manager", "resource_manager", "mock_adapter")
core_available = {name: find_spec(name) is not None for name in forbidden}
assert not any(core_available.values()), core_available
assert find_spec("command_platform_action_utils") is None
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform.examples") is None
assert find_spec("command_platform.resources") is None
assert find_spec("command_platform_runtime") is None
assert find_spec("command_platform_spatial") is None
assert find_spec("command_platform.tasks") is None
assert find_spec("command_platform_utils") is None

entries = sorted(
    (entry.name, entry.value)
    for entry in metadata.entry_points(group="command_platform.tasks")
)
entry_points = dict(entries)
assert entry_points == {
    "example_move_to": "example_task_plugin.example_move_to:ExampleMoveToTask",
    "move_to": "builtin_tasks.move_to:MoveToTask",
}, entry_points

move_entry = metadata.entry_points(
    group="command_platform.tasks",
    name="move_to",
)
move_cls = next(iter(move_entry)).load()
assert move_cls is builtin_tasks.MoveToTask
assert move_cls.task_type == "move_to"

external_entry = metadata.entry_points(
    group="command_platform.tasks",
    name="example_move_to",
)
external_cls = next(iter(external_entry)).load()
assert external_cls is example_task_plugin.ExampleMoveToTask
assert external_cls.task_type == "example_move_to"

params = move_to_pb2.MoveToParams(
    device_id="UAV-001",
    target=geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id="map2",
            x=20.0,
            y=35.0,
            z=0.0,
        )
    ),
    speed_mps=1.0,
)


def goal_summary(task_type, task_cls):
    goal = task_cls().build_goal(params)
    assert not goal.HasField("header")
    assert goal.device_id == "UAV-001"
    assert goal.speed_mps == 1.0
    assert goal.target == params.target
    return {
        "task_type": task_type,
        "action_uid": task_cls.action_uid,
        "device_id": goal.device_id,
        "has_header": goal.HasField("header"),
        "speed_mps": goal.speed_mps,
        "target": {
            "frame_id": goal.target.local.frame_id,
            "x": goal.target.local.x,
            "y": goal.target.local.y,
            "z": goal.target.local.z,
        },
    }


try:
    builtin_tasks.MoveToTask().build_goal(
        move_to_pb2.MoveToParams(device_id="UAV-001")
    )
except InvalidTaskParams:
    invalid_target_rejected = True
else:
    raise AssertionError("move_to accepted params without target")

print(
    json.dumps(
        {
            "python_version": platform.python_version(),
            "core_available": core_available,
            "entry_points": entry_points,
            "builtin_goal": goal_summary("move_to", builtin_tasks.MoveToTask),
            "external_goal": goal_summary(
                "example_move_to",
                example_task_plugin.ExampleMoveToTask,
            ),
            "invalid_target_rejected": invalid_target_rejected,
            "module_origins": {
                "builtin_tasks": site_relative(Path(builtin_tasks.__file__)),
                "common_geometry_pb2": site_relative(Path(geometry_pb2.__file__)),
                "command_platform_sdk": site_relative(
                    Path(command_platform_sdk.__file__)
                ),
                "device_pb2": site_relative(Path(device_pb2.__file__)),
                "example_task_plugin": site_relative(
                    Path(example_task_plugin.__file__)
                ),
                "move_to_pb2": site_relative(Path(move_to_pb2.__file__)),
                "task_devkit": site_relative(Path(task_devkit.__file__)),
            },
            "versions": {
                "command-platform-builtin-tasks": metadata.version(
                    "command-platform-builtin-tasks"
                ),
                "command-platform-builtin-task-contracts": metadata.version(
                    "command-platform-builtin-task-contracts"
                ),
                "command-platform-common-contracts": metadata.version(
                    "command-platform-common-contracts"
                ),
                "command-platform-device-contracts": metadata.version(
                    "command-platform-device-contracts"
                ),
                "command-platform-example-task-plugin": metadata.version(
                    "command-platform-example-task-plugin"
                ),
                "command-platform-sdk": metadata.version("command-platform-sdk"),
                "command-platform-task-devkit": metadata.version(
                    "command-platform-task-devkit"
                ),
            },
        },
        sort_keys=True,
    )
)
"""

HOST_PROGRAM = r"""
import json
import platform
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import builtin_tasks
import command_platform_sdk
import example_task_plugin
import task_control
import task_devkit
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.tasks.v1 import task_control_pb2
from task_control import TaskRegistry


def site_relative(module_path):
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert task_control.__version__ == "0.1.0"
assert task_devkit.__version__ == "0.1.0"
assert builtin_tasks.__version__ == "0.1.0"
assert example_task_plugin.__version__ == "0.1.0"
assert metadata.version("command-platform-task-control") == "0.1.0"
assert metadata.version("command-platform-task-devkit") == "0.1.0"
assert metadata.version("command-platform-common-contracts") == "0.1.0"
assert metadata.version("command-platform-device-contracts") == "0.1.0"
assert metadata.version("command-platform-builtin-task-contracts") == "0.1.0"
assert metadata.version("command-platform-task-contracts") == "0.1.0"
assert metadata.version("command-platform-runtime") == "0.1.0"

forbidden = ("device_manager", "resource_manager", "mock_adapter")
host_core_available = {name: find_spec(name) is not None for name in forbidden}
assert not any(host_core_available.values()), host_core_available
assert find_spec("command_platform_action_utils") is None
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform.examples") is None
assert find_spec("command_platform.resources") is None
assert find_spec("command_platform_spatial") is None
assert find_spec("command_platform_utils") is None

entry_points = dict(
    sorted(
        (entry.name, entry.value)
        for entry in metadata.entry_points(group="command_platform.tasks")
    )
)
registry = TaskRegistry.load()
assert registry.task_types == ("example_move_to", "move_to")
assert set(registry.action_specs) == {"navigation/navigate"}
action_specs = {
    uid: spec.contract for uid, spec in sorted(registry.action_specs.items())
}
assert action_specs == {
    "navigation/navigate": "command_platform.devices.v1.Navigation.Navigate"
}

infos = {info.task_type: info for info in registry.task_type_infos()}
assert infos["move_to"].params_type == "command_platform.builtin_tasks.v1.MoveToParams"
assert infos["move_to"].feedback_type == "command_platform.devices.v1.NavigateFeedback"
assert infos["move_to"].result_type == "command_platform.devices.v1.NavigateResult"
assert infos["example_move_to"].params_type == "command_platform.builtin_tasks.v1.MoveToParams"

params = move_to_pb2.MoveToParams(
    device_id="UAV-002",
    target=geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id="map1",
            x=10.0,
            y=12.0,
            z=0.0,
        )
    ),
    speed_mps=1.5,
)
goals = {}
goal_objects = []
for task_type in registry.task_types:
    definition = registry.get(task_type)
    assert definition is not None
    goal = definition.build_goal(params)
    assert isinstance(goal, navigation_pb2.NavigateGoal)
    assert not goal.HasField("header")
    goal_objects.append(goal)
    goals[task_type] = {
        "device_id": goal.device_id,
        "has_header": goal.HasField("header"),
        "speed_mps": goal.speed_mps,
        "target_x": goal.target.local.x,
        "target_y": goal.target.local.y,
    }

assert goal_objects[0] is not goal_objects[1]
assert goal_objects[0].target is not goal_objects[1].target
goal_objects[0].target.local.x = 99.0
assert goal_objects[1].target.local.x == 10.0
assert params.target.local.x == 10.0

print(
    json.dumps(
        {
            "python_version": platform.python_version(),
            "core_available": host_core_available,
            "entry_points": entry_points,
            "task_types": list(registry.task_types),
            "action_specs": action_specs,
            "type_infos": {
                task_type: {
                    "display_name": info.display_name,
                    "description": info.description,
                    "params_type": info.params_type,
                    "feedback_type": info.feedback_type,
                    "result_type": info.result_type,
                }
                for task_type, info in sorted(infos.items())
            },
            "goals": goals,
            "goals_independent": True,
            "module_origins": {
                "builtin_tasks": site_relative(Path(builtin_tasks.__file__)),
                "common_geometry_pb2": site_relative(Path(geometry_pb2.__file__)),
                "command_platform_sdk": site_relative(
                    Path(command_platform_sdk.__file__)
                ),
                "device_navigation_pb2": site_relative(Path(navigation_pb2.__file__)),
                "example_task_plugin": site_relative(
                    Path(example_task_plugin.__file__)
                ),
                "move_to_pb2": site_relative(Path(move_to_pb2.__file__)),
                "task_control": site_relative(Path(task_control.__file__)),
                "task_control_pb2": site_relative(Path(task_control_pb2.__file__)),
                "task_devkit": site_relative(Path(task_devkit.__file__)),
            },
            "versions": {
                "command-platform-builtin-tasks": metadata.version(
                    "command-platform-builtin-tasks"
                ),
                "command-platform-builtin-task-contracts": metadata.version(
                    "command-platform-builtin-task-contracts"
                ),
                "command-platform-common-contracts": metadata.version(
                    "command-platform-common-contracts"
                ),
                "command-platform-device-contracts": metadata.version(
                    "command-platform-device-contracts"
                ),
                "command-platform-example-task-plugin": metadata.version(
                    "command-platform-example-task-plugin"
                ),
                "command-platform-runtime": metadata.version(
                    "command-platform-runtime"
                ),
                "command-platform-sdk": metadata.version("command-platform-sdk"),
                "command-platform-task-contracts": metadata.version(
                    "command-platform-task-contracts"
                ),
                "command-platform-task-control": metadata.version(
                    "command-platform-task-control"
                ),
                "command-platform-task-devkit": metadata.version(
                    "command-platform-task-devkit"
                ),
            },
        },
        sort_keys=True,
    )
)
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Reuse an existing directory containing workspace wheel artifacts",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized Phase 5 plugin delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def validate_wheel(path: Path, *, distribution: str) -> None:
    members = archive_members(path, "wheel")
    for required in REQUIRED_WHEEL_MEMBERS[distribution]:
        if required not in members:
            raise RuntimeError(f"{path.name} is missing required member {required}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def validate_sdist(path: Path, *, distribution: str) -> None:
    members = archive_members(path, "sdist")
    for required in REQUIRED_WHEEL_MEMBERS[distribution]:
        if not any(member.endswith(f"/src/{required}") for member in members):
            raise RuntimeError(f"{path.name} is missing required member {required}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def validate_example_wheel(path: Path) -> None:
    members = archive_members(path, "wheel")
    required = "example_task_plugin/example_move_to.py"
    if required not in members:
        raise RuntimeError(f"{path.name} is missing required member {required}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def collect_artifacts(dist_dir: Path) -> list[Artifact]:
    artifacts: list[Artifact] = []
    for distribution in HOST_DISTRIBUTIONS:
        wheel_path = find_one(
            sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}-*.whl")),
            f"{distribution} wheel in {dist_dir}",
        )
        validate_wheel(wheel_path, distribution=distribution)
        artifacts.append(
            Artifact(
                name=wheel_path.name,
                kind="wheel",
                path=wheel_path,
                sha256=sha256_file(wheel_path),
            )
        )
    return artifacts


def artifact_for(artifacts: list[Artifact], distribution: str) -> Path:
    for artifact in artifacts:
        if artifact.name.startswith(f"{distribution}-"):
            return artifact.path
    raise RuntimeError(f"missing wheel for {distribution}")


def build_example_plugin(out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    source = ROOT / "examples" / "task_control" / "example_plugin"
    result = run(
        [
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            str(out_dir),
            str(source),
        ],
        cwd=ROOT,
    )
    require_success(result, "uv build example task plugin wheel")
    wheel_path = find_one(
        sorted(out_dir.glob(f"{EXAMPLE_PLUGIN_DISTRIBUTION}-*.whl")),
        f"{EXAMPLE_PLUGIN_DISTRIBUTION} wheel in {out_dir}",
    )
    validate_example_wheel(wheel_path)
    return wheel_path


def require_site_origins(
    value: object,
    label: str,
    *,
    expected_names: set[str],
) -> dict[str, object]:
    origins = require_mapping(value, label)
    if set(origins) != expected_names:
        raise RuntimeError(
            f"{label} names are {sorted(origins)!r}, expected {sorted(expected_names)!r}"
        )
    for name, origin in origins.items():
        rendered = require_str(origin, f"{label}.{name}")
        if not rendered.startswith("site-packages/"):
            raise RuntimeError(f"{label}.{name} was not imported from site-packages")
    return origins


def validate_versions(summary: dict[str, object], *, expected: tuple[str, ...]) -> None:
    versions = require_mapping(summary.get("versions"), "versions")
    for package in expected:
        if versions.get(package) != EXPECTED_VERSION:
            raise RuntimeError(f"unexpected version for {package}: {versions.get(package)!r}")


def validate_plugin_summary(summary: dict[str, object]) -> None:
    availability = require_mapping(summary.get("core_available"), "core_available")
    for name in ("task_control", "device_manager", "resource_manager", "mock_adapter"):
        if availability.get(name) is not False:
            raise RuntimeError(f"plugin-only environment unexpectedly provides {name}")
    if summary.get("entry_points") != EXPECTED_PLUGIN_ENTRY_POINTS:
        raise RuntimeError(
            f"plugin entry points were {summary.get('entry_points')!r}, "
            f"expected {EXPECTED_PLUGIN_ENTRY_POINTS!r}"
        )
    if summary.get("invalid_target_rejected") is not True:
        raise RuntimeError("built-in move_to did not reject missing target")
    expected_goal = {
        "action_uid": "navigation/navigate",
        "device_id": "UAV-001",
        "has_header": False,
        "speed_mps": 1.0,
        "target": {"frame_id": "map2", "x": 20.0, "y": 35.0, "z": 0.0},
    }
    builtin_goal = require_mapping(summary.get("builtin_goal"), "builtin_goal")
    if builtin_goal != {"task_type": "move_to", **expected_goal}:
        raise RuntimeError(f"unexpected built-in goal summary: {builtin_goal!r}")
    external_goal = require_mapping(summary.get("external_goal"), "external_goal")
    if external_goal != {"task_type": "example_move_to", **expected_goal}:
        raise RuntimeError(f"unexpected external goal summary: {external_goal!r}")
    require_site_origins(
        summary.get("module_origins"),
        "plugin module origins",
        expected_names={
            "builtin_tasks",
            "common_geometry_pb2",
            "command_platform_sdk",
            "device_pb2",
            "example_task_plugin",
            "move_to_pb2",
            "task_devkit",
        },
    )
    validate_versions(
        summary,
        expected=(
            "command-platform-builtin-tasks",
            "command-platform-builtin-task-contracts",
            "command-platform-common-contracts",
            "command-platform-device-contracts",
            "command-platform-example-task-plugin",
            "command-platform-sdk",
            "command-platform-task-devkit",
        ),
    )


def validate_host_summary(summary: dict[str, object]) -> None:
    availability = require_mapping(summary.get("core_available"), "core_available")
    for name in ("device_manager", "resource_manager", "mock_adapter"):
        if availability.get(name) is not False:
            raise RuntimeError(f"task host environment unexpectedly provides {name}")
    if summary.get("entry_points") != EXPECTED_PLUGIN_ENTRY_POINTS:
        raise RuntimeError("host loaded unexpected task entry points")
    if summary.get("task_types") != ["example_move_to", "move_to"]:
        raise RuntimeError(f"unexpected task types: {summary.get('task_types')!r}")
    if summary.get("action_specs") != {
        "navigation/navigate": "command_platform.devices.v1.Navigation.Navigate"
    }:
        raise RuntimeError(f"unexpected action specs: {summary.get('action_specs')!r}")
    if summary.get("goals_independent") is not True:
        raise RuntimeError("parallel definitions shared mutable Goal state")

    type_infos = require_mapping(summary.get("type_infos"), "type_infos")
    for task_type in ("example_move_to", "move_to"):
        info = require_mapping(type_infos.get(task_type), f"type_infos.{task_type}")
        if info.get("params_type") != "command_platform.builtin_tasks.v1.MoveToParams":
            raise RuntimeError(f"{task_type} reported unexpected params_type")
        if info.get("feedback_type") != "command_platform.devices.v1.NavigateFeedback":
            raise RuntimeError(f"{task_type} reported unexpected feedback_type")
        if info.get("result_type") != "command_platform.devices.v1.NavigateResult":
            raise RuntimeError(f"{task_type} reported unexpected result_type")
    require_site_origins(
        summary.get("module_origins"),
        "host module origins",
        expected_names={
            "builtin_tasks",
            "common_geometry_pb2",
            "command_platform_sdk",
            "device_navigation_pb2",
            "example_task_plugin",
            "move_to_pb2",
            "task_control",
            "task_control_pb2",
            "task_devkit",
        },
    )
    validate_versions(
        summary,
        expected=(
            "command-platform-builtin-tasks",
            "command-platform-builtin-task-contracts",
            "command-platform-common-contracts",
            "command-platform-device-contracts",
            "command-platform-example-task-plugin",
            "command-platform-runtime",
            "command-platform-sdk",
            "command-platform-task-contracts",
            "command-platform-task-control",
            "command-platform-task-devkit",
        ),
    )


def run_probe(python: Path, program: str, *, cwd: Path, label: str) -> dict[str, object]:
    return run_json_program(python, program, cwd=cwd, label=label)


def main() -> int:
    args = parse_args()
    try:
        source_identity = git_source_identity(require_clean=bool(args.require_clean))
        with temporary_workspace() as temp_dir:
            temporary_root = Path(temp_dir).resolve()
            if args.dist_dir is None:
                dist_dir = temporary_root / "dist"
                build_distributions(dist_dir)
            else:
                dist_dir = args.dist_dir.expanduser().resolve()
                if not dist_dir.is_dir():
                    raise RuntimeError(f"distribution directory does not exist: {dist_dir}")

            artifacts = collect_artifacts(dist_dir)
            example_wheel = build_example_plugin(temporary_root / "example-wheel")
            artifacts.append(
                Artifact(
                    name=example_wheel.name,
                    kind="wheel",
                    path=example_wheel,
                    sha256=sha256_file(example_wheel),
                )
            )
            host_sdists: list[tuple[str, Path]] = []
            for distribution in HOST_DISTRIBUTIONS:
                sdist_path = find_one(
                    sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}.tar.gz")),
                    f"{distribution} sdist in {dist_dir}",
                )
                validate_sdist(sdist_path, distribution=distribution)
                host_sdists.append((distribution, sdist_path))

            third_party_python = create_venv(temporary_root / "third-party-venv")
            install_files(
                third_party_python,
                [example_wheel],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install third-party task plugin root",
            )
            require_installed_workspace(
                third_party_python,
                (
                    *(name.replace("_", "-") for name in THIRD_PARTY_DISTRIBUTIONS),
                    EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="third-party task plugin environment",
            )
            require_pip_check(
                third_party_python,
                cwd=temporary_root,
                label="third-party task plugin pip check",
            )
            third_party_summary = run_probe(
                third_party_python,
                THIRD_PARTY_PROGRAM,
                cwd=temporary_root,
                label="third-party task plugin Goal construction",
            )
            if (
                third_party_summary.get("goal_built") is not True
                or third_party_summary.get("action_uid") != "navigation/navigate"
            ):
                raise RuntimeError("third-party task plugin Goal probe returned unexpected data")

            plugin_python = create_venv(temporary_root / "plugin-venv")
            install_files(
                plugin_python,
                [
                    artifact_for(artifacts, "command_platform_builtin_tasks"),
                    example_wheel,
                ],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install task plugin roots with declared dependencies",
            )
            require_installed_workspace(
                plugin_python,
                (
                    *(name.replace("_", "-") for name in PLUGIN_DISTRIBUTIONS),
                    EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="task plugin environment",
            )
            require_pip_check(
                plugin_python,
                cwd=temporary_root,
                label="task plugin pip check",
            )
            plugin_summary = run_probe(
                plugin_python,
                PLUGIN_ONLY_PROGRAM,
                cwd=temporary_root,
                label="validate plugin-only task installation",
            )
            validate_plugin_summary(plugin_summary)

            host_python = create_venv(temporary_root / "host-venv")
            install_files(
                host_python,
                [
                    artifact_for(artifacts, "command_platform_task_control"),
                    artifact_for(artifacts, "command_platform_builtin_tasks"),
                    example_wheel,
                ],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install Task Control host roots with declared dependencies",
            )
            require_installed_workspace(
                host_python,
                (
                    *(name.replace("_", "-") for name in HOST_DISTRIBUTIONS),
                    EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="Task Control host environment",
            )
            require_pip_check(
                host_python,
                cwd=temporary_root,
                label="Task Control host pip check",
            )
            host_summary = run_probe(
                host_python,
                HOST_PROGRAM,
                cwd=temporary_root,
                label="validate Task Control host registry",
            )
            validate_host_summary(host_summary)

            uninstall_distributions(
                host_python,
                [EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION],
                cwd=temporary_root,
                label="remove external task plugin from host",
            )
            require_installed_workspace(
                host_python,
                tuple(name.replace("_", "-") for name in HOST_DISTRIBUTIONS),
                cwd=temporary_root,
                label="Task Control host after external plugin removal",
            )
            require_pip_check(
                host_python,
                cwd=temporary_root,
                label="Task Control host without external plugin pip check",
            )
            removal_summary = run_probe(
                host_python,
                HOST_WITHOUT_EXTERNAL_PROGRAM,
                cwd=temporary_root,
                label="Task Control host restart without external plugin",
            )
            if removal_summary.get("external_removed") is not True or removal_summary.get(
                "task_types"
            ) != ["move_to"]:
                raise RuntimeError("host did not recover cleanly after external plugin removal")

            host_sdist_python = create_venv(temporary_root / "host-sdist-venv")
            install_files(
                host_sdist_python,
                [*(sdist for _distribution, sdist in host_sdists), example_wheel],
                cwd=temporary_root,
                label="install Task Control host source distributions",
            )
            require_installed_workspace(
                host_sdist_python,
                (
                    *(name.replace("_", "-") for name in HOST_DISTRIBUTIONS),
                    EXAMPLE_PLUGIN_WORKSPACE_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="Task Control host sdist environment",
            )
            require_pip_check(
                host_sdist_python,
                cwd=temporary_root,
                label="Task Control host sdist pip check",
            )
            host_sdist_summary = run_probe(
                host_sdist_python,
                HOST_PROGRAM,
                cwd=temporary_root,
                label="validate Task Control host source distributions",
            )
            validate_host_summary(host_sdist_summary)

            host_versions = require_mapping(host_summary.get("versions"), "host versions")
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "python_version": require_str(
                    plugin_summary.get("python_version"),
                    "python_version",
                ),
                "versions": host_versions,
                "artifacts": [
                    {
                        "name": artifact.name,
                        "kind": artifact.kind,
                        "sha256": artifact.sha256,
                    }
                    for artifact in artifacts
                ],
                "sdist_artifacts": [
                    {
                        "name": sdist.name,
                        "sha256": sha256_file(sdist),
                    }
                    for _distribution, sdist in host_sdists
                ],
                "plugin_entry_points": require_mapping(
                    plugin_summary.get("entry_points"),
                    "plugin entry points",
                ),
                "module_origins": {
                    "third_party_only": require_mapping(
                        third_party_summary.get("module_origins"),
                        "third-party plugin module origins",
                    ),
                    "plugin_only": require_mapping(
                        plugin_summary.get("module_origins"),
                        "plugin module origins",
                    ),
                    "host": require_mapping(
                        host_summary.get("module_origins"),
                        "host module origins",
                    ),
                },
                "checks": {
                    "a5_12_plugin_without_core": True,
                    "a5_12_public_entry_points": True,
                    "a5_12_shared_action_contract": True,
                    "a5_12_goal_copy_isolation": True,
                    "a5_12_third_party_plugin_without_host": True,
                    "a5_12_host_remove_external_and_restart": True,
                    "metadata_dependency_closure": True,
                    "host_sdist_isolated_install": True,
                },
            }
            if args.report is not None:
                report_path = args.report.expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            print(
                "Phase 5 task plugin delivery check passed: "
                f"{len(artifacts)} wheels and {len(host_sdists)} sdists, "
                "third-party construction, plugin/host isolation, external removal, "
                "shared Action contract, and TaskRegistry discovery."
            )
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
