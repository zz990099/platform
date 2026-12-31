#!/usr/bin/env python3
"""Verify domain contract and utility wheel/sdist delivery in isolated environments."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from contextlib import AbstractContextManager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from tests.support.router import RouterEndpoint

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_VERSION = "0.1.0"
PACKAGE_DISTRIBUTIONS = (
    "command_platform_sdk",
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_resource_contracts",
    "command_platform_task_contracts",
    "command_platform_builtin_task_contracts",
    "command_platform_example_contracts",
    "command_platform_action_utils",
    "command_platform_spatial",
)
REQUIRED_ARCHIVE_MEMBERS: dict[str, tuple[str, ...]] = {
    "command_platform_sdk": (
        "command_platform_sdk/py.typed",
        "command_platform_sdk/platform/contract/v1/action_pb2.pyi",
        "command_platform_sdk/platform/contract/v1/error_pb2.pyi",
        "command_platform_sdk/platform/contract/v1/options_pb2.pyi",
    ),
    "command_platform_common_contracts": (
        "command_platform/common/py.typed",
        "command_platform/common/v1/geometry_pb2.pyi",
        "command_platform/common/v1/task_pb2.pyi",
    ),
    "command_platform_device_contracts": (
        "command_platform/devices/py.typed",
        "command_platform/devices/v1/device_pb2.pyi",
        "command_platform/devices/v1/navigation_pb2.pyi",
        "command_platform/devices/v1/bindings.py",
    ),
    "command_platform_resource_contracts": (
        "command_platform/resources/py.typed",
        "command_platform/resources/v1/resource_pb2.pyi",
        "command_platform/resources/v1/bindings.py",
    ),
    "command_platform_task_contracts": (
        "command_platform/tasks/py.typed",
        "command_platform/tasks/v1/task_control_pb2.pyi",
        "command_platform/tasks/v1/task_pb2.pyi",
        "command_platform/tasks/v1/bindings.py",
    ),
    "command_platform_builtin_task_contracts": (
        "command_platform/builtin_tasks/py.typed",
        "command_platform/builtin_tasks/v1/move_to_pb2.pyi",
    ),
    "command_platform_example_contracts": (
        "command_platform/examples/py.typed",
        "command_platform/examples/v1/compute_pb2.pyi",
        "command_platform/examples/v1/ping_pb2.pyi",
        "command_platform/examples/v1/telemetry_pb2.pyi",
    ),
    "command_platform_action_utils": (
        "command_platform_action_utils/py.typed",
        "command_platform_action_utils/preemption.py",
        "command_platform_action_utils/simple_action_server.py",
    ),
    "command_platform_spatial": (
        "command_platform_spatial/py.typed",
        "command_platform_spatial/spatial.py",
    ),
}
REQUIRED_SDIST_PROTO_MEMBERS: dict[str, tuple[str, ...]] = {
    "command_platform_sdk": (
        "command_platform_sdk/platform/contract/v1/action.proto",
        "command_platform_sdk/platform/contract/v1/error.proto",
        "command_platform_sdk/platform/contract/v1/options.proto",
    ),
    "command_platform_common_contracts": (
        "command_platform/common/v1/geometry.proto",
        "command_platform/common/v1/task.proto",
    ),
    "command_platform_device_contracts": (
        "command_platform/devices/v1/device.proto",
        "command_platform/devices/v1/navigation.proto",
    ),
    "command_platform_resource_contracts": ("command_platform/resources/v1/resource.proto",),
    "command_platform_task_contracts": (
        "command_platform/tasks/v1/task.proto",
        "command_platform/tasks/v1/task_control.proto",
    ),
    "command_platform_builtin_task_contracts": ("command_platform/builtin_tasks/v1/move_to.proto",),
    "command_platform_example_contracts": (
        "command_platform/examples/v1/compute.proto",
        "command_platform/examples/v1/ping.proto",
        "command_platform/examples/v1/telemetry.proto",
    ),
    "command_platform_action_utils": (),
    "command_platform_spatial": (),
}
CONTRACT_DOMAINS: dict[str, str] = {
    "command_platform_common_contracts": "common",
    "command_platform_device_contracts": "devices",
    "command_platform_resource_contracts": "resources",
    "command_platform_task_contracts": "tasks",
    "command_platform_builtin_task_contracts": "builtin_tasks",
    "command_platform_example_contracts": "examples",
}
FORBIDDEN_ARCHIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

EXAMPLES_PROGRAM = """\
import json
import platform
import sys
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import command_platform.examples
import command_platform_sdk
from command_platform.examples.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import ActionSpec, Node, ServiceSpec
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2


