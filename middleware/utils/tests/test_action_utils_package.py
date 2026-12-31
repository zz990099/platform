"""Package-local unit tests for the public Action utilities package."""

from __future__ import annotations

import pytest

import command_platform_action_utils

pytestmark = pytest.mark.unit


def test_action_utils_package_exports_its_version() -> None:
    """The package exposes its public Action helper and locked version."""
    assert command_platform_action_utils.__all__ == [
        "SimpleActionServer",
        "__version__",
    ]
    assert command_platform_action_utils.SimpleActionServer.__name__ == "SimpleActionServer"
    assert command_platform_action_utils.__version__ == "0.1.0"
