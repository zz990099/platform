#!/usr/bin/env python3
"""Verify domain contract and utility wheel/sdist delivery in isolated environments."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from tests.support.router import RouterEndpoint

ROOT = Path(__file__).resolve().parents[1]
PYRIGHT = Path(sys.executable).with_name("pyright")
EXPECTED_VERSION = "0.1.0"
PACKAGE_DISTRIBUTIONS = (
    "command_platform_sdk",
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_resource_contracts",
    "command_platform_task_contracts",
    "command_platform_builtin_task_contracts",
    "command_platform_example_contracts",
    "command_platform_web_gateway_contracts",
    "command_platform_action_utils",
    "command_platform_spatial",
    "command_platform_resource_manager",
    "command_platform_web_gateway",
)
CORE_DISTRIBUTIONS = PACKAGE_DISTRIBUTIONS[:-2]
CONTRACT_DISTRIBUTIONS = (
    "command_platform_common_contracts",
    "command_platform_device_contracts",
    "command_platform_resource_contracts",
    "command_platform_task_contracts",
    "command_platform_builtin_task_contracts",
    "command_platform_example_contracts",
    "command_platform_web_gateway_contracts",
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
    "command_platform_web_gateway_contracts": (
        "command_platform/web/py.typed",
        "command_platform/web/v1/gateway_pb2.pyi",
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
    "command_platform_resource_manager": (
        "resource_manager/py.typed",
        "resource_manager/server.py",
        "resource_manager/store.py",
    ),
    "command_platform_web_gateway": (
        "web_gateway/py.typed",
        "web_gateway/codec.py",
        "web_gateway/platform_client.py",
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
    "command_platform_web_gateway_contracts": ("command_platform/web/v1/gateway.proto",),
    "command_platform_action_utils": (),
    "command_platform_spatial": (),
    "command_platform_resource_manager": (),
    "command_platform_web_gateway": (),
}
CONTRACT_DOMAINS: dict[str, str] = {
    "command_platform_common_contracts": "common",
    "command_platform_device_contracts": "devices",
    "command_platform_resource_contracts": "resources",
    "command_platform_task_contracts": "tasks",
    "command_platform_builtin_task_contracts": "builtin_tasks",
    "command_platform_example_contracts": "examples",
    "command_platform_web_gateway_contracts": "web",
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
import command_platform.web
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import bindings as device_bindings, device_pb2, navigation_pb2
from command_platform.resources.v1 import bindings as resource_bindings, resource_pb2
from command_platform.tasks.v1 import (
    bindings as task_bindings,
    task_control_pb2,
    task_pb2 as task_contract_pb2,
)
from command_platform.web.v1 import gateway_pb2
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
    "command-platform-web-gateway-contracts": "0.1.0",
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
    "command-platform-web-gateway-contracts": {
        "command-platform-common-contracts==0.1.0",
        "command-platform-device-contracts==0.1.0",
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
    command_platform.web,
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
assert device_bindings.NAVIGATE_UID == "navigation/navigate"
assert device_bindings.NAVIGATE_SPEC == navigate_spec
limits_method = (
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["GetLimits"]
)
limits_spec = ServiceSpec(
    limits_method,
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)
assert limits_spec.contract == "command_platform.devices.v1.Navigation.GetLimits"
assert device_bindings.GET_LIMITS_UID == "navigation/get_limits"
assert device_bindings.GET_LIMITS_SPEC == limits_spec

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
assert gateway_pb2.GatewayError.CODE_FIELD_NUMBER == 1
assert gateway_pb2.GatewayEvent.PAYLOAD_FIELD_NUMBER == 2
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
                "web_gateway_pb2": site_relative(Path(gateway_pb2.__file__)),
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
import command_platform.web
import command_platform_action_utils
import command_platform_sdk
import command_platform_spatial
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.examples.v1 import compute_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2
from command_platform.web.v1 import gateway_pb2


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
    "command-platform-web-gateway-contracts": "0.1.0",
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
assert gateway_pb2.GatewayEvent.PAYLOAD_FIELD_NUMBER == 2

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
                "web_gateway_pb2": site_relative(Path(gateway_pb2.__file__)),
            },
            "versions": {name: version(name) for name in expected_versions},
        },
        sort_keys=True,
    )
)
"""

SDK_MINIMAL_PROGRAM = r"""
import asyncio
import json
import platform
import sys
from importlib.metadata import version
from importlib.util import find_spec

import zenoh

from command_platform_sdk import Node, open_session
from command_platform_sdk.platform.contract.v1 import error_pb2


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


assert version("command-platform-sdk") == "0.1.0"
assert version("eclipse-zenoh") == "1.10.2"
assert version("protobuf") == "7.37.1"
for forbidden in (
    "command_platform.common",
    "command_platform.devices",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform.builtin_tasks",
    "command_platform.examples",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "yaml",
    "device_manager",
    "device_devkit",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "builtin_tasks",
    "web_gateway",
):
    assert module_absent(forbidden), forbidden


def client_config(endpoint):
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


async def run(endpoint):
    session = await open_session(client_config(endpoint))
    received = []
    event = asyncio.Event()
    try:
        async with Node("sdk-minimal", session) as node:
            def on_message(message):
                received.append(message.message)
                event.set()

            node.create_subscription("local/sdk/minimal", error_pb2.Error, on_message)
            publisher = node.create_publisher("local/sdk/minimal", error_pb2.Error)
            await asyncio.sleep(0.1)
            publisher.publish(error_pb2.Error(message="sdk-only"))
            await asyncio.wait_for(event.wait(), timeout=3.0)
    finally:
        session.close()
    assert received == ["sdk-only"]


asyncio.run(run(sys.argv[1]))
print(
    json.dumps(
        {
            "python_version": platform.python_version(),
            "node_closed": True,
            "service_available": False,
            "message": "sdk-only",
        },
        sort_keys=True,
    )
)
"""

