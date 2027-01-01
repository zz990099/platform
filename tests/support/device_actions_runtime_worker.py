"""Test-only Resource Manager and Device Manager workers for P4-04 acceptance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import zenoh

import device_manager.manager as manager_module
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import ActionSpec, GoalContext, Outcome, open_session
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import AdapterContext
from device_manager import DeviceManagerRuntime, load_device_manager_config
from device_manager.plugins import ADAPTER_PLUGIN_GROUP
from mock_adapter import (
    DiscoveryAnnouncement,
    MockAdapter,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.adapter import NAVIGATE_UID as MOCK_NAVIGATE_UID
from mock_adapter.motion import MockNavigationOperation
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime

RuntimeRole = Literal["resource_manager", "device_manager"]

ALT_NAVIGATE_UID = "test/navigate"
SITE_ID = "site-a"
_NAVIGATION_METHODS = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_METHODS["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)

_ACQUIRE_STATUS = {
    int(resource_pb2.AcquireResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.AcquireResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.AcquireResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.AcquireResponse.STATUS_CLOSED): "CLOSED",
}
_RELEASE_STATUS = {
    int(resource_pb2.ReleaseResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.ReleaseResponse.STATUS_RELEASED): "RELEASED",
    int(resource_pb2.ReleaseResponse.STATUS_MISMATCH): "MISMATCH",
}
_WITHDRAW_STATUS = {
    int(resource_pb2.WithdrawResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.WithdrawResponse.STATUS_CLOSED): "CLOSED",
}
_GET_STATUS = {
    int(resource_pb2.GetResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.GetResponse.STATUS_FREE): "FREE",
    int(resource_pb2.GetResponse.STATUS_OCCUPIED): "OCCUPIED",
    int(resource_pb2.GetResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.GetResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.GetResponse.STATUS_CLOSED): "CLOSED",
    int(resource_pb2.GetResponse.STATUS_NOT_FOUND): "NOT_FOUND",
}
_GOAL_STATUS = {
    int(action_pb2.GOAL_STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(action_pb2.GOAL_STATUS_ACCEPTED): "ACCEPTED",
    int(action_pb2.GOAL_STATUS_EXECUTING): "EXECUTING",
    int(action_pb2.GOAL_STATUS_CANCELING): "CANCELING",
    int(action_pb2.GOAL_STATUS_SUCCEEDED): "SUCCEEDED",
    int(action_pb2.GOAL_STATUS_CANCELED): "CANCELED",
    int(action_pb2.GOAL_STATUS_ABORTED): "ABORTED",
}


def _status_name(statuses: dict[int, str], value: int) -> str:
    return statuses.get(int(value), f"UNKNOWN_{int(value)}")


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


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if any(
        marker in rendered
        for marker in ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "connect_private_key")
    ):
        raise AssertionError("worker report contains a private-key marker")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


async def _wait_for_file(path: Path, *, timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier file {path.name}")
        await asyncio.sleep(0.01)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


class _RecordingStore(MemoryResourceStore):
    """Real in-memory store that records calls and optionally drops one Acquire reply."""

    def __init__(
        self,
        *,
        site_id: str,
        retention_s: float,
        drop_acquire_task: str | None,
    ) -> None:
        super().__init__(site_id=site_id, retention_s=retention_s)
        self.events: list[dict[str, object]] = []
        self._drop_acquire_task = drop_acquire_task

    def _record_claim(
        self,
        operation: str,
        claim: resource_pb2.Claim,
        status: str,
        *,
        dropped_reply: bool = False,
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
        if dropped_reply:
            event["dropped_reply"] = True
        self.events.append(event)

    def _record_resource(
        self,
        operation: str,
        resource: resource_pb2.ResourceKey,
        response: resource_pb2.GetResponse,
    ) -> None:
        event: dict[str, object] = {
            "sequence": len(self.events) + 1,
            "operation": operation,
            "site_id": resource.site_id,
            "resource_id": resource.resource_id,
            "status": _status_name(_GET_STATUS, response.status),
        }
        if response.HasField("owner_task_id"):
            event["owner_task_id"] = response.owner_task_id
        if response.HasField("ref_count"):
            event["ref_count"] = response.ref_count
        self.events.append(event)

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        response = super().acquire(claim)
        dropped = self._drop_acquire_task == claim.task_id
        if dropped:
            self._drop_acquire_task = None
        self._record_claim(
            "acquire",
            claim,
            _status_name(_ACQUIRE_STATUS, response.status),
            dropped_reply=dropped,
        )
        if dropped:
            raise asyncio.CancelledError
        return response

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        response = super().release(claim)
        self._record_claim(
            "release",
            claim,
            _status_name(_RELEASE_STATUS, response.status),
        )
        return response

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        response = super().withdraw(claim)
        self._record_claim(
            "withdraw",
            claim,
            _status_name(_WITHDRAW_STATUS, response.status),
        )
        return response

    def get(self, resource: resource_pb2.ResourceKey) -> resource_pb2.GetResponse:
        response = super().get(resource)
        self._record_resource("get", resource, response)
        return response

    def get_claim(self, claim: resource_pb2.Claim) -> resource_pb2.GetResponse:
        response = super().get_claim(claim)
        self._record_claim(
            "get_claim",
            claim,
            _status_name(_GET_STATUS, response.status),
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
            store.active_snapshot(), key=lambda item: (item.site_id, item.resource_id)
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
    site_id: str,
    retention_s: float,
    report_path: Path,
    ready_file: Path | None,
    drop_acquire_task: str | None,
) -> None:
    config = ResourceManagerConfig(
        site_id=site_id,
        retention_s=retention_s,
        router_endpoint=endpoint,
    )
    store = _RecordingStore(
        site_id=site_id,
        retention_s=retention_s,
        drop_acquire_task=drop_acquire_task,
    )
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
        ready_path = (
            ready_file if ready_file is not None else report_path.with_name("rm-ready.json")
        )
        _atomic_write_json(
            ready_path,
            {
                "pid": os.getpid(),
                "role": "resource_manager",
                "site_id": site_id,
                "services": [
                    RESOURCE_SERVICE_BINDINGS.acquire.uid,
                    RESOURCE_SERVICE_BINDINGS.release.uid,
                    RESOURCE_SERVICE_BINDINGS.withdraw.uid,
                    RESOURCE_SERVICE_BINDINGS.get.uid,
                    RESOURCE_SERVICE_BINDINGS.get_claim.uid,
                ],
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
        session_closed = session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "resource_manager",
                "site_id": site_id,
                "events": events,
                "active": active,
                "recent": recent,
                "runtime_closed": runtime_closed,
                "session_open_after_runtime_close": session_open_after_runtime_close,
                "session_closed": session_closed,
            },
        )
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


class _CrossEndpointMockAdapter(MockAdapter):
    """Test-only Adapter registering a second Action UID on the same Mock implementation."""

    def __init__(self, context: AdapterContext, config: SimpleNamespace) -> None:
        super().__init__(context, config)
        self.register_action(ALT_NAVIGATE_UID, NAVIGATE_SPEC, MockInstance.navigate)


def _install_test_adapter_plugin() -> None:
    original_resolve = cast(Any, manager_module).resolve_plugin

    def resolve_cross_endpoint(
        group: str,
        plugin_name: str,
        *,
        config_name: str,
    ) -> Callable[..., object]:
        if group == ADAPTER_PLUGIN_GROUP and plugin_name == "mock_alt":
            return _CrossEndpointMockAdapter
        return original_resolve(group, plugin_name, config_name=config_name)

    cast(Any, manager_module).resolve_plugin = resolve_cross_endpoint


def _install_gated_operation_recorder(
    *,
    control_dir: Path,
) -> list[dict[str, object]]:
    commands: list[dict[str, object]] = []
    original_wait_result = MockNavigationOperation.wait_result

    async def recorded_wait_result(
        operation: MockNavigationOperation,
        context: GoalContext[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
        ],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        task_id = context.goal.header.task_id
        device_id = context.goal.device_id
        goal_id = str(context.goal_id)
        entry: dict[str, object] = {
            "sequence": len(commands) + 1,
            "task_id": task_id,
            "device_id": device_id,
            "goal_id": goal_id,
            "claim_id": goal_id,
            "speed_mps": context.goal.speed_mps,
            "target": {
                "frame_id": context.goal.target.local.frame_id,
                "x": context.goal.target.local.x,
                "y": context.goal.target.local.y,
                "z": context.goal.target.local.z,
            },
        }
        commands.append(entry)
        _atomic_write_json(
            control_dir / f"entered-{goal_id}.json",
            {
                "sequence": int(cast(int, entry["sequence"])),
                "task_id": task_id,
                "device_id": device_id,
                "goal_id": goal_id,
            },
        )
        if task_id.startswith("t1"):
            await _wait_for_file(control_dir / f"release-{goal_id}.json")
        try:
            outcome = await original_wait_result(operation, context)
        except BaseException as exc:
            entry["exception_type"] = type(exc).__name__
            raise
        entry["status"] = _status_name(_GOAL_STATUS, outcome.status)
        entry["reason"] = outcome.reason
        entry["stop_reason"] = outcome.stop_reason
        return outcome

    cast(Any, MockNavigationOperation).wait_result = recorded_wait_result
    return commands


def _local_pose(frame_id: str, x: float, y: float) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=0.0)
        )
    )


def _announcement(
    *,
    group: str,
    device_id: str,
    pose: geometry_pb2.Pose,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name=f"mock-{device_id}",
        device_type="uav",
        connected=True,
        observed_at=100.0,
        pose=pose,
        battery_percent=90.0,
    )


async def _run_device_manager(
    *,
    endpoint: str,
    config_path: Path,
    control_dir: Path,
    report_path: Path,
    ready_file: Path | None,
) -> None:
    _install_test_adapter_plugin()
    commands = _install_gated_operation_recorder(control_dir=control_dir)
    session = await open_session(_client_config(endpoint))
    runtime: DeviceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(config_path),
            session=session,
            site_id=SITE_ID,
        )
        discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
        transport = cast(MockTransport, runtime.manager.resources.get("bus"))
        discovery.publish(
            _announcement(
                group="a",
                device_id="UAV-001",
                pose=_local_pose("map2", 10.0, 5.0),
            )
        )
        discovery.publish(
            _announcement(
                group="b",
                device_id="UAV-002",
                pose=_local_pose("map1", 10.0, 10.0),
            )
        )
        await _wait_until(
            lambda: (
                len(runtime.index.devices) == 2
                and runtime.index.get_state("UAV-001") is not None
                and runtime.index.get_state("UAV-002") is not None
                and bool(cast(Any, runtime.index.get_state("UAV-001")).connected)
                and bool(cast(Any, runtime.index.get_state("UAV-002")).connected)
            )
        )
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        ready_path = (
            ready_file if ready_file is not None else report_path.with_name("dm-ready.json")
        )
        _atomic_write_json(
            ready_path,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "site_id": SITE_ID,
                "devices": ["UAV-001", "UAV-002"],
                "action_uids": [MOCK_NAVIGATE_UID, ALT_NAVIGATE_UID],
            },
        )
        await stop.wait()

        active_operations: dict[str, int | None] = {}
        for device_id in ("UAV-001", "UAV-002"):
            instance = cast(MockInstance, runtime.index.get(device_id))
            device_session = instance.session
            active_operations[device_id] = (
                None if device_session is None else device_session.active_operation_count
            )
        await runtime.close()
        runtime_closed = runtime.is_closed
        node_closed = runtime.node.is_closed
        session_open_after_runtime_close = not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        transport_closed = transport.is_closed
        discovery_closed = discovery.is_closed
        active_sessions_after_close = transport.active_session_count
        session.close()  # pyright: ignore[reportUnknownMemberType]
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "commands": list(commands),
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
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--role",
        choices=("resource_manager", "device_manager"),
        required=True,
    )
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--site-id", default=SITE_ID)
    parser.add_argument("--retention-s", type=float, default=60.0)
    parser.add_argument("--drop-acquire-task", default=None)
    parser.add_argument("--config", type=Path, default=None)
    return parser.parse_args()


def main() -> None:
    """Run one isolated P4-04 runtime worker."""
    args = _parse_args()
    role = cast(RuntimeRole, args.role)
    endpoint = str(args.endpoint)
    control_dir = cast(Path, args.control_dir)
    report_path = cast(Path, args.report)
    ready_file = cast(Path | None, args.ready_file)
    control_dir.mkdir(parents=True, exist_ok=True)
    if role == "resource_manager":
        asyncio.run(
            _run_resource_manager(
                endpoint=endpoint,
                site_id=str(args.site_id),
                retention_s=float(args.retention_s),
                report_path=report_path,
                ready_file=ready_file,
                drop_acquire_task=cast(str | None, args.drop_acquire_task),
            )
        )
        return
    config_path = cast(Path | None, args.config)
    if config_path is None:
        raise SystemExit("--config is required for device_manager")
    asyncio.run(
        _run_device_manager(
            endpoint=endpoint,
            config_path=config_path,
            control_dir=control_dir,
            report_path=report_path,
            ready_file=ready_file,
        )
    )


if __name__ == "__main__":
    main()
