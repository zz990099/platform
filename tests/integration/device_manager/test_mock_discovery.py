"""Integration checks for installed mock plugins, discovery, and site ownership."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from google.protobuf import message

import mock_adapter.adapter as adapter_module
import mock_adapter.resources as resources_module
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from device_devkit import DeviceAdapter, DeviceInstance
from device_manager import (
    ADAPTER_PLUGIN_GROUP,
    RESOURCE_PLUGIN_GROUP,
    DeviceIndex,
    DeviceManager,
    load_device_manager_config,
    resolve_plugin,
)
from mock_adapter import (
    DiscoveryAnnouncement,
    MockAdapter,
    MockDeviceSession,
    MockDiscovery,
    MockInstance,
    MockTransport,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "examples" / "phase2" / "device-manager.yaml"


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


async def _drain_event_loop() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


def test_example_config_resolves_installed_mock_entry_points() -> None:
    """The workspace packages expose the three mock entry points used by the example."""
    config = load_device_manager_config(CONFIG_PATH)
    assert [resource.plugin for resource in config.resources] == [
        "mock_transport",
        "mock_discovery",
    ]
    assert [adapter.name for adapter in config.adapters] == ["fleet_a", "fleet_b"]
    assert (
        resolve_plugin(
            RESOURCE_PLUGIN_GROUP,
            "mock_transport",
            config_name="bus",
        )
        is MockTransport
    )
    assert (
        resolve_plugin(
            RESOURCE_PLUGIN_GROUP,
            "mock_discovery",
            config_name="discovery",
        )
        is MockDiscovery
    )
    assert (
        resolve_plugin(
            ADAPTER_PLUGIN_GROUP,
            "mock",
            config_name="fleet_a",
        )
        is MockAdapter
    )


@pytest.mark.asyncio
async def test_d07_duplicate_discovery_reconnect_and_cross_config_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D07: 100 repeats reuse one instance, offline retains ownership, reconnect swaps session."""
    decode_calls: list[bytes] = []
    original_decode = resources_module.decode_discovery

    def counted_decode(payload: bytes) -> DiscoveryAnnouncement:
        decode_calls.append(payload)
        return original_decode(payload)

    monkeypatch.setattr(resources_module, "decode_discovery", counted_decode)
    construction_counts: dict[str, int] = {}

    class CountingInstance(MockInstance):
        def __init__(
            self,
            adapter: DeviceAdapter[SimpleNamespace],
            announcement: DiscoveryAnnouncement,
            session: MockDeviceSession | None,
        ) -> None:
            construction_counts[announcement.device_id] = (
                construction_counts.get(announcement.device_id, 0) + 1
            )
            super().__init__(adapter, announcement, session)

    monkeypatch.setattr(adapter_module, "MockInstance", CountingInstance)
    published: list[tuple[DeviceInstance, str, message.Message]] = []
    published_states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = []
    index = DeviceIndex(
        event_publisher=lambda instance, uid, payload: published.append((instance, uid, payload)),
        state_publisher=lambda instance, state: published_states.append((instance, state)),
    )
    manager = await DeviceManager.start(
        load_device_manager_config(CONFIG_PATH),
        host=index,
    )
    discovery = cast(MockDiscovery, manager.resources.get("discovery"))
    transport = cast(MockTransport, manager.resources.get("bus"))
    adapter_a = cast(MockAdapter, manager.adapters[0])
    adapter_b = cast(MockAdapter, manager.adapters[1])
    assert discovery.subscription_count == 2
    assert transport.subscription_count(resources_module.DISCOVERY_CHANNEL) == 1
    assert {entry.uid for entry in manager.declarations.entries} == {
        "mock/diagnostics",
        "navigation/get_limits",
        "navigation/navigate",
    }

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
    await _drain_event_loop()
    assert [device.device_id for device in index.devices] == ["UAV-001", "UAV-002"]
    uav1 = cast(MockInstance, index.get("UAV-001"))
    uav2 = cast(MockInstance, index.get("UAV-002"))
    assert construction_counts == {"UAV-001": 1, "UAV-002": 1}
    assert len(decode_calls) == 2
    assert transport.active_session_count == 2
    assert uav1.adapter is adapter_a
    assert uav2.adapter is adapter_b
    assert published == []
    assert [state.device_id for _instance, state in published_states] == [
        "UAV-001",
        "UAV-002",
    ]
    assert all(state.connected for _instance, state in published_states)

    info1 = uav1.to_device_info()
    assert info1.name == "模拟设备一"
    assert info1.adapter_name == "fleet_a"
    assert list(info1.supported_actions) == ["navigation/navigate"]
    assert list(info1.supported_services) == ["navigation/get_limits"]
    assert list(info1.supported_events) == ["mock/diagnostics"]
    state1 = uav1.to_device_state()
    assert state1.connected
    assert state1.observed_at.seconds == 100
    assert state1.pose.position.local.frame_id == "map2"
    assert state1.pose.position.local.x == 10.0
    assert state1.pose.position.local.y == 5.0
    assert state1.battery_percent == 88.0

    original_session = uav1.session
    assert original_session is not None
    for _ in range(100):
        discovery.publish(initial_a)
    await _drain_event_loop()
    assert len(index.devices) == 2
    assert index.get("UAV-001") is uav1
    assert uav1.session is original_session
    assert construction_counts["UAV-001"] == 1
    assert len(decode_calls) == 102
    assert discovery.subscription_count == 2
    assert transport.subscription_count(resources_module.DISCOVERY_CHANNEL) == 1
    assert transport.active_session_count == 2
    assert len(published_states) == 102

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
    await _drain_event_loop()
    assert index.get("UAV-001") is uav1
    assert uav1.adapter is adapter_a
    assert not uav1.connected
    assert uav1.observed_at == 100.0
    assert uav1.pose is not None
    assert uav1.pose.position.local.frame_id == "map2"
    assert uav1.battery_percent == 88.0
    assert uav1.session is None
    assert original_session.closed
    assert transport.active_session_count == 1
    assert len(decode_calls) == 103
    assert len(published_states) == 103
    assert not published_states[-1][1].connected
    assert published_states[-1][1].observed_at.seconds == 100
    assert published_states[-1][1].battery_percent == 88.0

    conflict = _announcement(
        group="b",
        device_id="UAV-001",
        name="冒用设备",
        connected=True,
        observed_at=210.0,
        pose=_local_pose("map1", 9.0, 9.0, 0.0),
        battery_percent=1.0,
    )
    discovery.publish(conflict)
    await _drain_event_loop()
    assert index.get("UAV-001") is uav1
    assert uav1.adapter is adapter_a
    assert not uav1.connected
    assert transport.active_session_count == 1
    assert len(adapter_b.discovery_errors) == 1
    assert "DeviceOwnershipError" in adapter_b.discovery_errors[0]
    assert "UAV-001" in adapter_b.discovery_errors[0]
    assert len(decode_calls) == 104
    assert len(published_states) == 103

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
    await _drain_event_loop()
    reconnected_session = uav1.session
    assert index.get("UAV-001") is uav1
    assert construction_counts["UAV-001"] == 1
    assert uav1.connected
    assert uav1.observed_at == 300.0
    assert uav1.pose is not None
    assert uav1.pose.position.local.x == 20.0
    assert uav1.pose.position.local.y == 6.0
    assert uav1.battery_percent == 90.0
    assert reconnected_session is not None
    assert not reconnected_session.closed
    assert reconnected_session.session_id != original_session.session_id
    assert transport.active_session_count == 2
    assert len(adapter_b.discovery_errors) == 1
    assert len(decode_calls) == 105
    assert len(published_states) == 104
    assert published_states[-1][1].connected
    assert published_states[-1][1].observed_at.seconds == 300
    assert published_states[-1][1].pose.position.local.x == 20.0

    await manager.close()
    assert transport.is_closed
    assert discovery.is_closed
    assert transport.active_session_count == 0
    assert reconnected_session.closed


