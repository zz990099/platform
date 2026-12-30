"""Test-only resource and device workers for the P6-08 three-device site."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID

import zenoh

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import mock_adapter.adapter as mock_adapter_module
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ActiveGoalsError, GoalContext, Node, Outcome, open_session
from device_devkit import DeviceAdapter
from device_manager import DeviceManagerRuntime, load_device_manager_config
from device_manager.execution import ClaimedActionExecutor
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance, MockTransport
from mock_adapter.motion import MockNavigationOperation
from mock_adapter.resources import MockDeviceSession
from resource_manager import (
    MemoryResourceStore,
    ResourceManagerConfig,
    ResourceManagerRuntime,
    load_resource_manager_config,
)

type RuntimeRole = Literal["resource_manager", "device_manager"]

_GOAL_STATUS_NAMES = {
    0: "UNSPECIFIED",
    1: "ACCEPTED",
    2: "EXECUTING",
    3: "CANCELING",
    4: "SUCCEEDED",
    5: "CANCELED",
    6: "ABORTED",
}
_ACQUIRE_STATUS_NAMES = {
    int(resource_pb2.AcquireResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.AcquireResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.AcquireResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.AcquireResponse.STATUS_CLOSED): "CLOSED",
}
_RELEASE_STATUS_NAMES = {
    int(resource_pb2.ReleaseResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.ReleaseResponse.STATUS_RELEASED): "RELEASED",
    int(resource_pb2.ReleaseResponse.STATUS_MISMATCH): "MISMATCH",
}
_WITHDRAW_STATUS_NAMES = {
    int(resource_pb2.WithdrawResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.WithdrawResponse.STATUS_CLOSED): "CLOSED",
}
_GET_STATUS_NAMES = {
    int(resource_pb2.GetResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.GetResponse.STATUS_FREE): "FREE",
    int(resource_pb2.GetResponse.STATUS_OCCUPIED): "OCCUPIED",
    int(resource_pb2.GetResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.GetResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.GetResponse.STATUS_CLOSED): "CLOSED",
    int(resource_pb2.GetResponse.STATUS_NOT_FOUND): "NOT_FOUND",
}


def _client_config(endpoint: str) -> zenoh.Config:
    config: dict[str, object] = {
        "mode": "client",
        "connect": {"endpoints": [endpoint]},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": False},
        },
    }
    return zenoh.Config.from_json5(json.dumps(config))


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if any(
        marker in rendered
        for marker in ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "connect_private_key")
    ):
        raise AssertionError("worker report contains a private-key marker")
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(rendered, encoding="utf-8")
    temp.replace(path)


async def _wait_for_file(path: Path, *, timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier {path.name}")
        await asyncio.sleep(0.01)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("condition was not met before timeout")
        await asyncio.sleep(0.01)


def _status_name(statuses: Mapping[int, str], value: int) -> str:
    return statuses.get(int(value), f"UNKNOWN_{int(value)}")


def _record_set(mapping: Mapping[str, object], key: str) -> tuple[str, ...]:
    raw = mapping.get(key, [])
    if not isinstance(raw, list):
        raise ValueError(f"{key} must be a list")
    values = cast(list[object], raw)
    if not all(isinstance(item, str) and item.strip() for item in values):
        raise ValueError(f"{key} must contain non-empty strings")
    return tuple(cast(str, item) for item in values)


@dataclass(frozen=True, slots=True)
class _SiteDeviceSpec:
    group: str
    device_id: str
    name: str
    device_type: str
    connected: bool
    observed_at: float
    battery_percent: float | None
    pose: geometry_pb2.Pose
    supported_actions: tuple[str, ...]
    supported_services: tuple[str, ...]
    supported_events: tuple[str, ...]

    def announcement(self) -> DiscoveryAnnouncement:
        return DiscoveryAnnouncement(
            group=self.group,
            device_id=self.device_id,
            name=self.name,
            device_type=self.device_type,
            connected=self.connected,
            observed_at=self.observed_at,
            pose=self.pose,
            battery_percent=self.battery_percent,
        )


def _pose_from_fields(
    *,
    frame_id: str,
    x: float,
    y: float,
    z: float,
    yaw_deg: float,
) -> geometry_pb2.Pose:
    yaw = math.radians(yaw_deg) / 2.0
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id=frame_id,
                x=x,
                y=y,
                z=z,
            )
        ),
        orientation=geometry_pb2.Quaternion(
            x=0.0,
            y=0.0,
            z=math.sin(yaw),
            w=math.cos(yaw),
        ),
    )


def _announcement_with_pose(
    base: DiscoveryAnnouncement,
    *,
    pose: geometry_pb2.Pose,
    observed_at: float,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=base.group,
        device_id=base.device_id,
        name=base.name,
        device_type=base.device_type,
        connected=True,
        observed_at=observed_at,
        pose=pose,
        battery_percent=base.battery_percent,
    )


def _load_device_specs(path: Path) -> tuple[_SiteDeviceSpec, ...]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("device fixture must be a JSON object")
    devices_raw = cast(dict[str, object], raw).get("devices")
    if not isinstance(devices_raw, list):
        raise ValueError("device fixture devices must be a list")
    specs: list[_SiteDeviceSpec] = []
    for index, raw_entry in enumerate(cast(list[object], devices_raw)):
        if not isinstance(raw_entry, dict):
            raise ValueError(f"device fixture entry {index} must be an object")
        entry = cast(dict[str, object], raw_entry)
        pose_raw = entry.get("pose")
        if not isinstance(pose_raw, dict):
            raise ValueError(f"device fixture entry {index} pose must be an object")
        pose = cast(dict[str, object], pose_raw)
        yaw_deg = float(cast(int | float, pose.get("yaw_deg", 0.0)))
        pose_message = _pose_from_fields(
            frame_id=str(pose["frame_id"]),
            x=float(cast(int | float, pose["x"])),
            y=float(cast(int | float, pose["y"])),
            z=float(cast(int | float, pose["z"])),
            yaw_deg=yaw_deg,
        )
        battery_raw = entry.get("battery_percent")
        battery = None if battery_raw is None else float(cast(int | float, battery_raw))
        specs.append(
            _SiteDeviceSpec(
                group=str(entry["group"]),
                device_id=str(entry["device_id"]),
                name=str(entry["name"]),
                device_type=str(entry["device_type"]),
                connected=bool(entry["connected"]),
                observed_at=float(cast(int | float, entry["observed_at"])),
                battery_percent=battery,
                pose=pose_message,
                supported_actions=_record_set(entry, "supported_actions"),
                supported_services=_record_set(entry, "supported_services"),
                supported_events=_record_set(entry, "supported_events"),
            )
        )
    return tuple(specs)


class _VirtualScheduler:
    """Await explicit test commands instead of sleeping for real time."""

    def __init__(self) -> None:
        self._now = 0.0
        self._generation = 0
        self._event = asyncio.Event()
        self._waiting = 0
        self._condition = asyncio.Condition()
        self.ticks: list[dict[str, object]] = []

    def now(self) -> float:
        return self._now

    @property
    def waiting(self) -> int:
        return self._waiting

    def tick(self, seconds: float = 0.0) -> float:
        if not math.isfinite(seconds) or seconds < 0.0:
            raise ValueError("virtual clock advance must be finite and non-negative")
        self._now += seconds
        self._generation += 1
        self.ticks.append(
            {
                "seconds": seconds,
                "clock": self._now,
                "generation": self._generation,
            }
        )
        previous = self._event
        self._event = asyncio.Event()
        previous.set()
        return self._now

    async def sleep(self, delay: float) -> None:
        if delay <= 0.0:
            await asyncio.sleep(0.0)
            return
        generation = self._generation
        event = self._event
        async with self._condition:
            self._waiting += 1
            self._condition.notify_all()
        try:
            while self._generation == generation:
                await event.wait()
        finally:
            async with self._condition:
                self._waiting -= 1
                self._condition.notify_all()

    async def wait_for_waiters(self, minimum: int, *, timeout: float = 10.0) -> None:
        async def wait() -> None:
            async with self._condition:
                await self._condition.wait_for(lambda: self._waiting >= minimum)

        await asyncio.wait_for(wait(), timeout)


class _RealTimeScheduler:
    """Use the process monotonic clock and asyncio sleep for real-time runs."""

    def __init__(self) -> None:
        self.ticks: list[dict[str, object]] = []

    def now(self) -> float:
        return time.monotonic()

    @property
    def waiting(self) -> int:
        return 0

    def tick(self, seconds: float = 0.0) -> float:
        del seconds
        raise RuntimeError("real-time scheduler cannot be advanced")

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)

    async def wait_for_waiters(self, minimum: int, *, timeout: float = 10.0) -> None:
        del minimum, timeout
        raise RuntimeError("real-time scheduler does not use virtual waiters")


class _RecordingStore(MemoryResourceStore):
    """Real memory arbitration store with a read-only event log for test evidence."""

    def __init__(self, *, site_id: str, retention_s: float) -> None:
        super().__init__(site_id=site_id, retention_s=retention_s)
        self.events: list[dict[str, object]] = []

    def _record_claim(
        self,
        operation: str,
        claim: resource_pb2.Claim,
        status: str,
        *,
        response: resource_pb2.GetResponse | None = None,
    ) -> None:
        event: dict[str, object] = {
            "sequence": len(self.events) + 1,
            "operation": operation,
            "site_id": claim.resource.site_id,
            "resource_id": claim.resource.resource_id,
            "task_id": claim.task_id,
            "claim_id": claim.claim_id,
            "status": status,
        }
        if response is not None:
            if response.HasField("owner_task_id"):
                event["owner_task_id"] = response.owner_task_id
            if response.HasField("ref_count"):
                event["ref_count"] = response.ref_count
        self.events.append(event)

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        response = super().acquire(claim)
        self._record_claim(
            "acquire",
            claim,
            _status_name(_ACQUIRE_STATUS_NAMES, response.status),
        )
        return response

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        response = super().release(claim)
        self._record_claim(
            "release",
            claim,
            _status_name(_RELEASE_STATUS_NAMES, response.status),
        )
        return response

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        response = super().withdraw(claim)
        self._record_claim(
            "withdraw",
            claim,
            _status_name(_WITHDRAW_STATUS_NAMES, response.status),
        )
        return response

    def get(self, resource: resource_pb2.ResourceKey) -> resource_pb2.GetResponse:
        response = super().get(resource)
        event: dict[str, object] = {
            "sequence": len(self.events) + 1,
            "operation": "get",
            "site_id": resource.site_id,
            "resource_id": resource.resource_id,
            "status": _status_name(_GET_STATUS_NAMES, response.status),
        }
        if response.HasField("owner_task_id"):
            event["owner_task_id"] = response.owner_task_id
        if response.HasField("ref_count"):
            event["ref_count"] = response.ref_count
        self.events.append(event)
        return response

    def get_claim(self, claim: resource_pb2.Claim) -> resource_pb2.GetResponse:
        response = super().get_claim(claim)
        self._record_claim(
            "get_claim",
            claim,
            _status_name(_GET_STATUS_NAMES, response.status),
            response=response,
        )
        return response


def _active_rows(store: MemoryResourceStore) -> list[dict[str, object]]:
    return [
        {
            "site_id": row.site_id,
            "resource_id": row.resource_id,
            "owner_task_id": row.owner_task_id,
            "claim_ids": sorted(row.claim_ids),
            "ref_count": row.ref_count,
        }
        for row in sorted(
            store.active_snapshot(),
            key=lambda item: (item.site_id, item.resource_id),
        )
    ]


def _recent_rows(store: MemoryResourceStore) -> list[dict[str, object]]:
    return [
        {
            "site_id": row.site_id,
            "resource_id": row.resource_id,
            "task_id": row.task_id,
            "claim_id": row.claim_id,
            "decision": row.decision.value,
        }
        for row in sorted(
            store.recent_snapshot(),
            key=lambda item: (item.site_id, item.resource_id, item.task_id, item.claim_id),
        )
    ]


async def _run_resource_manager(
    *,
    endpoint: str,
    config_path: Path,
    ready_file: Path,
    report_path: Path,
) -> None:
    base_config = load_resource_manager_config(config_path)
    config = ResourceManagerConfig(
        site_id=base_config.site_id,
        retention_s=base_config.retention_s,
        router_endpoint=endpoint,
    )
    store = _RecordingStore(site_id=config.site_id, retention_s=config.retention_s)
    session = await open_session(_client_config(endpoint))
    runtime: ResourceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = await ResourceManagerRuntime.start(config, session=session, store=store)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        _atomic_write_json(
            ready_file,
            {
                "pid": os.getpid(),
                "role": "resource_manager",
                "site_id": config.site_id,
            },
        )
        await stop.wait()
        events = list(store.events)
        active = _active_rows(store)
        recent = _recent_rows(store)
        await runtime.close()
        runtime_closed = runtime.is_closed
        session_open_after_runtime_close = not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        session.close()  # pyright: ignore[reportUnknownMemberType]
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "resource_manager",
                "site_id": config.site_id,
                "events": events,
                "active": active,
                "recent": recent,
                "runtime_closed": runtime_closed,
                "session_open_after_runtime_close": session_open_after_runtime_close,
            },
        )
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


class _CancelGateContext:
    """Hold cooperative cancellation until the browser test releases stop confirmation."""

    def __init__(
        self,
        inner: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
        *,
        control_dir: Path,
        stop_requests: list[dict[str, object]],
        gated: bool,
    ) -> None:
        self._inner = inner
        self._control_dir = control_dir
        self._stop_requests = stop_requests
        self._gated = gated

    @property
    def goal_id(self) -> UUID:
        return self._inner.goal_id

    @property
    def goal(self) -> navigation_pb2.NavigateGoal:
        return self._inner.goal

    @property
    def cancel_requested(self) -> bool:
        if not self._inner.cancel_requested:
            return False
        task_id = self._inner.goal.header.task_id
        marker = self._control_dir / f"stop-requested-{task_id}.json"
        if not marker.is_file():
            entry: dict[str, object] = {
                "task_id": task_id,
                "goal_id": str(self._inner.goal_id),
                "device_id": self._inner.goal.device_id,
                "observed_at": time.monotonic(),
            }
            self._stop_requests.append(entry)
            _atomic_write_json(marker, entry)
        if not self._gated:
            return True
        return (self._control_dir / f"release-stop-{task_id}.json").is_file()

    async def publish_feedback(self, feedback: navigation_pb2.NavigateFeedback) -> None:
        await self._inner.publish_feedback(feedback)


def _site_device_rows(runtime: DeviceManagerRuntime) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for instance in runtime.index.devices:
        state = runtime.index.get_state(instance.device_id)
        row: dict[str, object] = {
            "device_id": instance.device_id,
            "supported_actions": list(instance.supported_actions),
            "connected": bool(state.connected) if state is not None else False,
        }
        if state is not None and state.HasField("pose"):
            local = state.pose.position.local
            row["pose"] = {
                "frame_id": local.frame_id,
                "x": local.x,
                "y": local.y,
                "z": local.z,
            }
        rows.append(row)
    return rows


def _state_pose_matches(
    runtime: DeviceManagerRuntime,
    device_id: str,
    frame_id: str,
    x: float,
    y: float,
    z: float,
) -> bool:
    state = runtime.index.get_state(device_id)
    if state is None or not state.HasField("pose"):
        return False
    local = state.pose.position.local
    return (
        local.frame_id == frame_id
        and math.isclose(local.x, x, abs_tol=1e-6)
        and math.isclose(local.y, y, abs_tol=1e-6)
        and math.isclose(local.z, z, abs_tol=1e-6)
    )


def _has_replacement_session(
    instance: MockInstance,
    old_session: MockDeviceSession | None,
) -> bool:
    session = instance.session
    return (
        session is not None
        and session is not old_session
        and not session.closed
        and session.connected
    )


async def _run_device_manager(
    *,
    endpoint: str,
    config_path: Path,
    devices_path: Path,
    site_id: str,
    control_dir: Path,
    ready_file: Path,
    report_path: Path,
    faults: bool,
    action_clock: bool,
    action_result_timeout_s: float,
    action_max_goals: int | None,
    real_time: bool,
) -> None:
    device_specs = {spec.device_id: spec for spec in _load_device_specs(devices_path)}
    scheduler = _RealTimeScheduler() if real_time else _VirtualScheduler()
    commands: list[dict[str, object]] = []
    pose_trace: list[dict[str, object]] = []
    pose_update_count = [0]
    stop_requests: list[dict[str, object]] = []
    close_attempts: list[dict[str, object]] = []
    fault_state: dict[str, object] = {"hold_navigation": False}
    executor_holder: list[ClaimedActionExecutor] = []
    base_navigate = MockInstance.navigate
    original_wait_result = MockNavigationOperation.wait_result
    original_cancel = ClaimedActionExecutor.cancel
    original_executor_init = cast(Any, ClaimedActionExecutor).__init__
    action_server_limits: dict[str, int] = {}

    def capture_executor_init(
        self: ClaimedActionExecutor,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        original_executor_init(self, *args, **kwargs)
        executor_holder.append(self)

    class SiteMockInstance(MockInstance):
        __slots__ = ("_site_device",)

        def __init__(
            self,
            adapter: DeviceAdapter[SimpleNamespace],
            announcement: DiscoveryAnnouncement,
            session: MockDeviceSession | None,
        ) -> None:
            super().__init__(
                adapter,
                announcement,
                session,
                clock=scheduler.now,
                sleep=scheduler.sleep,
            )
            spec = device_specs.get(announcement.device_id)
            if spec is None:
                raise ValueError(f"device {announcement.device_id!r} is not in the fixture")
            self._site_device = spec

        @property
        def supported_actions(self) -> tuple[str, ...]:
            return self._site_device.supported_actions

        @property
        def supported_services(self) -> tuple[str, ...]:
            return self._site_device.supported_services

        @property
        def supported_events(self) -> tuple[str, ...]:
            return self._site_device.supported_events

        async def navigate(
            self,
            context: GoalContext[
                navigation_pb2.NavigateGoal,
                navigation_pb2.NavigateFeedback,
            ],
        ) -> Outcome[navigation_pb2.NavigateResult]:
            if faults and bool(fault_state["hold_navigation"]):
                fault_state["hold_navigation"] = False
                task_id = context.goal.header.task_id
                _atomic_write_json(
                    control_dir / "navigation-held.json",
                    {
                        "task_id": task_id,
                        "device_id": context.goal.device_id,
                        "goal_id": str(context.goal_id),
                        "time": time.monotonic(),
                    },
                )
                await _wait_for_file(control_dir / "release-navigation.json", timeout=60.0)
            gated = _CancelGateContext(
                context,
                control_dir=control_dir,
                stop_requests=stop_requests,
                gated=not real_time,
            )
            return await base_navigate(self, cast(Any, gated))

        def _apply_navigation_pose(self, pose: geometry_pb2.Pose) -> None:
            if real_time:
                pose_update_count[0] += 1
                super()._apply_navigation_pose(pose)
                return
            local = pose.position.local
            pose_trace.append(
                {
                    "device_id": self.device_id,
                    "clock": scheduler.now(),
                    "frame_id": local.frame_id,
                    "x": local.x,
                    "y": local.y,
                    "z": local.z,
                }
            )
            _atomic_write_json(
                control_dir / "pose-trace.json",
                {
                    "ticks": scheduler.ticks,
                    "poses": pose_trace,
                },
            )
            super()._apply_navigation_pose(pose)

    async def wait_for_waiter_or_completion(
        task: asyncio.Task[Outcome[navigation_pb2.NavigateResult]],
        minimum: int,
    ) -> None:
        if task.done():
            return
        waiter = asyncio.create_task(scheduler.wait_for_waiters(minimum))
        try:
            done, _pending = await asyncio.wait(
                {task, waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if waiter in done:
                waiter.result()
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def gated_wait_result(
        self: MockNavigationOperation,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        task_id = context.goal.header.task_id
        goal_id = str(context.goal_id)
        entry: dict[str, object] = {
            "sequence": len(commands) + 1,
            "task_id": task_id,
            "device_id": context.goal.device_id,
            "goal_id": goal_id,
            "claim_id": goal_id,
            "frame_id": self.target.frame_id,
            "x": self.target.x,
            "y": self.target.y,
            "z": self.target.z,
            "speed_mps": self.goal.speed_mps,
            "enqueued_at": time.monotonic(),
        }
        commands.append(entry)
        _atomic_write_json(
            control_dir / "enqueue-count.json",
            {
                "count": len(commands),
                "task_ids": [cast(str, item["task_id"]) for item in commands],
            },
        )
        _atomic_write_json(control_dir / f"enqueued-{task_id}.json", entry)
        if real_time:
            operation_task = asyncio.create_task(original_wait_result(self, context))
        else:
            await _wait_for_file(control_dir / f"start-{task_id}.json", timeout=60.0)
            waiter_before = scheduler.waiting
            operation_task = asyncio.create_task(original_wait_result(self, context))
            await wait_for_waiter_or_completion(operation_task, waiter_before + 1)
        _atomic_write_json(
            control_dir / f"started-{task_id}.json",
            {
                "task_id": task_id,
                "goal_id": goal_id,
                "clock": scheduler.now(),
            },
        )
        try:
            outcome = await operation_task
        except BaseException as exc:
            entry["error"] = type(exc).__name__
            _atomic_write_json(
                control_dir / f"finished-{task_id}.json",
                {
                    "task_id": task_id,
                    "goal_id": goal_id,
                    "status": "ERROR",
                    "error": type(exc).__name__,
                },
            )
            raise
        entry["status"] = _status_name(_GOAL_STATUS_NAMES, outcome.status)
        entry["reason"] = outcome.reason
        entry["stop_confirmed"] = self.stop_confirmed
        _atomic_write_json(
            control_dir / f"finished-{task_id}.json",
            {
                "task_id": task_id,
                "goal_id": goal_id,
                "status": entry["status"],
                "reason": outcome.reason,
                "stop_confirmed": self.stop_confirmed,
            },
        )
        return outcome

    def cancel_and_wake(
        self: ClaimedActionExecutor,
        context: GoalContext[Any, Any],
    ) -> None:
        original_cancel(self, context)
        scheduler.tick(0.0)

    mock_adapter_module.MockInstance = SiteMockInstance
    MockNavigationOperation.wait_result = gated_wait_result
    cast(Any, ClaimedActionExecutor).__init__ = capture_executor_init
    if not real_time:
        ClaimedActionExecutor.cancel = cancel_and_wake

    if action_clock or action_max_goals is not None:
        original_create_action_server = cast(Any, Node).create_action_server

        def create_action_server_with_test_config(
            self: Node,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            if action_clock:
                kwargs["clock"] = scheduler.now
            server = original_create_action_server(self, *args, **kwargs)
            uid = getattr(server, "uid", None)
            max_goals = getattr(server, "max_goals", None)
            if (
                isinstance(uid, str)
                and isinstance(max_goals, int)
                and not isinstance(max_goals, bool)
            ):
                action_server_limits[uid] = max_goals
            return server

        cast(Any, Node).create_action_server = create_action_server_with_test_config

    session = await open_session(_client_config(endpoint))
    runtime: DeviceManagerRuntime | None = None
    discovery: MockDiscovery | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    command_task: asyncio.Task[None] | None = None
    processed: set[str] = set()
    current_announcements: dict[str, DiscoveryAnnouncement] = {}
    transport: MockTransport | None = None

    async def command_loop() -> None:
        while not stop.is_set():
            for path in sorted(control_dir.glob("cmd-*.json")):
                if path.name in processed:
                    continue
                ack = control_dir / f"ack-{path.name.removeprefix('cmd-')}"
                if ack.is_file():
                    processed.add(path.name)
                    continue
                payload_raw: object = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(payload_raw, dict):
                    raise ValueError("control command must be a JSON object")
                payload = cast(dict[str, object], payload_raw)
                operation = payload.get("op")
                command_result: object = None
                if operation == "advance":
                    seconds = float(cast(int | float, payload.get("seconds", 0.0)))
                    scheduler.tick(seconds)
                elif operation == "wake":
                    scheduler.tick(0.0)
                elif operation == "arm-navigation-hold":
                    if not faults:
                        raise ValueError("navigation hold requires the test --faults flag")
                    fault_state["hold_navigation"] = True
                elif operation == "set-pose":
                    if not faults or discovery is None or runtime is None:
                        raise ValueError("set-pose requires the test --faults flag and runtime")
                    active_discovery = discovery
                    active_runtime = runtime
                    device_id = str(payload["device_id"])
                    base = current_announcements.get(device_id)
                    if base is None:
                        raise ValueError(f"unknown device {device_id!r}")
                    frame_id = str(payload["frame_id"])
                    x = float(cast(int | float, payload["x"]))
                    y = float(cast(int | float, payload["y"]))
                    z = float(cast(int | float, payload["z"]))
                    yaw_deg = float(cast(int | float, payload.get("yaw_deg", 0.0)))
                    pose = _pose_from_fields(
                        frame_id=frame_id,
                        x=x,
                        y=y,
                        z=z,
                        yaw_deg=yaw_deg,
                    )
                    current_instance = cast(
                        MockInstance | None,
                        active_runtime.index.get(device_id),
                    )
                    current_observed_at = max(
                        base.observed_at,
                        (
                            current_instance.observed_at
                            if current_instance is not None
                            else base.observed_at
                        ),
                    )
                    updated = _announcement_with_pose(
                        base,
                        pose=pose,
                        observed_at=current_observed_at + 1.0,
                    )
                    current_announcements[device_id] = updated
                    active_discovery.publish(updated)
                    await _wait_until(
                        partial(
                            _state_pose_matches,
                            active_runtime,
                            device_id,
                            frame_id,
                            x,
                            y,
                            z,
                        ),
                        timeout=5.0,
                    )
                    command_result = {"device_id": device_id, "frame_id": frame_id}
                elif operation == "inject-session-failure":
                    if not faults or discovery is None or runtime is None:
                        raise ValueError(
                            "session failure requires the test --faults flag and runtime"
                        )
                    active_discovery = discovery
                    active_runtime = runtime
                    device_id = str(payload["device_id"])
                    instance = cast(MockInstance | None, active_runtime.index.get(device_id))
                    base = current_announcements.get(device_id)
                    if instance is None or base is None:
                        raise ValueError(f"unknown device {device_id!r}")
                    old_session = instance.session
                    if old_session is not None:
                        old_session.close()
                    current_pose = instance.pose
                    if current_pose is None:
                        current_pose = base.pose
                    if current_pose is None:
                        raise ValueError(f"device {device_id!r} has no pose")
                    updated = _announcement_with_pose(
                        base,
                        pose=current_pose,
                        observed_at=max(base.observed_at, instance.observed_at) + 1.0,
                    )
                    current_announcements[device_id] = updated
                    active_discovery.publish(updated)
                    await _wait_until(
                        partial(_has_replacement_session, instance, old_session),
                        timeout=5.0,
                    )
                    scheduler.tick(0.0)
                    command_result = {"device_id": device_id}
                elif operation == "confirm-stopped":
                    if not faults or not executor_holder:
                        raise ValueError(
                            "confirm-stopped requires the test --faults flag and executor"
                        )
                    device_id = str(payload["device_id"])
                    executor = executor_holder[-1]
                    pending = [
                        claim
                        for claim in sorted(
                            executor.pending_claims,
                            key=lambda item: (
                                item.resource_id,
                                item.task_id,
                                item.claim_id,
                            ),
                        )
                        if claim.resource_id == device_id
                    ]
                    pending_reasons = executor.pending_claim_reasons
                    pending_before_rows: list[dict[str, object]] = []
                    for claim in pending:
                        reason = pending_reasons.get(claim)
                        pending_before_rows.append(
                            {
                                "resource_id": claim.resource_id,
                                "task_id": claim.task_id,
                                "claim_id": claim.claim_id,
                                "reason": None if reason is None else reason.value,
                            }
                        )
                    resolutions: list[dict[str, object]] = []
                    for claim in pending:
                        resolution = await executor.confirm_stopped(claim)
                        resolutions.append(
                            {
                                "site_id": claim.site_id,
                                "resource_id": claim.resource_id,
                                "task_id": claim.task_id,
                                "claim_id": claim.claim_id,
                                "resolution": resolution.value,
                            }
                        )
                    command_result = {
                        "pending_before": pending_before_rows,
                        "resolutions": resolutions,
                    }
                elif operation == "attempt-close":
                    if runtime is None:
                        raise ValueError("attempt-close requires an active runtime")
                    try:
                        await runtime.close()
                    except ActiveGoalsError as exc:
                        attempt: dict[str, object] = {
                            "closed": False,
                            "active_goals": dict(exc.active_goals),
                            "error": "ActiveGoalsError",
                        }
                    else:
                        attempt = {
                            "closed": True,
                            "active_goals": {},
                            "error": None,
                        }
                    close_attempts.append(attempt)
                    command_result = attempt
                else:
                    raise ValueError(f"unknown control operation {operation!r}")
                _atomic_write_json(
                    ack,
                    {
                        "ok": True,
                        "clock": scheduler.now(),
                        "waiters": scheduler.waiting,
                        "result": command_result,
                    },
                )
                processed.add(path.name)
            await asyncio.sleep(0.01)

    try:
        config = load_device_manager_config(config_path)
        if action_clock:
            config = replace(config, action_result_timeout_s=action_result_timeout_s)
        if action_max_goals is not None:
            config = replace(config, action_max_goals=action_max_goals)
        runtime = await DeviceManagerRuntime.start(
            config,
            session=session,
            site_id=site_id,
        )
        active_discovery = cast(
            MockDiscovery,
            runtime.manager.resources.get("discovery"),
        )
        discovery = active_discovery
        transport = cast(MockTransport, runtime.manager.resources.get("bus"))
        current_announcements.update(
            {spec.device_id: spec.announcement() for spec in device_specs.values()}
        )
        for spec in device_specs.values():
            active_discovery.publish(current_announcements[spec.device_id])
        await _wait_until(
            lambda: (
                len(runtime.index.devices) == len(device_specs)
                and all(
                    runtime.index.get_state(device_id) is not None
                    and bool(cast(Any, runtime.index.get_state(device_id)).connected)
                    for device_id in device_specs
                )
            )
        )
        if not real_time:
            command_task = asyncio.create_task(command_loop())
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        _atomic_write_json(
            ready_file,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "site_id": site_id,
                "devices": list(device_specs),
            },
        )
        await stop.wait()
        if command_task is not None:
            command_task.cancel()
            await asyncio.gather(command_task, return_exceptions=True)
            command_task = None
        final_states = _site_device_rows(runtime)
        active_operations: dict[str, int | None] = {}
        for device_id in device_specs:
            instance = cast(MockInstance, runtime.index.get(device_id))
            device_session = instance.session
            active_operations[device_id] = (
                None if device_session is None else device_session.active_operation_count
            )
        assert transport is not None
        await runtime.close()
        runtime_closed = runtime.is_closed
        node_closed = runtime.node.is_closed
        transport_closed = transport.is_closed
        discovery_closed = active_discovery.is_closed
        active_sessions_after_close = transport.active_session_count
        session_open_after_runtime_close = not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        session.close()  # pyright: ignore[reportUnknownMemberType]
        pending_claim_rows: list[dict[str, object]] = []
        if executor_holder:
            executor = executor_holder[-1]
            reasons = executor.pending_claim_reasons
            for claim in sorted(
                executor.pending_claims,
                key=lambda item: (item.resource_id, item.task_id, item.claim_id),
            ):
                reason = reasons.get(claim)
                pending_claim_rows.append(
                    {
                        "resource_id": claim.resource_id,
                        "task_id": claim.task_id,
                        "claim_id": claim.claim_id,
                        "reason": None if reason is None else reason.value,
                    }
                )
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "site_id": site_id,
                "commands": commands,
                "stop_requests": stop_requests,
                "close_attempts": close_attempts,
                "faults_enabled": faults,
                "mock_clock_mode": "real" if real_time else "virtual",
                "action_clock_enabled": action_clock,
                "action_result_timeout_s": action_result_timeout_s,
                "action_max_goals": action_max_goals,
                "action_server_limits": dict(action_server_limits),
                "ticks": scheduler.ticks,
                "pose_trace": pose_trace,
                "pose_update_count": pose_update_count[0],
                "pending_claims_before_close": pending_claim_rows,
                "final_states": final_states,
                "active_operations_before_close": active_operations,
                "runtime_closed": runtime_closed,
                "node_closed": node_closed,
                "session_open_after_runtime_close": session_open_after_runtime_close,
                "transport_closed": transport_closed,
                "discovery_closed": discovery_closed,
                "active_sessions_after_close": active_sessions_after_close,
            },
        )
    finally:
        if command_task is not None:
            command_task.cancel()
            await asyncio.gather(command_task, return_exceptions=True)
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("resource_manager", "device_manager"), required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--devices", type=Path, default=None)
    parser.add_argument("--site-id", default="phase6-site")
    parser.add_argument("--faults", action="store_true")
    parser.add_argument("--action-clock", action="store_true")
    parser.add_argument("--action-result-timeout", type=float, default=60.0)
    parser.add_argument("--action-max-goals", type=int, default=None)
    parser.add_argument("--real-clock", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    role = cast(RuntimeRole, args.role)
    endpoint = cast(str, args.endpoint)
    config_path = cast(Path, args.config)
    control_dir = cast(Path, args.control_dir)
    ready_file = cast(Path, args.ready_file)
    report_path = cast(Path, args.report)
    control_dir.mkdir(parents=True, exist_ok=True)
    if role == "resource_manager":
        asyncio.run(
            _run_resource_manager(
                endpoint=endpoint,
                config_path=config_path,
                ready_file=ready_file,
                report_path=report_path,
            )
        )
        return 0
    devices_path = cast(Path | None, args.devices)
    if devices_path is None:
        raise SystemExit("--devices is required for device_manager")
    asyncio.run(
        _run_device_manager(
            endpoint=endpoint,
            config_path=config_path,
            devices_path=devices_path,
            site_id=cast(str, args.site_id),
            control_dir=control_dir,
            ready_file=ready_file,
            report_path=report_path,
            faults=bool(args.faults),
            action_clock=bool(args.action_clock),
            action_result_timeout_s=float(args.action_result_timeout),
            action_max_goals=cast(int | None, args.action_max_goals),
            real_time=bool(args.real_clock),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
