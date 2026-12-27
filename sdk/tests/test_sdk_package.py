"""Package-local unit tests for the public SDK skeleton."""

from __future__ import annotations

import pytest

import command_platform_sdk

pytestmark = pytest.mark.unit


def test_sdk_package_exports_its_version() -> None:
    """The package exposes the locked public version through its exported name."""
    assert command_platform_sdk.__all__ == ["__version__"]
    assert command_platform_sdk.__version__ == "0.1.0"
