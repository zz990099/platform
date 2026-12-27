"""Device Manager configuration, plugin, and lifecycle errors."""

from __future__ import annotations


class ConfigurationError(ValueError):
    """Raised when a Device Manager configuration is invalid."""


class DeviceManagerError(RuntimeError):
    """Base class for Device Manager startup, resource, and cleanup failures."""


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
