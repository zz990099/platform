"""Positive and negative coverage for workspace import-boundary checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_import_boundaries.py"
FORBIDDEN_SAMPLE = """\
import command_platform_utils
"""

pytestmark = pytest.mark.unit


def test_real_workspace_passes_boundary_check() -> None:
    """The checked-in workspace has no dependency-direction violations."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(ROOT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Import boundary checks passed" in result.stdout


def test_sdk_importing_utils_is_rejected(tmp_path: Path) -> None:
    """A negative sample proves the boundary checker catches reversals."""
    source_file = tmp_path / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(FORBIDDEN_SAMPLE, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_utils'" in result.stderr


def test_contracts_importing_public_sdk_protocol_is_allowed(tmp_path: Path) -> None:
    """Contracts may reference the public SDK protobuf namespace."""
    source_file = (
        tmp_path / "contracts" / "src" / "command_platform_contracts" / "public_protocol.py"
    )
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_sdk.platform.contract.v1 import options_pb2\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_contracts_importing_business_package_is_rejected(tmp_path: Path) -> None:
    """Contracts still cannot depend on business services or Core internals."""
    source_file = tmp_path / "contracts" / "src" / "command_platform_contracts" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_contracts_importing_device_devkit_is_rejected(tmp_path: Path) -> None:
    """Shared resource contracts cannot depend on the device plugin DevKit."""
    source_file = tmp_path / "contracts" / "src" / "command_platform_contracts" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from device_devkit import DeclarationTable\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'device_devkit'" in result.stderr


def test_device_devkit_importing_core_is_rejected(tmp_path: Path) -> None:
    """D02: public plugins cannot import Device Manager core."""
    source_file = tmp_path / "device_devkit" / "src" / "device_devkit" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_device_manager_importing_mock_adapter_is_rejected(tmp_path: Path) -> None:
    """D02: Device Manager core cannot depend on a specific adapter package."""
    source_file = tmp_path / "device_manager" / "src" / "device_manager" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import mock_adapter\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'mock_adapter'" in result.stderr


def test_mock_adapter_importing_core_is_rejected(tmp_path: Path) -> None:
    """D02: the mock plugin remains independent from Device Manager core."""
    source_file = tmp_path / "adapters" / "mock" / "src" / "mock_adapter" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_manager\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'device_manager'" in result.stderr


def test_mock_adapter_importing_public_devkit_is_allowed(tmp_path: Path) -> None:
    """D02: adapters may depend on the public development kit."""
    source_file = tmp_path / "adapters" / "mock" / "src" / "mock_adapter" / "good.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import device_devkit\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_task_devkit_importing_task_control_is_rejected(tmp_path: Path) -> None:
    """Public task plugins cannot depend on Task Control internals."""
    source_file = tmp_path / "task_devkit" / "src" / "task_devkit" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_builtin_tasks_importing_task_control_is_rejected(tmp_path: Path) -> None:
    """Built-in plugins are discovered by Task Control rather than importing it."""
    source_file = tmp_path / "tasks" / "builtin" / "src" / "builtin_tasks" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_task_control_importing_builtin_tasks_is_rejected(tmp_path: Path) -> None:
    """Task Control discovers plugins through metadata rather than hardcoding builtins."""
    source_file = tmp_path / "task_control" / "src" / "task_control" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import builtin_tasks\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'builtin_tasks'" in result.stderr


def test_builtin_tasks_importing_task_devkit_is_allowed(tmp_path: Path) -> None:
    """Built-in plugins use the same public development kit as external plugins."""
    source_file = tmp_path / "tasks" / "builtin" / "src" / "builtin_tasks" / "good.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_devkit\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_resource_manager_importing_utils_is_rejected(tmp_path: Path) -> None:
    """Resource Manager cannot depend on platform utility or device packages."""
    source_file = tmp_path / "resource_manager" / "src" / "resource_manager" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("from command_platform_utils import FrameGraph\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_utils'" in result.stderr


def test_service_runtime_support_package_is_allowed(tmp_path: Path) -> None:
    """Deployment services share dependency-free local control, metrics, and logging helpers."""
    source_file = tmp_path / "task_control" / "src" / "task_control" / "good.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_runtime import MetricsRegistry, SiteControlStore\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_sdk_importing_runtime_support_is_rejected(tmp_path: Path) -> None:
    """The public SDK remains independent from deployment-only runtime support."""
    source_file = tmp_path / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_runtime import MetricsRegistry\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_runtime'" in result.stderr


def test_resource_manager_importing_contracts_and_sdk_is_allowed(tmp_path: Path) -> None:
    """Resource Manager may depend only on public contracts and the SDK."""
    source_file = tmp_path / "resource_manager" / "src" / "resource_manager" / "good.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform_contracts.resources.v1.bindings import validate_claim\n"
        "from command_platform_sdk import Node\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_web_gateway_importing_service_core_is_rejected(tmp_path: Path) -> None:
    """Gateway depends only on public contracts, SDK, utils, and generic Web libraries."""
    source_file = tmp_path / "web_gateway" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("import task_control\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'task_control'" in result.stderr


def test_web_gateway_importing_public_packages_is_allowed(tmp_path: Path) -> None:
    """Gateway may use the public SDK, contracts, and static utilities."""
    source_file = tmp_path / "web_gateway" / "src" / "web_gateway" / "good.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform.resources.v1 import resource_pb2\n"
        "from command_platform_utils import FrameGraph\n"
        "from command_platform_sdk import Node, ServiceClient\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_web_gateway_action_client_import_is_rejected(tmp_path: Path) -> None:
    """Gateway must never acquire an ActionClient or bypass Task Control."""
    source_file = tmp_path / "web_gateway" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "from command_platform_sdk import ActionClient\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import symbol 'command_platform_sdk.ActionClient'" in result.stderr


def test_web_gateway_action_client_attribute_is_rejected(tmp_path: Path) -> None:
    """Gateway cannot access ActionClient through a module alias either."""
    source_file = tmp_path / "web_gateway" / "src" / "web_gateway" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "import command_platform_sdk as sdk\nclient_type = sdk.ActionClient\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import symbol 'command_platform_sdk.ActionClient'" in result.stderr