def site_relative(module_path: Path) -> str:
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert version("command-platform-sdk") == "0.1.0"
assert version("command-platform-example-contracts") == "0.1.0"
assert set(requires("command-platform-example-contracts") or []) == {
    "command-platform-sdk==0.1.0",
    "protobuf==7.37.1",
}
assert version("eclipse-zenoh") == "1.10.2"
assert version("protobuf") == "7.37.1"
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform_utils") is None
for absent in (
    "command_platform.common",
    "command_platform.devices",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform.builtin_tasks",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_manager",
    "resource_manager",
    "task_control",
    "web_gateway",
):
    assert find_spec(absent) is None, absent

namespace_spec = find_spec("command_platform")
assert namespace_spec is not None
assert namespace_spec.origin is None
examples_root = Path(command_platform.examples.__file__).resolve().parent
assert (examples_root / "py.typed").is_file()
assert not (examples_root.parent / "py.typed").exists()
assert not (examples_root.parent / "__init__.py").exists()
assert "site-packages" in Path(command_platform_sdk.__file__).resolve().parts

compute_method = (
    compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
)
action_spec = ActionSpec(
    compute_method,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)
assert action_spec.contract == "command_platform.examples.v1.Calculator.Compute"

ping_method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
ping_spec: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    ping_method,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
assert ping_spec.contract == "command_platform.examples.v1.Calculator.Ping"
assert Node.__module__ == "command_platform_sdk.node"
assert action_pb2.GoalStatus.GOAL_STATUS_SUCCEEDED
assert error_pb2.ErrorCode.ERROR_CODE_BUSY

telemetry = telemetry_pb2.Telemetry(source_id="wheel-check", value=1.5, sequence=2)
assert telemetry_pb2.Telemetry.FromString(telemetry.SerializeToString()) == telemetry

for entry in sys.path:
    normalized = entry.replace("\\\\", "/")
    assert not normalized.endswith(
        (
            "/middleware/sdk/src",
            "/middleware/utils/src",
            "/examples/phase1/contracts/src",
        )
    )

print(
    json.dumps(
        {
            "module_origins": {
                "command_platform.examples": site_relative(
                    Path(command_platform.examples.__file__)
                ),
                "command_platform_sdk": site_relative(
                    Path(command_platform_sdk.__file__)
                ),
                "compute_pb2": site_relative(Path(compute_pb2.__file__)),
            },
            "python_version": platform.python_version(),
            "versions": {
                "command-platform-example-contracts": version(
                    "command-platform-example-contracts"
                ),
                "command-platform-sdk": version("command-platform-sdk"),
                "eclipse-zenoh": version("eclipse-zenoh"),
                "protobuf": version("protobuf"),
            },
        },
        sort_keys=True,
    )
)
"""

ACTION_UTILS_PROGRAM = """\
import json
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import command_platform_action_utils
import command_platform_sdk
from command_platform_action_utils import SimpleActionServer
from command_platform_action_utils.preemption import evaluate_preemption


def site_relative(module_path: Path) -> str:
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert version("command-platform-sdk") == "0.1.0"
assert version("command-platform-action-utils") == "0.1.0"
assert requires("command-platform-action-utils") == ["command-platform-sdk==0.1.0"]
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform_runtime") is None
assert find_spec("command_platform_spatial") is None
assert find_spec("command_platform_utils") is None
assert find_spec("yaml") is None
assert SimpleActionServer.__module__ == "command_platform_action_utils.simple_action_server"
assert evaluate_preemption(None, None, None) is False

action_utils_root = Path(command_platform_action_utils.__file__).resolve().parent
assert "site-packages" in action_utils_root.parts
assert (action_utils_root / "py.typed").is_file()
assert "site-packages" in Path(command_platform_sdk.__file__).resolve().parts

print(
    json.dumps(
        {
            "module_origins": {
                "command_platform_action_utils": site_relative(
                    Path(command_platform_action_utils.__file__)
                ),
                "command_platform_sdk": site_relative(
                    Path(command_platform_sdk.__file__)
                ),
            },
            "versions": {
                "command-platform-action-utils": version(
                    "command-platform-action-utils"
                ),
                "command-platform-sdk": version("command-platform-sdk"),
            },
        },
        sort_keys=True,
    )
)
"""

ALL_CONTRACTS_PROGRAM = """\
import json
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import command_platform.builtin_tasks
import command_platform.common
import command_platform.devices
import command_platform.resources
import command_platform.tasks
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import bindings as device_bindings, device_pb2, navigation_pb2
from command_platform.resources.v1 import bindings as resource_bindings, resource_pb2
from command_platform.tasks.v1 import (
    bindings as task_bindings,
    task_control_pb2,
    task_pb2 as task_contract_pb2,
)
from command_platform_sdk import ActionSpec, Node, ServiceSpec


