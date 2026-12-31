"""Validated static configuration for the Resource Manager process."""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import yaml
from yaml import YAMLError
from yaml.constructor import ConstructorError


class ResourceManagerConfigError(ValueError):
    """Raised when Resource Manager configuration is invalid or unreadable."""


@dataclass(frozen=True, slots=True)
class ResourceManagerConfig:
    """Site, retention duration, and Router endpoint for one Resource Manager."""

    site_id: str
    retention_s: float
    router_endpoint: str


_TOP_LEVEL_KEYS = frozenset({"site_id", "retention_s", "router"})
_ROUTER_KEYS = frozenset({"endpoint"})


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


def _require_mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise ResourceManagerConfigError(f"{label} must be a mapping")
    mapping = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in mapping.items():
        if not isinstance(key, str):
            raise ResourceManagerConfigError(f"{label} keys must be strings")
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
        raise ResourceManagerConfigError(f"{label} contains unknown fields: {unknown!r}")


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResourceManagerConfigError(f"{label} must be a non-empty string")
    return value


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceManagerConfigError(f"{label} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ResourceManagerConfigError(f"{label} must be a positive finite number")
    return number


def parse_resource_manager_config(raw: Mapping[str, object]) -> ResourceManagerConfig:
    """Validate one in-memory Resource Manager configuration mapping."""
    top = _require_mapping(raw, label="Resource Manager config")
    _reject_unknown_keys(top, _TOP_LEVEL_KEYS, label="Resource Manager config")
    site_id = _require_non_blank(top.get("site_id"), label="site_id")
    retention_s = _require_positive_finite(top.get("retention_s"), label="retention_s")
    router = _require_mapping(top.get("router"), label="router")
    _reject_unknown_keys(router, _ROUTER_KEYS, label="router")
    endpoint = _require_non_blank(router.get("endpoint"), label="router.endpoint")
    return ResourceManagerConfig(
        site_id=site_id,
        retention_s=retention_s,
        router_endpoint=endpoint,
    )


def load_resource_manager_config(path: Path | str) -> ResourceManagerConfig:
    """Read and validate one YAML Resource Manager configuration file."""
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ResourceManagerConfigError(
            f"cannot read config file {config_path.name!r}: {exc}"
        ) from exc
    try:
        loaded = cast(object, yaml.load(text, Loader=_UniqueKeyLoader))
    except (TypeError, YAMLError) as exc:
        raise ResourceManagerConfigError(f"invalid YAML in {config_path.name!r}: {exc}") from exc
    return parse_resource_manager_config(
        _require_mapping(loaded, label=f"config file {config_path.name!r}")
    )


__all__ = [
    "ResourceManagerConfig",
    "ResourceManagerConfigError",
    "load_resource_manager_config",
    "parse_resource_manager_config",
]
