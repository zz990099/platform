"""Workspace smoke tests for the public package skeleton."""

from __future__ import annotations

from importlib.metadata import version

import pytest

import command_platform_contracts
import command_platform_sdk
import command_platform_utils

pytestmark = pytest.mark.unit


def test_public_package_modules_are_importable() -> None:
    """Each workspace package exposes its package and version."""
    assert command_platform_contracts.__version__ == "0.1.0"
    assert command_platform_sdk.__version__ == "0.1.0"
    assert command_platform_utils.__version__ == "0.1.0"


def test_distribution_metadata_matches_workspace_packages() -> None:
    """Installed distributions expose the expected public package names."""
    assert version("command-platform-contracts") == "0.1.0"
    assert version("command-platform-sdk") == "0.1.0"
    assert version("command-platform-utils") == "0.1.0"