def site_relative(module_path: Path) -> str:
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


expected_versions = {
    "command-platform-common-contracts": "0.1.0",
    "command-platform-device-contracts": "0.1.0",
    "command-platform-resource-contracts": "0.1.0",
    "command-platform-task-contracts": "0.1.0",
    "command-platform-builtin-task-contracts": "0.1.0",
    "command-platform-sdk": "0.1.0",
}
for package_name, expected in expected_versions.items():
    assert version(package_name) == expected, package_name

expected_requires = {
    "command-platform-common-contracts": {"protobuf==7.37.1"},
    "command-platform-device-contracts": {
        "command-platform-common-contracts==0.1.0",
        "command-platform-sdk==0.1.0",
        "protobuf==7.37.1",
    },
    "command-platform-resource-contracts": {
        "command-platform-sdk==0.1.0",
        "protobuf==7.37.1",
    },
    "command-platform-task-contracts": {
        "command-platform-sdk==0.1.0",
        "protobuf==7.37.1",
    },
    "command-platform-builtin-task-contracts": {
        "command-platform-common-contracts==0.1.0",
        "protobuf==7.37.1",
    },
}
for package_name, expected in expected_requires.items():
    assert set(requires(package_name) or []) == expected, package_name
assert version("protobuf") == "7.37.1"
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform_utils") is None
assert find_spec("command_platform.contracts") is None
for absent in (
    "command_platform.examples",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "web_gateway",
    "builtin_tasks",
):
    assert find_spec(absent) is None, absent

roots = (
    command_platform.common,
    command_platform.devices,
    command_platform.resources,
    command_platform.tasks,
    command_platform.builtin_tasks,
)
for package in roots:
    package_root = Path(package.__file__).resolve().parent
    assert "site-packages" in package_root.parts
    assert (package_root / "py.typed").is_file()
    assert not (package_root.parent / "__init__.py").exists()
    assert not (package_root.parent / "py.typed").exists()

navigate_method = (
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"]
)
navigate_spec = ActionSpec(
    navigate_method,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
assert navigate_spec.contract == "command_platform.devices.v1.Navigation.Navigate"

list_method = (
    device_pb2.DESCRIPTOR.services_by_name["DeviceCatalog"].methods_by_name["ListDevices"]
)
list_spec = ServiceSpec(
    list_method,
    device_pb2.ListDevicesRequest,
    device_pb2.ListDevicesReply,
)
assert list_spec.contract == "command_platform.devices.v1.DeviceCatalog.ListDevices"
assert device_bindings.DEVICE_CATALOG_SERVICE_BINDINGS.state_uid == "devices/state"
assert resource_bindings.RESOURCE_SERVICE_BINDINGS.acquire.spec.contract == (
    "command_platform.resources.v1.ResourceService.Acquire"
)
assert task_bindings.TASK_CONTROL_SERVICE_BINDINGS.list_types.spec.contract == (
    "command_platform.tasks.v1.TaskControlService.ListTaskTypes"
)

position = geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=3.0)
assert geometry_pb2.LocalPosition.FromString(position.SerializeToString()) == position
assert task_pb2.TaskHeader(task_id="wheel-check").task_id == "wheel-check"
assert task_contract_pb2.TaskSummary.STATUS_FIELD_NUMBER == 3
assert task_control_pb2.ListTasksRequest.LIMIT_FIELD_NUMBER == 3
assert move_to_pb2.MoveToParams.SPEED_MPS_FIELD_NUMBER == 3
assert move_to_pb2.MoveToParams.DESCRIPTOR.full_name == (
    "command_platform.builtin_tasks.v1.MoveToParams"
)
assert resource_pb2.GetResponse.Status.STATUS_OCCUPIED == 2
assert Node.__module__ == "command_platform_sdk.node"

print(
    json.dumps(
        {
            "module_origins": {
                "common_geometry": site_relative(Path(geometry_pb2.__file__)),
                "device_bindings": site_relative(Path(device_bindings.__file__)),
                "device_pb2": site_relative(Path(device_pb2.__file__)),
                "move_to_pb2": site_relative(Path(move_to_pb2.__file__)),
                "resource_bindings": site_relative(Path(resource_bindings.__file__)),
                "task_bindings": site_relative(Path(task_bindings.__file__)),
            },
            "versions": {name: version(name) for name in expected_versions},
        },
        sort_keys=True,
    )
)
"""


SPATIAL_PROGRAM = """\
import json
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import command_platform.common
import command_platform_spatial
from command_platform.common.v1 import geometry_pb2
from command_platform_spatial import FrameConfigError, FrameGraph, InvalidPositionError


