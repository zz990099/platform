"""Mock device Adapter and per-device instance lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Protocol, cast

from google.protobuf import timestamp_pb2

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActionSpec, GoalContext, Outcome, ServiceSpec
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import AdapterContext, DeviceAdapter, DeviceInstance
from mock_adapter.contracts.v1 import diagnostics_pb2
from mock_adapter.motion import MockNavigationOperation
from mock_adapter.resources import (
    DiscoveryAnnouncement,
    MockDeviceSession,
    MockDiscovery,
    MockTransport,
    decode_discovery,
)

_MAX_DIAGNOSTICS = 32
_MIN_SPEED_MPS = 0.1
_MAX_SPEED_MPS = 2.0
_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_UID = "navigation/navigate"
GET_LIMITS_UID = "navigation/get_limits"
DIAGNOSTICS_UID = "mock/diagnostics"
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    _NAVIGATION_SERVICE.methods_by_name["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)

_DISCOVERY_FIELDS = frozenset(
    {
        "battery_percent",
        "connected",
        "device_id",
        "device_type",
        "name",
        "observed_at",
        "pose",
    }
)
_SUPPORT_FIELDS = frozenset(
    {
        "supported_actions",
        "supported_events",
        "supported_services",
    }
)
_DEVICE_FIELDS = _DISCOVERY_FIELDS | _SUPPORT_FIELDS
_LOGGER = logging.getLogger(__name__)


class _AdapterSettings(Protocol):
    devices: object
    discovery: str
    transport: str
    group: object


@dataclass(frozen=True, slots=True)
class _DeviceProfile:
    announcement: DiscoveryAnnouncement
    supported_actions: tuple[str, ...] | None
    supported_services: tuple[str, ...] | None
    supported_events: tuple[str, ...] | None


def _parse_supported_uids(
    raw: object,
    *,
    allowed: frozenset[str],
    label: str,
) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{label} must be a list of UID strings")
    values = cast(list[object] | tuple[object, ...], raw)
    selected: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} entries must be non-empty strings")
        if value in seen:
            raise ValueError(f"{label} contains duplicate UID {value!r}")
        if value not in allowed:
            raise ValueError(f"{label} contains undeclared UID {value!r}")
        seen.add(value)
        selected.append(value)
    return tuple(selected)


def _parse_device_profiles(
    raw_devices: object,
    *,
    group: str,
) -> dict[str, _DeviceProfile]:
    if raw_devices is None:
        return {}
    if not isinstance(raw_devices, (list, tuple)):
        raise ValueError("mock Adapter devices must be a list")
    device_items = cast(list[object] | tuple[object, ...], raw_devices)
    profiles: dict[str, _DeviceProfile] = {}
    for index, raw_item in enumerate(device_items):
        label = f"devices[{index}]"
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"{label} must be a mapping")
        item = cast(Mapping[object, object], raw_item)
        mapping: dict[str, object] = {}
        for key, value in item.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} keys must be strings")
            mapping[key] = value
        unknown = sorted(set(mapping) - _DEVICE_FIELDS)
        if unknown:
            raise ValueError(f"{label} contains unknown fields: {unknown!r}")
        payload: dict[str, object] = {"group": group}
        payload.update({key: value for key, value in mapping.items() if key in _DISCOVERY_FIELDS})
        try:
            encoded = json.dumps(payload, allow_nan=False).encode("utf-8")
            announcement = decode_discovery(encoded)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} is invalid: {exc}") from exc
        if announcement.device_id in profiles:
            raise ValueError(f"{label} duplicates device_id {announcement.device_id!r}")
        profiles[announcement.device_id] = _DeviceProfile(
            announcement=announcement,
            supported_actions=_parse_supported_uids(
                mapping.get("supported_actions"),
                allowed=frozenset({NAVIGATE_UID}),
                label=f"{label}.supported_actions",
            ),
            supported_services=_parse_supported_uids(
                mapping.get("supported_services"),
                allowed=frozenset({GET_LIMITS_UID}),
                label=f"{label}.supported_services",
            ),
            supported_events=_parse_supported_uids(
                mapping.get("supported_events"),
                allowed=frozenset({DIAGNOSTICS_UID}),
                label=f"{label}.supported_events",
            ),
        )
    return profiles


def _copy_pose(pose: geometry_pb2.Pose) -> geometry_pb2.Pose:
    copied = geometry_pb2.Pose()
    copied.CopyFrom(pose)
    return copied


def _valid_frame_id(frame_id: str) -> bool:
    return bool(frame_id) and frame_id == frame_id.strip()


def _timestamp_from_seconds(value: float) -> timestamp_pb2.Timestamp:
    seconds = math.floor(value)
    nanos = round((value - seconds) * 1_000_000_000)
    if nanos == 1_000_000_000:
        seconds += 1
        nanos = 0
    return timestamp_pb2.Timestamp(seconds=seconds, nanos=nanos)


class MockInstance(DeviceInstance):
    """One stable mock device instance retaining its latest discovery snapshot."""

    def __init__(
        self,
        adapter: DeviceAdapter[SimpleNamespace],
        announcement: DiscoveryAnnouncement,
        session: MockDeviceSession | None,
        *,
        supported_actions: tuple[str, ...] | None = None,
        supported_services: tuple[str, ...] | None = None,
        supported_events: tuple[str, ...] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(
            adapter,
            announcement.device_id,
            supported_actions=supported_actions,
            supported_services=supported_services,
            supported_events=supported_events,
        )
        self._name = announcement.name
        self._device_type = announcement.device_type
        self._connected = announcement.connected
        self._observed_at = announcement.observed_at
        self._pose = _copy_pose(announcement.pose) if announcement.pose is not None else None
        self._battery_percent = announcement.battery_percent
        self._session = session
        self.clock = clock
        self.sleep = sleep
        self._observation_clock = clock()

    @property
    def name(self) -> str:
        """Return the latest discovered device name."""
        return self._name

    @property
    def device_type(self) -> str:
        """Return the latest discovered device type."""
        return self._device_type

    @property
    def connected(self) -> bool:
        """Return the latest observed connection state."""
        return self._connected

    @property
    def observed_at(self) -> float:
        """Return the last retained telemetry observation time."""
        return self._observed_at

    @property
    def battery_percent(self) -> float | None:
        """Return the last retained battery percentage, if reported."""
        return self._battery_percent

    @property
    def pose(self) -> geometry_pb2.Pose | None:
        """Return a defensive copy of the last retained pose, if reported."""
        return None if self._pose is None else _copy_pose(self._pose)

    @property
    def session(self) -> MockDeviceSession | None:
        """Return the active or most recently bound mock session."""
        return self._session

    def update_discovery(self, announcement: DiscoveryAnnouncement) -> None:
        """Update discovery metadata and retain the last telemetry snapshot."""
        if announcement.device_id != self.device_id:
            raise ValueError(
                f"discovery device {announcement.device_id!r} does not match "
                f"instance {self.device_id!r}"
            )
        self._name = announcement.name
        self._device_type = announcement.device_type
        if announcement.connected:
            self._connected = True
            observed = False
            if announcement.pose is not None:
                self._pose = _copy_pose(announcement.pose)
                self._observed_at = announcement.observed_at
                observed = True
            if announcement.battery_percent is not None:
                self._battery_percent = announcement.battery_percent
                if announcement.pose is None:
                    self._observed_at = announcement.observed_at
                    observed = True
            if observed:
                self._observation_clock = self.clock()
            return

        self._connected = False

    def bind_session(self, session: MockDeviceSession) -> None:
        """Bind one new session after confirming no active session remains."""
        if self._session is not None and not self._session.closed:
            raise ValueError(f"device {self.device_id!r} already has an active session")
        self.advance_session_generation()
        self._session = session

    def clear_session(self) -> None:
        """Detach the current session without changing retained telemetry."""
        self.advance_session_generation()
        self._session = None

    def to_device_info(self) -> device_pb2.DeviceInfo:
        """Build the public catalog description from the declaration table."""
        return device_pb2.DeviceInfo(
            device_id=self.device_id,
            name=self._name,
            device_type=self._device_type,
            adapter_name=self.adapter.config_name,
            supported_actions=list(self.supported_actions),
            supported_services=list(self.supported_services),
            supported_events=list(self.supported_events),
        )

    def to_device_state(self) -> device_pb2.DeviceState:
        """Build a public state snapshot, retaining the last telemetry on offline."""
        state = device_pb2.DeviceState(
            device_id=self.device_id,
            connected=self._connected,
        )
        state.observed_at.CopyFrom(_timestamp_from_seconds(self._observed_at))
        if self._pose is not None:
            state.pose.CopyFrom(self._pose)
        if self._battery_percent is not None:
            state.battery_percent = self._battery_percent
        return state

    async def get_limits(
        self,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        """Return the fixed read-only navigation limits for this mock device."""
        del request
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=_MIN_SPEED_MPS,
                max_speed_mps=_MAX_SPEED_MPS,
            )
        )

    async def navigate(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        """Prepare, synchronously enqueue, and await one independent mock navigation."""
        goal = context.goal
        if not isinstance(goal, navigation_pb2.NavigateGoal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("mock navigation requires a NavigateGoal")
        if not goal.header.task_id.strip():
            return Outcome.aborted("INVALID_TASK_ID")
        if goal.device_id != self.device_id:
            return Outcome.aborted("DEVICE_NOT_FOUND")
        if goal.target.WhichOneof("value") != "local":
            return Outcome.aborted("UNSUPPORTED_FRAME")
        target = goal.target.local
        if (
            not math.isfinite(target.x)
            or not math.isfinite(target.y)
            or not math.isfinite(target.z)
            or target.z != 0.0
        ):
            return Outcome.aborted("UNSUPPORTED_FRAME")
        if (
            not math.isfinite(goal.speed_mps)
            or goal.speed_mps < _MIN_SPEED_MPS
            or goal.speed_mps > _MAX_SPEED_MPS
        ):
            return Outcome.aborted("INVALID_SPEED")

        def frame_failure() -> Outcome[navigation_pb2.NavigateResult] | None:
            pose = self._pose
            if pose is None or pose.position.WhichOneof("value") != "local":
                return Outcome.aborted("UNSUPPORTED_FRAME")
            current_frame = pose.position.local.frame_id
            if not _valid_frame_id(current_frame) or current_frame != target.frame_id:
                return Outcome.aborted("UNSUPPORTED_FRAME")
            return None

        before_prepare_frame = frame_failure()
        if before_prepare_frame is not None:
            return before_prepare_frame
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")

        session = self._session
        if session is None or session.closed or not session.connected or not self._connected:
            return Outcome.aborted("DEVICE_OFFLINE")

        await self.sleep(0.0)
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")
        if (
            self._session is not session
            or session.closed
            or not session.connected
            or not self._connected
        ):
            return Outcome.aborted("DEVICE_OFFLINE")
        after_prepare_frame = frame_failure()
        if after_prepare_frame is not None:
            return after_prepare_frame
        pose = cast(geometry_pb2.Pose, self._pose)

        operation = MockNavigationOperation(
            goal=goal,
            target=target,
            session=session,
            start_pose=pose,
            clock=self.clock,
            sleep=self.sleep,
            publish_pose=self._apply_navigation_pose,
            current_session=lambda: self._session,
            connected=lambda: self._connected,
        )
        enqueued = session.enqueue_operation(operation)
        raw_goal_id = getattr(context, "goal_id", None)
        goal_id = "" if raw_goal_id is None else str(raw_goal_id)
        correlation: dict[str, object] = {
            "task_id": goal.header.task_id,
            "device_id": self.device_id,
        }
        if goal_id:
            correlation["goal_id"] = goal_id
            correlation["claim_id"] = goal_id
        self._record_mock_metric("mock_enqueue")
        _LOGGER.info(
            "mock navigation enqueued",
            extra={"event": "mock_enqueued", **correlation},
        )
        try:
            outcome = await enqueued.wait_result(context)
        except Exception as exc:
            self._record_mock_metric("mock_stop", {"outcome": "unconfirmed"})
            _LOGGER.warning(
                "mock navigation stop was not confirmed",
                extra={
                    "event": "mock_stop_unconfirmed",
                    "operation": "navigate",
                    "outcome": "unconfirmed",
                    "reason": type(exc).__name__,
                    **correlation,
                },
            )
            raise
        outcome_name = {
            action_pb2.GOAL_STATUS_SUCCEEDED: "succeeded",
            action_pb2.GOAL_STATUS_CANCELED: "canceled",
            action_pb2.GOAL_STATUS_ABORTED: "aborted",
        }.get(outcome.status, "unknown")
        self._record_mock_metric("mock_stop", {"outcome": outcome_name})
        _LOGGER.info(
            "mock navigation stopped",
            extra={
                "event": "mock_stop_confirmed",
                "operation": "navigate",
                "outcome": outcome_name,
                "reason": outcome.reason,
                **correlation,
            },
        )
        return outcome

    def _record_mock_metric(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        self.adapter.report_metric(name, labels)

    def _apply_navigation_pose(self, pose: geometry_pb2.Pose) -> None:
        now = self.clock()
        elapsed = now - self._observation_clock
        if math.isfinite(elapsed) and elapsed > 0.0:
            self._observed_at += elapsed
            self._observation_clock = now
        self._pose = _copy_pose(pose)
        self.update_state(self.to_device_state())


class MockAdapter(DeviceAdapter[SimpleNamespace]):
    """In-memory Adapter sharing transport and discovery with other config instances."""

    def __init__(self, context: AdapterContext, config: SimpleNamespace) -> None:
        super().__init__(context, config)
        settings = cast(_AdapterSettings, config)
        group = settings.group
        if not isinstance(group, str) or not group.strip():
            raise ValueError("mock Adapter group must be a non-empty string")
        discovery_value = context.resources.get(settings.discovery)
        transport_value = context.resources.get(settings.transport)
        if not isinstance(discovery_value, MockDiscovery):
            raise TypeError("mock Adapter requires a mock_discovery resource")
        if not isinstance(transport_value, MockTransport):
            raise TypeError("mock Adapter requires a mock_transport resource")
        self._discovery = discovery_value
        self._transport = transport_value
        self._group = group
        self._profiles = _parse_device_profiles(
            getattr(settings, "devices", None),
            group=group,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._discovery_token: int | None = None
        self._sessions: set[MockDeviceSession] = set()
        self._errors: deque[str] = deque(maxlen=_MAX_DIAGNOSTICS)
        self._lock = threading.RLock()
        self._closed = False
        self.register_action(NAVIGATE_UID, NAVIGATE_SPEC, MockInstance.navigate)
        self.register_service(GET_LIMITS_UID, GET_LIMITS_SPEC, MockInstance.get_limits)
        self.register_event(DIAGNOSTICS_UID, diagnostics_pb2.MockDiagnostics)

    @property
    def discovery_errors(self) -> tuple[str, ...]:
        """Return recent bounded discovery/session diagnostics."""
        with self._lock:
            return tuple(self._errors)

    @property
    def is_closed(self) -> bool:
        """Return whether discovery and device sessions are closed."""
        return self._closed

    def start(self) -> None:
        """Subscribe to the shared discovery group on the owning event loop."""
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot start a closed MockAdapter")
            if self._discovery_token is not None:
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError(
                    "MockAdapter.start requires a running asyncio event loop"
                ) from exc
            self._loop = loop
            self._discovery_token = self._discovery.subscribe(
                self._group,
                self._schedule_discovery,
            )
            for profile in self._profiles.values():
                self._discovery.publish(profile.announcement)

    def _schedule_discovery(self, announcement: DiscoveryAnnouncement) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._closed:
            return
        try:
            loop.call_soon_threadsafe(self.on_discovered, announcement)
        except RuntimeError:
            return

    def _record_error(self, device_id: str, exc: Exception) -> None:
        with self._lock:
            self._errors.append(f"{device_id}: {type(exc).__name__}: {exc}")

    def _sync_state(self, instance: MockInstance) -> None:
        try:
            instance.update_state(instance.to_device_state())
        except Exception as exc:
            self._record_error(instance.device_id, exc)

    def on_discovered(self, announcement: DiscoveryAnnouncement) -> None:
        """Apply one announcement for this Adapter's group on its event loop."""
        if self._closed or announcement.group != self._group:
            return
        created = [False]
        opened_sessions: list[MockDeviceSession] = []

        def factory() -> DeviceInstance:
            session = (
                self._transport.open_session(announcement.device_id)
                if announcement.connected
                else None
            )
            if session is not None:
                opened_sessions.append(session)
            profile = self._profiles.get(announcement.device_id)
            if profile is None:
                instance = MockInstance(self, announcement, session)
            else:
                instance = MockInstance(
                    self,
                    announcement,
                    session,
                    supported_actions=profile.supported_actions,
                    supported_services=profile.supported_services,
                    supported_events=profile.supported_events,
                )
            created[0] = True
            if session is not None:
                self._sessions.add(session)
            return instance

        try:
            instance = self.get_or_create_instance(announcement.device_id, factory)
        except Exception as exc:
            for session in opened_sessions:
                session.close()
                self._sessions.discard(session)
            self._record_error(announcement.device_id, exc)
            return

        if not isinstance(instance, MockInstance):
            self._record_error(
                announcement.device_id,
                TypeError("indexed device is not a MockInstance"),
            )
            return
        if created[0]:
            self._sync_state(instance)
            return
        try:
            if announcement.connected:
                current_session = instance.session
                if (
                    current_session is not None
                    and current_session.connected
                    and not current_session.closed
                ):
                    instance.update_discovery(announcement)
                    self._sync_state(instance)
                    return
                session = self._transport.open_session(announcement.device_id)
                self._sessions.add(session)
                try:
                    instance.bind_session(session)
                    instance.update_discovery(announcement)
                except Exception:
                    session.close()
                    self._sessions.discard(session)
                    raise
                self._sync_state(instance)
                return

            current_session = instance.session
            instance.clear_session()
            instance.update_discovery(announcement)
            if current_session is not None:
                current_session.close()
                self._sessions.discard(current_session)
            self._sync_state(instance)
        except Exception as exc:
            self._record_error(announcement.device_id, exc)

    def close(self) -> None:
        """Unsubscribe discovery once and close every remaining device session."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            token = self._discovery_token
            self._discovery_token = None
            sessions = tuple(self._sessions)
            self._sessions.clear()
            self._loop = None
        if token is not None:
            self._discovery.unsubscribe(token)
        for session in sessions:
            session.close()


__all__ = ["MockAdapter", "MockInstance"]
