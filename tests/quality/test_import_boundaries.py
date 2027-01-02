"""Positive and negative coverage for workspace import-boundary checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_import_boundaries.py"
FORBIDDEN_SAMPLE = """\
import command_platform_action_utils
"""
MEMBER_DISTRIBUTIONS = {
    "applications/inspection/contracts": "command-platform-inspection-contracts",
    "applications/inspection/server": "command-platform-inspection-server",
    "examples/phase1/contracts": "command-platform-example-contracts",
    "middleware/sdk": "command-platform-sdk",
    "middleware/utils": "command-platform-action-utils",
    "modules/common/behavior_tree": "command-platform-behavior-tree",
    "modules/common/contracts": "command-platform-common-contracts",
    "modules/common/spatial": "command-platform-spatial",
    "modules/device_manager/adapters/mock": "command-platform-mock-adapter",
    "modules/device_manager/contracts": "command-platform-device-contracts",
    "modules/device_manager/devkit": "command-platform-device-devkit",
    "modules/device_manager/server": "command-platform-device-manager",
    "modules/device_manager/bt_nodes": "command-platform-device-bt-nodes",
    "modules/resource_manager/bt_nodes": "command-platform-resource-bt-nodes",
    "modules/resource_manager/contracts": "command-platform-resource-contracts",
    "modules/resource_manager/server": "command-platform-resource-manager",
    "modules/task_control/contracts": "command-platform-task-contracts",
    "modules/task_control/devkit": "command-platform-task-devkit",
    "modules/task_control/server": "command-platform-task-control",
    "modules/task_control/tasks/builtin/contracts": "command-platform-builtin-task-contracts",
    "modules/task_control/tasks/builtin/plugin": "command-platform-builtin-tasks",
    "modules/web_gateway/contracts": "command-platform-web-gateway-contracts",
    "modules/web_gateway/server": "command-platform-web-gateway",
}

pytestmark = pytest.mark.unit


def run_script(root: Path, source_file: Path | None = None) -> subprocess.CompletedProcess[str]:
    if source_file is not None:
        relative = source_file.relative_to(root)
        parts = relative.parts
        src_index = parts.index("src")
        member = Path(*parts[:src_index]).as_posix()
        package = Path("src", *parts[src_index + 1 : -1]).as_posix()
        if member not in MEMBER_DISTRIBUTIONS:
            raise AssertionError(f"test fixture has unknown workspace member: {member}")
        distribution = MEMBER_DISTRIBUTIONS[member]
        (root / "pyproject.toml").write_text(
            '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
            f'[tool.uv.workspace]\nmembers = ["{member}"]\n',
            encoding="utf-8",
        )
        (root / member / "pyproject.toml").write_text(
            f'[project]\nname = "{distribution}"\nversion = "0.1.0"\n\n'
            "[tool.hatch.build.targets.wheel]\n"
            f'packages = ["{package}"]\n',
            encoding="utf-8",
        )
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_real_workspace_passes_boundary_check() -> None:
    """The checked-in workspace has no dependency-direction violations."""
    result = run_script(ROOT)
    assert result.returncode == 0, result.stderr
    assert "Import boundary checks passed" in result.stdout


def test_sdk_importing_action_utils_is_rejected(tmp_path: Path) -> None:
    """The SDK remains independent from higher-level Action utilities."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(FORBIDDEN_SAMPLE, encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_action_utils'" in result.stderr


def test_sdk_importing_legacy_utils_is_rejected(tmp_path: Path) -> None:
    """The removed aggregate utility root cannot reappear in middleware."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform_utils\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_utils'" in result.stderr


def test_sdk_importing_spatial_is_rejected(tmp_path: Path) -> None:
    """The SDK remains independent from spatial utilities."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform_spatial\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_spatial'" in result.stderr