def site_relative(module_path: Path) -> str:
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert version("command-platform-common-contracts") == "0.1.0"
assert version("command-platform-spatial") == "0.1.0"
assert set(requires("command-platform-spatial") or []) == {
    "command-platform-common-contracts==0.1.0",
    "pyyaml==6.0.3",
}
assert set(requires("command-platform-common-contracts") or []) == {"protobuf==7.37.1"}
for absent in (
    "command_platform_sdk",
    "command_platform.devices",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform.builtin_tasks",
    "command_platform.examples",
    "command_platform_action_utils",
    "command_platform_contracts",
    "command_platform_runtime",
    "command_platform_utils",
    "device_manager",
    "resource_manager",
    "task_control",
    "web_gateway",
):
    assert find_spec(absent) is None, absent

graph = FrameGraph.from_mapping(
    {
        "default_frame": "map1",
        "transforms": [
            {
                "parent": "map1",
                "child": "map2",
                "translation": {"x": 10.0, "y": 0.0, "z": 0.0},
                "rotation_rpy_deg": {"roll": 0.0, "pitch": 0.0, "yaw": 90.0},
            }
        ],
    }
)
position = geometry_pb2.LocalPosition(frame_id="map2", x=1.0, y=0.0, z=0.0)
transformed = graph.transform_position(position, "map1")
assert transformed.frame_id == "map1"
assert abs(transformed.x - 10.0) < 1e-9
assert abs(transformed.y - 1.0) < 1e-9
assert abs(transformed.z) < 1e-9

try:
    FrameGraph.from_mapping(
        {
            "default_frame": "map1",
            "transforms": [{"parent": "map1", "child": "map1"}],
        }
    )
except FrameConfigError:
    pass
else:
    raise AssertionError("invalid frame graph was accepted")

bad_position = geometry_pb2.LocalPosition(frame_id="map2", x=float("nan"), y=0.0, z=0.0)
try:
    graph.transform_position(bad_position, "map1")
except InvalidPositionError:
    pass
else:
    raise AssertionError("non-finite position was accepted")

spatial_root = Path(command_platform_spatial.__file__).resolve().parent
assert "site-packages" in spatial_root.parts
assert (spatial_root / "py.typed").is_file()
common_root = Path(command_platform.common.__file__).resolve().parent
assert (common_root / "py.typed").is_file()
assert not (common_root.parent / "__init__.py").exists()
assert not (common_root.parent / "py.typed").exists()
assert "site-packages" in Path(geometry_pb2.__file__).resolve().parts

print(
    json.dumps(
        {
            "module_origins": {
                "command_platform.common": site_relative(
                    Path(command_platform.common.__file__)
                ),
                "command_platform_spatial": site_relative(
                    Path(command_platform_spatial.__file__)
                ),
                "geometry_pb2": site_relative(Path(geometry_pb2.__file__)),
            },
            "versions": {
                "command-platform-common-contracts": version(
                    "command-platform-common-contracts"
                ),
                "command-platform-spatial": version("command-platform-spatial"),
            },
        },
        sort_keys=True,
    )
)
"""

SDIST_PROGRAM = """\
import json
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import command_platform.builtin_tasks
import command_platform.common
import command_platform.devices
import command_platform.examples
import command_platform.resources
import command_platform.tasks
import command_platform_action_utils
import command_platform_sdk
import command_platform_spatial
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.examples.v1 import compute_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2


def site_relative(module_path: Path) -> str:
    resolved = module_path.resolve()
    parts = resolved.parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


expected_versions = {
    "command-platform-sdk": "0.1.0",
    "command-platform-common-contracts": "0.1.0",
    "command-platform-device-contracts": "0.1.0",
    "command-platform-resource-contracts": "0.1.0",
    "command-platform-task-contracts": "0.1.0",
    "command-platform-builtin-task-contracts": "0.1.0",
    "command-platform-example-contracts": "0.1.0",
    "command-platform-action-utils": "0.1.0",
    "command-platform-spatial": "0.1.0",
}
for package_name, expected in expected_versions.items():
    assert version(package_name) == expected, package_name