COMMUNICATION_PROGRAM = r"""
import asyncio
import json
import platform
import sys
from importlib.metadata import version
from importlib.util import find_spec

import zenoh
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    ActionSpec,
    Node,
    Outcome,
    ServiceSpec,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, options_pb2


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


assert version("command-platform-sdk") == "0.1.0"
assert version("command-platform-action-utils") == "0.1.0"
assert version("eclipse-zenoh") == "1.10.2"
assert version("protobuf") == "7.37.1"
for forbidden in (
    "command_platform.common",
    "command_platform.devices",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform.builtin_tasks",
    "command_platform.examples",
    "command_platform_runtime",
    "command_platform_spatial",
    "yaml",
    "device_manager",
    "device_devkit",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "builtin_tasks",
    "web_gateway",
):
    assert module_absent(forbidden), forbidden

file_proto = descriptor_pb2.FileDescriptorProto()
file_proto.name = "local_communication_v1.proto"
file_proto.package = "local.communication.v1"
file_proto.syntax = "proto3"
file_proto.dependency.append(options_pb2.DESCRIPTOR.name)
for message_name, field_name in (
    ("Goal", "value"),
    ("Feedback", "progress"),
    ("Result", "done"),
    ("EchoRequest", "message"),
    ("EchoReply", "message"),
):
    message_proto = file_proto.message_type.add()
    message_proto.name = message_name
    field = message_proto.field.add()
    field.name = field_name
    field.number = 1
    field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    field.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

action_service = file_proto.service.add()
action_service.name = "LocalActions"
action_method = action_service.method.add()
action_method.name = "Run"
action_method.input_type = ".local.communication.v1.Goal"
action_method.output_type = ".local.communication.v1.Result"
action_options = descriptor_pb2.MethodOptions()
action_options.Extensions[options_pb2.action].feedback_type = ".local.communication.v1.Feedback"
action_method.options.CopyFrom(action_options)

echo_service = file_proto.service.add()
echo_service.name = "LocalService"
echo_method = echo_service.method.add()
echo_method.name = "Echo"
echo_method.input_type = ".local.communication.v1.EchoRequest"
echo_method.output_type = ".local.communication.v1.EchoReply"

pool = descriptor_pool.Default()
pool.AddSerializedFile(file_proto.SerializeToString())
goal_type = message_factory.GetMessageClass(
    pool.FindMessageTypeByName("local.communication.v1.Goal")
)
feedback_type = message_factory.GetMessageClass(
    pool.FindMessageTypeByName("local.communication.v1.Feedback")
)
result_type = message_factory.GetMessageClass(
    pool.FindMessageTypeByName("local.communication.v1.Result")
)
echo_request_type = message_factory.GetMessageClass(
    pool.FindMessageTypeByName("local.communication.v1.EchoRequest")
)
echo_reply_type = message_factory.GetMessageClass(
    pool.FindMessageTypeByName("local.communication.v1.EchoReply")
)
action_spec = ActionSpec(
    pool.FindServiceByName("local.communication.v1.LocalActions").methods_by_name["Run"],
    goal_type,
    feedback_type,
    result_type,
)
service_spec = ServiceSpec(
    pool.FindServiceByName("local.communication.v1.LocalService").methods_by_name["Echo"],
    echo_request_type,
    echo_reply_type,
)


def client_config(endpoint):
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


async def wait_matching(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("communication endpoint did not become ready")
        await asyncio.sleep(0.01)


async def run(endpoint):
    server_session = await open_session(client_config(endpoint))
    client_session = await open_session(client_config(endpoint))
    started = asyncio.Event()
    cancel_seen = False
    try:
        async with Node("communication-server", server_session) as server_node:
            async with Node("communication-client", client_session) as client_node:
                async def echo(request):
                    return echo_reply_type(message=f"echo:{request.message}")

                server_node.create_service(
                    "local/communication/service",
                    service_spec,
                    echo,
                )

                async def execute(context):
                    nonlocal cancel_seen
                    started.set()
                    while not context.stop_requested:
                        await asyncio.sleep(0.01)
                    cancel_seen = context.cancel_requested
                    return Outcome.aborted(
                        "CLIENT_CANCELED",
                        stop_reason=context.stop_reason,
                    )

                action_server = SimpleActionServer(
                    server_node,
                    uid="local/communication/action",
                    spec=action_spec,
                    execute=execute,
                    max_goals=8,
                    result_timeout=5.0,
                )
                service_client = client_node.create_client(
                    "local/communication/service",
                    service_spec,
                )
                action_client = client_node.create_action_client(
                    "local/communication/action",
                    action_spec,
                )
                await wait_matching(lambda: service_client.is_matching)
                await wait_matching(lambda: action_client.is_matching)

                reply = await service_client.call(
                    echo_request_type(message="delivery"),
                    timeout=2.0,
                )
                assert reply.message == "echo:delivery"

                handle = await action_client.send_goal(
                    goal_type(value="cancel-me"),
                    timeout=2.0,
                )
                assert handle.accepted
                await asyncio.wait_for(started.wait(), timeout=3.0)
                cancel_reply = await handle.cancel(timeout=2.0)
                assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
                outcome = await handle.result(timeout=3.0)
                assert outcome.status == action_pb2.GOAL_STATUS_ABORTED
                assert outcome.reason == "CLIENT_CANCELED"
                assert outcome.stop_reason == "USER_CANCEL"
                assert cancel_seen
                await action_server.close()
    finally:
        client_session.close()
        server_session.close()
    return reply.message, outcome.status, outcome.stop_reason


service_reply, action_status, action_stop_reason = asyncio.run(run(sys.argv[1]))
print(
    json.dumps(
        {
            "action_stop_reason": action_stop_reason,
            "action_status": (
                "ABORTED" if action_status == action_pb2.GOAL_STATUS_ABORTED else "OTHER"
            ),
            "python_version": platform.python_version(),
            "service_reply": service_reply,
        },
        sort_keys=True,
    )
)
"""

