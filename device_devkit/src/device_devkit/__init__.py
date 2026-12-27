"""Public device adapter development kit."""

from device_devkit.api import (
    PLATFORM_RESERVED_UIDS,
    ActionDeclaration,
    AdapterContext,
    DeclarationError,
    DeclarationTable,
    DeviceActionHandler,
    DeviceAdapter,
    DeviceHost,
    DeviceInstance,
    DeviceServiceHandler,
    EventDeclaration,
    EventPublishError,
    InterfaceKind,
    ResourceProvider,
    ServiceDeclaration,
)

__version__ = "0.1.0"

__all__ = [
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
]