assert find_spec("command_platform_contracts") is None
assert find_spec("command_platform_utils") is None
assert find_spec("command_platform.contracts") is None
assert command_platform_action_utils.SimpleActionServer.__name__ == "SimpleActionServer"
assert command_platform_spatial.FrameGraph.__name__ == "FrameGraph"
assert geometry_pb2.LocalPosition(frame_id="map1").frame_id == "map1"
assert device_pb2.DeviceInfo(device_id="UAV-001").device_id == "UAV-001"
assert resource_pb2.ResourceKey(resource_id="bus").resource_id == "bus"
assert task_control_pb2.ListTasksRequest(limit=1).limit == 1
assert move_to_pb2.MoveToParams(device_id="UAV-001").device_id == "UAV-001"
assert compute_pb2.ComputeGoal(steps=1).steps == 1

print(
    json.dumps(
        {
            "module_origins": {
                "command_platform_action_utils": site_relative(
                    Path(command_platform_action_utils.__file__)
                ),
                "command_platform_sdk": site_relative(
                    Path(command_platform_sdk.__file__)
                ),
                "command_platform_spatial": site_relative(
                    Path(command_platform_spatial.__file__)
                ),
                "common_geometry": site_relative(Path(geometry_pb2.__file__)),
                "device_pb2": site_relative(Path(device_pb2.__file__)),
                "example_compute": site_relative(Path(compute_pb2.__file__)),
            },
            "versions": {name: version(name) for name in expected_versions},
        },
        sort_keys=True,
    )
)
"""


@dataclass(frozen=True, slots=True)
class Artifact:
    """One built distribution with its digest and archive kind."""

    name: str
    kind: Literal["wheel", "sdist"]
    path: Path
    sha256: str


def parse_args() -> argparse.Namespace:
    """Parse artifact, report, and clean-source options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Reuse an existing directory containing the selected wheel and sdist artifacts",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized JSON delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one command and return its captured output."""
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def require_success(result: subprocess.CompletedProcess[str], label: str) -> None:
    """Raise a concise error when an isolated delivery step fails."""
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(f"{label} failed:\n{output.strip()}")


def clean_environment() -> dict[str, str]:
    """Return an environment with workspace import variables removed."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return env


def sha256_file(path: Path) -> str:
    """Return the SHA-256 digest of one artifact."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_distributions(out_dir: Path) -> None:
    """Build all workspace wheels and source distributions."""
    out_dir.mkdir(parents=True, exist_ok=True)
    result = run(
        ["uv", "build", "--all-packages", "--out-dir", str(out_dir)],
        cwd=ROOT,
    )
    require_success(result, "uv build --all-packages")


def find_one(paths: list[Path], label: str) -> Path:
    """Require exactly one artifact for a distribution and format."""
    if len(paths) != 1:
        raise RuntimeError(f"expected one {label}, found {len(paths)}")
    return paths[0]


def archive_members(path: Path, kind: Literal["wheel", "sdist"]) -> set[str]:
    """Read member paths without extracting an archive to disk."""
    if kind == "wheel":
        with zipfile.ZipFile(path) as archive:
            return set(archive.namelist())
    with tarfile.open(path) as archive:
        return {member.name.removeprefix("./") for member in archive.getmembers()}


def validate_archive(
    path: Path,
    *,
    kind: Literal["wheel", "sdist"],
    distribution: str,
) -> None:
    """Require typing markers, generated stubs, and no private-key artifacts."""
    members = archive_members(path, kind)
    for required in REQUIRED_ARCHIVE_MEMBERS[distribution]:
        if kind == "wheel":
            present = required in members
        else:
            present = any(
                member == f"{distribution}-{EXPECTED_VERSION}/src/{required}"
                or member.endswith(f"/src/{required}")
                for member in members
            )
        if not present:
            raise RuntimeError(f"{path.name} is missing required member {required}")
    if kind == "sdist":
        for required_proto in REQUIRED_SDIST_PROTO_MEMBERS[distribution]:
            if not any(
                member == f"{distribution}-{EXPECTED_VERSION}/proto/{required_proto}"
                or member.endswith(f"/proto/{required_proto}")
                for member in members
            ):
                raise RuntimeError(f"{path.name} is missing required Proto source {required_proto}")

    contract_domain = CONTRACT_DOMAINS.get(distribution)
    if contract_domain is not None:
        allowed_prefix = f"command_platform/{contract_domain}/"
        for member in members:
            if kind == "wheel":
                relative = member
            else:
                marker = "/src/" if "/src/" in member else "/proto/"
                relative = member.split(marker, 1)[1] if marker in member else ""
            if relative.startswith("command_platform/") and not relative.startswith(allowed_prefix):
                raise RuntimeError(
                    f"{path.name} contains foreign contract namespace member {member}"
                )

    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def collect_artifacts(dist_dir: Path) -> list[Artifact]:
    """Find, validate, and hash the configured wheels and sdists."""
    artifacts: list[Artifact] = []
    for distribution in PACKAGE_DISTRIBUTIONS:
        wheel_path = find_one(
            sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}-*.whl")),
            f"{distribution} wheel in {dist_dir}",
        )
        sdist_path = find_one(
            sorted(dist_dir.glob(f"{distribution}-{EXPECTED_VERSION}.tar.gz")),
            f"{distribution} sdist in {dist_dir}",
        )
        validate_archive(wheel_path, kind="wheel", distribution=distribution)
        validate_archive(sdist_path, kind="sdist", distribution=distribution)
        artifacts.extend(
            (
                Artifact(
                    name=wheel_path.name,
                    kind="wheel",
                    path=wheel_path,
                    sha256=sha256_file(wheel_path),
                ),
                Artifact(
                    name=sdist_path.name,
                    kind="sdist",
                    path=sdist_path,
                    sha256=sha256_file(sdist_path),
                ),
            )
        )
    return artifacts


