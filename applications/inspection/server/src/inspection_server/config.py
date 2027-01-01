"""Validated settings for the standalone inspection server."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import cast

_CONFIG_KEYS = frozenset(
    {
        "cleanup_timeout_s",
        "max_concurrent_goals",
        "max_goals",
        "navigation_result_timeout_s",
        "navigation_speed_mps",
        "navigation_submit_timeout_s",
        "result_timeout_s",
        "tick_period_ms",
    }
)


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be a positive integer")
    if value <= 0:
        raise ValueError(f"{label} must be positive")
    return value


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return converted


@dataclass(frozen=True, slots=True)
class InspectionServerSettings:
    """Root concurrency, timing, and fixed navigation-speed settings."""

    max_concurrent_goals: int = 4
    max_goals: int = 16
    result_timeout_s: float = 60.0
    tick_period_ms: int = 25
    cleanup_timeout_s: float = 5.0
    navigation_submit_timeout_s: float = 5.0
    navigation_result_timeout_s: float = 60.0
    navigation_speed_mps: float = 1.0

    def __post_init__(self) -> None:
        max_concurrent = _require_positive_int(
            self.max_concurrent_goals,
            label="max_concurrent_goals",
        )
        max_goals = _require_positive_int(self.max_goals, label="max_goals")
        if max_goals <= max_concurrent:
            raise ValueError("max_goals must be greater than max_concurrent_goals")
        _require_positive_finite(self.result_timeout_s, label="result_timeout_s")
        _require_positive_int(self.tick_period_ms, label="tick_period_ms")
        _require_positive_finite(self.cleanup_timeout_s, label="cleanup_timeout_s")
        _require_positive_finite(
            self.navigation_submit_timeout_s,
            label="navigation_submit_timeout_s",
        )
        _require_positive_finite(
            self.navigation_result_timeout_s,
            label="navigation_result_timeout_s",
        )
        _require_positive_finite(self.navigation_speed_mps, label="navigation_speed_mps")


def _settings_mapping(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("inspection server configuration must be a JSON object")
    raw = cast(Mapping[object, object], value)
    mapping: dict[str, object] = {}
    for key, item in raw.items():
        if not isinstance(key, str):
            raise TypeError("inspection server configuration keys must be strings")
        mapping[key] = item
    unknown = sorted(set(mapping) - _CONFIG_KEYS)
    if unknown:
        raise ValueError(f"inspection server configuration has unknown fields: {unknown!r}")
    return mapping


def settings_from_mapping(value: object) -> InspectionServerSettings:
    """Decode one complete or partial JSON-like configuration mapping."""
    mapping = _settings_mapping(value)
    defaults = InspectionServerSettings()
    return InspectionServerSettings(
        max_concurrent_goals=_require_positive_int(
            mapping.get("max_concurrent_goals", defaults.max_concurrent_goals),
            label="max_concurrent_goals",
        ),
        max_goals=_require_positive_int(
            mapping.get("max_goals", defaults.max_goals),
            label="max_goals",
        ),
        result_timeout_s=_require_positive_finite(
            mapping.get("result_timeout_s", defaults.result_timeout_s),
            label="result_timeout_s",
        ),
        tick_period_ms=_require_positive_int(
            mapping.get("tick_period_ms", defaults.tick_period_ms),
            label="tick_period_ms",
        ),
        cleanup_timeout_s=_require_positive_finite(
            mapping.get("cleanup_timeout_s", defaults.cleanup_timeout_s),
            label="cleanup_timeout_s",
        ),
        navigation_submit_timeout_s=_require_positive_finite(
            mapping.get(
                "navigation_submit_timeout_s",
                defaults.navigation_submit_timeout_s,
            ),
            label="navigation_submit_timeout_s",
        ),
        navigation_result_timeout_s=_require_positive_finite(
            mapping.get(
                "navigation_result_timeout_s",
                defaults.navigation_result_timeout_s,
            ),
            label="navigation_result_timeout_s",
        ),
        navigation_speed_mps=_require_positive_finite(
            mapping.get("navigation_speed_mps", defaults.navigation_speed_mps),
            label="navigation_speed_mps",
        ),
    )


def load_settings(path: Path | None = None) -> InspectionServerSettings:
    """Load an optional external configuration file or the packaged default."""
    try:
        if path is None:
            source = resources.files(__package__).joinpath("inspection-server.json")
            text = source.read_text(encoding="utf-8")
        else:
            text = path.read_text(encoding="utf-8")
        decoded: object = json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load inspection server configuration: {exc}") from exc
    return settings_from_mapping(decoded)
