"""Package-local checks for Device Manager core."""

from __future__ import annotations

import pytest

import device_manager

pytestmark = pytest.mark.unit


def test_device_manager_exports_version() -> None:
    """The package exposes its locked version and public host API."""
    assert device_manager.__version__ == "0.1.0"
    assert set(device_manager.__all__) == {
        "ADAPTER_PLUGIN_GROUP",
        "RESOURCE_PLUGIN_GROUP",
        "AdapterConfig",
        "ConfigurationError",
        "DeviceManager",
        "DeviceManagerCloseError",
        "DeviceManagerConfig",
        "DeviceManagerError",
        "DeviceManagerProcessConfig",
        "DeviceManagerRuntime",
        "DeviceIndex",
        "DeviceIndexError",
        "DeviceOwnershipError",
        "DeviceSourceError",
        "DeviceStateError",
        "EventPublisher",
        "GET_DEVICE_SPEC",
        "LIST_DEVICES_SPEC",
        "PluginError",
        "ResourceCloseError",
        "ResourceConfig",
        "ResourceConflictError",
        "ResourceContainerClosedError",
        "ResourceNotFoundError",
        "SharedResources",
        "StartupHook",
        "StartupError",
        "StatePublisher",
        "__version__",
        "load_device_manager_config",
        "load_device_manager_process_config",
        "parse_device_manager_config",
        "parse_device_manager_process_config",
        "resolve_plugin",
    }
