"""Integration checks for the P2-05 read-only Device Manager runtime."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.contracts.v1 import ping_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import (
    ActionSpec,
    Node,
    ServiceSpec,
    SubmissionUnknown,
    open_session,
)
from device_devkit import EventPublishError
from device_manager import (
    GET_DEVICE_SPEC,
    LIST_DEVICES_SPEC,
    DeviceManager,
    DeviceManagerCloseError,
    DeviceManagerConfig,
    DeviceManagerRuntime,
    DeviceSourceError,
    load_device_manager_config,
)
from mock_adapter import (
    DiscoveryAnnouncement,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.adapter import DIAGNOSTICS_UID, GET_LIMITS_UID, NAVIGATE_UID
from mock_adapter.contracts.v1 import diagnostics_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "examples" / "phase2" / "device-manager.yaml"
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
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    _NAVIGATION_METHODS["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


@asynccontextmanager
async def _sessions(
    endpoint: str,
) -> AsyncGenerator[tuple[zenoh.Session, zenoh.Session]]:
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        yield server_session, client_session
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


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


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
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
    assert received.is_set(), "LIVE subscription did not become active"


@pytest.mark.asyncio
async def test_d09_fixed_service_client_switches_devices_offline_snapshot_and_reconnect(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D09: one client routes by device_id, rejects offline targets, and recovers on reconnect."""
    calls: list[tuple[str, str]] = []

    async def routed_limits(
        instance: MockInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        calls.append((instance.device_id, request.device_id))
        max_speed = 2.0 if instance.device_id == "UAV-001" else 3.0
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.1,
                max_speed_mps=max_speed,
            )
        )

    monkeypatch.setattr(MockInstance, "get_limits", routed_limits)
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("read-only-client", client_session) as client_node,
    ):
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(CONFIG_PATH),
            session=server_session,
        )
        assert runtime.session is server_session
        assert runtime.state_publisher.uid == "devices/state"
        discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
        transport = cast(MockTransport, runtime.manager.resources.get("bus"))
        list_client = client_node.create_client("devices/list", LIST_DEVICES_SPEC)
        get_client = client_node.create_client("devices/get", GET_DEVICE_SPEC)
        limits_client = client_node.create_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        action_client = client_node.create_action_client(NAVIGATE_UID, NAVIGATE_SPEC)

        await _wait_until(
            lambda: list_client.is_matching and get_client.is_matching and limits_client.is_matching
        )
        empty = await list_client.call(device_pb2.ListDevicesRequest(), timeout=2.0)
        assert list(empty.devices) == []
        assert not empty.HasField("error")

        missing = await get_client.call(
            device_pb2.GetDeviceRequest(device_id="missing"),
            timeout=2.0,
        )
        assert missing.WhichOneof("outcome") == "error"
        assert missing.error.reason == "DEVICE_NOT_FOUND"

        missing_limits = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="missing"),
            timeout=2.0,
        )
        assert missing_limits.WhichOneof("outcome") == "error"
        assert missing_limits.error.reason == "DEVICE_NOT_FOUND"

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

        listed = await list_client.call(device_pb2.ListDevicesRequest(), timeout=2.0)
        assert [info.device_id for info in listed.devices] == ["UAV-001", "UAV-002"]
        assert listed.devices[0].adapter_name == "fleet_a"
        assert list(listed.devices[0].supported_actions) == [NAVIGATE_UID]
        assert list(listed.devices[0].supported_services) == [GET_LIMITS_UID]
        assert list(listed.devices[0].supported_events) == [DIAGNOSTICS_UID]
        assert listed.devices[1].adapter_name == "fleet_b"

        first = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
            timeout=2.0,
        )
        second = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="UAV-002"),
            timeout=2.0,
        )
        assert first.WhichOneof("outcome") == "limits"
        assert first.limits.max_speed_mps == 2.0
        assert second.WhichOneof("outcome") == "limits"
        assert second.limits.max_speed_mps == 3.0
        assert calls == [("UAV-001", "UAV-001"), ("UAV-002", "UAV-002")]

        assert not action_client.is_matching
        goal = navigation_pb2.NavigateGoal(
            header=task_pb2.TaskHeader(task_id="task-d09"),
            device_id="UAV-001",
            target=geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(frame_id="map2", x=20.0, y=5.0, z=0.0)
            ),
            speed_mps=1.0,
        )
        with pytest.raises(SubmissionUnknown) as submission:
            await action_client.send_goal(goal, timeout=1.0)
        assert submission.value.reason == "NO_MATCHING_ACTION"

        offline = _announcement(
            group="a",
            device_id="UAV-001",
            name="模拟设备一",
            connected=False,
            observed_at=200.0,
            pose=None,
            battery_percent=None,
        )
        discovery.publish(offline)
        await _wait_until(
            lambda: (
                (state := runtime.index.get_state("UAV-001")) is not None and not state.connected
            )
        )
        offline_record = await get_client.call(
            device_pb2.GetDeviceRequest(device_id="UAV-001"),
            timeout=2.0,
        )
        assert offline_record.WhichOneof("outcome") == "device"
        assert not offline_record.device.state.connected
        assert offline_record.device.state.observed_at.seconds == 100
        assert offline_record.device.state.pose.position.local.frame_id == "map2"
        assert offline_record.device.state.pose.position.local.x == 10.0
        assert offline_record.device.state.battery_percent == 88.0

        offline_limits = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
            timeout=2.0,
        )
        assert offline_limits.WhichOneof("outcome") == "error"
        assert offline_limits.error.reason == "DEVICE_OFFLINE"
        still_online = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="UAV-002"),
            timeout=2.0,
        )
        assert still_online.WhichOneof("outcome") == "limits"
        assert calls == [
            ("UAV-001", "UAV-001"),
            ("UAV-002", "UAV-002"),
            ("UAV-002", "UAV-002"),
        ]

        reconnect = _announcement(
            group="a",
            device_id="UAV-001",
            name="模拟设备一",
            connected=True,
            observed_at=300.0,
            pose=_local_pose("map2", 20.0, 6.0, 0.0),
            battery_percent=90.0,
        )
        discovery.publish(reconnect)
        await _wait_until(
            lambda: (
                (state := runtime.index.get_state("UAV-001")) is not None
                and state.connected
                and state.observed_at.seconds == 300
            )
        )
        recovered = await limits_client.call(
            navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
            timeout=2.0,
        )
        assert recovered.WhichOneof("outcome") == "limits"
        assert calls[-1] == ("UAV-001", "UAV-001")

        await runtime.close()
        assert runtime.is_closed
        assert runtime.node.is_closed
        assert transport.is_closed
        assert discovery.is_closed
        assert not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        await runtime.close()


