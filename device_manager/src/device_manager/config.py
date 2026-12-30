"""Validated Device Manager resource and Adapter configuration."""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import yaml
from yaml import YAMLError
from yaml.constructor import ConstructorError

from device_manager.errors import ConfigurationError

_TOP_LEVEL_KEYS = frozenset({"adapters", "resources", "action_server"})
_PROCESS_TOP_LEVEL_KEYS = _TOP_LEVEL_KEYS | {"router", "site_id"}
_ACTION_SERVER_KEYS = frozenset({"max_goals", "result_timeout"})
_DEFAULT_ACTION_MAX_GOALS = 4096
_DEFAULT_ACTION_RESULT_TIMEOUT_S = 3600.0
_ROUTER_KEYS = frozenset({"endpoint"})
_RESOURCE_KEYS = frozenset({"config", "type"})
_ADAPTER_KEYS = frozenset({"config", "name", "type"})


@dataclass(frozen=True, slots=True)
class ResourceConfig:
    """One configured shared resource instance."""

    name: str
    plugin: str
    settings: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    """One configured Adapter plugin instance."""

    name: str
    plugin: str
    settings: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class DeviceManagerConfig:
    """Ordered resources and Adapters validated as one startup configuration."""

    resources: tuple[ResourceConfig, ...]
    adapters: tuple[AdapterConfig, ...]
    action_max_goals: int = _DEFAULT_ACTION_MAX_GOALS
    action_result_timeout_s: float = _DEFAULT_ACTION_RESULT_TIMEOUT_S


@dataclass(frozen=True, slots=True)
class DeviceManagerProcessConfig:
    """Site and Router parameters plus the core Device Manager configuration."""

    site_id: str
    router_endpoint: str
    manager: DeviceManagerConfig


