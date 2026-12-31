"""Device Manager configuration, plugin, and lifecycle errors."""

from __future__ import annotations


class ConfigurationError(ValueError):
    """Raised when a Device Manager configuration is invalid."""


class DeviceManagerError(RuntimeError):
    """Base class for Device Manager startup, resource, and cleanup failures."""


class DeviceOwnershipError(DeviceManagerError):
    """Raised when a device identity belongs to a different Adapter configuration."""

    def __init__(
        self,
        *,
        device_id: str,
        existing_adapter: str,
        incoming_adapter: str,
    ) -> None:
        super().__init__(
            f"device {device_id!r} belongs to Adapter config {existing_adapter!r}; "
            f"config {incoming_adapter!r} cannot claim it"
        )
        self.device_id = device_id
        self.existing_adapter = existing_adapter
        self.incoming_adapter = incoming_adapter


class DeviceIndexError(DeviceManagerError):
    """Raised when an Adapter constructs an instance inconsistent with its registration."""


class DeviceSourceError(DeviceManagerError):
    """Raised when an instance attempts to publish as an unregistered device source."""

    def __init__(self, *, device_id: str, uid: str) -> None:
        super().__init__(f"device {device_id!r} is not the registered source for event {uid!r}")
        self.device_id = device_id
        self.uid = uid


class DeviceStateError(DeviceManagerError):
    """Raised when a state update is not owned by the registered device instance."""

    def __init__(self, *, device_id: str, detail: str) -> None:
        super().__init__(f"invalid state update for device {device_id!r}: {detail}")
        self.device_id = device_id


class PluginError(DeviceManagerError):
    """Raised when an entry-point plugin cannot be resolved or loaded."""

    def __init__(
        self,
        message_text: str,
        *,
        config_name: str,
        group: str,
        plugin_name: str,
    ) -> None:
        super().__init__(message_text)
        self.config_name = config_name
        self.group = group
        self.plugin_name = plugin_name


class StartupError(DeviceManagerError):
    """Raised when a configured resource or Adapter fails during startup."""

    def __init__(
        self,
        message_text: str,
        *,
        config_name: str,
        cleanup_errors: tuple[tuple[str, Exception], ...] = (),
    ) -> None:
        super().__init__(message_text)
        self.config_name = config_name
        self.cleanup_errors = cleanup_errors


class ResourceNotFoundError(DeviceManagerError):
    """Raised when a plugin requests an unavailable shared resource name."""

    def __init__(self, resource_name: str) -> None:
        super().__init__(f"shared resource {resource_name!r} is not available")
        self.resource_name = resource_name


class ResourceConflictError(DeviceManagerError):
    """Raised when a resource configuration name is registered twice."""

    def __init__(self, resource_name: str) -> None:
        super().__init__(f"shared resource {resource_name!r} is already registered")
        self.resource_name = resource_name


class ResourceContainerClosedError(DeviceManagerError):
    """Raised when a closed resource container is accessed or modified."""


class ResourceCloseError(DeviceManagerError):
    """Raised when one or more shared resources fail during reverse cleanup."""

    def __init__(self, errors: tuple[tuple[str, Exception], ...]) -> None:
        details = ", ".join(f"{name}: {type(exc).__name__}" for name, exc in errors)
        super().__init__(f"failed to close shared resources: {details}")
        self.errors = errors


class DeviceManagerCloseError(DeviceManagerError):
    """Raised after all possible Adapter and resource closes have been attempted."""

    def __init__(self, errors: tuple[tuple[str, Exception], ...]) -> None:
        details = ", ".join(f"{name}: {type(exc).__name__}" for name, exc in errors)
        super().__init__(f"failed to close Device Manager objects: {details}")
        self.errors = errors
