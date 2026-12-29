"""Device Manager core package."""

from device_manager.config import (
    AdapterConfig,
    DeviceManagerConfig,
    DeviceManagerProcessConfig,
    ResourceConfig,
    load_device_manager_config,
    load_device_manager_process_config,
    parse_device_manager_config,
    parse_device_manager_process_config,
)
from device_manager.errors import (
    ConfigurationError,
    DeviceIndexError,
    DeviceManagerCloseError,
    DeviceManagerError,
    DeviceOwnershipError,
    DeviceSourceError,
    DeviceStateError,
    PluginError,
    ResourceCloseError,
    ResourceConflictError,
    ResourceContainerClosedError,
    ResourceNotFoundError,
    StartupError,
)
from device_manager.index import DeviceIndex, EventPublisher, StatePublisher
from device_manager.manager import DeviceManager, StartupHook
from device_manager.plugins import (
    ADAPTER_PLUGIN_GROUP,
    RESOURCE_PLUGIN_GROUP,
    resolve_plugin,
)
from device_manager.resources import SharedResources
from device_manager.runtime import (
    GET_DEVICE_SPEC,
    LIST_DEVICES_SPEC,
    DeviceManagerRuntime,
)

__version__ = "0.1.0"

__all__ = [
    "ADAPTER_PLUGIN_GROUP",
    "GET_DEVICE_SPEC",
    "LIST_DEVICES_SPEC",
    "RESOURCE_PLUGIN_GROUP",
    "AdapterConfig",
    "ConfigurationError",
    "DeviceIndex",
    "DeviceIndexError",
    "DeviceManager",
    "DeviceManagerCloseError",
    "DeviceManagerConfig",
    "DeviceManagerError",
    "DeviceManagerProcessConfig",
    "DeviceManagerRuntime",
    "DeviceOwnershipError",
    "DeviceSourceError",
    "DeviceStateError",
    "EventPublisher",
    "PluginError",
    "ResourceCloseError",
    "ResourceConfig",
    "ResourceConflictError",
    "ResourceContainerClosedError",
    "ResourceNotFoundError",
    "SharedResources",
    "StartupError",
    "StartupHook",
    "StatePublisher",
    "__version__",
    "load_device_manager_config",
    "load_device_manager_process_config",
    "parse_device_manager_config",
    "parse_device_manager_process_config",
    "resolve_plugin",
]
