"""Package-local checks for the public device development kit."""

from __future__ import annotations

import pytest

import device_devkit

pytestmark = pytest.mark.unit


def test_device_devkit_exports_version() -> None:
    """The package exposes one locked version."""
    assert device_devkit.__version__ == "0.1.0"
    assert device_devkit.__all__ == ["__version__"]
