"""Mock transport, discovery codec, and Adapter unit tests."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from google.protobuf import message

import mock_adapter.resources as resources_module
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
)
from mock_adapter import (
    DISCOVERY_CHANNEL,
    DiscoveryAnnouncement,
    DiscoveryDecodeError,
    MockAdapter,
    MockDiscovery,
    MockInstance,
    MockTransport,
    decode_discovery,
    encode_discovery,
)

pytestmark = pytest.mark.unit


class _Resources:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get(self, name: str) -> object:
        return self.values[name]


class _TestHost:
    def __init__(self) -> None:
        self.states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = []

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        del adapter, device_id
        return factory()

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        del instance, uid, payload

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        self.states.append((instance, state))


def _local_pose(
    frame_id: str,
    x: float,
    y: float,
    z: float,
    *,
    orientation: geometry_pb2.Quaternion | None = None,
) -> geometry_pb2.Pose:
    pose = geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z)
        )
    )
    if orientation is not None:
        pose.orientation.CopyFrom(orientation)
    return pose


def _announcement(
    *,
    group: str = "a",
    device_id: str = "UAV-001",
    connected: bool = True,
    observed_at: float = 100.0,
    pose: geometry_pb2.Pose | None = None,
    battery_percent: float | None = 88.0,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name="模拟设备一",
        device_type="uav",
        connected=connected,
        observed_at=observed_at,
        pose=pose,
        battery_percent=battery_percent,
    )


def _make_resources() -> tuple[MockTransport, MockDiscovery, _Resources]:
    transport = MockTransport(SimpleNamespace(), _Resources({}))
    resources = _Resources({"bus": transport})
    discovery = MockDiscovery(
        SimpleNamespace(transport="bus"),
        resources,
    )
    resources.values["discovery"] = discovery
    return transport, discovery, resources


def _make_adapter(
    resources: _Resources,
    *,
    group: str = "a",
    host: _TestHost | None = None,
) -> MockAdapter:
    context = AdapterContext(
        config_name="fleet_a",
        resources=resources,
        declarations=DeclarationTable(),
        host=_TestHost() if host is None else host,
    )
    return MockAdapter(
        context,
        SimpleNamespace(
            discovery="discovery",
            transport="bus",
            group=group,
        ),
    )


def test_discovery_codec_round_trips_optional_pose_and_battery() -> None:
    """Discovery JSON preserves local poses, orientation, and optional telemetry."""
    plain = _announcement(group="fleet", device_id="UAV-010", pose=None, battery_percent=None)
    assert decode_discovery(encode_discovery(plain)) == plain

    pose = _local_pose(
        "map1",
        1.5,
        2.5,
        0.0,
        orientation=geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=1.0),
    )
    rich = _announcement(pose=pose, battery_percent=61.25)
    encoded = encode_discovery(rich)
    assert encoded.startswith(b"{")
    decoded = decode_discovery(encoded)
    assert decoded == rich
    assert decoded.pose is not None
    assert decoded.pose.HasField("orientation")
    assert decoded.pose.position.local.frame_id == "map1"


@pytest.mark.parametrize(
    ("announcement", "fragment"),
    [
        (_announcement(group=" "), "group must be a non-empty string"),
        (_announcement(observed_at=math.inf), "observed_at must be a finite number"),
        (_announcement(battery_percent=math.nan), "battery_percent must be a finite number"),
        (
            _announcement(connected=cast(Any, 1)),
            "connected must be a boolean",
        ),
        (
            _announcement(pose=geometry_pb2.Pose()),
            "requires a position",
        ),
        (
            _announcement(
                pose=geometry_pb2.Pose(
                    position=geometry_pb2.Position(
                        geo=geometry_pb2.GeoPosition(latitude=31.0, longitude=121.0)
                    )
                )
            ),
            "must use a local position",
        ),
    ],
)
def test_encode_discovery_rejects_invalid_announcements(
    announcement: DiscoveryAnnouncement,
    fragment: str,
) -> None:
    """Outgoing discovery payloads require complete, finite, local values."""
    with pytest.raises(ValueError, match=fragment):
        encode_discovery(announcement)


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        (b"\xff", "not valid UTF-8 JSON"),
        (b"{", "not valid UTF-8 JSON"),
        (b"[]", "must be a mapping"),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": True,
                    "observed_at": 1.0,
                    "extra": True,
                }
            ).encode(),
            "unknown fields",
        ),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": 1,
                    "observed_at": 1.0,
                }
            ).encode(),
            "connected must be a boolean",
        ),
        (
            b'{"group":"a","device_id":"UAV-001","name":"one","device_type":"uav",'
            b'"connected":true,"observed_at":NaN}',
            "observed_at must be a finite number",
        ),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": True,
                    "observed_at": 1.0,
                    "pose": {"frame_id": "map1", "x": 1, "y": 2, "z": 0, "bad": 1},
                }
            ).encode(),
            "unknown fields",
        ),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": True,
                    "observed_at": 1.0,
                    "pose": {
                        "frame_id": "map1",
                        "x": 1,
                        "y": 2,
                        "z": 0,
                        "orientation": {"x": 0, "y": 0, "z": 0, "w": 1, "bad": 1},
                    },
                }
            ).encode(),
            "unknown fields",
        ),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": True,
                    "observed_at": 1.0,
                    "pose": [],
                }
            ).encode(),
            "pose must be a mapping",
        ),
        (
            json.dumps(
                {
                    "group": "a",
                    "device_id": "UAV-001",
                    "name": "one",
                    "device_type": "uav",
                    "connected": True,
                    "observed_at": 1.0,
                    "battery_percent": "high",
                }
            ).encode(),
            "battery_percent must be a finite number",
        ),
        (
            json.dumps({"group": "a"}).encode(),
            "device_id must be a non-empty string",
        ),
    ],
)
def test_decode_discovery_rejects_invalid_payloads(payload: bytes, fragment: str) -> None:
    """Invalid wire payloads fail at the shared protocol boundary."""
    with pytest.raises(DiscoveryDecodeError, match=fragment):
        decode_discovery(payload)


def test_mock_transport_subscriptions_sessions_and_close() -> None:
    """Transport isolates channels, tracks sessions, and closes once."""
    transport = MockTransport(SimpleNamespace(), _Resources({}))
    received: list[bytes] = []
    token = transport.subscribe(DISCOVERY_CHANNEL, received.append)
    second_token = transport.subscribe(DISCOVERY_CHANNEL, lambda payload: None)
    assert transport.subscription_count() == 2
    assert transport.subscription_count("other") == 0
    transport.publish(DISCOVERY_CHANNEL, b"one")
    assert received == [b"one"]

    transport.unsubscribe("missing", 99)
    transport.unsubscribe(DISCOVERY_CHANNEL, token)
    assert transport.subscription_count() == 1
    transport.unsubscribe(DISCOVERY_CHANNEL, second_token)
    transport.publish(DISCOVERY_CHANNEL, b"two")
    assert received == [b"one"]
    assert transport.subscription_count() == 0

    first = transport.open_session("UAV-001")
    second = transport.open_session("UAV-002")
    assert first.session_id != second.session_id
    assert transport.active_session_count == 2
    first.close()
    first.close()
    transport.release_session(999)
    assert first.closed
    assert not first.connected
    assert transport.active_session_count == 1

    transport.close()
    transport.close()
    assert transport.is_closed
    assert second.closed
    assert transport.active_session_count == 0
    with pytest.raises(RuntimeError, match="closed"):
        transport.subscribe("x", received.append)
    with pytest.raises(RuntimeError, match="closed"):
        transport.publish("x", b"x")
    with pytest.raises(RuntimeError, match="closed"):
        transport.open_session("UAV-003")


def test_mock_discovery_decodes_once_and_filters_group_listeners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared discovery parses one frame once, then fans out by group."""
    transport, discovery, _resources = _make_resources()
    assert transport.subscription_count(DISCOVERY_CHANNEL) == 1
    assert discovery.subscription_count == 0

    group_a: list[DiscoveryAnnouncement] = []
    group_b: list[DiscoveryAnnouncement] = []
    token_a = discovery.subscribe("a", group_a.append)
    token_b = discovery.subscribe("b", group_b.append)
    assert discovery.subscription_count == 2

    decode_count = 0
    original_decode = resources_module.decode_discovery

    def counted_decode(payload: bytes) -> DiscoveryAnnouncement:
        nonlocal decode_count
        decode_count += 1
        return original_decode(payload)

    monkeypatch.setattr(resources_module, "decode_discovery", counted_decode)
    discovery.publish(_announcement(group="a", device_id="UAV-001"))
    discovery.publish(_announcement(group="b", device_id="UAV-002"))
    assert decode_count == 2
    assert [item.device_id for item in group_a] == ["UAV-001"]
    assert [item.device_id for item in group_b] == ["UAV-002"]

    discovery.unsubscribe(token_a)
    discovery.unsubscribe(9999)
    assert discovery.subscription_count == 1
    discovery.publish(_announcement(group="a", device_id="UAV-003"))
    assert decode_count == 3
    assert [item.device_id for item in group_a] == ["UAV-001"]

    discovery.close()
    discovery.close()
    assert discovery.is_closed
    assert discovery.subscription_count == 0
    assert transport.subscription_count(DISCOVERY_CHANNEL) == 0
    with pytest.raises(RuntimeError, match="closed"):
        discovery.subscribe("a", group_a.append)
    with pytest.raises(RuntimeError, match="closed"):
        discovery.publish(_announcement())
    discovery.unsubscribe(token_b)


