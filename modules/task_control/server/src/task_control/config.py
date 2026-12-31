"""Validated static configuration for the Task Control process."""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import yaml
from yaml import YAMLError
from yaml.constructor import ConstructorError


class TaskControlConfigError(ValueError):
    """Raised when Task Control configuration is invalid or unreadable."""


@dataclass(frozen=True, slots=True)
class TaskControlConfig:
    """Task limits and Router endpoint for one Task Control process."""

    max_tasks: int
    result_timeout_s: float
    router_endpoint: str


_TOP_LEVEL_KEYS = frozenset({"router", "task_control"})
_ROUTER_KEYS = frozenset({"endpoint"})
_TASK_CONTROL_KEYS = frozenset({"max_tasks", "result_timeout"})


class _YamlConstructor(Protocol):
    def construct_object(self, node: yaml.Node, deep: bool = False) -> Hashable: ...


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""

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
        raise TaskControlConfigError(f"{label} must be a mapping")
    mapping = cast(Mapping[object, object], value)
    result: dict[str, object] = {}
    for key, item in mapping.items():
        if not isinstance(key, str):
            raise TaskControlConfigError(f"{label} keys must be strings")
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
        raise TaskControlConfigError(f"{label} contains unknown fields: {unknown!r}")


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaskControlConfigError(f"{label} must be a non-empty string")
    return value


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise TaskControlConfigError(f"{label} must be a positive integer")
    return value


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaskControlConfigError(f"{label} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise TaskControlConfigError(f"{label} must be a positive finite number")
    return number


def parse_task_control_config(raw: Mapping[str, object]) -> TaskControlConfig:
    """Validate one in-memory Task Control configuration mapping."""
    top = _require_mapping(raw, label="Task Control config")
    _reject_unknown_keys(top, _TOP_LEVEL_KEYS, label="Task Control config")
    router = _require_mapping(top.get("router"), label="router")
    _reject_unknown_keys(router, _ROUTER_KEYS, label="router")
    endpoint = _require_non_blank(router.get("endpoint"), label="router.endpoint")
    task_control = _require_mapping(top.get("task_control"), label="task_control")
    _reject_unknown_keys(task_control, _TASK_CONTROL_KEYS, label="task_control")
    max_tasks = _require_positive_int(
        task_control.get("max_tasks"),
        label="task_control.max_tasks",
    )
    result_timeout_s = _require_positive_finite(
        task_control.get("result_timeout"),
        label="task_control.result_timeout",
    )
    return TaskControlConfig(
        max_tasks=max_tasks,
        result_timeout_s=result_timeout_s,
        router_endpoint=endpoint,
    )


def load_task_control_config(path: Path | str) -> TaskControlConfig:
    """Read and validate one YAML Task Control configuration file."""
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskControlConfigError(
            f"cannot read config file {config_path.name!r}: {exc}"
        ) from exc
    try:
        loaded = cast(object, yaml.load(text, Loader=_UniqueKeyLoader))
    except (TypeError, YAMLError) as exc:
        raise TaskControlConfigError(f"invalid YAML in {config_path.name!r}: {exc}") from exc
    return parse_task_control_config(
        _require_mapping(loaded, label=f"config file {config_path.name!r}")
    )


__all__ = [
    "TaskControlConfig",
    "TaskControlConfigError",
    "load_task_control_config",
    "parse_task_control_config",
]