def artifact_for(
    artifacts: list[Artifact],
    distribution: str,
    kind: Literal["wheel", "sdist"],
) -> Path:
    """Return one validated artifact path by distribution and format."""
    for artifact in artifacts:
        if artifact.kind == kind and artifact.name.startswith(f"{distribution}-"):
            return artifact.path
    raise RuntimeError(f"missing {kind} for {distribution}")


def create_venv(path: Path) -> Path:
    """Create one isolated virtual environment outside the repository."""
    result = run(
        ["uv", "venv", "--python", sys.executable, str(path)],
        cwd=path.parent,
    )
    require_success(result, "uv venv")
    return path / "bin" / "python"


def install_files(
    python: Path,
    paths: list[Path],
    *,
    cwd: Path,
    label: str,
) -> None:
    """Install local artifacts into one isolated environment."""
    result = run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            *(str(path) for path in paths),
        ],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)


def run_json_program(
    python: Path,
    program: str,
    *,
    cwd: Path,
    label: str,
) -> dict[str, object]:
    """Run one isolated-Python JSON probe and return its object."""
    result = run(
        [str(python), "-I", "-c", program],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"{label} produced no JSON output")
    raw_payload: object = json.loads(lines[-1])
    if not isinstance(raw_payload, dict):
        raise RuntimeError(f"{label} did not produce a JSON object")
    return cast(dict[str, object], raw_payload)


def run_example(
    python: Path,
    script: Path,
    *,
    endpoint: str,
    cwd: Path,
    label: str,
) -> dict[str, object]:
    """Run one copied example against the isolated Router."""
    result = run(
        [
            str(python),
            "-I",
            str(script),
            "--endpoint",
            endpoint,
        ],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"{label} produced no JSON output")
    raw_payload: object = json.loads(lines[-1])
    if not isinstance(raw_payload, dict):
        raise RuntimeError(f"{label} did not produce a JSON object")
    return cast(dict[str, object], raw_payload)


def require_mapping(value: object, label: str) -> dict[str, object]:
    """Require a JSON object in a fixed report field."""
    if not isinstance(value, dict):
        raise RuntimeError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def require_list(value: object, label: str) -> list[object]:
    """Require a JSON list in a fixed report field."""
    if not isinstance(value, list):
        raise RuntimeError(f"{label} must be a JSON list")
    return cast(list[object], value)


def require_str(value: object, label: str) -> str:
    """Require a JSON string in a fixed report field."""
    if not isinstance(value, str):
        raise RuntimeError(f"{label} must be a JSON string")
    return value