def test_sdk_importing_behavior_tree_is_rejected(tmp_path: Path) -> None:
    """The communication SDK must not depend on the behavior-tree package."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform_behavior_tree\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_behavior_tree'" in result.stderr


def test_behavior_tree_importing_sdk_is_allowed(tmp_path: Path) -> None:
    """Behavior trees may use the public communication SDK."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "behavior_tree"
        / "src"
        / "command_platform_behavior_tree"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform_sdk import Node\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_behavior_tree_importing_business_core_is_rejected(tmp_path: Path) -> None:
    """The common behavior-tree library must not import a business Core."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "behavior_tree"
        / "src"
        / "command_platform_behavior_tree"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_behavior_tree_importing_contract_namespace_is_rejected(tmp_path: Path) -> None:
    """Behavior trees cannot acquire business contracts through the shared namespace."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "behavior_tree"
        / "src"
        / "command_platform_behavior_tree"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform.common.v1 import task_pb2\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform'" in result.stderr


def test_behavior_tree_importing_background_custodian_is_rejected(tmp_path: Path) -> None:
    """The package uses the tick generator directly, without BehaviourTree tick_tock."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "behavior_tree"
        / "src"
        / "command_platform_behavior_tree"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from py_trees.trees import BehaviourTree\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import symbol 'py_trees.trees.BehaviourTree'" in result.stderr


def test_resource_bt_nodes_importing_public_dependencies_is_allowed(tmp_path: Path) -> None:
    """The resource plugin may use public behavior-tree, SDK, and contract packages."""
    source_file = (
        tmp_path
        / "modules"
        / "resource_manager"
        / "bt_nodes"
        / "src"
        / "command_platform_resource_bt_nodes"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.common.v1 import task_pb2\n"
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform_behavior_tree import NodeSpec\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_device_bt_nodes_importing_public_dependencies_is_allowed(tmp_path: Path) -> None:
    """The device plugin may use public behavior-tree, SDK, and contract packages."""
    source_file = (
        tmp_path
        / "modules"
        / "device_manager"
        / "bt_nodes"
        / "src"
        / "command_platform_device_bt_nodes"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.common.v1 import task_pb2\n"
        "from command_platform.devices.v1 import device_pb2\n"
        "from command_platform_behavior_tree import NodeSpec\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_device_bt_nodes_importing_server_or_other_domain_is_rejected(tmp_path: Path) -> None:
    """The device plugin must not depend on business Core or another domain."""
    source_file = (
        tmp_path
        / "modules"
        / "device_manager"
        / "bt_nodes"
        / "src"
        / "command_platform_device_bt_nodes"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "import device_manager\nfrom command_platform.resources.v1 import resource_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr
    assert "forbidden import module 'command_platform.resources'" in result.stderr


def test_resource_bt_nodes_importing_server_or_other_domain_is_rejected(tmp_path: Path) -> None:
    """The resource plugin must not depend on business Core or other domain contracts."""
    source_file = (
        tmp_path
        / "modules"
        / "resource_manager"
        / "bt_nodes"
        / "src"
        / "command_platform_resource_bt_nodes"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "import resource_manager\nfrom command_platform.devices.v1 import device_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'resource_manager'" in result.stderr
    assert "forbidden import module 'command_platform.devices'" in result.stderr


def test_action_utils_importing_sdk_is_allowed(tmp_path: Path) -> None:
    """Action utilities may build on the public SDK."""
    source_file = (
        tmp_path / "middleware" / "utils" / "src" / "command_platform_action_utils" / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform_sdk import Node\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_action_utils_importing_contracts_is_rejected(tmp_path: Path) -> None:
    """Action utilities must not acquire contracts or business dependencies."""
    source_file = (
        tmp_path / "middleware" / "utils" / "src" / "command_platform_action_utils" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform.common.v1 import task_pb2\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform'" in result.stderr


def test_spatial_importing_common_contracts_is_allowed(tmp_path: Path) -> None:
    """Spatial utilities may use common geometry contracts."""
    source_file = (
        tmp_path / "modules" / "common" / "spatial" / "src" / "command_platform_spatial" / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.common.v1 import geometry_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_spatial_importing_sdk_is_rejected(tmp_path: Path) -> None:
    """Spatial utilities do not depend directly on the SDK."""
    source_file = (
        tmp_path / "modules" / "common" / "spatial" / "src" / "command_platform_spatial" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform_sdk\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_sdk'" in result.stderr


def test_device_contracts_importing_public_sdk_protocol_is_allowed(tmp_path: Path) -> None:
    """Device contracts may reference the public SDK Protobuf namespace."""
    source_file = (
        tmp_path
        / "modules"
        / "device_manager"
        / "contracts"
        / "src"
        / "command_platform"
        / "devices"
        / "v1"
        / "public_protocol.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_sdk.platform.contract.v1 import options_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_common_contracts_importing_business_package_is_rejected(tmp_path: Path) -> None:
    """Common contracts cannot depend on business services or Core internals."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "contracts"
        / "src"
        / "command_platform"
        / "common"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_resource_contracts_importing_device_devkit_is_rejected(tmp_path: Path) -> None:
    """Resource contracts cannot depend on the device plugin DevKit."""
    source_file = (
        tmp_path
        / "modules"
        / "resource_manager"
        / "contracts"
        / "src"
        / "command_platform"
        / "resources"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from device_devkit import DeclarationTable\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_devkit'" in result.stderr


def test_common_contracts_importing_device_domain_is_rejected(tmp_path: Path) -> None:
    """Common contracts cannot acquire another domain through the shared namespace."""
    source_file = (
        tmp_path
        / "modules"
        / "common"
        / "contracts"
        / "src"
        / "command_platform"
        / "common"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.devices.v1 import device_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import module 'command_platform.devices'" in result.stderr


def test_task_contracts_importing_builtin_task_domain_is_rejected(tmp_path: Path) -> None:
    """Generic task contracts cannot depend on built-in task parameters."""
    source_file = (
        tmp_path
        / "modules"
        / "task_control"
        / "contracts"
        / "src"
        / "command_platform"
        / "tasks"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.builtin_tasks.v1 import move_to_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import module 'command_platform.builtin_tasks'" in result.stderr


def test_builtin_task_contracts_importing_common_domain_is_allowed(tmp_path: Path) -> None:
    """Built-in task contracts may use common geometry and TaskHeader types."""
    source_file = (
        tmp_path
        / "modules"
        / "task_control"
        / "tasks"
        / "builtin"
        / "contracts"
        / "src"
        / "command_platform"
        / "builtin_tasks"
        / "v1"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.common.v1 import geometry_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_example_contracts_importing_other_domain_is_rejected(tmp_path: Path) -> None:
    """Teaching contracts stay independent from product domain contracts."""
    source_file = (
        tmp_path
        / "examples"
        / "phase1"
        / "contracts"
        / "src"
        / "command_platform"
        / "examples"
        / "v1"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform.tasks.v1\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import module 'command_platform.tasks'" in result.stderr


def test_inspection_server_uses_public_packages_only(tmp_path: Path) -> None:
    """The standalone example may use public contracts, SDK, and behavior trees."""
    source_file = (
        tmp_path
        / "applications"
        / "inspection"
        / "server"
        / "src"
        / "inspection_server"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.devices.v1 import navigation_pb2\n"
        "from command_platform_behavior_tree import ActionNode\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_inspection_server_importing_business_core_is_rejected(tmp_path: Path) -> None:
    """The example server cannot acquire Device Manager or other Core internals."""
    source_file = (
        tmp_path / "applications" / "inspection" / "server" / "src" / "inspection_server" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_product_package_importing_inspection_application_is_rejected(tmp_path: Path) -> None:
    """Platform packages cannot acquire the application-specific inspection domain."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.inspection.v1 import inspection_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert (
        "forbidden import root 'command_platform'" in result.stderr
        or "forbidden import module 'command_platform.inspection'" in result.stderr
    )


def test_device_devkit_importing_core_is_rejected(tmp_path: Path) -> None:
    """D02: public plugins cannot import Device Manager core."""
    source_file = (
        tmp_path / "modules" / "device_manager" / "devkit" / "src" / "device_devkit" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_device_manager_importing_mock_adapter_is_rejected(tmp_path: Path) -> None:
    """D02: Device Manager core cannot depend on a specific adapter package."""
    source_file = (
        tmp_path / "modules" / "device_manager" / "server" / "src" / "device_manager" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import mock_adapter\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'mock_adapter'" in result.stderr


def test_mock_adapter_importing_core_is_rejected(tmp_path: Path) -> None:
    """D02: the mock plugin remains independent from Device Manager core."""
    source_file = (
        tmp_path
        / "modules"
        / "device_manager"
        / "adapters"
        / "mock"
        / "src"
        / "mock_adapter"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_mock_adapter_importing_public_devkit_is_allowed(tmp_path: Path) -> None:
    """D02: adapters may depend on the public development kit."""
    source_file = (
        tmp_path
        / "modules"
        / "device_manager"
        / "adapters"
        / "mock"
        / "src"
        / "mock_adapter"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_devkit\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_task_devkit_importing_task_control_is_rejected(tmp_path: Path) -> None:
    """Public task plugins cannot depend on Task Control internals."""
    source_file = (
        tmp_path / "modules" / "task_control" / "devkit" / "src" / "task_devkit" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_builtin_tasks_importing_task_control_is_rejected(tmp_path: Path) -> None:
    """Built-in plugins are discovered by Task Control rather than importing it."""
    source_file = (
        tmp_path
        / "modules"
        / "task_control"
        / "tasks"
        / "builtin"
        / "plugin"
        / "src"
        / "builtin_tasks"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_task_control_importing_builtin_tasks_is_rejected(tmp_path: Path) -> None:
    """Task Control discovers plugins through metadata rather than hardcoding builtins."""
    source_file = (
        tmp_path / "modules" / "task_control" / "server" / "src" / "task_control" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import builtin_tasks\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'builtin_tasks'" in result.stderr


def test_builtin_tasks_importing_task_devkit_is_allowed(tmp_path: Path) -> None:
    """Built-in plugins use the same public development kit as external plugins."""
    source_file = (
        tmp_path
        / "modules"
        / "task_control"
        / "tasks"
        / "builtin"
        / "plugin"
        / "src"
        / "builtin_tasks"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_devkit\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_resource_manager_importing_spatial_is_rejected(tmp_path: Path) -> None:
    """Resource Manager cannot depend on spatial or device packages."""
    source_file = (
        tmp_path / "modules" / "resource_manager" / "server" / "src" / "resource_manager" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform_spatial import FrameGraph\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_spatial'" in result.stderr


def test_service_runtime_support_package_is_allowed(tmp_path: Path) -> None:
    """Deployment services share dependency-free local control, metrics, and logging helpers."""
    source_file = (
        tmp_path / "modules" / "task_control" / "server" / "src" / "task_control" / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_runtime import MetricsRegistry, SiteControlStore\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_sdk_importing_runtime_support_is_rejected(tmp_path: Path) -> None:
    """The public SDK remains independent from deployment-only runtime support."""
    source_file = tmp_path / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_runtime import MetricsRegistry\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_runtime'" in result.stderr


def test_resource_manager_importing_contracts_and_sdk_is_allowed(tmp_path: Path) -> None:
    """Resource Manager may depend only on public contracts and the SDK."""
    source_file = (
        tmp_path
        / "modules"
        / "resource_manager"
        / "server"
        / "src"
        / "resource_manager"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform.resources.v1.bindings import validate_claim\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_web_gateway_importing_service_core_is_rejected(tmp_path: Path) -> None:
    """Gateway depends only on public contracts, SDK, spatial, and generic Web libraries."""
    source_file = tmp_path / "modules" / "web_gateway" / "server" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_web_gateway_importing_public_packages_is_allowed(tmp_path: Path) -> None:
    """Gateway may use the public SDK, contracts, and spatial utilities."""
    source_file = (
        tmp_path / "modules" / "web_gateway" / "server" / "src" / "web_gateway" / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform_spatial import FrameGraph\n"
        "from command_platform_sdk import Node, ServiceClient\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_web_gateway_importing_action_utils_is_rejected(tmp_path: Path) -> None:
    """Gateway must not acquire server-side Action utilities."""
    source_file = tmp_path / "modules" / "web_gateway" / "server" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import command_platform_action_utils\n", encoding="utf-8")

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_action_utils'" in result.stderr


def test_web_gateway_action_client_import_is_rejected(tmp_path: Path) -> None:
    """Gateway must never acquire an ActionClient or bypass Task Control."""
    source_file = tmp_path / "modules" / "web_gateway" / "server" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_sdk import ActionClient\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import symbol 'command_platform_sdk.ActionClient'" in result.stderr


def test_web_gateway_action_client_attribute_is_rejected(tmp_path: Path) -> None:
    """Gateway cannot access ActionClient through a module alias either."""
    source_file = tmp_path / "modules" / "web_gateway" / "server" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "import command_platform_sdk as sdk\nclient_type = sdk.ActionClient\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import symbol 'command_platform_sdk.ActionClient'" in result.stderr


def test_web_contracts_importing_public_dependencies_is_allowed(tmp_path: Path) -> None:
    """Web contracts may use their declared common and device message dependencies."""
    source_file = (
        tmp_path
        / "modules"
        / "web_gateway"
        / "contracts"
        / "src"
        / "command_platform"
        / "web"
        / "v1"
        / "good.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.common.v1 import geometry_pb2\n"
        "from command_platform.devices.v1 import device_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 0, result.stderr


def test_web_contracts_importing_other_domains_is_rejected(tmp_path: Path) -> None:
    """Web contracts remain independent from runtime clients and other domains."""
    source_file = (
        tmp_path
        / "modules"
        / "web_gateway"
        / "contracts"
        / "src"
        / "command_platform"
        / "web"
        / "v1"
        / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import module 'command_platform.resources'" in result.stderr
    assert "forbidden import root 'command_platform_sdk'" in result.stderr


def test_non_gateway_package_importing_web_contracts_is_rejected(tmp_path: Path) -> None:
    """Only the Web Gateway package may consume the public Web contract module."""
    source_file = (
        tmp_path / "modules" / "task_control" / "server" / "src" / "task_control" / "bad.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.web.v1 import gateway_pb2\n",
        encoding="utf-8",
    )

    result = run_script(tmp_path, source_file)
    assert result.returncode == 1
    assert "forbidden import module 'command_platform.web'" in result.stderr


def test_missing_boundary_policy_or_source_root_is_rejected(tmp_path: Path) -> None:
    """Current metadata cannot silently omit a workspace project or source tree."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["unknown"]\n',
        encoding="utf-8",
    )
    unknown = tmp_path / "unknown"
    (unknown / "src" / "unknown_package").mkdir(parents=True)
    (unknown / "src" / "unknown_package" / "__init__.py").write_text("", encoding="utf-8")
    (unknown / "pyproject.toml").write_text(
        '[project]\nname = "command-platform-unknown"\nversion = "0.1.0"\n\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/unknown_package"]\n',
        encoding="utf-8",
    )
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "has no import-boundary policy" in result.stderr

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["middleware/sdk"]\n',
        encoding="utf-8",
    )
    sdk = tmp_path / "middleware" / "sdk"
    sdk.mkdir(parents=True)
    (sdk / "pyproject.toml").write_text(
        '[project]\nname = "command-platform-sdk"\nversion = "0.1.0"\n\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/missing"]\n',
        encoding="utf-8",
    )
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "package path is missing" in result.stderr