DOMAIN_MATRIX_PROGRAM = r"""
import json
import platform
import sys
from importlib.util import find_spec

scenario, absent_raw = sys.argv[1:3]


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


for name in absent_raw.split(",") if absent_raw else ():
    assert module_absent(name), (scenario, name)
for name in (
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "resource_manager",
    "task_devkit",
    "task_control",
    "builtin_tasks",
    "web_gateway",
    "yaml",
):
    assert module_absent(name), (scenario, name)

if scenario == "common":
    from command_platform.common.v1 import geometry_pb2, task_pb2

    position = geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=3.0)
    assert geometry_pb2.LocalPosition.FromString(position.SerializeToString()) == position
    header = task_pb2.TaskHeader(task_id="common-task")
    assert task_pb2.TaskHeader.FromString(header.SerializeToString()) == header
elif scenario == "device":
    from command_platform.common.v1 import geometry_pb2
    from command_platform.devices.v1 import device_pb2, navigation_pb2
    from command_platform.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS

    goal = navigation_pb2.NavigateGoal(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map2", x=10.0, y=20.0, z=0.0)
        ),
    )
    assert navigation_pb2.NavigateGoal.FromString(goal.SerializeToString()) == goal
    assert device_pb2.DeviceInfo(device_id="UAV-001").device_id == "UAV-001"
    assert DEVICE_CATALOG_SERVICE_BINDINGS.list.uid == "devices/list"
elif scenario == "resource":
    from command_platform.resources.v1 import resource_pb2
    from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS

    claim = resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id="site-a", resource_id="bus"),
        task_id="task-a",
        claim_id="11111111-1111-4111-8111-111111111111",
    )
    assert resource_pb2.Claim.FromString(claim.SerializeToString()) == claim
    assert RESOURCE_SERVICE_BINDINGS.acquire.uid == "resources/acquire"
elif scenario == "task":
    from command_platform.tasks.v1 import task_control_pb2, task_pb2
    from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS

    summary = task_pb2.TaskSummary(
        task_id="task-a",
        task_type="move_to",
        status=task_pb2.TASK_STATUS_PENDING,
        revision=1,
    )
    assert task_pb2.TaskSummary.FromString(summary.SerializeToString()) == summary
    assert task_control_pb2.ListTasksRequest(limit=1).limit == 1
    assert TASK_CONTROL_SERVICE_BINDINGS.submit.uid == "tasks/submit"
elif scenario == "builtin":
    from command_platform.builtin_tasks.v1 import move_to_pb2
    from command_platform.common.v1 import geometry_pb2

    params = move_to_pb2.MoveToParams(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=0.0)
        ),
        speed_mps=1.0,
    )
    assert move_to_pb2.MoveToParams.FromString(params.SerializeToString()) == params
    assert params.DESCRIPTOR.full_name == "command_platform.builtin_tasks.v1.MoveToParams"
elif scenario == "example":
    from command_platform.examples.v1 import compute_pb2, telemetry_pb2

    telemetry = telemetry_pb2.Telemetry(source_id="sensor", value=1.5, sequence=2)
    assert telemetry_pb2.Telemetry.FromString(telemetry.SerializeToString()) == telemetry
    method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
    assert method.full_name == "command_platform.examples.v1.Calculator.Compute"
elif scenario == "web":
    from command_platform.devices.v1 import device_pb2
    from command_platform.web.v1 import gateway_pb2

    view = gateway_pb2.DeviceView(
        info=device_pb2.DeviceInfo(device_id="UAV-001", name="无人机"),
        resource=gateway_pb2.ResourceSummary(
            status=gateway_pb2.RESOURCE_STATUS_FREE,
        ),
    )
    assert gateway_pb2.DeviceView.FromString(view.SerializeToString()) == view
    assert gateway_pb2.GatewayError.CODE_FIELD_NUMBER == 1
elif scenario == "all":
    from command_platform.builtin_tasks.v1 import move_to_pb2
    from command_platform.common.v1 import geometry_pb2, task_pb2
    from command_platform.devices.v1 import device_pb2, navigation_pb2
    from command_platform.examples.v1 import telemetry_pb2
    from command_platform.resources.v1 import resource_pb2
    from command_platform.tasks.v1 import task_control_pb2, task_pb2 as task_contract_pb2
    from command_platform.web.v1 import gateway_pb2

    assert geometry_pb2.LocalPosition(frame_id="map1").frame_id == "map1"
    assert task_pb2.TaskHeader(task_id="all-domain").task_id == "all-domain"
    assert device_pb2.DeviceInfo(device_id="UAV-001").device_id == "UAV-001"
    assert navigation_pb2.NavigateGoal(device_id="UAV-001").device_id == "UAV-001"
    assert resource_pb2.ResourceKey(resource_id="bus").resource_id == "bus"
    assert task_contract_pb2.TaskSummary(task_id="task-a").task_id == "task-a"
    assert task_control_pb2.ListTasksRequest(limit=1).limit == 1
    assert move_to_pb2.MoveToParams(device_id="UAV-001").device_id == "UAV-001"
    assert telemetry_pb2.Telemetry(source_id="sensor").source_id == "sensor"
    assert gateway_pb2.WorkbenchInfo(workbench_id="inspection").workbench_id == "inspection"
elif scenario == "all_without_examples":
    from command_platform.builtin_tasks.v1 import move_to_pb2
    from command_platform.common.v1 import geometry_pb2, task_pb2
    from command_platform.devices.v1 import device_pb2, navigation_pb2
    from command_platform.resources.v1 import resource_pb2
    from command_platform.tasks.v1 import task_control_pb2, task_pb2 as task_contract_pb2
    from command_platform.web.v1 import gateway_pb2

    assert geometry_pb2.LocalPosition(frame_id="map1").frame_id == "map1"
    assert task_pb2.TaskHeader(task_id="all-domain").task_id == "all-domain"
    assert device_pb2.DeviceInfo(device_id="UAV-001").device_id == "UAV-001"
    assert navigation_pb2.NavigateGoal(device_id="UAV-001").device_id == "UAV-001"
    assert resource_pb2.ResourceKey(resource_id="bus").resource_id == "bus"
    assert task_contract_pb2.TaskSummary(task_id="task-a").task_id == "task-a"
    assert task_control_pb2.ListTasksRequest(limit=1).limit == 1
    assert move_to_pb2.MoveToParams(device_id="UAV-001").device_id == "UAV-001"
    assert gateway_pb2.GatewayEvent(event_type="ready").event_type == "ready"
else:
    raise AssertionError(f"unknown scenario {scenario}")

print(
    json.dumps(
        {
            "python_version": platform.python_version(),
            "round_trip": True,
            "scenario": scenario,
        },
        sort_keys=True,
    )
)
"""

RESOURCE_MANAGER_PROGRAM = r"""
import json
import platform
from importlib.metadata import version
from importlib.util import find_spec

from command_platform.resources.v1 import resource_pb2
from resource_manager import MemoryResourceStore

for forbidden in (
    "command_platform.common",
    "command_platform.devices",
    "command_platform.tasks",
    "command_platform.builtin_tasks",
    "command_platform.examples",
    "command_platform_action_utils",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "task_control",
    "task_devkit",
    "builtin_tasks",
    "web_gateway",
):
    assert find_spec(forbidden) is None, forbidden

store = MemoryResourceStore(site_id="site-a", retention_s=60.0, clock=lambda: 10.0)
resource = resource_pb2.ResourceKey(site_id="site-a", resource_id="bus")
first = resource_pb2.Claim(
    resource=resource,
    task_id="task-a",
    claim_id="11111111-1111-4111-8111-111111111111",
)
second = resource_pb2.Claim(
    resource=resource,
    task_id="task-a",
    claim_id="22222222-2222-4222-8222-222222222222",
)
other = resource_pb2.Claim(
    resource=resource,
    task_id="task-b",
    claim_id="33333333-3333-4333-8333-333333333333",
)
assert store.acquire(first).status == resource_pb2.AcquireResponse.STATUS_GRANTED
assert store.acquire(second).status == resource_pb2.AcquireResponse.STATUS_GRANTED
occupied = store.get(resource)
assert occupied.status == resource_pb2.GetResponse.STATUS_OCCUPIED
assert occupied.ref_count == 2
assert store.acquire(other).status == resource_pb2.AcquireResponse.STATUS_BUSY
assert store.release(first).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
assert store.get(resource).ref_count == 1
print(
    json.dumps(
        {
            "dual_reference_ref_count": occupied.ref_count,
            "other_task_status": "BUSY",
            "python_version": platform.python_version(),
            "versions": {
                "command-platform-resource-contracts": version(
                    "command-platform-resource-contracts"
                ),
                "command-platform-resource-manager": version(
                    "command-platform-resource-manager"
                ),
                "command-platform-runtime": version("command-platform-runtime"),
                "command-platform-sdk": version("command-platform-sdk"),
            },
        },
        sort_keys=True,
    )
)
"""

