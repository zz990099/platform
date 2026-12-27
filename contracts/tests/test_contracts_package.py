"""Package-local unit tests for the public contracts skeleton."""

from __future__ import annotations

import pytest

import command_platform_contracts

pytestmark = pytest.mark.unit


def test_contracts_package_exports_its_version() -> None:
    """The package exposes the locked public version through its exported name."""
    assert command_platform_contracts.__all__ == ["__version__"]
    assert command_platform_contracts.__version__ == "0.1.0"