def require_int(value: object, label: str) -> int:
    """Require a JSON integer in a fixed report field."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError(f"{label} must be a JSON integer")
    return value


def validate_standard_result(summary: dict[str, object]) -> None:
    """Verify Service, LIVE, Action result, and feedback from the standard example."""
    if require_str(summary.get("service_reply"), "service_reply") != "pong:delivery":
        raise RuntimeError("standard example returned an unexpected Service reply")
    if require_int(summary.get("live_sequence"), "live_sequence") != 2:
        raise RuntimeError("standard example did not receive the expected LIVE sequence")
    if require_str(summary.get("action_status"), "action_status") != "SUCCEEDED":
        raise RuntimeError("standard example Action Goal did not succeed")
    if require_int(summary.get("action_done"), "action_done") != 3:
        raise RuntimeError("standard example Action Result did not contain done=3")
    feedback = [
        require_int(item, "action_feedback item")
        for item in require_list(summary.get("action_feedback"), "action_feedback")
    ]
    if any(value not in (1, 2, 3) for value in feedback) or any(
        left >= right for left, right in pairwise(feedback)
    ):
        raise RuntimeError(
            f"standard example Action feedback was {feedback!r}; "
            "expected an ordered subset of [1, 2, 3]"
        )


def validate_preemption_result(summary: dict[str, object]) -> None:
    """Verify single execution and preemption from the action-utils example."""
    if require_str(summary.get("first_status"), "first_status") != "ABORTED":
        raise RuntimeError("preemption example first Goal was not aborted")
    if require_str(summary.get("first_reason"), "first_reason") != "PREEMPTED":
        raise RuntimeError("preemption example first Goal reason was not PREEMPTED")
    if require_str(summary.get("first_stop_reason"), "first_stop_reason") != "PREEMPT":
        raise RuntimeError("preemption example first Goal stop reason was not PREEMPT")
    if require_str(summary.get("replacement_status"), "replacement_status") != "SUCCEEDED":
        raise RuntimeError("preemption example replacement Goal did not succeed")
    if require_int(summary.get("replacement_done"), "replacement_done") != 2:
        raise RuntimeError("preemption example replacement Result did not contain done=2")
    if require_int(summary.get("execution_peak"), "execution_peak") != 1:
        raise RuntimeError("preemption example executed more than one Goal at once")
    events = [require_str(item, "event") for item in require_list(summary.get("events"), "events")]
    if events != ["enter:A", "exit:A", "enter:B", "exit:B"]:
        raise RuntimeError(f"preemption example observed unexpected event order: {events!r}")


def isolated_router() -> AbstractContextManager[RouterEndpoint]:
    """Return the repository's isolated Router fixture for artifact runs."""
    root_text = str(ROOT)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    from tests.support.router import start_isolated_router

    return start_isolated_router()


def git_source_identity(*, require_clean: bool) -> dict[str, object]:
    """Return the public commit identity and clean-state check."""
    commit_result = run(["git", "rev-parse", "HEAD"], cwd=ROOT)
    require_success(commit_result, "git rev-parse HEAD")
    status_result = run(
        ["git", "status", "--porcelain", "--untracked-files=normal"],
        cwd=ROOT,
    )
    require_success(status_result, "git status")
    dirty = bool((status_result.stdout or "").strip())
    if require_clean and dirty:
        raise RuntimeError("candidate worktree is dirty; --require-clean rejected it")
    return {
        "clean": not dirty,
        "commit": (commit_result.stdout or "").strip(),
    }


def temporary_workspace() -> tempfile.TemporaryDirectory[str]:
    """Create a temporary workspace guaranteed to be outside the repository."""
    workspace = tempfile.TemporaryDirectory(prefix="cp-delivery-")
    resolved = Path(workspace.name).resolve()
    try:
        resolved.relative_to(ROOT)
    except ValueError:
        return workspace
    workspace.cleanup()
    raise RuntimeError("temporary delivery workspace must be outside the repository")


