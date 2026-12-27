"""Package-local unit tests for the public utils skeleton."""

from __future__ import annotations

import pytest

import command_platform_utils

pytestmark = pytest.mark.unit


def test_utils_package_exports_its_version() -> None:
    """The package exposes its public utilities and locked version."""
    assert command_platform_utils.__all__ == [
        "FrameConfigError",
        "FrameGraph",
        "FrameUnavailable",
        "InvalidFrameIdError",
        "InvalidPositionError",
        "InvalidQuaternionError",
        "QuaternionValue",
        "RigidTransform",
        "SimpleActionServer",
        "Vec3",
        "__version__",
        "validate_frame_id",
    ]
    assert command_platform_utils.SimpleActionServer.__name__ == "SimpleActionServer"
    assert command_platform_utils.FrameGraph.__name__ == "FrameGraph"
    assert command_platform_utils.__version__ == "0.1.0"