GATEWAY_PROGRAM = r"""
import asyncio
import json
import platform
import sys
import uuid
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import zenoh

import web_gateway.app as gateway_app
import web_gateway.platform_client as platform_client_module
from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import Node, open_session
from command_platform_spatial import FrameGraph
from web_gateway.codec import MessageCodec
from web_gateway.config import (
    DeviceQueryConfig,
    GatewayConfig,
    WebSocketConfig,
)
from web_gateway.models import SubmitTaskRequestJson
from web_gateway.platform_client import PlatformClient

for forbidden in (
    "command_platform.examples",
    "command_platform_action_utils",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "builtin_tasks",
    "example_task_plugin",
):
    assert find_spec(forbidden) is None, forbidden
assert "ActionClient" not in vars(platform_client_module)
assert "ActionClient" not in vars(gateway_app)


def client_config(endpoint):
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


async def run(endpoint):
    server_session = await open_session(client_config(endpoint))
    gateway_session = await open_session(client_config(endpoint))
    platform = None
    received = {}
    try:
        async with Node("gateway-service-fixture", server_session) as server_node:
            async def handle_submit(request):
                received["request_id"] = request.request_id
                received["task_type"] = request.task_type
                received["params_type"] = request.params.TypeName()
                return task_control_pb2.SubmitTaskResponse(
                    task=task_pb2.TaskInfo(
                        summary=task_pb2.TaskSummary(
                            task_id="task-gateway",
                            task_type=request.task_type,
                            status=task_pb2.TASK_STATUS_PENDING,
                            revision=1,
                        ),
                        params=request.params,
                    )
                )

            server_node.create_service(
                TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
                TASK_CONTROL_SERVICE_BINDINGS.submit.spec,
                handle_submit,
            )
            config = GatewayConfig(
                site_id="gateway-minimal",
                router_endpoint=endpoint,
                frames_file=Path("unused-frames.yaml").resolve(),
                frames=FrameGraph.from_mapping(
                    {"default_frame": "map1", "transforms": []}
                ),
                device_queries=DeviceQueryConfig(
                    max_concurrency=2,
                    single_timeout_s=1.0,
                    total_timeout_s=2.0,
                ),
                websocket=WebSocketConfig(queue_capacity=16),
            )
            codec = MessageCodec()
            platform = await PlatformClient.start(
                config,
                session=gateway_session,
                codec=codec,
            )
            assert len(platform.client_uids) == 8
            assert platform.subscription_uids == ("devices/state", "tasks/state")

            catalog = codec.task_type_catalog(
                (
                    task_control_pb2.TaskTypeInfo(
                        task_type="move_to",
                        display_name="Move to",
                        description="Move one device",
                        params_type="command_platform.builtin_tasks.v1.MoveToParams",
                        feedback_type="command_platform.devices.v1.NavigateFeedback",
                        result_type="command_platform.devices.v1.NavigateResult",
                    ),
                )
            )
            request = codec.encode_submit_request(
                SubmitTaskRequestJson(
                    request_id=str(uuid.uuid4()),
                    task_type="move_to",
                    params={
                        "device_id": "UAV-001",
                        "target": {
                            "local": {
                                "frame_id": "map2",
                                "x": 10.0,
                                "y": 20.0,
                                "z": 0.0,
                            }
                        },
                        "speed_mps": 1.0,
                    },
                ),
                catalog,
            )
            assert request.params.TypeName() == "command_platform.builtin_tasks.v1.MoveToParams"
            assert codec.decode_any(request.params)["device_id"] == "UAV-001"
            await asyncio.sleep(0.1)
            response = await platform.submit_task(request, timeout=3.0)
            assert response.task.summary.task_id == "task-gateway"
            assert received["request_id"] == request.request_id
            assert received["task_type"] == "move_to"
            assert received["params_type"] == "command_platform.builtin_tasks.v1.MoveToParams"
    finally:
        if platform is not None:
            await platform.close()
        gateway_session.close()
        server_session.close()
    return {
        "client_count": 8,
        "params_type": received["params_type"],
        "request_id_matched": True,
        "subscription_uids": ["devices/state", "tasks/state"],
    }


result = asyncio.run(run(sys.argv[1]))
result["python_version"] = platform.python_version()
result["versions"] = {
    name: version(name)
    for name in (
        "command-platform-builtin-task-contracts",
        "command-platform-common-contracts",
        "command-platform-device-contracts",
        "command-platform-resource-contracts",
        "command-platform-runtime",
        "command-platform-sdk",
        "command-platform-spatial",
        "command-platform-task-contracts",
        "command-platform-web-gateway",
    )
}
print(json.dumps(result, sort_keys=True))
"""

DOMAIN_TYPE_SAMPLES: dict[str, tuple[str, str]] = {
    "common": (
        """\
from command_platform.common.v1 import geometry_pb2, task_pb2

position = geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=3.0)
header = task_pb2.TaskHeader(task_id="common-task")
""",
        """\
from command_platform.common.v1 import geometry_pb2

position = geometry_pb2.LocalPosition(frame_id="map1", x="not-a-number", y=2.0, z=3.0)
""",
    ),
    "device": (
        """\
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec

method = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"]
spec: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    method,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
""",
        """\
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec

method = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"]
spec: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    method,
    geometry_pb2.LocalPosition,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
""",
    ),
    "resource": (
        """\
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ServiceSpec

method = resource_pb2.DESCRIPTOR.services_by_name["ResourceService"].methods_by_name["Acquire"]
spec: ServiceSpec[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse] = ServiceSpec(
    method, resource_pb2.AcquireRequest, resource_pb2.AcquireResponse
)
""",
        """\
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ServiceSpec

method = resource_pb2.DESCRIPTOR.services_by_name["ResourceService"].methods_by_name["Acquire"]
spec: ServiceSpec[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse] = ServiceSpec(
    method, resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse
)
""",
    ),
    "task": (
        """\
from command_platform.tasks.v1 import task_control_pb2
from command_platform_sdk import ServiceSpec

method = (
    task_control_pb2.DESCRIPTOR.services_by_name["TaskControlService"]
    .methods_by_name["ListTasks"]
)
spec: ServiceSpec[
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
] = ServiceSpec(
    method,
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
)
""",
        """\
from command_platform.tasks.v1 import task_control_pb2
from command_platform_sdk import ServiceSpec

method = (
    task_control_pb2.DESCRIPTOR.services_by_name["TaskControlService"]
    .methods_by_name["ListTasks"]
)
spec: ServiceSpec[
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
] = ServiceSpec(
    method,
    task_control_pb2.GetTaskRequest,
    task_control_pb2.GetTaskResponse,
)
""",
    ),
    "builtin": (
        """\
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2

params = move_to_pb2.MoveToParams(
    device_id="UAV-001",
    target=geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=0.0)
    ),
    speed_mps=1.0,
)
""",
        """\
from command_platform.builtin_tasks.v1 import move_to_pb2

params = move_to_pb2.MoveToParams(device_id="UAV-001", target="not-a-position")
""",
    ),
    "example": (
        """\
from command_platform.examples.v1 import compute_pb2
from command_platform_sdk import ActionSpec

method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    method,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)
""",
        """\
from command_platform.examples.v1 import compute_pb2, telemetry_pb2
from command_platform_sdk import ActionSpec

method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    method,
    telemetry_pb2.Telemetry,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)
""",
    ),
    "web": (
        """\
from command_platform.devices.v1 import device_pb2
from command_platform.web.v1 import gateway_pb2

view = gateway_pb2.DeviceView(
    info=device_pb2.DeviceInfo(device_id="UAV-001"),
    resource=gateway_pb2.ResourceSummary(status=gateway_pb2.RESOURCE_STATUS_FREE),
)
""",
        """\
from command_platform.web.v1 import gateway_pb2

view = gateway_pb2.DeviceView(info="not-a-device-info")
""",
    ),
}

