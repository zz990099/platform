"""Atomic discovery and assembly of trusted behavior-tree node plugins."""

from __future__ import annotations

# Plugin source scopes and registry copying intentionally coordinate inside this package.
# pyright: reportPrivateUsage=false
import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from typing import Protocol, cast

from command_platform_behavior_tree.controls import ensure_control_nodes
from command_platform_behavior_tree.registry import (
    NodeRegistry,
    RegistryFrozenError,
)

BT_NODE_PLUGIN_GROUP = "command_platform.bt_nodes"


class BehaviorTreePluginError(RuntimeError):
    """Base error for behavior-tree plugin discovery and assembly."""


class PluginSelectionError(BehaviorTreePluginError):
    """Raised for invalid selection arguments or duplicate selected entry names."""


class PluginNotFoundError(PluginSelectionError):
    """Raised when an explicitly selected plugin entry does not exist."""


class PluginLoadError(BehaviorTreePluginError):
    """Raised when importing one selected plugin entry fails."""


class PluginRegistrationError(BehaviorTreePluginError):
    """Raised when a selected plugin registrar is invalid or fails."""


class _EntryPointLike(Protocol):
    @property
    def name(self) -> str:
        """Return the entry-point name."""
        ...

    @property
    def value(self) -> str:
        """Return the import target."""
        ...

    def load(self) -> object:
        """Import and return the entry-point target."""
        ...


@dataclass(frozen=True, slots=True)
class _PluginSource:
    entry_name: str
    package: str
    value: str

    def describe(self) -> str:
        return f"entry point {self.entry_name!r} from package {self.package!r} ({self.value})"


def _package_name(entry_point: _EntryPointLike) -> str:
    distribution: object = getattr(entry_point, "dist", None)
    direct_name: object = getattr(distribution, "name", None)
    if isinstance(direct_name, str) and direct_name.strip():
        return direct_name
    raw_metadata: object = getattr(distribution, "metadata", None)
    if isinstance(raw_metadata, Mapping):
        metadata_name = cast(Mapping[object, object], raw_metadata).get("Name")
        if isinstance(metadata_name, str) and metadata_name.strip():
            return metadata_name
    return "<unknown>"


def _source_for(entry_point: _EntryPointLike) -> _PluginSource:
    return _PluginSource(
        entry_name=entry_point.name,
        package=_package_name(entry_point),
        value=entry_point.value,
    )


def _validate_raw_entries(
    entries: tuple[_EntryPointLike, ...],
) -> tuple[_EntryPointLike, ...]:
    for entry in entries:
        if (
            not isinstance(entry.name, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not entry.name.strip()
            or not isinstance(entry.value, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not entry.value.strip()
        ):
            raise PluginSelectionError(
                "discovered behavior-tree plugin entry has invalid name or value"
            )
    return entries


def _discover_entries() -> tuple[_EntryPointLike, ...]:
    try:
        discovered = tuple(metadata.entry_points(group=BT_NODE_PLUGIN_GROUP))
    except Exception as exc:
        raise PluginSelectionError(
            f"failed to discover entry points in group {BT_NODE_PLUGIN_GROUP!r}: {exc}"
        ) from exc
    return _validate_raw_entries(cast(tuple[_EntryPointLike, ...], discovered))


def _duplicate_name_error(
    duplicates: Mapping[str, Sequence[_EntryPointLike]],
) -> PluginSelectionError:
    details = "; ".join(
        f"{name!r}: " + ", ".join(_source_for(entry).describe() for entry in entries)
        for name, entries in sorted(duplicates.items())
    )
    return PluginSelectionError(f"duplicate selected plugin entry names: {details}")


def _select_entries(
    discovered: tuple[_EntryPointLike, ...],
    bt_plugins: Sequence[str] | None,
) -> tuple[_EntryPointLike, ...]:
    if bt_plugins is None:
        selected = list(discovered)
        by_name: dict[str, list[_EntryPointLike]] = {}
        for entry in selected:
            by_name.setdefault(entry.name, []).append(entry)
        duplicates = {name: entries for name, entries in by_name.items() if len(entries) > 1}
        if duplicates:
            raise _duplicate_name_error(duplicates)
        return tuple(sorted(selected, key=lambda entry: (entry.name, entry.value)))

    requested = _requested_entry_names(cast(object, bt_plugins))
    selected: list[_EntryPointLike] = []
    for name in requested:
        matches = [entry for entry in discovered if entry.name == name]
        if not matches:
            available = sorted({entry.name for entry in discovered})
            raise PluginNotFoundError(
                f"requested behavior-tree plugin entry {name!r} is not installed; "
                f"available entries are {available!r}"
            )
        if len(matches) > 1:
            raise _duplicate_name_error({name: matches})
        selected.append(matches[0])
    return tuple(selected)


def _requested_entry_names(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(
        value,
        Sequence,
    ):
        raise TypeError("bt_plugins must be a sequence of entry-point names or None")
    requested: list[str] = []
    seen_requested: set[str] = set()
    for item in cast(Sequence[object], value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError("bt_plugins entries must be non-empty strings")
        if item in seen_requested:
            raise PluginSelectionError(f"plugin entry name {item!r} was selected more than once")
        seen_requested.add(item)
        requested.append(item)
    return tuple(requested)


def _is_async_callable(callback: object) -> bool:
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _load_selected_plugins(
    registry: NodeRegistry,
    selected: tuple[_EntryPointLike, ...],
) -> None:
    if selected and registry.frozen:
        raise RegistryFrozenError("cannot load behavior-tree plugins into a frozen registry")
    for entry_point in selected:
        source = _source_for(entry_point)
        try:
            loaded = entry_point.load()
        except Exception as exc:
            raise PluginLoadError(f"{source.describe()}: plugin import failed: {exc}") from exc
        if not callable(loaded) or _is_async_callable(loaded):
            raise PluginRegistrationError(
                f"{source.describe()}: registrar must be a synchronous callable"
            )
        registrar = cast(Callable[[NodeRegistry], object], loaded)
        try:
            with registry._registration_source(source.describe()):
                result = registrar(registry)
        except Exception as exc:
            raise PluginRegistrationError(
                f"{source.describe()}: plugin registration failed: {exc}"
            ) from exc
        if inspect.iscoroutine(result):
            result.close()
            raise PluginRegistrationError(
                f"{source.describe()}: registrar must return None synchronously"
            )
        if inspect.isawaitable(result):
            raise PluginRegistrationError(
                f"{source.describe()}: registrar must return None synchronously"
            )
        if result is not None:
            raise PluginRegistrationError(f"{source.describe()}: registrar must return None")


def assemble_node_registry(
    *,
    local_registry: NodeRegistry | None = None,
    bt_plugins: Sequence[str] | None = None,
) -> NodeRegistry:
    """Atomically merge built-in controls, explicit registrations, and selected plugins."""
    if local_registry is not None and not isinstance(
        local_registry,
        NodeRegistry,
    ):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("local_registry must be a NodeRegistry")
    assembled = NodeRegistry() if local_registry is None else local_registry._mutable_copy()
    ensure_control_nodes(assembled)
    discovered = _discover_entries()
    selected = _select_entries(discovered, bt_plugins)
    _load_selected_plugins(assembled, selected)
    assembled.freeze()
    return assembled
