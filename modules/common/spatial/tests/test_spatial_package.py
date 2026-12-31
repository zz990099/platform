"""Package-local unit tests for the public spatial package."""

from __future__ import annotations

import pytest

import command_platform_spatial

pytestmark = pytest.mark.unit


def test_spatial_package_exports_its_version() -> None:
    """The package exposes its public spatial utilities and locked version."""
    assert command_platform_spatial.__all__ == [
        "FrameConfigError",
        "FrameGraph",
        "FrameUnavailable",
        "InvalidFrameIdError",
        "InvalidPositionError",
        "InvalidQuaternionError",
        "QuaternionValue",
        "RigidTransform",
        "Vec3",
        "__version__",
        "validate_frame_id",
    ]
    assert command_platform_spatial.FrameGraph.__name__ == "FrameGraph"
    assert command_platform_spatial.__version__ == "0.1.0"
