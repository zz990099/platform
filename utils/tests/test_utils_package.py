"""Package-local unit tests for the public utils skeleton."""

from __future__ import annotations

import pytest

import command_platform_utils

pytestmark = pytest.mark.unit


def test_utils_package_exports_its_version() -> None:
    """The package exposes SimpleActionServer and its locked public version."""
    assert command_platform_utils.__all__ == ["SimpleActionServer", "__version__"]
    assert command_platform_utils.SimpleActionServer.__name__ == "SimpleActionServer"
    assert command_platform_utils.__version__ == "0.1.0"
