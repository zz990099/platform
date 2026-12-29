"""Workspace smoke tests for the public package skeleton."""

from __future__ import annotations

from importlib.metadata import version

import pytest

import builtin_tasks
import command_platform_contracts
import command_platform_runtime
import command_platform_sdk
import command_platform_utils
import device_devkit
import device_manager
import mock_adapter
import resource_manager
import task_control
import task_devkit
import web_gateway

pytestmark = pytest.mark.unit


def test_public_package_modules_are_importable() -> None:
    """Each workspace package exposes its package and version."""
    assert command_platform_contracts.__version__ == "0.1.0"
    assert command_platform_runtime.__version__ == "0.1.0"
    assert command_platform_sdk.__version__ == "0.1.0"
    assert command_platform_utils.__version__ == "0.1.0"
    assert builtin_tasks.__version__ == "0.1.0"
    assert device_devkit.__version__ == "0.1.0"
    assert device_manager.__version__ == "0.1.0"
    assert mock_adapter.__version__ == "0.1.0"
    assert resource_manager.__version__ == "0.1.0"
    assert task_control.__version__ == "0.1.0"
    assert task_devkit.__version__ == "0.1.0"
    assert web_gateway.__version__ == "0.1.0"


def test_distribution_metadata_matches_workspace_packages() -> None:
    """Installed distributions expose the expected public package names."""
    assert version("command-platform-contracts") == "0.1.0"
    assert version("command-platform-runtime") == "0.1.0"
    assert version("command-platform-sdk") == "0.1.0"
    assert version("command-platform-utils") == "0.1.0"
    assert version("command-platform-builtin-tasks") == "0.1.0"
    assert version("command-platform-device-devkit") == "0.1.0"
    assert version("command-platform-device-manager") == "0.1.0"
    assert version("command-platform-mock-adapter") == "0.1.0"
    assert version("command-platform-resource-manager") == "0.1.0"
    assert version("command-platform-task-control") == "0.1.0"
    assert version("command-platform-task-devkit") == "0.1.0"
    assert version("command-platform-web-gateway") == "0.1.0"