def main() -> int:
    """Run archive, isolated-install, and example delivery checks."""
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
            examples_dir = temporary_root / "examples"
            shutil.copytree(ROOT / "examples" / "phase1", examples_dir)

            examples_python = create_venv(temporary_root / "examples-venv")
            install_files(
                examples_python,
                [
                    artifact_for(artifacts, "command_platform_sdk", "wheel"),
                    artifact_for(artifacts, "command_platform_example_contracts", "wheel"),
                ],
                cwd=temporary_root,
                label="install SDK and example-contracts wheels",
            )
            examples_probe = run_json_program(
                examples_python,
                EXAMPLES_PROGRAM,
                cwd=temporary_root,
                label="validate SDK and example-contracts wheel install",
            )

            contracts_python = create_venv(temporary_root / "contracts-venv")
            install_files(
                contracts_python,
                [
                    artifact_for(artifacts, "command_platform_sdk", "wheel"),
                    artifact_for(artifacts, "command_platform_common_contracts", "wheel"),
                    artifact_for(artifacts, "command_platform_device_contracts", "wheel"),
                    artifact_for(artifacts, "command_platform_resource_contracts", "wheel"),
                    artifact_for(artifacts, "command_platform_task_contracts", "wheel"),
                    artifact_for(artifacts, "command_platform_builtin_task_contracts", "wheel"),
                ],
                cwd=temporary_root,
                label="install SDK and all product domain contract wheels",
            )
            all_contracts = run_json_program(
                contracts_python,
                ALL_CONTRACTS_PROGRAM,
                cwd=temporary_root,
                label="validate isolated product domain contract install",
            )

            action_python = create_venv(temporary_root / "action-utils-venv")
            install_files(
                action_python,
                [
                    artifact_for(artifacts, "command_platform_sdk", "wheel"),
                    artifact_for(artifacts, "command_platform_action_utils", "wheel"),
                ],
                cwd=temporary_root,
                label="install SDK and action-utils wheels",
            )
            action_utils = run_json_program(
                action_python,
                ACTION_UTILS_PROGRAM,
                cwd=temporary_root,
                label="validate isolated action-utils wheel install",
            )

            spatial_python = create_venv(temporary_root / "spatial-venv")
            install_files(
                spatial_python,
                [
                    artifact_for(artifacts, "command_platform_common_contracts", "wheel"),
                    artifact_for(artifacts, "command_platform_spatial", "wheel"),
                ],
                cwd=temporary_root,
                label="install spatial wheel set",
            )
            spatial = run_json_program(
                spatial_python,
                SPATIAL_PROGRAM,
                cwd=temporary_root,
                label="validate isolated spatial wheel install",
            )

            with isolated_router() as router:
                standard_result = run_example(
                    examples_python,
                    examples_dir / "standard_round_trip.py",
                    endpoint=router.endpoint,
                    cwd=examples_dir,
                    label="run standard delivery example",
                )
                validate_standard_result(standard_result)

                install_files(
                    examples_python,
                    [artifact_for(artifacts, "command_platform_action_utils", "wheel")],
                    cwd=temporary_root,
                    label="install action-utils wheel",
                )
                preemption_result = run_example(
                    examples_python,
                    examples_dir / "preemptible_round_trip.py",
                    endpoint=router.endpoint,
                    cwd=examples_dir,
                    label="run preemptible delivery example",
                )
                validate_preemption_result(preemption_result)

            sdist_python = create_venv(temporary_root / "sdist-venv")
            install_files(
                sdist_python,
                [
                    artifact_for(artifacts, distribution, "sdist")
                    for distribution in PACKAGE_DISTRIBUTIONS
                ],
                cwd=temporary_root,
                label="install all source distributions",
            )
            sdist_packages = run_json_program(
                sdist_python,
                SDIST_PROGRAM,
                cwd=temporary_root,
                label="validate source distribution install",
            )

            versions = require_mapping(examples_probe.get("versions"), "versions")
            for probe, label in (
                (all_contracts, "product contracts"),
                (action_utils, "action-utils"),
                (spatial, "spatial"),
                (sdist_packages, "sdist"),
            ):
                versions.update(
                    require_mapping(
                        probe.get("versions"),
                        f"{label} install versions",
                    )
                )
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "python_version": require_str(
                    examples_probe.get("python_version"),
                    "python_version",
                ),
                "versions": versions,
                "artifacts": [
                    {
                        "name": artifact.name,
                        "kind": artifact.kind,
                        "sha256": artifact.sha256,
                    }
                    for artifact in artifacts
                ],
                "module_origins": {
                    "wheel_sdk_and_examples": require_mapping(
                        examples_probe.get("module_origins"),
                        "wheel SDK and example-contracts module origins",
                    ),
                    "wheel_product_contracts": require_mapping(
                        all_contracts.get("module_origins"),
                        "isolated product contract module origins",
                    ),
                    "wheel_action_utils_isolated": require_mapping(
                        action_utils.get("module_origins"),
                        "isolated action-utils module origins",
                    ),
                    "wheel_spatial_isolated": require_mapping(
                        spatial.get("module_origins"),
                        "isolated spatial module origins",
                    ),
                    "sdist_all_packages": require_mapping(
                        sdist_packages.get("module_origins"),
                        "sdist module origins",
                    ),
                },
                "checks": {
                    "i01_standard_three_communications": True,
                    "i02_action_utils_preemption_same_client": True,
                    "i03_source_identity": source_identity,
                    "product_domains_isolated_install": True,
                    "spatial_isolated_install": True,
                    "sdist_isolated_install": True,
                },
                "examples": {
                    "standard": standard_result,
                    "preemption": preemption_result,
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
                "Independent delivery check passed: "
                f"{len(artifacts)} artifacts, isolated example/product contracts, "
                "action/spatial tools, preemption, and sdist install."
            )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
