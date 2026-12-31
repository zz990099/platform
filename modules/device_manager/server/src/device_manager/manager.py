"""Device Manager resource/Adapter assembly and lifecycle ownership."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import SimpleNamespace, TracebackType
from typing import Any, Self, cast

from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceHost,
)
from device_manager.config import DeviceManagerConfig
from device_manager.errors import (
    DeviceManagerCloseError,
    ResourceCloseError,
    StartupError,
)
from device_manager.plugins import (
    ADAPTER_PLUGIN_GROUP,
    RESOURCE_PLUGIN_GROUP,
    resolve_plugin,
)
from device_manager.resources import SharedResources

type StartupHook = Callable[
    [DeclarationTable, tuple[DeviceAdapter[Any], ...]],
    Awaitable[None],
]


def _plugin_config(settings: Mapping[str, object]) -> SimpleNamespace:
    return SimpleNamespace(**dict(settings))


def _reject_async_factory(value: object, *, label: str) -> None:
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise TypeError(f"{label} must be synchronous")


async def _close_adapters(
    adapters: Sequence[DeviceAdapter[Any]],
) -> list[tuple[str, Exception]]:
    errors: list[tuple[str, Exception]] = []
    for adapter in reversed(adapters):
        close = getattr(adapter, "close", None)
        if not callable(close):
            continue
        try:
            result: object = close()
            if inspect.isawaitable(result):
                await cast(Awaitable[object], result)
        except Exception as exc:
            errors.append((adapter.config_name, exc))
    return errors


class DeviceManager:
    """Own loaded resources, merged declarations, and configured Adapters."""

    def __init__(
        self,
        *,
        config: DeviceManagerConfig,
        resources: SharedResources,
        declarations: DeclarationTable,
        adapters: Sequence[DeviceAdapter[Any]],
        host: DeviceHost,
    ) -> None:
        self._config = config
        self._resources = resources
        self._declarations = declarations
        self._adapters = tuple(adapters)
        self._host = host
        self._adapters_stopped = False
        self._resources_closed = False
        self._closed = False

    @classmethod
    async def start(
        cls,
        config: DeviceManagerConfig,
        *,
        host: DeviceHost,
        startup_hook: StartupHook | None = None,
    ) -> Self:
        """Resolve plugins, create resources and Adapters, and roll back on failure."""
        resources = SharedResources()
        provider = resources.provider
        declarations = DeclarationTable()
        adapters: list[DeviceAdapter[Any]] = []
        try:
            for resource_config in config.resources:
                factory = resolve_plugin(
                    RESOURCE_PLUGIN_GROUP,
                    resource_config.plugin,
                    config_name=resource_config.name,
                )
                try:
                    settings = _plugin_config(resource_config.settings)
                    created: object = factory(settings, provider)
                    _reject_async_factory(
                        created,
                        label=f"resource factory for {resource_config.name!r}",
                    )
                    resources.register(resource_config.name, created)
                except Exception as exc:
                    raise StartupError(
                        f"resource {resource_config.name!r} of type "
                        f"{resource_config.plugin!r} failed: {exc}",
                        config_name=resource_config.name,
                    ) from exc

            for adapter_config in config.adapters:
                factory = resolve_plugin(
                    ADAPTER_PLUGIN_GROUP,
                    adapter_config.plugin,
                    config_name=adapter_config.name,
                )
                try:
                    settings = _plugin_config(adapter_config.settings)
                    context = AdapterContext(
                        config_name=adapter_config.name,
                        resources=provider,
                        declarations=declarations,
                        host=host,
                    )
                    created_adapter: object = factory(context, settings)
                    _reject_async_factory(
                        created_adapter,
                        label=f"Adapter factory for {adapter_config.name!r}",
                    )
                    if not isinstance(created_adapter, DeviceAdapter):
                        raise TypeError("Adapter plugin must return a DeviceAdapter")
                    adapter = cast(DeviceAdapter[Any], created_adapter)
                    if adapter.config_name != adapter_config.name:
                        raise ValueError(
                            f"Adapter config_name {adapter.config_name!r} does not match "
                            f"configured name {adapter_config.name!r}"
                        )
                    adapters.append(adapter)
                except Exception as exc:
                    raise StartupError(
                        f"Adapter {adapter_config.name!r} of type "
                        f"{adapter_config.plugin!r} failed: {exc}",
                        config_name=adapter_config.name,
                    ) from exc

            if startup_hook is not None:
                await startup_hook(declarations, tuple(adapters))

            for adapter in adapters:
                start = getattr(adapter, "start", None)
                if not callable(start):
                    continue
                try:
                    result: object = start()
                    if inspect.isawaitable(result):
                        await cast(Awaitable[object], result)
                except Exception as exc:
                    raise StartupError(
                        f"Adapter {adapter.config_name!r} failed to start: {exc}",
                        config_name=adapter.config_name,
                    ) from exc
        except Exception as primary:
            cleanup_errors = await _close_adapters(adapters)
            try:
                await resources.close()
            except ResourceCloseError as close_error:
                cleanup_errors.extend(close_error.errors)
            if cleanup_errors:
                raise StartupError(
                    f"{primary}; cleanup failed for "
                    + ", ".join(name for name, _ in cleanup_errors),
                    config_name=getattr(primary, "config_name", "unknown"),
                    cleanup_errors=tuple(cleanup_errors),
                ) from primary
            raise

        return cls(
            config=config,
            resources=resources,
            declarations=declarations,
            adapters=adapters,
            host=host,
        )

    @property
    def config(self) -> DeviceManagerConfig:
        """Return the validated startup configuration."""
        return self._config

    @property
    def resources(self) -> SharedResources:
        """Return the host-owned shared resource container."""
        return self._resources

    @property
    def declarations(self) -> DeclarationTable:
        """Return the single declaration table shared by all Adapters."""
        return self._declarations

    @property
    def adapters(self) -> tuple[DeviceAdapter[Any], ...]:
        """Return configured Adapters in construction order."""
        return self._adapters

    @property
    def host(self) -> DeviceHost:
        """Return the injected Core device host boundary."""
        return self._host

    @property
    def is_closed(self) -> bool:
        """Return whether Adapter and resource cleanup has started."""
        return self._closed

    async def close(self) -> None:
        """Close Adapters, then shared resources, exactly once."""
        if self._adapters_stopped and self._resources_closed:
            return
        errors: list[tuple[str, Exception]] = []
        try:
            await self.stop_adapters()
        except DeviceManagerCloseError as close_error:
            errors.extend(close_error.errors)
        try:
            await self.close_resources()
        except DeviceManagerCloseError as close_error:
            errors.extend(close_error.errors)
        if errors:
            raise DeviceManagerCloseError(tuple(errors))

    async def stop_adapters(self) -> None:
        """Stop configured Adapters once without releasing shared resources."""
        if self._adapters_stopped:
            return
        self._adapters_stopped = True
        self._closed = True
        errors = await _close_adapters(self._adapters)
        if errors:
            raise DeviceManagerCloseError(tuple(errors))

    async def close_resources(self) -> None:
        """Release shared resources once without closing their owner Session."""
        if self._resources_closed:
            return
        self._resources_closed = True
        self._closed = True
        try:
            await self._resources.close()
        except ResourceCloseError as close_error:
            raise DeviceManagerCloseError(close_error.errors) from None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()


__all__ = ["DeviceManager", "StartupHook"]