@pytest.mark.asyncio
async def test_d08_first_construction_failure_leaves_no_index_or_session_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D08: failed construction leaks nothing; the next discovery registers exactly once."""
    attempts: dict[str, int] = {}

    class FlakyInstance(MockInstance):
        def __init__(
            self,
            adapter: DeviceAdapter[SimpleNamespace],
            announcement: DiscoveryAnnouncement,
            session: MockDeviceSession | None,
        ) -> None:
            count = attempts.get(announcement.device_id, 0) + 1
            attempts[announcement.device_id] = count
            if count == 1:
                raise RuntimeError("injected construction failure")
            super().__init__(adapter, announcement, session)

    monkeypatch.setattr(adapter_module, "MockInstance", FlakyInstance)
    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda _instance, _state: None,
    )
    manager = await DeviceManager.start(
        load_device_manager_config(CONFIG_PATH),
        host=index,
    )
    discovery = cast(MockDiscovery, manager.resources.get("discovery"))
    transport = cast(MockTransport, manager.resources.get("bus"))
    adapter_a = cast(MockAdapter, manager.adapters[0])
    announcement = _announcement(
        group="a",
        device_id="UAV-001",
        name="模拟设备一",
        connected=True,
        observed_at=100.0,
        pose=_local_pose("map2", 10.0, 5.0, 0.0),
        battery_percent=88.0,
    )

    discovery.publish(announcement)
    await _drain_event_loop()
    assert index.devices == ()
    assert index.get("UAV-001") is None
    assert transport.active_session_count == 0
    assert discovery.subscription_count == 2
    assert transport.subscription_count(resources_module.DISCOVERY_CHANNEL) == 1
    assert attempts["UAV-001"] == 1
    assert len(adapter_a.discovery_errors) == 1
    assert "RuntimeError" in adapter_a.discovery_errors[0]
    assert "injected construction failure" in adapter_a.discovery_errors[0]

    discovery.publish(announcement)
    await _drain_event_loop()
    instance = cast(MockInstance, index.get("UAV-001"))
    assert index.devices == (instance,)
    assert transport.active_session_count == 1
    assert instance.session is not None
    assert not instance.session.closed
    assert attempts["UAV-001"] == 2
    assert discovery.subscription_count == 2
    assert transport.subscription_count(resources_module.DISCOVERY_CHANNEL) == 1
    assert len(adapter_a.discovery_errors) == 1
    await manager.close()