class _YamlConstructor(Protocol):
    def construct_object(self, node: yaml.Node, deep: bool = False) -> Hashable: ...


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys instead of overwriting them."""

    def construct_mapping(
        self,
        node: yaml.MappingNode,
        deep: bool = False,
    ) -> dict[Hashable, Any]:
        seen: set[Hashable] = set()
        for key_node, _value_node in node.value:
            key = cast(_YamlConstructor, self).construct_object(key_node, deep=deep)
            if key in seen:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{label} must be a non-empty string")
    return value


def _require_mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{label} must be a mapping")
    mapping = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in mapping.items():
        if not isinstance(key, str):
            raise ConfigurationError(f"{label} keys must be strings")
        result[key] = item
    return result


def _reject_unknown_keys(
    mapping: Mapping[str, object],
    allowed: frozenset[str],
    *,
    label: str,
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigurationError(f"{label} contains unknown fields: {unknown!r}")


def _optional_settings(
    entry: Mapping[str, object],
    *,
    label: str,
) -> Mapping[str, object]:
    raw = entry.get("config", {})
    return _require_mapping(raw, label=f"{label}.config")


def _parse_action_server_limits(raw: object) -> tuple[int, float]:
    settings = _require_mapping(raw, label="action_server")
    _reject_unknown_keys(settings, _ACTION_SERVER_KEYS, label="action_server")
    max_goals = settings.get("max_goals", _DEFAULT_ACTION_MAX_GOALS)
    if isinstance(max_goals, bool) or not isinstance(max_goals, int) or max_goals <= 0:
        raise ConfigurationError("action_server.max_goals must be a positive integer")
    result_timeout = settings.get("result_timeout", _DEFAULT_ACTION_RESULT_TIMEOUT_S)
    message = "action_server.result_timeout must be a positive finite number"
    if isinstance(result_timeout, bool) or not isinstance(result_timeout, (int, float)):
        raise ConfigurationError(message)
    try:
        timeout_s = float(result_timeout)
    except OverflowError as exc:
        raise ConfigurationError(message) from exc
    if not math.isfinite(timeout_s) or timeout_s <= 0.0:
        raise ConfigurationError(message)
    return max_goals, timeout_s


def parse_device_manager_config(raw: Mapping[str, object]) -> DeviceManagerConfig:
    """Validate one in-memory Device Manager configuration mapping."""
    top = _require_mapping(raw, label="Device Manager config")
    _reject_unknown_keys(top, _TOP_LEVEL_KEYS, label="Device Manager config")
    max_goals, result_timeout_s = _parse_action_server_limits(top.get("action_server", {}))
    raw_resources = top.get("resources", {})
    resources_mapping = _require_mapping(raw_resources, label="resources")
    raw_adapters = top.get("adapters", [])
    if not isinstance(raw_adapters, list):
        raise ConfigurationError("adapters must be a list")
    adapter_entries = cast(list[object], raw_adapters)

    names: set[str] = set()
    resources: list[ResourceConfig] = []
    for raw_name, raw_entry in resources_mapping.items():
        name = _require_non_blank(raw_name, label="resource name")
        names.add(name)
        entry = _require_mapping(raw_entry, label=f"resource {name!r}")
        _reject_unknown_keys(entry, _RESOURCE_KEYS, label=f"resource {name!r}")
        plugin = _require_non_blank(entry.get("type"), label=f"resource {name!r}.type")
        settings = _optional_settings(entry, label=f"resource {name!r}")
        resources.append(ResourceConfig(name=name, plugin=plugin, settings=settings))

    adapters: list[AdapterConfig] = []
    for index, raw_entry in enumerate(adapter_entries):
        entry = _require_mapping(raw_entry, label=f"adapters[{index}]")
        _reject_unknown_keys(entry, _ADAPTER_KEYS, label=f"adapters[{index}]")
        name = _require_non_blank(entry.get("name"), label=f"adapters[{index}].name")
        if name in names:
            raise ConfigurationError(f"config name {name!r} is duplicated")
        names.add(name)
        plugin = _require_non_blank(entry.get("type"), label=f"adapters[{index}].type")
        settings = _optional_settings(entry, label=f"adapter {name!r}")
        adapters.append(AdapterConfig(name=name, plugin=plugin, settings=settings))

    return DeviceManagerConfig(
        resources=tuple(resources),
        adapters=tuple(adapters),
        action_max_goals=max_goals,
        action_result_timeout_s=result_timeout_s,
    )


def parse_device_manager_process_config(
    raw: Mapping[str, object],
) -> DeviceManagerProcessConfig:
    """Validate one production Device Manager process configuration mapping."""
    top = _require_mapping(raw, label="Device Manager process config")
    _reject_unknown_keys(
        top,
        _PROCESS_TOP_LEVEL_KEYS,
        label="Device Manager process config",
    )
    site_id = _require_non_blank(top.get("site_id"), label="site_id")
    router = _require_mapping(top.get("router"), label="router")
    _reject_unknown_keys(router, _ROUTER_KEYS, label="router")
    router_endpoint = _require_non_blank(router.get("endpoint"), label="router.endpoint")
    manager = parse_device_manager_config(
        {
            "resources": top.get("resources", {}),
            "adapters": top.get("adapters", []),
            "action_server": top.get("action_server", {}),
        }
    )
    return DeviceManagerProcessConfig(
        site_id=site_id,
        router_endpoint=router_endpoint,
        manager=manager,
    )


def _read_yaml_mapping(path: Path) -> dict[str, object]:
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"cannot read config file {config_path.name!r}: {exc}") from exc
    try:
        loaded = cast(object, yaml.load(text, Loader=_UniqueKeyLoader))
    except (TypeError, YAMLError) as exc:
        raise ConfigurationError(f"invalid YAML in {config_path.name!r}: {exc}") from exc
    return _require_mapping(loaded, label=f"config file {config_path.name!r}")


def load_device_manager_config(path: Path | str) -> DeviceManagerConfig:
    """Read and validate one YAML Device Manager configuration file."""
    return parse_device_manager_config(_read_yaml_mapping(Path(path)))


def load_device_manager_process_config(path: Path | str) -> DeviceManagerProcessConfig:
    """Read and validate one YAML Device Manager process configuration file."""
    return parse_device_manager_process_config(_read_yaml_mapping(Path(path)))
