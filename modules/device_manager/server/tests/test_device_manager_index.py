"""Site device index ownership, deduplication, and event-source tests."""

from __future__ import annotations

from typing import Any, cast

import pytest
from google.protobuf import message

from command_platform.contracts.v1 import compute_pb2
from command_platform.devices.v1 import device_pb2
from device_devkit import DeviceAdapter, DeviceInstance
from device_manager import (
    DeviceIndex,
    DeviceIndexError,
    DeviceOwnershipError,
    DeviceSourceError,
    DeviceStateError,
)

pytestmark = pytest.mark.unit


class _NamedAdapter(DeviceAdapter[object]):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def config_name(self) -> str:
        return self._name


class _NamedInstance(DeviceInstance):
    def __init__(self, adapter: DeviceAdapter[Any], device_id: str) -> None:
        super().__init__(adapter, device_id)


def test_device_index_registers_once_and_rejects_other_adapters() -> None:
    """One site index returns the existing instance and refuses cross-adapter claims."""
    published: list[tuple[DeviceInstance, str, message.Message]] = []
    index = DeviceIndex(
        event_publisher=lambda instance, uid, payload: published.append((instance, uid, payload)),
        state_publisher=lambda _instance, _state: None,
    )
    adapter_a = _NamedAdapter("fleet_a")
    adapter_b = _NamedAdapter("fleet_b")
    created: list[_NamedInstance] = []

    def factory() -> DeviceInstance:
        instance = _NamedInstance(adapter_a, "UAV-001")
        created.append(instance)
        return instance

    first = index.get_or_create_instance(
        adapter=adapter_a,
        device_id="UAV-001",
        factory=factory,
    )
    second = index.get_or_create_instance(
        adapter=adapter_a,
        device_id="UAV-001",
        factory=lambda: cast(DeviceInstance, object()),
    )
    assert first is second
    assert len(created) == 1
    assert index.get("UAV-001") is first
    assert index.get("unknown") is None
    assert index.devices == (first,)

    with pytest.raises(DeviceOwnershipError) as conflict:
        index.get_or_create_instance(
            adapter=adapter_b,
            device_id="UAV-001",
            factory=lambda: cast(DeviceInstance, object()),
        )
    assert conflict.value.device_id == "UAV-001"
    assert conflict.value.existing_adapter == "fleet_a"
    assert conflict.value.incoming_adapter == "fleet_b"
    assert index.get("UAV-001") is first
    assert published == []


def test_device_index_factory_failure_does_not_reserve_identity() -> None:
    """A failed factory leaves no entry, and a later discovery can register once."""
    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda _instance, _state: None,
    )
    adapter = _NamedAdapter("fleet_a")
    with pytest.raises(RuntimeError, match="factory failed"):
        index.get_or_create_instance(
            adapter=adapter,
            device_id="UAV-001",
            factory=lambda: (_ for _ in ()).throw(RuntimeError("factory failed")),
        )
    assert index.get("UAV-001") is None
    instance = _NamedInstance(adapter, "UAV-001")
    assert (
        index.get_or_create_instance(
            adapter=adapter,
            device_id="UAV-001",
            factory=lambda: instance,
        )
        is instance
    )
    assert index.devices == (instance,)


def test_device_index_rejects_inconsistent_instance() -> None:
    """Constructed instances must match the requested Adapter and stable device id."""
    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda _instance, _state: None,
    )
    adapter_a = _NamedAdapter("fleet_a")
    adapter_b = _NamedAdapter("fleet_b")
    wrong_owner = _NamedInstance(adapter_b, "UAV-001")
    with pytest.raises(DeviceOwnershipError, match="fleet_b"):
        index.get_or_create_instance(
            adapter=adapter_a,
            device_id="UAV-001",
            factory=lambda: wrong_owner,
        )
    wrong_id = _NamedInstance(adapter_a, "UAV-999")
    with pytest.raises(DeviceIndexError, match=r"does not match registration"):
        index.get_or_create_instance(
            adapter=adapter_a,
            device_id="UAV-001",
            factory=lambda: wrong_id,
        )
    assert index.devices == ()


def test_device_index_publishes_only_registered_instance_sources() -> None:
    """Event publication is allowed for the indexed instance and rejected otherwise."""
    published: list[tuple[DeviceInstance, str, message.Message]] = []
    index = DeviceIndex(
        event_publisher=lambda instance, uid, payload: published.append((instance, uid, payload)),
        state_publisher=lambda _instance, _state: None,
    )
    adapter = _NamedAdapter("fleet_a")
    instance = _NamedInstance(adapter, "UAV-001")
    index.get_or_create_instance(
        adapter=adapter,
        device_id="UAV-001",
        factory=lambda: instance,
    )
    payload = compute_pb2.ComputeGoal(steps=1)
    index.publish_event(instance=instance, uid="mock/diagnostics", payload=payload)
    assert published == [(instance, "mock/diagnostics", payload)]

    forged = _NamedInstance(adapter, "UAV-001")
    with pytest.raises(DeviceSourceError) as error:
        index.publish_event(instance=forged, uid="mock/diagnostics", payload=payload)
    assert error.value.device_id == "UAV-001"
    assert error.value.uid == "mock/diagnostics"
    assert len(published) == 1


def test_device_index_retains_and_publishes_defensive_state_snapshots() -> None:
    """State snapshots are copied before storage/publication and require a real source."""
    published: list[tuple[DeviceInstance, device_pb2.DeviceState]] = []
    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda instance, state: published.append((instance, state)),
    )
    adapter = _NamedAdapter("fleet_a")
    instance = _NamedInstance(adapter, "UAV-001")
    index.get_or_create_instance(
        adapter=adapter,
        device_id="UAV-001",
        factory=lambda: instance,
    )
    assert index.get_state("UAV-001") is None
    assert index.get_state("unknown") is None

    state = device_pb2.DeviceState(
        device_id="UAV-001",
        connected=True,
        battery_percent=75.0,
    )
    index.update_state(instance=instance, state=state)
    state.connected = False
    state.battery_percent = 1.0
    stored = index.get_state("UAV-001")
    assert stored is not None
    assert stored.connected
    assert stored.battery_percent == 75.0
    assert published[0][0] is instance
    assert published[0][1].connected
    published[0][1].connected = False
    refreshed = index.get_state("UAV-001")
    assert refreshed is not None
    assert refreshed.connected

    with pytest.raises(TypeError, match="DeviceState"):
        index.update_state(instance=instance, state=cast(Any, object()))
    with pytest.raises(DeviceStateError, match="registered device source") as wrong_source:
        index.update_state(
            instance=_NamedInstance(adapter, "UAV-001"),
            state=device_pb2.DeviceState(device_id="UAV-001"),
        )
    assert wrong_source.value.device_id == "UAV-001"
    with pytest.raises(DeviceStateError, match=r"does not match source") as wrong_id:
        index.update_state(
            instance=instance,
            state=device_pb2.DeviceState(device_id="UAV-002"),
        )
    assert wrong_id.value.device_id == "UAV-001"
