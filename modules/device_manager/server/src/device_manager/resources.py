"""Shared resource container owned by one Device Manager instance."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from typing import cast

from device_manager.errors import (
    ResourceCloseError,
    ResourceConflictError,
    ResourceContainerClosedError,
    ResourceNotFoundError,
)


class _ResourceProviderView:
    """Read-only resource access handed to resources and Adapters."""

    __slots__ = ("_container",)

    def __init__(self, container: SharedResources) -> None:
        self._container = container

    def get(self, name: str) -> object:
        return self._container.get(name)


class SharedResources:
    """Hold named resource instances and close them once in reverse order."""

    def __init__(self) -> None:
        self._resources: dict[str, object] = {}
        self._closed = False

    @property
    def names(self) -> tuple[str, ...]:
        """Return configured resource names in construction order."""
        return tuple(self._resources)

    @property
    def is_closed(self) -> bool:
        """Return whether resource lookup and registration are closed."""
        return self._closed

    @property
    def provider(self) -> _ResourceProviderView:
        """Return a narrow provider view without register or close operations."""
        return _ResourceProviderView(self)

    def get(self, name: str) -> object:
        """Return one previously registered shared resource by config name."""
        if self._closed:
            raise ResourceContainerClosedError("shared resources are closed")
        try:
            return self._resources[name]
        except KeyError:
            raise ResourceNotFoundError(name) from None

    def register(self, name: str, resource: object) -> None:
        """Register one resource instance owned by this container."""
        if self._closed:
            raise ResourceContainerClosedError("shared resources are closed")
        if not name.strip():
            raise ValueError("resource name must be a non-empty string")
        if name in self._resources:
            raise ResourceConflictError(name)
        self._resources[name] = resource

    async def close(self) -> None:
        """Close every resource once in reverse construction order."""
        if self._closed:
            return
        self._closed = True
        resources = list(self._resources.items())
        self._resources.clear()
        errors: list[tuple[str, Exception]] = []
        for name, resource in reversed(resources):
            close = getattr(resource, "close", None)
            if not callable(close):
                continue
            try:
                result: object = close()
                if inspect.isawaitable(result):
                    await cast(Awaitable[object], result)
            except Exception as exc:
                errors.append((name, exc))
        if errors:
            raise ResourceCloseError(tuple(errors))