def test_mock_discovery_rejects_wrong_transport_resource() -> None:
    """Mock discovery requires the configured resource to be a MockTransport."""
    with pytest.raises(TypeError, match="mock_transport"):
        MockDiscovery(
            SimpleNamespace(transport="bus"),
            _Resources({"bus": object()}),
        )


def test_transport_and_discovery_reject_non_callable_callbacks() -> None:
    """Callback registration requires callable values."""
    transport, discovery, _resources = _make_resources()
    with pytest.raises(TypeError, match="callback must be callable"):
        transport.subscribe(DISCOVERY_CHANNEL, cast(Any, None))
    with pytest.raises(TypeError, match="callback must be callable"):
        discovery.subscribe("a", cast(Any, None))
    transport.close()


def test_mock_instance_retains_snapshot_and_builds_public_messages() -> None:
    """MockInstance preserves last telemetry and exposes contract views."""
    transport, _discovery, resources = _make_resources()
    adapter = _make_adapter(resources)
    pose = _local_pose("map1", 1.0, 2.0, 0.0)
    offline = _announcement(
        connected=False,
        observed_at=10.0,
        pose=pose,
        battery_percent=50.0,
    )
    instance = MockInstance(adapter, offline, None)
    assert not instance.connected
    assert instance.observed_at == 10.0
    assert instance.name == "模拟设备一"
    assert instance.device_type == "uav"
    assert instance.battery_percent == 50.0
    assert instance.session is None
    pose_copy = instance.pose
    assert pose_copy is not None
    pose_copy.position.local.x = 99.0
    assert instance.pose is not None
    assert instance.pose.position.local.x == 1.0

    info = instance.to_device_info()
    assert info.device_id == "UAV-001"
    assert info.adapter_name == "fleet_a"
    assert list(info.supported_actions) == ["navigation/navigate"]
    assert list(info.supported_services) == ["navigation/get_limits"]
    assert list(info.supported_events) == ["mock/diagnostics"]
    state = instance.to_device_state()
    assert state.device_id == "UAV-001"
    assert not state.connected
    assert state.observed_at.seconds == 10
    assert state.pose.position.local.frame_id == "map1"
    assert state.pose.position.local.x == 1.0
    assert state.HasField("battery_percent")
    assert state.battery_percent == 50.0

    online = _announcement(
        connected=True,
        observed_at=20.0,
        pose=_local_pose("map1", 5.0, 6.0, 0.0),
        battery_percent=60.0,
    )
    instance.update_discovery(online)
    assert instance.connected
    assert instance.observed_at == 20.0
    assert instance.pose is not None
    assert instance.pose.position.local.x == 5.0
    assert instance.battery_percent == 60.0

    instance.update_discovery(
        _announcement(
            connected=True,
            observed_at=22.0,
            pose=None,
            battery_percent=62.0,
        )
    )
    assert instance.observed_at == 22.0
    assert instance.battery_percent == 62.0
    assert instance.pose is not None
    assert instance.pose.position.local.x == 5.0

    instance.update_discovery(
        _announcement(
            connected=True,
            observed_at=25.0,
            pose=None,
            battery_percent=None,
        )
    )
    assert instance.connected
    assert instance.observed_at == 22.0
    assert instance.pose is not None
    assert instance.pose.position.local.x == 5.0

    instance.update_discovery(
        _announcement(
            connected=False,
            observed_at=30.0,
            pose=None,
            battery_percent=None,
        )
    )
    assert not instance.connected
    assert instance.observed_at == 22.0
    assert instance.pose is not None
    assert instance.pose.position.local.y == 6.0
    assert instance.battery_percent == 62.0

    with pytest.raises(ValueError, match="does not match instance"):
        instance.update_discovery(_announcement(device_id="UAV-OTHER"))

    first = transport.open_session("UAV-001")
    second = transport.open_session("UAV-001")
    instance.bind_session(first)
    assert instance.session is first
    with pytest.raises(ValueError, match="already has an active session"):
        instance.bind_session(second)
    instance.clear_session()
    assert instance.session is None
    first.close()
    instance.bind_session(second)
    assert instance.session is second
    transport.close()

    initial_online = MockInstance(
        adapter,
        _announcement(
            connected=True,
            observed_at=12.0,
            pose=None,
            battery_percent=None,
        ),
        None,
    )
    assert initial_online.observed_at == 12.0
    assert initial_online.pose is None
    assert not initial_online.to_device_state().HasField("pose")
    assert not initial_online.to_device_state().HasField("battery_percent")

    rollover = MockInstance(
        adapter,
        _announcement(
            connected=True,
            observed_at=0.9999999999,
            pose=None,
            battery_percent=None,
        ),
        None,
    )
    rollover_state = rollover.to_device_state()
    assert rollover_state.observed_at.seconds == 1
    assert rollover_state.observed_at.nanos == 0


