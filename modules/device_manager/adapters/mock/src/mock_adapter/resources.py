"""In-memory mock transport and shared discovery protocol resources."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Protocol, cast

from command_platform.common.v1 import geometry_pb2
from device_devkit import ResourceProvider

DISCOVERY_CHANNEL = "discovery"


class DiscoveryDecodeError(ValueError):
    """Raised when one discovery payload cannot be decoded into a valid announcement."""


@dataclass(frozen=True, slots=True)
class DiscoveryAnnouncement:
    """One decoded mock discovery announcement."""

    group: str
    device_id: str
    name: str
    device_type: str
    connected: bool
    observed_at: float
    pose: geometry_pb2.Pose | None = None
    battery_percent: float | None = None


class _DiscoverySettings(Protocol):
    transport: str


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DiscoveryDecodeError(f"{label} must be a non-empty string")
    return value


def _require_bool(value: object, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise DiscoveryDecodeError(f"{label} must be a boolean")
    return value


def _require_finite_number(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DiscoveryDecodeError(f"{label} must be a finite number")
    return float(value)


def _require_mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise DiscoveryDecodeError(f"{label} must be a mapping")
    return dict(cast(Mapping[str, object], value))


def _reject_unknown_keys(
    mapping: Mapping[str, object],
    allowed: frozenset[str],
    *,
    label: str,
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise DiscoveryDecodeError(f"{label} contains unknown fields: {unknown!r}")


def _encode_pose(pose: geometry_pb2.Pose) -> dict[str, object]:
    if not pose.HasField("position"):
        raise ValueError("mock discovery pose requires a position")
    position = pose.position
    if position.WhichOneof("value") != "local":
        raise ValueError("mock discovery pose must use a local position")
    local = position.local
    values: dict[str, object] = {
        "frame_id": _require_non_blank(local.frame_id, label="pose.frame_id"),
        "x": _require_finite_number(local.x, label="pose.x"),
        "y": _require_finite_number(local.y, label="pose.y"),
        "z": _require_finite_number(local.z, label="pose.z"),
    }
    if pose.HasField("orientation"):
        orientation = pose.orientation
        values["orientation"] = {
            "x": _require_finite_number(orientation.x, label="orientation.x"),
            "y": _require_finite_number(orientation.y, label="orientation.y"),
            "z": _require_finite_number(orientation.z, label="orientation.z"),
            "w": _require_finite_number(orientation.w, label="orientation.w"),
        }
    return values


def _decode_pose(value: object) -> geometry_pb2.Pose:
    mapping = _require_mapping(value, label="pose")
    _reject_unknown_keys(
        mapping,
        frozenset({"frame_id", "orientation", "x", "y", "z"}),
        label="pose",
    )
    local = geometry_pb2.LocalPosition(
        frame_id=_require_non_blank(mapping.get("frame_id"), label="pose.frame_id"),
        x=_require_finite_number(mapping.get("x"), label="pose.x"),
        y=_require_finite_number(mapping.get("y"), label="pose.y"),
        z=_require_finite_number(mapping.get("z"), label="pose.z"),
    )
    pose = geometry_pb2.Pose(position=geometry_pb2.Position(local=local))
    if "orientation" in mapping:
        orientation = _require_mapping(mapping["orientation"], label="pose.orientation")
        _reject_unknown_keys(
            orientation,
            frozenset({"w", "x", "y", "z"}),
            label="pose.orientation",
        )
        pose.orientation.CopyFrom(
            geometry_pb2.Quaternion(
                x=_require_finite_number(
                    orientation.get("x"),
                    label="pose.orientation.x",
                ),
                y=_require_finite_number(
                    orientation.get("y"),
                    label="pose.orientation.y",
                ),
                z=_require_finite_number(
                    orientation.get("z"),
                    label="pose.orientation.z",
                ),
                w=_require_finite_number(
                    orientation.get("w"),
                    label="pose.orientation.w",
                ),
            )
        )
    return pose


def encode_discovery(announcement: DiscoveryAnnouncement) -> bytes:
    """Serialize one discovery announcement to deterministic JSON bytes."""
    payload: dict[str, object] = {
        "group": _require_non_blank(announcement.group, label="group"),
        "device_id": _require_non_blank(announcement.device_id, label="device_id"),
        "name": _require_non_blank(announcement.name, label="name"),
        "device_type": _require_non_blank(
            announcement.device_type,
            label="device_type",
        ),
        "connected": _require_bool(announcement.connected, label="connected"),
        "observed_at": _require_finite_number(
            announcement.observed_at,
            label="observed_at",
        ),
    }
    if announcement.pose is not None:
        payload["pose"] = _encode_pose(announcement.pose)
    if announcement.battery_percent is not None:
        payload["battery_percent"] = _require_finite_number(
            announcement.battery_percent,
            label="battery_percent",
        )
    return json.dumps(
        payload,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def decode_discovery(payload: bytes) -> DiscoveryAnnouncement:
    """Decode one discovery frame exactly once at the shared protocol boundary."""
    try:
        raw: object = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DiscoveryDecodeError(f"discovery payload is not valid UTF-8 JSON: {exc}") from exc
    mapping = _require_mapping(raw, label="discovery")
    _reject_unknown_keys(
        mapping,
        frozenset(
            {
                "battery_percent",
                "connected",
                "device_id",
                "device_type",
                "group",
                "name",
                "observed_at",
                "pose",
            }
        ),
        label="discovery",
    )
    pose = _decode_pose(mapping["pose"]) if "pose" in mapping else None
    battery_percent = (
        _require_finite_number(mapping["battery_percent"], label="battery_percent")
        if "battery_percent" in mapping
        else None
    )
    return DiscoveryAnnouncement(
        group=_require_non_blank(mapping.get("group"), label="group"),
        device_id=_require_non_blank(mapping.get("device_id"), label="device_id"),
        name=_require_non_blank(mapping.get("name"), label="name"),
        device_type=_require_non_blank(
            mapping.get("device_type"),
            label="device_type",
        ),
        connected=_require_bool(mapping.get("connected"), label="connected"),
        observed_at=_require_finite_number(
            mapping.get("observed_at"),
            label="observed_at",
        ),
        pose=pose,
        battery_percent=battery_percent,
    )


@dataclass(slots=True, eq=False)
class MockDeviceSession:
    """One per-device mock control session; reconnect creates a new instance."""

    session_id: int
    device_id: str
    _transport: MockTransport
    connected: bool = True
    closed: bool = False
    _operations: list[object] = field(default_factory=list[object], init=False, repr=False)

    @property
    def active_operation_count(self) -> int:
        """Return unresolved operations still associated with this session."""
        return len(self._operations)

    def enqueue_operation[OperationT](self, operation: OperationT) -> OperationT:
        """Synchronously admit and return one operation on an open session."""
        if self.closed or not self.connected:
            raise RuntimeError("cannot enqueue an operation on a closed mock session")
        self._operations.append(operation)
        return operation

    def finish_operation(self, operation: object) -> None:
        """Remove one confirmed-finished operation by exact object identity."""
        for index, existing in enumerate(self._operations):
            if existing is operation:
                del self._operations[index]
                return

    def close(self) -> None:
        """Close this session once and release its transport slot."""
        if self.closed:
            return
        self.closed = True
        self.connected = False
        self._transport.release_session(self.session_id)


class MockTransport:
    """Shared in-memory channel bus and session registry."""

    def __init__(
        self,
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> None:
        self._lock = threading.RLock()
        self._callbacks: dict[str, dict[int, Callable[[bytes], None]]] = {}
        self._next_token = 1
        self._sessions: dict[int, MockDeviceSession] = {}
        self._next_session_id = 1
        self._closed = False

    @property
    def is_closed(self) -> bool:
        """Return whether this transport has been closed."""
        return self._closed

    @property
    def active_session_count(self) -> int:
        """Return the number of open device sessions."""
        with self._lock:
            return len(self._sessions)

    def subscribe(self, channel: str, callback: Callable[[bytes], None]) -> int:
        """Register one synchronous callback for a channel and return its token."""
        _require_non_blank(channel, label="channel")
        if not callable(callback):
            raise TypeError("transport callback must be callable")
        with self._lock:
            if self._closed:
                raise RuntimeError("mock transport is closed")
            token = self._next_token
            self._next_token += 1
            self._callbacks.setdefault(channel, {})[token] = callback
            return token

    def unsubscribe(self, channel: str, token: int) -> None:
        """Remove one subscription; unknown tokens are ignored."""
        _require_non_blank(channel, label="channel")
        with self._lock:
            callbacks = self._callbacks.get(channel)
            if callbacks is None:
                return
            callbacks.pop(token, None)
            if not callbacks:
                self._callbacks.pop(channel, None)

    def publish(self, channel: str, payload: bytes) -> None:
        """Publish one payload to a snapshot of channel subscribers."""
        _require_non_blank(channel, label="channel")
        with self._lock:
            if self._closed:
                raise RuntimeError("mock transport is closed")
            callbacks = tuple(self._callbacks.get(channel, {}).values())
        for callback in callbacks:
            callback(payload)

    def subscription_count(self, channel: str | None = None) -> int:
        """Return active subscription count for one channel or all channels."""
        with self._lock:
            if channel is not None:
                return len(self._callbacks.get(channel, {}))
            return sum(len(callbacks) for callbacks in self._callbacks.values())

    def open_session(self, device_id: str) -> MockDeviceSession:
        """Open one unique in-memory session for a discovered device."""
        resolved_device_id = _require_non_blank(device_id, label="device_id")
        with self._lock:
            if self._closed:
                raise RuntimeError("mock transport is closed")
            session_id = self._next_session_id
            self._next_session_id += 1
            session = MockDeviceSession(
                session_id=session_id,
                device_id=resolved_device_id,
                _transport=self,
            )
            self._sessions[session_id] = session
            return session

    def release_session(self, session_id: int) -> None:
        """Remove one closed session slot if still present."""
        with self._lock:
            self._sessions.pop(session_id, None)

    def close(self) -> None:
        """Close callbacks and all active sessions once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
            self._callbacks.clear()
        for session in sessions:
            session.close()