@pytest.mark.asyncio
async def test_d10_snapshot_survives_lost_live_and_host_validates_events(
    isolated_router: RouterEndpoint,
) -> None:
    """D10: lost LIVE cannot corrupt snapshots and event identity/type/source are enforced."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("read-only-client", client_session) as client_node,
    ):
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(CONFIG_PATH),
            session=server_session,
        )
        discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
        get_client = client_node.create_client("devices/get", GET_DEVICE_SPEC)
        list_client = client_node.create_client("devices/list", LIST_DEVICES_SPEC)
        await _wait_until(lambda: get_client.is_matching and list_client.is_matching)

        initial = _announcement(
            group="a",
            device_id="UAV-001",
            name="模拟设备一",
            connected=True,
            observed_at=100.0,
            pose=_local_pose("map2", 10.0, 5.0, 0.0),
            battery_percent=88.0,
        )
        discovery.publish(initial)
        await _wait_until(lambda: runtime.index.get_state("UAV-001") is not None)
        instance = cast(MockInstance, runtime.index.get("UAV-001"))

        listed = await list_client.call(device_pb2.ListDevicesRequest(), timeout=2.0)
        assert len(listed.devices) == 1
        assert list(listed.devices[0].supported_actions) == [NAVIGATE_UID]
        assert list(listed.devices[0].supported_services) == [GET_LIMITS_UID]
        assert list(listed.devices[0].supported_events) == [DIAGNOSTICS_UID]

        state_events: list[device_pb2.DeviceState] = []
        state_seen = asyncio.Event()

        def on_state(state: device_pb2.DeviceState) -> None:
            state_events.append(state)
            state_seen.set()

        state_subscription = client_node.create_subscription(
            "devices/state",
            device_pb2.DeviceState,
            on_state,
        )
        try:
            await _publish_until_event(lambda: discovery.publish(initial), state_seen)
            assert state_events
            state_subscription.close()

            updated = _announcement(
                group="a",
                device_id="UAV-001",
                name="模拟设备一",
                connected=True,
                observed_at=150.0,
                pose=_local_pose("map2", 12.0, 7.0, 0.0),
                battery_percent=80.0,
            )
            discovery.publish(updated)
            await _wait_until(
                lambda: (
                    (state := runtime.index.get_state("UAV-001")) is not None
                    and state.observed_at.seconds == 150
                )
            )
            snapshot = await get_client.call(
                device_pb2.GetDeviceRequest(device_id="UAV-001"),
                timeout=2.0,
            )
            assert snapshot.WhichOneof("outcome") == "device"
            assert snapshot.device.state.observed_at.seconds == 150
            assert snapshot.device.state.pose.position.local.x == 12.0
            assert snapshot.device.state.battery_percent == 80.0
        finally:
            state_subscription.close()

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
                    diagnostics_pb2.MockDiagnostics(message="ready"),
                ),
                diagnostic_seen,
            )
            assert any(
                item.device_id == "UAV-001" and item.message == "ready" for item in diagnostics
            )

            with pytest.raises(EventPublishError, match="does not match source"):
                instance.publish_event(
                    DIAGNOSTICS_UID,
                    diagnostics_pb2.MockDiagnostics(
                        device_id="UAV-002",
                        message="spoof",
                    ),
                )
            with pytest.raises(TypeError, match="expects"):
                instance.publish_event(
                    DIAGNOSTICS_UID,
                    cast(Any, ping_pb2.PingReply(message="wrong")),
                )
            with pytest.raises(EventPublishError, match="cannot publish undeclared"):
                instance.publish_event(
                    "mock/undeclared",
                    diagnostics_pb2.MockDiagnostics(
                        device_id="UAV-001",
                        message="undeclared",
                    ),
                )
            with pytest.raises(EventPublishError, match="does not match source"):
                runtime.index.publish_event(
                    instance=instance,
                    uid=DIAGNOSTICS_UID,
                    payload=diagnostics_pb2.MockDiagnostics(message="missing-id"),
                )
            with pytest.raises(EventPublishError, match="not a registered device Event"):
                runtime.index.publish_event(
                    instance=instance,
                    uid="mock/undeclared",
                    payload=diagnostics_pb2.MockDiagnostics(
                        device_id="UAV-001",
                        message="undeclared",
                    ),
                )
            with pytest.raises(TypeError, match="expects"):
                runtime.index.publish_event(
                    instance=instance,
                    uid=DIAGNOSTICS_UID,
                    payload=ping_pb2.PingReply(message="wrong-type"),
                )
            forged = type(instance)(
                instance.adapter,
                initial,
                None,
            )
            with pytest.raises(DeviceSourceError):
                runtime.index.publish_event(
                    instance=forged,
                    uid=DIAGNOSTICS_UID,
                    payload=diagnostics_pb2.MockDiagnostics(
                        device_id="UAV-001",
                        message="forged",
                    ),
                )
            await asyncio.sleep(0)
            assert diagnostics
            assert all(
                item.device_id == "UAV-001" and item.message == "ready" for item in diagnostics
            )
        finally:
            diagnostics_subscription.close()

        await runtime.close()
    assert runtime.is_closed
    assert runtime.node.is_closed


@pytest.mark.asyncio
async def test_runtime_startup_failure_closes_node_and_keeps_session(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial startup closes the new Node without closing the caller's Session."""
    closed_nodes: list[Node] = []
    original_close = Node.close

    async def tracked_close(node: Node) -> None:
        closed_nodes.append(node)
        await original_close(node)

    async def failing_start(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("assembly failed")

    monkeypatch.setattr(Node, "close", tracked_close)
    monkeypatch.setattr(DeviceManager, "start", failing_start)
    async with _sessions(isolated_router.endpoint) as (server_session, _client_session):
        with pytest.raises(RuntimeError, match="assembly failed"):
            await DeviceManagerRuntime.start(
                load_device_manager_config(CONFIG_PATH),
                session=server_session,
            )
        assert len(closed_nodes) == 1
        assert not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_runtime_close_aggregates_errors_and_keeps_session(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close continues through Adapter, Node, and resource errors without closing Session."""
    async with _sessions(isolated_router.endpoint) as (server_session, _client_session):
        runtime = await DeviceManagerRuntime.start(
            DeviceManagerConfig(resources=(), adapters=()),
            session=server_session,
        )

        async def failing_adapters() -> None:
            raise DeviceManagerCloseError((("adapter", RuntimeError("adapter close failed")),))

        async def failing_node() -> None:
            raise RuntimeError("node close failed")

        async def failing_resources() -> None:
            raise DeviceManagerCloseError((("resource", RuntimeError("resource close failed")),))

        monkeypatch.setattr(runtime.manager, "stop_adapters", failing_adapters)
        monkeypatch.setattr(runtime.node, "close", failing_node)
        monkeypatch.setattr(runtime.manager, "close_resources", failing_resources)
        with pytest.raises(DeviceManagerCloseError) as error:
            await runtime.close()
        assert {name for name, _exc in error.value.errors} == {
            "adapter",
            "node",
            "resource",
        }
        await runtime.close()
        assert not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
