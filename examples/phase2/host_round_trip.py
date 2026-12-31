#!/usr/bin/env python3
"""Standalone Phase 2 Device Manager read-only round trip using installed packages."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from typing import Any, cast

import zenoh

import command_platform_sdk
import device_devkit
import device_manager
import mock_adapter
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.resources.v1 import resource_pb2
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
    DiscoveryAnnouncement,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.contracts.v1 import diagnostics_pb2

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


def _client_config(endpoint: str) -> zenoh.Config:
    """Connect directly to the selected Router without scouting."""
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


def _site_relative(module_file: str | None) -> str:
    if module_file is None:
        raise RuntimeError("module is missing a file path")
    parts = Path(module_file).resolve().parts
    try:
        index = parts.index("site-packages")
    except ValueError as exc:
        raise RuntimeError("module was not imported from site-packages") from exc
    return "/".join(parts[index:])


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


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("condition was not met before the deadline")
        await asyncio.sleep(0.01)


async def _publish_until_event(
    publish: Callable[[], None],
    received: asyncio.Event,
    *,
    timeout: float = 5.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not received.is_set():
        publish()
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(received.wait(), timeout=min(0.02, remaining))
        except TimeoutError:
            continue
    if not received.is_set():
        raise TimeoutError("LIVE subscriber did not receive a message")


async def _run(endpoint: str, config_path: Path) -> dict[str, object]:
    for forbidden in (
        "command_platform_action_utils",
        "command_platform_contracts",
        "command_platform.builtin_tasks",
        "command_platform.examples",
        "command_platform_spatial",
        "command_platform.tasks",
        "command_platform_utils",
    ):
        if find_spec(forbidden) is not None:
            raise RuntimeError(f"host example must not require {forbidden}")
    command_count = 0
    original_navigate = MockInstance.navigate

    async def counted_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        nonlocal command_count
        command_count += 1
        return await original_navigate(instance, context)

    cast(Any, MockInstance).navigate = counted_navigate
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(config_path),
            session=server_session,
        )
        try:
            transport = cast(MockTransport, runtime.manager.resources.get("bus"))
            discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
            adapter_types = sorted(
                {
                    f"{type(adapter).__module__}.{type(adapter).__qualname__}"
                    for adapter in runtime.manager.adapters
                }
            )
            discovery_type = f"{type(discovery).__module__}.{type(discovery).__qualname__}"
            transport_type = f"{type(transport).__module__}.{type(transport).__qualname__}"

            async with Node("phase2-example-client", client_session) as client_node:
                list_client = client_node.create_client("devices/list", LIST_DEVICES_SPEC)
                get_client = client_node.create_client("devices/get", GET_DEVICE_SPEC)
                limits_client = client_node.create_client(
                    GET_LIMITS_UID,
                    GET_LIMITS_SPEC,
                )
                action_client = client_node.create_action_client(
                    NAVIGATE_UID,
                    NAVIGATE_SPEC,
                )
                await _wait_until(
                    lambda: (
                        list_client.is_matching
                        and get_client.is_matching
                        and limits_client.is_matching
                    )
                )

                empty_reply = await list_client.call(
                    device_pb2.ListDevicesRequest(),
                    timeout=3.0,
                )
                if list(empty_reply.devices):
                    raise RuntimeError("phase2 example expected an empty initial device list")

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

                listed = await list_client.call(
                    device_pb2.ListDevicesRequest(),
                    timeout=3.0,
                )
                device_ids = [info.device_id for info in listed.devices]
                if device_ids != ["UAV-001", "UAV-002"]:
                    raise RuntimeError(f"unexpected device directory order: {device_ids!r}")

                limits_results: list[float] = []
                for device_id in device_ids:
                    reply = await limits_client.call(
                        navigation_pb2.GetLimitsRequest(device_id=device_id),
                        timeout=3.0,
                    )
                    if reply.WhichOneof("outcome") != "limits":
                        raise RuntimeError(f"get_limits failed for {device_id}")
                    limits_results.append(reply.limits.max_speed_mps)

                instance = cast(MockInstance, runtime.index.get("UAV-001"))
                diagnostics: list[diagnostics_pb2.MockDiagnostics] = []
                diagnostic_seen = asyncio.Event()

                def on_diagnostic(message_value: diagnostics_pb2.MockDiagnostics) -> None:
                    diagnostics.append(message_value)
                    diagnostic_seen.set()

                diagnostics_subscription = client_node.create_subscription(
                    DIAGNOSTICS_UID,
                    diagnostics_pb2.MockDiagnostics,
                    on_diagnostic,
                )
                try:
                    await _publish_until_event(
                        lambda: instance.publish_event(
                            DIAGNOSTICS_UID,
                            diagnostics_pb2.MockDiagnostics(message="host-delivery"),
                        ),
                        diagnostic_seen,
                    )
                    if not any(
                        item.device_id == "UAV-001" and item.message == "host-delivery"
                        for item in diagnostics
                    ):
                        raise RuntimeError("diagnostic event did not carry the source device_id")
                finally:
                    diagnostics_subscription.close()

                if action_client.is_matching:
                    raise RuntimeError("Phase 2 unexpectedly exposed a callable Action endpoint")
                goal = navigation_pb2.NavigateGoal(
                    header=task_pb2.TaskHeader(task_id="phase2-host-example"),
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
                    raise RuntimeError("Action submission unexpectedly found a writable endpoint")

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
                offline_reply = await get_client.call(
                    device_pb2.GetDeviceRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if offline_reply.WhichOneof("outcome") != "device":
                    raise RuntimeError("offline device record was missing")
                offline_snapshot = _snapshot_dict(offline_reply.device.state)
                offline_limits = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if offline_limits.WhichOneof("outcome") != "error":
                    raise RuntimeError("offline device query unexpectedly succeeded")
                offline_reason = offline_limits.error.reason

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
                reconnected = await limits_client.call(
                    navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
                    timeout=3.0,
                )
                if reconnected.WhichOneof("outcome") != "limits":
                    raise RuntimeError("same get_limits client did not recover after reconnect")

            await runtime.close()
            runtime_closed = runtime.is_closed
            node_closed = runtime.node.is_closed
            session_open_after_runtime_close = not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
            transport_closed = transport.is_closed
            discovery_closed = discovery.is_closed
            active_sessions_after_close = transport.active_session_count
            snapshots = {
                device_id: _snapshot_dict(
                    cast(device_pb2.DeviceState, runtime.index.get_state(device_id))
                )
                for device_id in ("UAV-001", "UAV-002")
            }
        finally:
            await runtime.close()
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]

    return {
        "action_endpoint_matching": False,
        "action_submission_reason": submission_reason,
        "active_sessions_after_close": active_sessions_after_close,
        "adapter_types": adapter_types,
        "command_dispatch_count": command_count,
        "device_ids": device_ids,
        "diagnostics_device_id": diagnostics[-1].device_id,
        "discovery_closed": discovery_closed,
        "discovery_type": discovery_type,
        "limits_max_speeds": limits_results,
        "module_origins": {
            "common_geometry_pb2": _site_relative(geometry_pb2.__file__),
            "command_platform_sdk": _site_relative(command_platform_sdk.__file__),
            "device_devkit": _site_relative(device_devkit.__file__),
            "device_manager": _site_relative(device_manager.__file__),
            "device_pb2": _site_relative(device_pb2.__file__),
            "mock_adapter": _site_relative(mock_adapter.__file__),
            "resource_pb2": _site_relative(resource_pb2.__file__),
        },
        "node_closed": node_closed,
        "offline_reason": offline_reason,
        "offline_snapshot": offline_snapshot,
        "runtime_closed": runtime_closed,
        "session_open_after_runtime_close": session_open_after_runtime_close,
        "snapshots": snapshots,
        "transport_closed": transport_closed,
        "transport_type": transport_type,
        "utils_available": False,
        "versions": {
            "command-platform-common-contracts": version("command-platform-common-contracts"),
            "command-platform-device-contracts": version("command-platform-device-contracts"),
            "command-platform-device-devkit": version("command-platform-device-devkit"),
            "command-platform-device-manager": version("command-platform-device-manager"),
            "command-platform-mock-adapter": version("command-platform-mock-adapter"),
            "command-platform-resource-contracts": version("command-platform-resource-contracts"),
            "command-platform-sdk": version("command-platform-sdk"),
        },
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint",
        default="tcp/127.0.0.1:7447",
        help="Zenoh Router endpoint",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("device-manager.yaml"),
        help="Device Manager YAML configuration",
    )
    return parser.parse_args()


def main() -> None:
    """Run the installed host example and print one JSON summary."""
    args = _parse_args()
    endpoint = str(args.endpoint).strip()
    if not endpoint:
        raise SystemExit("--endpoint must be non-empty")
    summary = asyncio.run(_run(endpoint, cast(Path, args.config)))
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