@pytest.mark.asyncio
async def test_mock_instance_implements_limits_and_minimal_navigation() -> None:
    """Mock service replies are read-only and navigation validates/updates local state."""
    transport, discovery, resources = _make_resources()
    host = _TestHost()
    adapter = _make_adapter(resources, host=host)
    pose = _local_pose("map1", 1.0, 2.0, 0.0)
    instance = MockInstance(
        adapter,
        _announcement(observed_at=10.0, pose=pose, battery_percent=80.0),
        transport.open_session("UAV-001"),
    )

    limits = await instance.get_limits(navigation_pb2.GetLimitsRequest(device_id="UAV-001"))
    assert limits.WhichOneof("outcome") == "limits"
    assert limits.limits.min_speed_mps == 0.1
    assert limits.limits.max_speed_mps == 2.0

    goal = navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id="task-1"),
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map1", x=8.0, y=9.0, z=0.0)
        ),
        speed_mps=1.0,
    )
    result = await instance.navigate(cast(Any, SimpleNamespace(goal=goal, cancel_requested=False)))
    assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert result.result is not None
    assert result.result.final_position.local.x == 8.0
    assert len(host.states) == 1
    assert host.states[0][1].pose.position.local.x == 8.0
    assert instance.pose is not None
    assert instance.pose.position.local.y == 9.0

    with pytest.raises(TypeError, match="NavigateGoal"):
        await instance.navigate(cast(Any, SimpleNamespace(goal=object(), cancel_requested=False)))

    bad_task = navigation_pb2.NavigateGoal(
        device_id="UAV-001",
        target=goal.target,
        speed_mps=1.0,
    )
    bad_task_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=bad_task, cancel_requested=False))
    )
    assert bad_task_result.reason == "INVALID_TASK_ID"

    wrong_device = navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id="UAV-002",
        target=goal.target,
        speed_mps=1.0,
    )
    wrong_device_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=wrong_device, cancel_requested=False))
    )
    assert wrong_device_result.reason == "DEVICE_NOT_FOUND"

    geo_target = navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id="UAV-001",
        target=geometry_pb2.Position(geo=geometry_pb2.GeoPosition(latitude=31.0, longitude=121.0)),
        speed_mps=1.0,
    )
    geo_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=geo_target, cancel_requested=False))
    )
    assert geo_result.reason == "UNSUPPORTED_FRAME"

    non_planar = navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=1.0)
        ),
        speed_mps=1.0,
    )
    non_planar_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=non_planar, cancel_requested=False))
    )
    assert non_planar_result.reason == "UNSUPPORTED_FRAME"

    bad_speed = navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id="UAV-001",
        target=goal.target,
        speed_mps=math.nan,
    )
    bad_speed_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=bad_speed, cancel_requested=False))
    )
    assert bad_speed_result.reason == "INVALID_SPEED"

    wrong_frame = navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map2", x=1.0, y=2.0, z=0.0)
        ),
        speed_mps=1.0,
    )
    wrong_frame_result = await instance.navigate(
        cast(Any, SimpleNamespace(goal=wrong_frame, cancel_requested=False))
    )
    assert wrong_frame_result.reason == "UNSUPPORTED_FRAME"

    canceled = await instance.navigate(cast(Any, SimpleNamespace(goal=goal, cancel_requested=True)))
    assert canceled.status == action_pb2.GOAL_STATUS_CANCELED
    assert canceled.reason == "USER_CANCEL"

    no_pose_instance = MockInstance(
        adapter,
        _announcement(connected=True, pose=None),
        None,
    )
    no_pose_result = await no_pose_instance.navigate(
        cast(Any, SimpleNamespace(goal=goal, cancel_requested=False))
    )
    assert no_pose_result.reason == "UNSUPPORTED_FRAME"

    transport.close()
    discovery.close()


