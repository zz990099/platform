"""Device Manager core package."""

from device_manager.config import (
    AdapterConfig,
    DeviceManagerConfig,
    ResourceConfig,
    load_device_manager_config,
    parse_device_manager_config,
)
from device_manager.errors import (
    ConfigurationError,
    DeviceManagerCloseError,
    DeviceManagerError,
    PluginError,
    ResourceCloseError,
    ResourceConflictError,
    ResourceContainerClosedError,
    ResourceNotFoundError,
    StartupError,
)
from device_manager.manager import DeviceManager
from device_manager.plugins import (
    ADAPTER_PLUGIN_GROUP,
    RESOURCE_PLUGIN_GROUP,
    resolve_plugin,
)
from device_manager.resources import SharedResources

__version__ = "0.1.0"

__all__ = [
    "ADAPTER_PLUGIN_GROUP",
    "RESOURCE_PLUGIN_GROUP",
    "AdapterConfig",
    "ConfigurationError",
    "DeviceManager",
    "DeviceManagerCloseError",
    "DeviceManagerConfig",
    "DeviceManagerError",
    "PluginError",
    "ResourceCloseError",
    "ResourceConfig",
    "ResourceConflictError",
    "ResourceContainerClosedError",
    "ResourceNotFoundError",
    "SharedResources",
    "StartupError",
    "__version__",
    "load_device_manager_config",
    "parse_device_manager_config",
    "resolve_plugin",
]
