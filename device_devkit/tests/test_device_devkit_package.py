"""Package-local checks for the public device development kit."""

from __future__ import annotations

import pytest

import device_devkit

pytestmark = pytest.mark.unit


def test_device_devkit_exports_version() -> None:
    """The package exposes its locked version and public DevKit API."""
    assert device_devkit.__version__ == "0.1.0"
    assert set(device_devkit.__all__) == {
        "PLATFORM_RESERVED_UIDS",
        "ActionDeclaration",
        "AdapterContext",
        "DeclarationError",
        "DeclarationTable",
        "DeviceActionHandler",
        "DeviceAdapter",
        "DeviceHost",
        "DeviceInstance",
        "DeviceServiceHandler",
        "EventDeclaration",
        "EventPublishError",
        "InterfaceKind",
        "ResourceProvider",
        "ServiceDeclaration",
        "__version__",
    }