def test_mock_adapter_validates_configuration_and_start_outside_loop() -> None:
    """MockAdapter validates shared resources and requires an event loop to start."""
    transport, discovery, resources = _make_resources()
    adapter = _make_adapter(resources)
    with pytest.raises(RuntimeError, match="running asyncio event loop"):
        adapter.start()
    adapter.close()
    adapter.on_discovered(_announcement())
    adapter.close()
    assert adapter.is_closed
    with pytest.raises(RuntimeError, match="closed MockAdapter"):
        adapter.start()
    assert discovery.subscription_count == 0
    transport.close()

    wrong_discovery = AdapterContext(
        config_name="fleet_a",
        resources=_Resources(
            {
                "discovery": object(),
                "bus": MockTransport(SimpleNamespace(), _Resources({})),
            }
        ),
        declarations=DeclarationTable(),
        host=_TestHost(),
    )
    with pytest.raises(TypeError, match="mock_discovery"):
        MockAdapter(
            wrong_discovery,
            SimpleNamespace(discovery="discovery", transport="bus", group="a"),
        )

    wrong_transport = AdapterContext(
        config_name="fleet_a",
        resources=_Resources({"discovery": discovery, "bus": object()}),
        declarations=DeclarationTable(),
        host=_TestHost(),
    )
    with pytest.raises(TypeError, match="mock_transport"):
        MockAdapter(
            wrong_transport,
            SimpleNamespace(discovery="discovery", transport="bus", group="a"),
        )

    blank_group = AdapterContext(
        config_name="fleet_a",
        resources=resources,
        declarations=DeclarationTable(),
        host=_TestHost(),
    )
    with pytest.raises(ValueError, match="group must be a non-empty string"):
        MockAdapter(
            blank_group,
            SimpleNamespace(discovery="discovery", transport="bus", group=" "),
        )


