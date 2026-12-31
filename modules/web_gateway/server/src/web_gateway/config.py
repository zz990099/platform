"""Validated static configuration for the Web Gateway process."""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import yaml
from yaml import YAMLError
from yaml.constructor import ConstructorError

from command_platform_spatial import FrameConfigError, FrameGraph
from web_gateway.models import FramesResponse


class GatewayConfigError(ValueError):
    """Raised when Gateway static configuration is invalid or unreadable."""


@dataclass(frozen=True, slots=True)
class DeviceQueryConfig:
    """Bounded read-only aggregation limits for device and resource snapshots."""

    max_concurrency: int
    single_timeout_s: float
    total_timeout_s: float


@dataclass(frozen=True, slots=True)
class WebSocketConfig:
    """Per-connection WebSocket queue capacity."""

    queue_capacity: int


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Validated FrameGraph and local Web Gateway limits."""

    site_id: str
    router_endpoint: str
    frames_file: Path
    frames: FrameGraph
    device_queries: DeviceQueryConfig
    websocket: WebSocketConfig
    static_dir: Path | None = None

    def frames_response(self) -> FramesResponse:
        """Build a fresh canonical browser response from the validated graph."""
        return FramesResponse.model_validate(self.frames.to_gateway_dict())


_TOP_LEVEL_KEYS = frozenset(
    {"site_id", "router", "frames_file", "device_queries", "websocket", "static_dir"}
)
_ROUTER_KEYS = frozenset({"endpoint"})
_DEVICE_QUERY_KEYS = frozenset({"max_concurrency", "single_timeout_ms", "total_timeout_ms"})
_WEBSOCKET_KEYS = frozenset({"queue_capacity"})


class _YamlConstructor(Protocol):
    def construct_object(self, node: yaml.Node, deep: bool = False) -> Hashable: ...


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader rejecting duplicate mapping keys."""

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
        raise GatewayConfigError(f"{label} must be a mapping")
    result: dict[str, object] = {}
    for key, item in cast(Mapping[object, object], value).items():
        if not isinstance(key, str):
            raise GatewayConfigError(f"{label} keys must be strings")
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
        raise GatewayConfigError(f"{label} contains unknown fields: {unknown!r}")


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GatewayConfigError(f"{label} must be a non-empty string")
    return value


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GatewayConfigError(f"{label} must be a positive integer")
    return value


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GatewayConfigError(f"{label} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise GatewayConfigError(f"{label} must be a positive finite number")
    return number


def _load_yaml_mapping(path: Path, *, label: str) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GatewayConfigError(f"cannot read {label} {path.name!r}: {exc}") from exc
    try:
        loaded = cast(object, yaml.load(text, Loader=_UniqueKeyLoader))
    except (TypeError, YAMLError) as exc:
        raise GatewayConfigError(f"invalid YAML in {label} {path.name!r}: {exc}") from exc
    return _require_mapping(loaded, label=f"{label} {path.name!r}")


def load_frame_graph(path: Path | str) -> FrameGraph:
    """Load one frame YAML with duplicate-key rejection and full FrameGraph validation."""
    graph_path = Path(path)
    mapping = _load_yaml_mapping(graph_path, label="frame configuration")
    try:
        return FrameGraph.from_mapping(mapping)
    except FrameConfigError as exc:
        raise GatewayConfigError(f"invalid frame configuration: {exc}") from exc


def parse_gateway_config(
    raw: Mapping[str, object],
    *,
    base_dir: Path | str,
) -> GatewayConfig:
    """Validate one in-memory Gateway configuration mapping."""
    top = _require_mapping(raw, label="Gateway config")
    _reject_unknown_keys(top, _TOP_LEVEL_KEYS, label="Gateway config")
    site_id = _require_non_blank(top.get("site_id"), label="site_id")
    router = _require_mapping(top.get("router"), label="router")
    _reject_unknown_keys(router, _ROUTER_KEYS, label="router")
    router_endpoint = _require_non_blank(router.get("endpoint"), label="router.endpoint")
    frames_file_text = _require_non_blank(top.get("frames_file"), label="frames_file")
    device_queries = _require_mapping(top.get("device_queries"), label="device_queries")
    _reject_unknown_keys(device_queries, _DEVICE_QUERY_KEYS, label="device_queries")
    max_concurrency = _require_positive_int(
        device_queries.get("max_concurrency"),
        label="device_queries.max_concurrency",
    )
    single_timeout_ms = _require_positive_finite(
        device_queries.get("single_timeout_ms"),
        label="device_queries.single_timeout_ms",
    )
    total_timeout_ms = _require_positive_finite(
        device_queries.get("total_timeout_ms"),
        label="device_queries.total_timeout_ms",
    )
    if single_timeout_ms > total_timeout_ms:
        raise GatewayConfigError(
            "device_queries.single_timeout_ms must not exceed total_timeout_ms"
        )

    websocket = _require_mapping(top.get("websocket"), label="websocket")
    _reject_unknown_keys(websocket, _WEBSOCKET_KEYS, label="websocket")
    queue_capacity = _require_positive_int(
        websocket.get("queue_capacity"),
        label="websocket.queue_capacity",
    )
    resolved_frames_file = (Path(base_dir) / frames_file_text).resolve()
    frames = load_frame_graph(resolved_frames_file)
    static_dir: Path | None = None
    if "static_dir" in top:
        static_dir_text = _require_non_blank(top.get("static_dir"), label="static_dir")
        resolved_static_dir = (Path(base_dir) / static_dir_text).resolve()
        if not resolved_static_dir.is_dir():
            raise GatewayConfigError("static_dir must be an existing directory")
        if not (resolved_static_dir / "index.html").is_file():
            raise GatewayConfigError("static_dir must contain index.html")
        static_dir = resolved_static_dir
    return GatewayConfig(
        site_id=site_id,
        router_endpoint=router_endpoint,
        frames_file=resolved_frames_file,
        frames=frames,
        device_queries=DeviceQueryConfig(
            max_concurrency=max_concurrency,
            single_timeout_s=single_timeout_ms / 1000.0,
            total_timeout_s=total_timeout_ms / 1000.0,
        ),
        websocket=WebSocketConfig(queue_capacity=queue_capacity),
        static_dir=static_dir,
    )


def load_gateway_config(path: Path | str) -> GatewayConfig:
    """Read and validate one Gateway YAML configuration file."""
    config_path = Path(path)
    mapping = _load_yaml_mapping(config_path, label="Gateway configuration")
    return parse_gateway_config(mapping, base_dir=config_path.parent)


__all__ = [
    "DeviceQueryConfig",
    "GatewayConfig",
    "GatewayConfigError",
    "WebSocketConfig",
    "load_frame_graph",
    "load_gateway_config",
    "parse_gateway_config",
]
