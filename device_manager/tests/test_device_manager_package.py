"""Package-local checks for Device Manager core."""

from __future__ import annotations

import pytest

import device_manager

pytestmark = pytest.mark.unit


def test_device_manager_exports_version() -> None:
    """The package exposes one locked version."""
    assert device_manager.__version__ == "0.1.0"
    assert device_manager.__all__ == ["__version__"]