def test_mock_adapter_records_state_sync_failure_without_losing_discovery() -> None:
    """A host snapshot-publish failure is diagnostic while discovery remains available."""
    transport, discovery, resources = _make_resources()

    class FailingStateHost(_TestHost):
        def update_state(
            self,
            *,
            instance: DeviceInstance,
            state: device_pb2.DeviceState,
        ) -> None:
            del instance, state
            raise RuntimeError("state sink unavailable")

    host = FailingStateHost()
    adapter = _make_adapter(resources, host=host)
    adapter.on_discovered(_announcement(group="a"))
    assert len(adapter.discovery_errors) == 1
    assert "RuntimeError: state sink unavailable" in adapter.discovery_errors[0]
    adapter.close()
    discovery.close()
    transport.close()


@pytest.mark.asyncio
async def test_mock_adapter_start_is_idempotent_and_close_unsubscribes() -> None:
    """Starting twice keeps one listener; close removes it and ignores late callbacks."""
    transport, discovery, resources = _make_resources()
    adapter = _make_adapter(resources)
    adapter.start()
    adapter.start()
    assert discovery.subscription_count == 1
    adapter.on_discovered(_announcement(group="b"))
    adapter.close()
    adapter.close()
    assert discovery.subscription_count == 0
    assert adapter.is_closed
    transport.close()
