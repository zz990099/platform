"""Workspace smoke tests for the public package skeleton."""

from __future__ import annotations

from importlib.metadata import version
from pathlib import Path
from typing import cast

import pytest
from scripts import check_workspace_inventory

import builtin_tasks
import command_platform.builtin_tasks
import command_platform.common
import command_platform.devices
import command_platform.examples
import command_platform.inspection
import command_platform.resources
import command_platform.tasks
import command_platform.web
import command_platform_action_utils
import command_platform_behavior_tree
import command_platform_device_bt_nodes
import command_platform_resource_bt_nodes
import command_platform_runtime
import command_platform_sdk
import command_platform_spatial
import device_devkit
import device_manager
import inspection_server
import mock_adapter
import resource_manager
import task_control
import task_devkit
import web_gateway

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def test_public_package_modules_are_importable() -> None:
    """Each workspace package exposes its package and version."""
    assert command_platform.builtin_tasks.__name__ == "command_platform.builtin_tasks"
    assert command_platform.common.__name__ == "command_platform.common"
    assert command_platform.devices.__name__ == "command_platform.devices"
    assert command_platform.examples.__name__ == "command_platform.examples"
    assert command_platform.inspection.__name__ == "command_platform.inspection"
    assert command_platform.resources.__name__ == "command_platform.resources"
    assert command_platform.tasks.__name__ == "command_platform.tasks"
    assert command_platform.web.__name__ == "command_platform.web"
    assert command_platform_action_utils.__version__ == "0.1.0"
    assert command_platform_behavior_tree.__version__ == "0.1.0"
    assert command_platform_device_bt_nodes.__version__ == "0.1.0"
    assert command_platform_runtime.__version__ == "0.1.0"
    assert command_platform_sdk.__version__ == "0.1.0"
    assert command_platform_spatial.__version__ == "0.1.0"
    assert command_platform_resource_bt_nodes.__version__ == "0.1.0"
    assert builtin_tasks.__version__ == "0.1.0"
    assert device_devkit.__version__ == "0.1.0"
    assert device_manager.__version__ == "0.1.0"
    assert inspection_server.__version__ == "0.1.0"
    assert mock_adapter.__version__ == "0.1.0"
    assert resource_manager.__version__ == "0.1.0"
    assert task_control.__version__ == "0.1.0"
    assert task_devkit.__version__ == "0.1.0"
    assert web_gateway.__version__ == "0.1.0"


def test_distribution_metadata_matches_workspace_packages() -> None:
    """Installed distributions expose the expected public package names."""
    assert version("command-platform-action-utils") == "0.1.0"
    assert version("command-platform-behavior-tree") == "0.1.0"
    assert version("command-platform-builtin-task-contracts") == "0.1.0"
    assert version("command-platform-common-contracts") == "0.1.0"
    assert version("command-platform-device-bt-nodes") == "0.1.0"
    assert version("command-platform-device-contracts") == "0.1.0"
    assert version("command-platform-example-contracts") == "0.1.0"
    assert version("command-platform-inspection-contracts") == "0.1.0"
    assert version("command-platform-inspection-server") == "0.1.0"
    assert version("command-platform-resource-contracts") == "0.1.0"
    assert version("command-platform-resource-bt-nodes") == "0.1.0"
    assert version("command-platform-runtime") == "0.1.0"
    assert version("command-platform-sdk") == "0.1.0"
    assert version("command-platform-spatial") == "0.1.0"
    assert version("command-platform-task-contracts") == "0.1.0"
    assert version("command-platform-builtin-tasks") == "0.1.0"
    assert version("command-platform-device-devkit") == "0.1.0"
    assert version("command-platform-device-manager") == "0.1.0"
    assert version("command-platform-mock-adapter") == "0.1.0"
    assert version("command-platform-resource-manager") == "0.1.0"
    assert version("command-platform-task-control") == "0.1.0"
    assert version("command-platform-task-devkit") == "0.1.0"
    assert version("command-platform-web-gateway-contracts") == "0.1.0"
    assert version("command-platform-web-gateway") == "0.1.0"


def test_workspace_inventory_and_check_coverage() -> None:
    """Every current project is discovered and covered by configured quality gates."""
    inventory = check_workspace_inventory.collect_inventory(ROOT)
    assert inventory["project_count"] == 24
    raw_projects = inventory["projects"]
    assert isinstance(raw_projects, list)
    distributions: set[str] = set()
    for raw_project in cast(list[object], raw_projects):
        assert isinstance(raw_project, dict)
        project = cast(dict[str, object], raw_project)
        distribution = project.get("distribution")
        assert isinstance(distribution, str)
        distributions.add(distribution)
    assert distributions == check_workspace_inventory.CURRENT_DISTRIBUTIONS
