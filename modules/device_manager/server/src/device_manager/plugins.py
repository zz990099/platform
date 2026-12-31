"""Entry-point resolution for trusted resource and Adapter plugins."""

from __future__ import annotations

from collections.abc import Callable
from importlib import metadata

from device_manager.errors import PluginError

RESOURCE_PLUGIN_GROUP = "command_platform.resources"
ADAPTER_PLUGIN_GROUP = "command_platform.adapters"


def resolve_plugin(
    group: str,
    plugin_name: str,
    *,
    config_name: str,
) -> Callable[..., object]:
    """Resolve exactly one callable entry point and report config-specific errors."""
    matches: list[metadata.EntryPoint] = list(metadata.entry_points(group=group, name=plugin_name))
    if not matches:
        raise PluginError(
            f"config {config_name!r} references missing plugin {plugin_name!r} "
            f"in entry-point group {group!r}",
            config_name=config_name,
            group=group,
            plugin_name=plugin_name,
        )
    if len(matches) > 1:
        raise PluginError(
            f"config {config_name!r} plugin {plugin_name!r} in group {group!r} "
            f"is ambiguous ({len(matches)} providers)",
            config_name=config_name,
            group=group,
            plugin_name=plugin_name,
        )
    entry_point = matches[0]
    try:
        loaded: object = entry_point.load()
    except Exception as exc:
        raise PluginError(
            f"config {config_name!r} failed to load plugin {plugin_name!r} "
            f"from {entry_point.value!r}: {type(exc).__name__}: {exc}",
            config_name=config_name,
            group=group,
            plugin_name=plugin_name,
        ) from exc
    if not callable(loaded):
        raise PluginError(
            f"config {config_name!r} plugin {plugin_name!r} in group {group!r} "
            "did not load as a callable",
            config_name=config_name,
            group=group,
            plugin_name=plugin_name,
        )
    return loaded