DOMAIN_SCENARIOS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "command_platform_common_contracts": (
        "common",
        ("command-platform-common-contracts",),
        (
            "command_platform_sdk",
            "command_platform.devices",
            "command_platform.resources",
            "command_platform.tasks",
            "command_platform.builtin_tasks",
            "command_platform.examples",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "device_manager",
            "resource_manager",
            "task_control",
            "web_gateway",
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_device_contracts": (
        "device",
        (
            "command-platform-common-contracts",
            "command-platform-device-contracts",
            "command-platform-sdk",
        ),
        (
            "command_platform.resources",
            "command_platform.tasks",
            "command_platform.builtin_tasks",
            "command_platform.examples",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "device_manager",
            "device_devkit",
            "mock_adapter",
            "resource_manager",
            "task_control",
            "web_gateway",
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_resource_contracts": (
        "resource",
        (
            "command-platform-resource-contracts",
            "command-platform-sdk",
        ),
        (
            "command_platform.common",
            "command_platform.devices",
            "command_platform.tasks",
            "command_platform.builtin_tasks",
            "command_platform.examples",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "device_manager",
            "resource_manager",
            "task_control",
            "web_gateway",
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_task_contracts": (
        "task",
        (
            "command-platform-sdk",
            "command-platform-task-contracts",
        ),
        (
            "command_platform.common",
            "command_platform.devices",
            "command_platform.resources",
            "command_platform.builtin_tasks",
            "command_platform.examples",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "device_manager",
            "resource_manager",
            "task_control",
            "web_gateway",
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_builtin_task_contracts": (
        "builtin",
        (
            "command-platform-builtin-task-contracts",
            "command-platform-common-contracts",
        ),
        (
            "command_platform_sdk",
            "command_platform.devices",
            "command_platform.resources",
            "command_platform.tasks",
            "command_platform.examples",
            "command_platform_action_utils",
            "command_platform_runtime",
            "command_platform_spatial",
            "device_manager",
            "resource_manager",
            "task_control",
            "web_gateway",
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_example_contracts": (
        "example",
        (
            "command-platform-example-contracts",
            "command-platform-sdk",
        ),
        (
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
            "command_platform.web",
            "yaml",
        ),
    ),
    "command_platform_web_gateway_contracts": (
        "web",
        (
            "command-platform-common-contracts",
            "command-platform-device-contracts",
            "command-platform-sdk",
            "command-platform-web-gateway-contracts",
        ),
        (
            "command_platform.resources",
            "command_platform.tasks",
            "command_platform.builtin_tasks",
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
            "yaml",
        ),
    ),
}

PRODUCT_DOMAIN_SCENARIOS = tuple(
    distribution
    for distribution in CONTRACT_DISTRIBUTIONS
    if distribution != "command_platform_example_contracts"
)
FULL_CONTRACT_WORKSPACE = (
    "command-platform-sdk",
    "command-platform-common-contracts",
    "command-platform-device-contracts",
    "command-platform-resource-contracts",
    "command-platform-task-contracts",
    "command-platform-builtin-task-contracts",
    "command-platform-example-contracts",
    "command-platform-web-gateway-contracts",
)
RESOURCE_MANAGER_WORKSPACE = (
    "command-platform-resource-contracts",
    "command-platform-resource-manager",
    "command-platform-runtime",
    "command-platform-sdk",
)
GATEWAY_WORKSPACE = (
    "command-platform-builtin-task-contracts",
    "command-platform-common-contracts",
    "command-platform-device-contracts",
    "command-platform-resource-contracts",
    "command-platform-runtime",
    "command-platform-sdk",
    "command-platform-spatial",
    "command-platform-task-contracts",
    "command-platform-web-gateway",
)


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


def find_one[T](paths: list[T], label: str) -> T:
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


def build_wheel_from_sdist(sdist: Path, *, out_dir: Path, cwd: Path) -> Path:
    """Build one candidate wheel from a source distribution and return it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    result = run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir), str(sdist)],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, f"build wheel from {sdist.name}")
    return find_one(sorted(out_dir.glob("*.whl")), f"wheel rebuilt from {sdist.name}")


def wheel_record_paths(path: Path) -> frozenset[str]:
    """Return the non-metadata paths owned by one wheel's RECORD."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = {name for name in archive.namelist() if not name.endswith("/")}
            records = [name for name in members if name.endswith(".dist-info/RECORD")]
            record_name = find_one(records, f"RECORD in {path.name}")
            raw_rows = csv.reader(archive.read(record_name).decode("utf-8").splitlines())
            recorded = {row[0] for row in raw_rows if row}
    except (OSError, KeyError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"cannot inspect wheel RECORD {path.name}: {exc}") from exc
    if recorded != members:
        missing = sorted(members - recorded)
        extra = sorted(recorded - members)
        raise RuntimeError(
            f"{path.name} RECORD contents differ: missing={missing!r}, extra={extra!r}"
        )
    dist_info = record_name.rsplit("/", 1)[0]
    return frozenset(name for name in recorded if not name.startswith(f"{dist_info}/"))


def validate_contract_record_ownership(wheels: dict[str, Path]) -> dict[str, int]:
    """Require each contract wheel to own only its domain and disjoint paths."""
    owners: dict[str, str] = {}
    counts: dict[str, int] = {}
    for distribution, path in sorted(wheels.items()):
        domain = CONTRACT_DOMAINS.get(distribution)
        if domain is None:
            raise RuntimeError(f"no contract namespace declared for {distribution}")
        owned = wheel_record_paths(path)
        allowed = f"command_platform/{domain}/"
        foreign = sorted(name for name in owned if not name.startswith(allowed))
        if foreign:
            raise RuntimeError(f"{path.name} owns paths outside {allowed!r}: {foreign!r}")
        for name in sorted(owned):
            prior = owners.get(name)
            if prior is not None:
                raise RuntimeError(
                    f"contract wheels overlap at {name!r}: {prior} and {distribution}"
                )
            owners[name] = distribution
        counts[distribution] = len(owned)
    return counts


def create_venv(path: Path) -> Path:
    """Create one isolated virtual environment outside the repository."""
    path.parent.mkdir(parents=True, exist_ok=True)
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
    no_deps: bool = False,
    find_links: Path | None = None,
) -> None:
    """Install local artifacts into one isolated environment."""
    command = ["uv", "pip", "install", "--python", str(python)]
    if no_deps:
        command.append("--no-deps")
    if find_links is not None:
        command.extend(["--find-links", str(find_links)])
    command.extend(str(path) for path in paths)
    result = run(
        command,
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)


def require_pip_check(python: Path, *, cwd: Path, label: str) -> None:
    """Require the isolated environment's declared dependencies to be satisfied."""
    result = run(
        ["uv", "pip", "check", "--python", str(python)],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)


def uninstall_distributions(
    python: Path,
    distributions: Sequence[str],
    *,
    cwd: Path,
    label: str,
) -> None:
    """Uninstall named distributions from one isolated environment."""
    result = run(
        [
            "uv",
            "pip",
            "uninstall",
            "--python",
            str(python),
            *distributions,
        ],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, label)


def installed_workspace_distributions(python: Path, *, cwd: Path) -> tuple[str, ...]:
    """Return canonical installed command-platform distribution names."""
    program = """\
import json
import re
from importlib import metadata

names = set()
for distribution in metadata.distributions():
    raw = distribution.metadata.get("Name")
    if raw is None:
        continue
    name = re.sub(r"[-_.]+", "-", raw).lower()
    if name.startswith("command-platform-"):
        names.add(name)
print(json.dumps(sorted(names)))
"""
    result = run(
        [str(python), "-I", "-c", program],
        cwd=cwd,
        env=clean_environment(),
    )
    require_success(result, "inspect installed workspace distributions")
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("installed workspace distribution probe produced no output")
    raw: object = json.loads(lines[-1])
    if not isinstance(raw, list):
        raise RuntimeError("installed workspace distributions must be a list of strings")
    raw_items = cast(list[object], raw)
    if not all(isinstance(item, str) for item in raw_items):
        raise RuntimeError("installed workspace distributions must contain strings")
    return tuple(cast(str, item) for item in raw_items)


def require_installed_workspace(
    python: Path,
    expected: Sequence[str],
    *,
    cwd: Path,
    label: str,
) -> None:
    """Require one isolated environment to contain an exact workspace closure."""
    actual = installed_workspace_distributions(python, cwd=cwd)
    normalized_expected = tuple(sorted(re.sub(r"[-_.]+", "-", name).lower() for name in expected))
    if actual != normalized_expected:
        raise RuntimeError(
            f"{label} workspace distributions are {actual!r}, expected {normalized_expected!r}"
        )


def run_json_program(
    python: Path,
    program: str,
    *,
    cwd: Path,
    label: str,
    arguments: Sequence[str] = (),
) -> dict[str, object]:
    """Run one isolated-Python JSON probe and return its object."""
    result = run(
        [str(python), "-I", "-c", program, *arguments],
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


def validate_domain_type_gate(
    python: Path,
    samples: tuple[str, str],
    *,
    temporary_root: Path,
    label: str,
) -> None:
    """Run strict Pyright against one isolated contract environment."""
    gate_root = temporary_root / f"type-gate-{label.replace(' ', '-')}"
    gate_root.mkdir(parents=True)
    positive, negative = samples
    (gate_root / "positive.py").write_text(positive, encoding="utf-8")
    (gate_root / "negative.py").write_text(negative, encoding="utf-8")
    config = {
        "pythonVersion": "3.12",
        "typeCheckingMode": "strict",
        "include": ["positive.py", "negative.py"],
        "exclude": ["**/*_pb2.py", "**/*_pb2.pyi"],
    }
    config_path = gate_root / "pyrightconfig.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    result = run(
        [
            str(PYRIGHT),
            "--pythonpath",
            str(python),
            "--project",
            str(config_path),
            "--outputjson",
        ],
        cwd=gate_root,
        env=clean_environment(),
    )
    try:
        raw: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{label} Pyright did not return JSON:\n{result.stdout}\n{result.stderr}"
        ) from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"{label} Pyright output must be a JSON object")
    payload = cast(dict[str, object], raw)
    diagnostics = payload.get("generalDiagnostics")
    if not isinstance(diagnostics, list):
        raise RuntimeError(f"{label} Pyright output has no generalDiagnostics list")
    errors: dict[str, list[str]] = {}
    for raw_diagnostic in cast(list[object], diagnostics):
        if not isinstance(raw_diagnostic, dict):
            raise RuntimeError(f"{label} Pyright diagnostic must be an object")
        diagnostic = cast(dict[str, object], raw_diagnostic)
        if diagnostic.get("severity") != "error":
            continue
        raw_file = diagnostic.get("file")
        raw_message = diagnostic.get("message")
        if not isinstance(raw_file, str) or not isinstance(raw_message, str):
            raise RuntimeError(f"{label} Pyright diagnostic is missing file or message")
        errors.setdefault(Path(raw_file).name, []).append(raw_message)
    if errors.get("positive.py"):
        raise RuntimeError(
            f"{label} positive type fixture failed:\n  " + "\n  ".join(errors["positive.py"])
        )
    if not errors.get("negative.py"):
        raise RuntimeError(f"{label} negative type fixture was accepted by Pyright")
    unexpected = sorted(set(errors) - {"negative.py"})
    if unexpected:
        raise RuntimeError(f"{label} Pyright reported unexpected files: {unexpected!r}")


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


def run_domain_install_matrix(
    artifacts: list[Artifact],
    *,
    dist_dir: Path,
    temporary_root: Path,
) -> dict[str, object]:
    """Install each contract domain independently from wheel and rebuilt sdist."""
    results: dict[str, object] = {}
    for distribution, (scenario, expected_workspace, absent_modules) in sorted(
        DOMAIN_SCENARIOS.items()
    ):
        samples = DOMAIN_TYPE_SAMPLES[scenario]
        for source_kind in ("wheel", "sdist"):
            environment = temporary_root / f"domain-{distribution}-{source_kind}"
            python = create_venv(environment / "venv")
            source_artifact = artifact_for(artifacts, distribution, source_kind)
            if source_kind == "wheel":
                install_path = source_artifact
            else:
                install_path = build_wheel_from_sdist(
                    source_artifact,
                    out_dir=temporary_root / f"rebuilt-{distribution}",
                    cwd=temporary_root,
                )
                validate_archive(install_path, kind="wheel", distribution=distribution)
            install_files(
                python,
                [install_path],
                cwd=temporary_root,
                find_links=dist_dir,
                label=f"install {distribution} {source_kind} closure",
            )
            require_installed_workspace(
                python,
                expected_workspace,
                cwd=temporary_root,
                label=f"{distribution} {source_kind}",
            )
            require_pip_check(
                python,
                cwd=temporary_root,
                label=f"{distribution} {source_kind} pip check",
            )
            probe = run_json_program(
                python,
                DOMAIN_MATRIX_PROGRAM,
                cwd=temporary_root,
                label=f"probe {distribution} {source_kind}",
                arguments=[scenario, ",".join(absent_modules)],
            )
            if probe.get("round_trip") is not True or probe.get("scenario") != scenario:
                raise RuntimeError(f"unexpected {distribution} {source_kind} probe result")
            validate_domain_type_gate(
                python,
                samples,
                temporary_root=temporary_root,
                label=f"{distribution}-{source_kind}",
            )
            results[f"{distribution}:{source_kind}"] = probe
    return results


def run_multi_domain_order_checks(
    artifacts: list[Artifact],
    *,
    dist_dir: Path,
    temporary_root: Path,
) -> dict[str, object]:
    """Install contract wheels forward/reverse and uninstall a leaf domain."""
    results: dict[str, object] = {}
    example = "command_platform_example_contracts"
    expected_without_example = tuple(
        name for name in FULL_CONTRACT_WORKSPACE if name != "command-platform-example-contracts"
    )
    for label, order in (
        ("forward", CONTRACT_DISTRIBUTIONS),
        ("reverse", tuple(reversed(CONTRACT_DISTRIBUTIONS))),
    ):
        python = create_venv(temporary_root / f"coexistence-{label}" / "venv")
        install_files(
            python,
            [artifact_for(artifacts, "command_platform_sdk", "wheel")],
            cwd=temporary_root,
            find_links=dist_dir,
            label=f"install coexistence SDK {label}",
        )
        for distribution in order:
            install_files(
                python,
                [artifact_for(artifacts, distribution, "wheel")],
                cwd=temporary_root,
                no_deps=True,
                label=f"install {distribution} {label} without dependency resolution",
            )
        require_installed_workspace(
            python,
            FULL_CONTRACT_WORKSPACE,
            cwd=temporary_root,
            label=f"coexistence {label} initial",
        )
        require_pip_check(
            python,
            cwd=temporary_root,
            label=f"coexistence {label} initial pip check",
        )
        run_json_program(
            python,
            DOMAIN_MATRIX_PROGRAM,
            cwd=temporary_root,
            label=f"coexistence {label} full import",
            arguments=["all", ""],
        )

        uninstall_distributions(
            python,
            [example],
            cwd=temporary_root,
            label=f"uninstall leaf example contracts {label}",
        )
        require_installed_workspace(
            python,
            expected_without_example,
            cwd=temporary_root,
            label=f"coexistence {label} after leaf uninstall",
        )
        require_pip_check(
            python,
            cwd=temporary_root,
            label=f"coexistence {label} after leaf uninstall pip check",
        )
        run_json_program(
            python,
            DOMAIN_MATRIX_PROGRAM,
            cwd=temporary_root,
            label=f"coexistence {label} remaining domains",
            arguments=["all_without_examples", "command_platform.examples"],
        )

        install_files(
            python,
            [artifact_for(artifacts, example, "wheel")],
            cwd=temporary_root,
            no_deps=True,
            label=f"reinstall leaf example contracts {label}",
        )
        require_installed_workspace(
            python,
            FULL_CONTRACT_WORKSPACE,
            cwd=temporary_root,
            label=f"coexistence {label} after reinstall",
        )
        require_pip_check(
            python,
            cwd=temporary_root,
            label=f"coexistence {label} after reinstall pip check",
        )
        run_json_program(
            python,
            DOMAIN_MATRIX_PROGRAM,
            cwd=temporary_root,
            label=f"coexistence {label} restored domains",
            arguments=["all", ""],
        )
        results[label] = {
            "install_order": list(order),
            "leaf_distribution": example,
            "leaf_uninstall_and_reinstall": True,
        }
    return results


def run_server_package_matrix(
    artifacts: list[Artifact],
    *,
    distribution: str,
    expected_workspace: tuple[str, ...],
    program: str,
    dist_dir: Path,
    temporary_root: Path,
    arguments: Sequence[str] = (),
) -> dict[str, object]:
    """Verify one service package through wheel and rebuilt sdist environments."""
    results: dict[str, object] = {}
    for source_kind in ("wheel", "sdist"):
        environment = temporary_root / f"server-{distribution}-{source_kind}"
        python = create_venv(environment / "venv")
        source_artifact = artifact_for(artifacts, distribution, source_kind)
        if source_kind == "wheel":
            install_path = source_artifact
        else:
            install_path = build_wheel_from_sdist(
                source_artifact,
                out_dir=temporary_root / f"rebuilt-{distribution}",
                cwd=temporary_root,
            )
            validate_archive(install_path, kind="wheel", distribution=distribution)
        install_files(
            python,
            [install_path],
            cwd=temporary_root,
            find_links=dist_dir,
            label=f"install {distribution} {source_kind} closure",
        )
        require_installed_workspace(
            python,
            expected_workspace,
            cwd=temporary_root,
            label=f"{distribution} {source_kind}",
        )
        require_pip_check(
            python,
            cwd=temporary_root,
            label=f"{distribution} {source_kind} pip check",
        )
        results[source_kind] = run_json_program(
            python,
            program,
            cwd=temporary_root,
            label=f"probe {distribution} {source_kind}",
            arguments=arguments,
        )
    return results


def run_communication_environment(
    artifacts: list[Artifact],
    *,
    dist_dir: Path,
    endpoint: str,
    temporary_root: Path,
) -> dict[str, object]:
    """Verify SDK-only and SDK plus action-utils communication environments."""
    python = create_venv(temporary_root / "communication" / "venv")
    install_files(
        python,
        [artifact_for(artifacts, "command_platform_sdk", "wheel")],
        cwd=temporary_root,
        find_links=dist_dir,
        label="install SDK-only communication environment",
    )
    require_installed_workspace(
        python,
        ("command-platform-sdk",),
        cwd=temporary_root,
        label="SDK-only communication environment",
    )
    require_pip_check(
        python,
        cwd=temporary_root,
        label="SDK-only communication environment pip check",
    )
    sdk_probe = run_json_program(
        python,
        SDK_MINIMAL_PROGRAM,
        cwd=temporary_root,
        label="SDK-only Node communication probe",
        arguments=[endpoint],
    )
    if sdk_probe.get("node_closed") is not True:
        raise RuntimeError("SDK-only Node did not close cleanly")

    install_files(
        python,
        [artifact_for(artifacts, "command_platform_action_utils", "wheel")],
        cwd=temporary_root,
        find_links=dist_dir,
        label="add action-utils to communication environment",
    )
    require_installed_workspace(
        python,
        ("command-platform-sdk", "command-platform-action-utils"),
        cwd=temporary_root,
        label="SDK plus action-utils communication environment",
    )
    require_pip_check(
        python,
        cwd=temporary_root,
        label="SDK plus action-utils pip check",
    )
    action_probe = run_json_program(
        python,
        ACTION_UTILS_PROGRAM,
        cwd=temporary_root,
        label="action-utils isolated package probe",
    )
    communication = run_json_program(
        python,
        COMMUNICATION_PROGRAM,
        cwd=temporary_root,
        label="SDK Service and Action cancel communication probe",
        arguments=[endpoint],
    )
    if (
        communication.get("service_reply") != "echo:delivery"
        or communication.get("action_status") != "ABORTED"
        or communication.get("action_stop_reason") != "USER_CANCEL"
    ):
        raise RuntimeError(f"unexpected communication result: {communication!r}")
    return {
        "sdk_only": sdk_probe,
        "action_utils": action_probe,
        "communication": communication,
    }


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

            contract_record_counts = validate_contract_record_ownership(
                {
                    distribution: artifact_for(artifacts, distribution, "wheel")
                    for distribution in CONTRACT_DISTRIBUTIONS
                }
            )
            domain_matrix = run_domain_install_matrix(
                artifacts,
                dist_dir=dist_dir,
                temporary_root=temporary_root,
            )
            multi_domain = run_multi_domain_order_checks(
                artifacts,
                dist_dir=dist_dir,
                temporary_root=temporary_root,
            )
            resource_manager = run_server_package_matrix(
                artifacts,
                distribution="command_platform_resource_manager",
                expected_workspace=RESOURCE_MANAGER_WORKSPACE,
                program=RESOURCE_MANAGER_PROGRAM,
                dist_dir=dist_dir,
                temporary_root=temporary_root,
            )

            examples_python = create_venv(temporary_root / "examples-venv")
            install_files(
                examples_python,
                [artifact_for(artifacts, "command_platform_example_contracts", "wheel")],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install example-contracts wheel with declared dependencies",
            )
            require_installed_workspace(
                examples_python,
                ("command-platform-example-contracts", "command-platform-sdk"),
                cwd=temporary_root,
                label="example contracts environment",
            )
            require_pip_check(
                examples_python,
                cwd=temporary_root,
                label="example contracts pip check",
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
                    artifact_for(artifacts, "command_platform_web_gateway_contracts", "wheel"),
                ],
                cwd=temporary_root,
                label="install SDK and all product domain contract wheels",
            )
            require_installed_workspace(
                contracts_python,
                (
                    "command-platform-sdk",
                    *(distribution for distribution in PRODUCT_DOMAIN_SCENARIOS),
                ),
                cwd=temporary_root,
                label="all product contract environment",
            )
            require_pip_check(
                contracts_python,
                cwd=temporary_root,
                label="all product contract pip check",
            )
            all_contracts = run_json_program(
                contracts_python,
                ALL_CONTRACTS_PROGRAM,
                cwd=temporary_root,
                label="validate isolated product domain contract install",
            )

            spatial_python = create_venv(temporary_root / "spatial-venv")
            install_files(
                spatial_python,
                [artifact_for(artifacts, "command_platform_spatial", "wheel")],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install spatial wheel with declared dependencies",
            )
            require_installed_workspace(
                spatial_python,
                ("command-platform-common-contracts", "command-platform-spatial"),
                cwd=temporary_root,
                label="spatial wheel environment",
            )
            require_pip_check(
                spatial_python,
                cwd=temporary_root,
                label="spatial wheel pip check",
            )
            spatial = run_json_program(
                spatial_python,
                SPATIAL_PROGRAM,
                cwd=temporary_root,
                label="validate isolated spatial wheel install",
            )

            spatial_sdist_python = create_venv(temporary_root / "spatial-sdist-venv")
            spatial_sdist_wheel = build_wheel_from_sdist(
                artifact_for(artifacts, "command_platform_spatial", "sdist"),
                out_dir=temporary_root / "rebuilt-command_platform_spatial",
                cwd=temporary_root,
            )
            install_files(
                spatial_sdist_python,
                [spatial_sdist_wheel],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install rebuilt spatial sdist wheel",
            )
            require_installed_workspace(
                spatial_sdist_python,
                ("command-platform-common-contracts", "command-platform-spatial"),
                cwd=temporary_root,
                label="spatial sdist environment",
            )
            require_pip_check(
                spatial_sdist_python,
                cwd=temporary_root,
                label="spatial sdist pip check",
            )
            spatial_sdist = run_json_program(
                spatial_sdist_python,
                SPATIAL_PROGRAM,
                cwd=temporary_root,
                label="validate rebuilt spatial sdist wheel",
            )

            action_sdist_python = create_venv(temporary_root / "action-sdist-venv")
            action_sdist_wheel = build_wheel_from_sdist(
                artifact_for(artifacts, "command_platform_action_utils", "sdist"),
                out_dir=temporary_root / "rebuilt-command_platform_action_utils",
                cwd=temporary_root,
            )
            install_files(
                action_sdist_python,
                [action_sdist_wheel],
                cwd=temporary_root,
                find_links=dist_dir,
                label="install rebuilt action-utils sdist wheel",
            )
            require_installed_workspace(
                action_sdist_python,
                ("command-platform-action-utils", "command-platform-sdk"),
                cwd=temporary_root,
                label="action-utils sdist environment",
            )
            require_pip_check(
                action_sdist_python,
                cwd=temporary_root,
                label="action-utils sdist pip check",
            )
            action_sdist = run_json_program(
                action_sdist_python,
                ACTION_UTILS_PROGRAM,
                cwd=temporary_root,
                label="validate rebuilt action-utils sdist wheel",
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
                require_installed_workspace(
                    examples_python,
                    (
                        "command-platform-action-utils",
                        "command-platform-example-contracts",
                        "command-platform-sdk",
                    ),
                    cwd=temporary_root,
                    label="example plus action-utils environment",
                )

                communication_result = run_communication_environment(
                    artifacts,
                    dist_dir=dist_dir,
                    endpoint=router.endpoint,
                    temporary_root=temporary_root,
                )
                gateway = run_server_package_matrix(
                    artifacts,
                    distribution="command_platform_web_gateway",
                    expected_workspace=GATEWAY_WORKSPACE,
                    program=GATEWAY_PROGRAM,
                    dist_dir=dist_dir,
                    temporary_root=temporary_root,
                    arguments=[router.endpoint],
                )

            sdist_python = create_venv(temporary_root / "sdist-venv")
            install_files(
                sdist_python,
                [
                    artifact_for(artifacts, distribution, "sdist")
                    for distribution in CORE_DISTRIBUTIONS
                ],
                cwd=temporary_root,
                label="install all source distributions",
            )
            require_installed_workspace(
                sdist_python,
                CORE_DISTRIBUTIONS,
                cwd=temporary_root,
                label="core source distribution environment",
            )
            require_pip_check(
                sdist_python,
                cwd=temporary_root,
                label="core source distribution pip check",
            )
            sdist_packages = run_json_program(
                sdist_python,
                SDIST_PROGRAM,
                cwd=temporary_root,
                label="validate source distribution install",
            )

            action_utils_probe = require_mapping(
                communication_result.get("action_utils"),
                "action-utils communication environment probe",
            )
            versions = require_mapping(examples_probe.get("versions"), "versions")
            for probe, label in (
                (all_contracts, "product contracts"),
                (action_utils_probe, "action-utils"),
                (spatial, "spatial"),
                (resource_manager.get("wheel"), "resource manager wheel"),
                (gateway.get("wheel"), "gateway wheel"),
                (sdist_packages, "sdist"),
            ):
                probe_mapping = require_mapping(probe, f"{label} install probe")
                versions.update(
                    require_mapping(
                        probe_mapping.get("versions"),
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
                        action_utils_probe.get("module_origins"),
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
                    "communication_minimal_install": True,
                    "contract_domain_wheel_and_sdist_matrix": True,
                    "contract_record_disjoint_ownership": True,
                    "multi_domain_forward_and_reverse_install": True,
                    "product_domains_isolated_install": True,
                    "resource_manager_wheel_and_sdist_isolated_install": True,
                    "spatial_isolated_install": True,
                    "sdist_isolated_install": True,
                    "gateway_isolated_install": True,
                },
                "examples": {
                    "standard": standard_result,
                    "preemption": preemption_result,
                },
                "communication": communication_result,
                "contract_domain_matrix": domain_matrix,
                "contract_record_ownership": contract_record_counts,
                "multi_domain_install_order": multi_domain,
                "resource_manager": resource_manager,
                "gateway": gateway,
                "action_utils_sdist": action_sdist,
                "spatial_sdist": spatial_sdist,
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
                f"{len(artifacts)} artifacts, per-domain wheel/sdist and Pyright gates, "
                "multi-domain order/uninstall, communication, resource manager, gateway, "
                "action/spatial tools, and preemption."
            )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
