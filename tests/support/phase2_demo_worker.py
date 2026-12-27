"""Test-only Device Manager and independent probe workers for the P2-06 demo."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceSpec,
    SubmissionUnknown,
    open_session,
)
from device_manager import (
    GET_DEVICE_SPEC,
    LIST_DEVICES_SPEC,
    DeviceManagerRuntime,
    load_device_manager_config,
)
from mock_adapter import (
    DISCOVERY_CHANNEL,
    DiscoveryAnnouncement,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.contracts.v1 import diagnostics_pb2

Role = Literal["manager", "probe"]

GET_LIMITS_UID = "navigation/get_limits"
NAVIGATE_UID = "navigation/navigate"
DIAGNOSTICS_UID = "mock/diagnostics"
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


def write_marker(control_dir: Path, name: str) -> None:
    """Atomically publish one scenario barrier marker."""
    path = control_dir / name
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text("ready\n", encoding="utf-8")
    temporary.replace(path)


def marker_exists(control_dir: Path, name: str) -> bool:
    """Return whether one scenario barrier marker is present."""
    return (control_dir / name).is_file()


async def _wait_for_marker(
    control_dir: Path,
    name: str,
    *,
    timeout: float = 20.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not marker_exists(control_dir, name):
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier {name!r}")
        await asyncio.sleep(0.01)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("condition was not met before the deadline")
        await asyncio.sleep(0.01)


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


def _local_pose(frame_id: str, x: float, y: float, z: float) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z)
        )
    )


def _announcement(
    *,
    group: str,
    device_id: str,
    name: str,
    connected: bool,
    observed_at: float,
    pose: geometry_pb2.Pose | None,
    battery_percent: float | None,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name=name,
        device_type="uav",
        connected=connected,
        observed_at=observed_at,
        pose=pose,
        battery_percent=battery_percent,
    )


def _snapshot_dict(state: device_pb2.DeviceState) -> dict[str, object]:
    result: dict[str, object] = {
        "connected": state.connected,
        "device_id": state.device_id,
        "observed_at": state.observed_at.seconds + state.observed_at.nanos / 1_000_000_000,
    }
    if state.HasField("battery_percent"):
        result["battery_percent"] = state.battery_percent
    if state.HasField("pose") and state.pose.position.WhichOneof("value") == "local":
        local = state.pose.position.local
        result["pose"] = {
            "frame_id": local.frame_id,
            "x": local.x,
            "y": local.y,
            "z": local.z,
        }
    return result


def _write_report(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


async def _run_manager(
    *,
    endpoint: str,
    config_path: Path,
    control_dir: Path,
) -> dict[str, object]:
    init_counts = {"mock_transport": 0, "mock_discovery": 0}
    original_transport_init = cast(Any, MockTransport.__init__)
    original_discovery_init = cast(Any, MockDiscovery.__init__)

    def counted_transport_init(
        instance: MockTransport,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        init_counts["mock_transport"] += 1
        original_transport_init(instance, *args, **kwargs)

    def counted_discovery_init(
        instance: MockDiscovery,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        init_counts["mock_discovery"] += 1
        original_discovery_init(instance, *args, **kwargs)

    cast(Any, MockTransport).__init__ = counted_transport_init
    cast(Any, MockDiscovery).__init__ = counted_discovery_init

    limits_calls: list[list[str]] = []

    async def routed_limits(
        instance: MockInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        limits_calls.append([instance.device_id, request.device_id])
        max_speed = 2.0 if instance.device_id == "UAV-001" else 3.0
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.1,
                max_speed_mps=max_speed,
            )
        )

    command_count = 0
    original_navigate = MockInstance.navigate

    async def counted_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        nonlocal command_count
        command_count += 1
        return await original_navigate(instance, context)

    cast(Any, MockInstance).get_limits = routed_limits
    cast(Any, MockInstance).navigate = counted_navigate

    server_session = await open_session(_client_config(endpoint))
    steps: list[str] = []
    snapshots: dict[str, dict[str, object]] = {}
    subscriptions_before_close: dict[str, int] = {}
    subscriptions_after_close: dict[str, int] = {}
    diagnostics_publish_count = 0
    try:
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(config_path),
            session=server_session,
        )
        try:
            transport = cast(MockTransport, runtime.manager.resources.get("bus"))
            discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
            steps.append("runtime_started")
            write_marker(control_dir, "manager_ready")

            await _wait_for_marker(control_dir, "empty_verified")
            steps.append("empty_verified")

            initial_a = _announcement(
                group="a",
                device_id="UAV-001",
                name="模拟设备一",
                connected=True,
                observed_at=100.0,
                pose=_local_pose("map2", 10.0, 5.0, 0.0),
                battery_percent=88.0,
            )
            initial_b = _announcement(
                group="b",
                device_id="UAV-002",
                name="模拟设备二",
                connected=True,
                observed_at=101.0,
                pose=_local_pose("map1", 10.0, 10.0, 0.0),
                battery_percent=77.0,
            )
            discovery.publish(initial_a)
            discovery.publish(initial_b)
            await _wait_until(
                lambda: (
                    len(runtime.index.devices) == 2
                    and runtime.index.get_state("UAV-001") is not None
                    and runtime.index.get_state("UAV-002") is not None
                )
            )
            steps.append("initial_devices_published")
            write_marker(control_dir, "devices_published")

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15.0
            while not marker_exists(control_dir, "state_live_received"):
                discovery.publish(initial_a)
                discovery.publish(initial_b)
                if loop.time() >= deadline:
                    raise TimeoutError("probe did not observe initial devices/state LIVE")
                await asyncio.sleep(0.02)
            steps.append("initial_state_live_observed")

            instance_a = cast(MockInstance, runtime.index.get("UAV-001"))
            deadline = loop.time() + 15.0
            while not marker_exists(control_dir, "diagnostics_received"):
                instance_a.publish_event(
                    DIAGNOSTICS_UID,
                    diagnostics_pb2.MockDiagnostics(message="readonly-demo"),
                )
                diagnostics_publish_count += 1
                if loop.time() >= deadline:
                    raise TimeoutError("probe did not receive mock/diagnostics LIVE")
                await asyncio.sleep(0.02)
            steps.append("diagnostics_published")

            await _wait_for_marker(control_dir, "devices_verified")
            steps.append("devices_verified")

            discovery.publish(
                _announcement(
                    group="a",
                    device_id="UAV-001",
                    name="模拟设备一",
                    connected=False,
                    observed_at=200.0,
                    pose=None,
                    battery_percent=None,
                )
            )
            await _wait_until(
                lambda: (
                    (state := runtime.index.get_state("UAV-001")) is not None
                    and not state.connected
                )
            )
            steps.append("offline_published")
            write_marker(control_dir, "offline_published")

            await _wait_for_marker(control_dir, "offline_verified")
            await _wait_for_marker(control_dir, "live_closed")
            steps.append("last_live_subscription_closed")

            discovery.publish(
                _announcement(
                    group="a",
                    device_id="UAV-001",
                    name="模拟设备一",
                    connected=True,
                    observed_at=150.0,
                    pose=_local_pose("map2", 12.0, 7.0, 0.0),
                    battery_percent=80.0,
                )
            )
            await _wait_until(
                lambda: (
                    (state := runtime.index.get_state("UAV-001")) is not None
                    and state.observed_at.seconds == 150
                )
            )
            steps.append("snapshot_updated_without_live")
            write_marker(control_dir, "snapshot_published")

            await _wait_for_marker(control_dir, "snapshot_verified")
            discovery.publish(
                _announcement(
                    group="a",
                    device_id="UAV-001",
                    name="模拟设备一",
                    connected=True,
                    observed_at=300.0,
                    pose=_local_pose("map2", 20.0, 6.0, 0.0),
                    battery_percent=90.0,
                )
            )
            await _wait_until(
                lambda: (
                    (state := runtime.index.get_state("UAV-001")) is not None
                    and state.connected
                    and state.observed_at.seconds == 300
                )
            )
            steps.append("reconnect_published")
            write_marker(control_dir, "reconnect_published")

            await _wait_for_marker(control_dir, "probe_done")
            steps.append("probe_done")
            snapshots = {
                device_id: _snapshot_dict(
                    cast(device_pb2.DeviceState, runtime.index.get_state(device_id))
                )
                for device_id in ("UAV-001", "UAV-002")
            }
            subscriptions_before_close = {
                "active_sessions": transport.active_session_count,
                "discovery_listeners": discovery.subscription_count,
                "transport_discovery": transport.subscription_count(DISCOVERY_CHANNEL),
            }
            await runtime.close()
            steps.append("runtime_closed")
            runtime_closed = runtime.is_closed
            node_closed = runtime.node.is_closed
            session_open_after_close = not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
            transport_closed = transport.is_closed
            discovery_closed = discovery.is_closed
            subscriptions_after_close = {
                "active_sessions": transport.active_session_count,
                "discovery_listeners": discovery.subscription_count,
                "transport_discovery": transport.subscription_count(DISCOVERY_CHANNEL),
            }
        finally:
            await runtime.close()
    finally:
        server_session.close()  # pyright: ignore[reportUnknownMemberType]

    return {
        "command_dispatch_count": command_count,
        "diagnostics_publish_count": diagnostics_publish_count,
        "discovery_closed": discovery_closed,
        "limits_calls": limits_calls,
        "node_closed": node_closed,
        "role": "manager",
        "runtime_closed": runtime_closed,
        "session_open_after_runtime_close": session_open_after_close,
        "shared_initialization_counts": init_counts,
        "snapshots": snapshots,
        "steps": steps,
        "subscriptions_after_close": subscriptions_after_close,
        "subscriptions_before_close": subscriptions_before_close,
        "transport_closed": transport_closed,
    }


async def _run_probe(
    *,
    endpoint: str,
    control_dir: Path,
) -> dict[str, object]:
    client_session = await open_session(_client_config(endpoint))
    steps: list[str] = []
    try:
        async with Node("p2-06-independent-probe", client_session) as client_node:
            list_client = client_node.create_client("devices/list", LIST_DEVICES_SPEC)
            get_client = client_node.create_client("devices/get", GET_DEVICE_SPEC)
            limits_client = client_node.create_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
            action_client = client_node.create_action_client(
                NAVIGATE_UID,
                NAVIGATE_SPEC,
            )
            state_received: list[device_pb2.DeviceState] = []

            def on_state(state: device_pb2.DeviceState) -> None:
                state_received.append(state)

            diagnostics: list[diagnostics_pb2.MockDiagnostics] = []
            diagnostic_seen = asyncio.Event()

            def on_diagnostic(message_value: diagnostics_pb2.MockDiagnostics) -> None:
                diagnostics.append(message_value)
                diagnostic_seen.set()

            state_subscription = client_node.create_subscription(
                "devices/state",
                device_pb2.DeviceState,
                on_state,
            )
            diagnostics_subscription = client_node.create_subscription(
                DIAGNOSTICS_UID,
                diagnostics_pb2.MockDiagnostics,
                on_diagnostic,
            )
            try:
                await _wait_until(
                    lambda: (
                        list_client.is_matching
                        and get_client.is_matching
                        and limits_client.is_matching
                    )
                )
                steps.append("subscribed")

                empty = await list_client.call(
                    device_pb2.ListDevicesRequest(),
                    timeout=3.0,
                )
                if list(empty.devices):
                    raise RuntimeError("probe expected an empty initial device list")
                missing = await get_client.call(
                    device_pb2.GetDeviceRequest(device_id="missing"),
                    timeout=3.0,
                )
                if missing.error.reason != "DEVICE_NOT_FOUND":
                    raise RuntimeError("missing device did not report DEVICE_NOT_FOUND")
                missing_limits = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="missing"),
                    timeout=3.0,
                )
                if missing_limits.error.reason != "DEVICE_NOT_FOUND":
                    raise RuntimeError("missing plugin device did not report DEVICE_NOT_FOUND")
                steps.append("empty_list_verified")
                write_marker(control_dir, "empty_verified")

                await _wait_for_marker(control_dir, "devices_published")
                await _wait_until(
                    lambda: any(state.device_id == "UAV-001" for state in state_received),
                    timeout=10.0,
                )
                state_live_device_ids = sorted({state.device_id for state in state_received})
                steps.append("state_live_received")
                write_marker(control_dir, "state_live_received")

                listed = await list_client.call(
                    device_pb2.ListDevicesRequest(),
                    timeout=3.0,
                )
                device_ids = [info.device_id for info in listed.devices]
                if device_ids != ["UAV-001", "UAV-002"]:
                    raise RuntimeError(f"unexpected discovered devices: {device_ids!r}")

                limits_results: list[float] = []
                for device_id in ("UAV-001", "UAV-002"):
                    reply = await limits_client.call(
                        navigation_pb2.GetLimitsRequest(device_id=device_id),
                        timeout=3.0,
                    )
                    if reply.WhichOneof("outcome") != "limits":
                        raise RuntimeError(f"get_limits failed for {device_id}")
                    limits_results.append(reply.limits.max_speed_mps)
                if limits_results != [2.0, 3.0]:
                    raise RuntimeError(
                        f"fixed client routed to unexpected devices: {limits_results}"
                    )
                steps.append("same_client_switched_devices")

                await asyncio.wait_for(diagnostic_seen.wait(), timeout=10.0)
                if not any(
                    item.device_id == "UAV-001" and item.message == "readonly-demo"
                    for item in diagnostics
                ):
                    raise RuntimeError("probe did not receive the expected diagnostics Event")
                diagnostics_device_id = diagnostics[-1].device_id
                steps.append("diagnostics_received")
                write_marker(control_dir, "diagnostics_received")
                steps.append("devices_verified")
                write_marker(control_dir, "devices_verified")

                await _wait_for_marker(control_dir, "offline_published")
                offline = await get_client.call(
                    device_pb2.GetDeviceRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if offline.WhichOneof("outcome") != "device":
                    raise RuntimeError("offline device record was not returned")
                offline_snapshot = _snapshot_dict(offline.device.state)
                offline_limits = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if offline_limits.WhichOneof("outcome") != "error":
                    raise RuntimeError("offline realtime query unexpectedly succeeded")
                offline_reason = offline_limits.error.reason
                online_b = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="UAV-002"),
                    timeout=3.0,
                )
                if (
                    online_b.WhichOneof("outcome") != "limits"
                    or online_b.limits.max_speed_mps != 3.0
                ):
                    raise RuntimeError("UAV-002 query failed while UAV-001 was offline")
                limits_results.append(online_b.limits.max_speed_mps)
                steps.append("offline_snapshot_verified")
                write_marker(control_dir, "offline_verified")

                state_subscription.close()
                steps.append("last_live_subscription_closed")
                write_marker(control_dir, "live_closed")

                await _wait_for_marker(control_dir, "snapshot_published")
                snapshot_reply = await get_client.call(
                    device_pb2.GetDeviceRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if snapshot_reply.WhichOneof("outcome") != "device":
                    raise RuntimeError("snapshot query failed after losing LIVE")
                snapshot_after_lost_live = _snapshot_dict(snapshot_reply.device.state)
                if snapshot_after_lost_live.get("observed_at") != 150.0:
                    raise RuntimeError("snapshot did not retain the post-LIVE-loss update")
                steps.append("snapshot_after_lost_live_verified")
                write_marker(control_dir, "snapshot_verified")

                await _wait_for_marker(control_dir, "reconnect_published")
                reconnected = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if reconnected.WhichOneof("outcome") != "limits":
                    raise RuntimeError("same client did not recover after reconnect")
                if reconnected.limits.max_speed_mps != 2.0:
                    raise RuntimeError("reconnected device routed to the wrong handler")
                limits_results.append(reconnected.limits.max_speed_mps)
                steps.append("reconnect_verified")

                if action_client.is_matching:
                    raise RuntimeError("Phase 2 probe found a callable Action endpoint")
                goal = navigation_pb2.NavigateGoal(
                    header=task_pb2.TaskHeader(task_id="p2-06-demo"),
                    device_id="UAV-001",
                    target=geometry_pb2.Position(
                        local=geometry_pb2.LocalPosition(frame_id="map2", x=20.0, y=5.0, z=0.0)
                    ),
                    speed_mps=1.0,
                )
                try:
                    await action_client.send_goal(goal, timeout=1.0)
                except SubmissionUnknown as exc:
                    submission_reason = exc.reason
                else:
                    raise RuntimeError("Action submission unexpectedly reached a write endpoint")
                steps.append("action_endpoint_absent")
            finally:
                state_subscription.close()
                diagnostics_subscription.close()
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]

    steps.append("closed")
    write_marker(control_dir, "probe_done")
    return {
        "action_endpoint_matching": False,
        "action_submission_reason": submission_reason,
        "device_ids": device_ids,
        "diagnostics_device_id": diagnostics_device_id,
        "limits_max_speeds": limits_results,
        "node_closed": client_node.is_closed,
        "offline_reason": offline_reason,
        "offline_snapshot": offline_snapshot,
        "reconnect_max_speed": limits_results[-1],
        "role": "probe",
        "session_closed": True,
        "snapshot_after_lost_live": snapshot_after_lost_live,
        "state_live_device_ids": state_live_device_ids,
        "steps": steps,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("manager", "probe"), required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=None)
    return parser.parse_args()


async def _run(args: argparse.Namespace) -> dict[str, object]:
    role = cast(Role, args.role)
    if role == "manager":
        config = cast(Path | None, args.config)
        if config is None:
            raise RuntimeError("manager role requires --config")
        return await _run_manager(
            endpoint=str(args.endpoint),
            config_path=config,
            control_dir=cast(Path, args.control_dir),
        )
    return await _run_probe(
        endpoint=str(args.endpoint),
        control_dir=cast(Path, args.control_dir),
    )


def main() -> None:
    args = _parse_args()
    report = asyncio.run(_run(args))
    _write_report(cast(Path, args.report), report)


if __name__ == "__main__":
    main()