class MockDiscovery:
    """Shared discovery decoder with one transport subscription and group fan-out."""

    def __init__(self, config: SimpleNamespace, resources: ResourceProvider) -> None:
        settings = cast(_DiscoverySettings, config)
        transport_value = resources.get(settings.transport)
        if not isinstance(transport_value, MockTransport):
            raise TypeError("mock_discovery requires a mock_transport resource")
        self._transport = transport_value
        self._transport_token = transport_value.subscribe(
            DISCOVERY_CHANNEL,
            self._receive,
        )
        self._lock = threading.RLock()
        self._listeners: dict[int, tuple[str, Callable[[DiscoveryAnnouncement], None]]] = {}
        self._next_token = 1
        self._closed = False

    @property
    def subscription_count(self) -> int:
        """Return the number of Adapter group listeners on this shared protocol."""
        with self._lock:
            return len(self._listeners)

    @property
    def is_closed(self) -> bool:
        """Return whether this discovery resource has been closed."""
        return self._closed

    def subscribe(
        self,
        group: str,
        callback: Callable[[DiscoveryAnnouncement], None],
    ) -> int:
        """Register one Adapter listener for a discovery group."""
        resolved_group = _require_non_blank(group, label="group")
        if not callable(callback):
            raise TypeError("discovery callback must be callable")
        with self._lock:
            if self._closed:
                raise RuntimeError("mock discovery is closed")
            token = self._next_token
            self._next_token += 1
            self._listeners[token] = (resolved_group, callback)
            return token

    def unsubscribe(self, token: int) -> None:
        """Remove one Adapter listener; unknown tokens are ignored."""
        with self._lock:
            self._listeners.pop(token, None)

    def publish(self, announcement: DiscoveryAnnouncement) -> None:
        """Encode and publish one discovery announcement through the shared bus."""
        with self._lock:
            if self._closed:
                raise RuntimeError("mock discovery is closed")
        self._transport.publish(DISCOVERY_CHANNEL, encode_discovery(announcement))

    def _receive(self, payload: bytes) -> None:
        """Decode once and dispatch to listeners matching the announced group."""
        with self._lock:
            if self._closed:
                return
            listeners = tuple(self._listeners.values())
        announcement = decode_discovery(payload)
        for group, callback in listeners:
            if group == announcement.group:
                callback(announcement)

    def close(self) -> None:
        """Unsubscribe the shared transport channel once and clear listeners."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            token = self._transport_token
            self._listeners.clear()
            self._transport.unsubscribe(DISCOVERY_CHANNEL, token)


__all__ = [
    "DISCOVERY_CHANNEL",
    "DiscoveryAnnouncement",
    "DiscoveryDecodeError",
    "MockDeviceSession",
    "MockDiscovery",
    "MockTransport",
    "decode_discovery",
    "encode_discovery",
]
