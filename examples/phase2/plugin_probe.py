#!/usr/bin/env python3
"""Standalone plugin-only probe using public SDK, domain contracts, DevKit, and Mock packages."""

from __future__ import annotations

import json
import platform
from collections.abc import Callable
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from google.protobuf import message

import command_platform_sdk
import device_devkit
import mock_adapter
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from device_devkit import AdapterContext, DeclarationTable, DeviceAdapter, DeviceInstance
from mock_adapter import (
    DiscoveryAnnouncement,
    MockAdapter,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.contracts.v1 import diagnostics_pb2

DIAGNOSTICS_UID = "mock/diagnostics"


class _Provider:
    def __init__(self) -> None:
        self._values: dict[str, object] = {}

    def set(self, name: str, value: object) -> None:
        self._values[name] = value

    def get(self, name: str) -> object:
        return self._values[name]


class _Host:
    def __init__(self) -> None:
        self.instances: dict[tuple[str, str], DeviceInstance] = {}
        self.events: list[tuple[DeviceInstance, str, message.Message]] = []
        self.states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = []

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        key = (adapter.config_name, device_id)
        instance = self.instances.get(key)
        if instance is None:
            instance = factory()
            self.instances[key] = instance
        return instance

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        self.events.append((instance, uid, payload))

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        self.states.append((instance, state))


def _load_entry_point(group: str, name: str) -> metadata.EntryPoint:
    matches = list(metadata.entry_points(group=group, name=name))
    if len(matches) != 1:
        raise RuntimeError(f"expected one entry point for {group}:{name}, found {len(matches)}")
    return matches[0]


def _site_relative(module_file: str | None) -> str:
    if module_file is None:
        raise RuntimeError("module is missing a file path")
    parts = Path(module_file).resolve().parts
    try:
        index = parts.index("site-packages")
    except ValueError as exc:
        raise RuntimeError("module was not imported from site-packages") from exc
    return "/".join(parts[index:])


def _run() -> dict[str, object]:
    if find_spec("device_manager") is not None:
        raise RuntimeError("device_manager must not be installed in the plugin-only environment")
    for forbidden in (
        "command_platform_action_utils",
        "command_platform.builtin_tasks",
        "command_platform_contracts",
        "command_platform.examples",
        "command_platform.resources",
        "command_platform_spatial",
        "command_platform.tasks",
        "command_platform_utils",
    ):
        if find_spec(forbidden) is not None:
            raise RuntimeError(f"{forbidden} must not be installed in the plugin-only environment")
    if find_spec("command_platform_runtime") is not None:
        raise RuntimeError(
            "command_platform_runtime must not be installed in the plugin-only environment"
        )

    transport_entry = _load_entry_point("command_platform.resources", "mock_transport")
    discovery_entry = _load_entry_point("command_platform.resources", "mock_discovery")
    adapter_entry = _load_entry_point("command_platform.adapters", "mock")
    transport_target = cast(object, transport_entry.load())
    discovery_target = cast(object, discovery_entry.load())
    adapter_target = cast(object, adapter_entry.load())
    if transport_target is not MockTransport:
        raise RuntimeError("mock_transport entry point did not load MockTransport")
    if discovery_target is not MockDiscovery:
        raise RuntimeError("mock_discovery entry point did not load MockDiscovery")
    if adapter_target is not MockAdapter:
        raise RuntimeError("mock entry point did not load MockAdapter")

    provider = _Provider()
    transport = MockTransport(SimpleNamespace(), provider)
    provider.set("bus", transport)
    discovery = MockDiscovery(SimpleNamespace(transport="bus"), provider)
    provider.set("discovery", discovery)
    host = _Host()
    table = DeclarationTable()
    context = AdapterContext(
        config_name="fleet_a",
        resources=provider,
        declarations=table,
        host=host,
    )
    adapter = MockAdapter(
        context,
        SimpleNamespace(discovery="discovery", transport="bus", group="probe"),
    )
    pose = geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map2", x=10.0, y=5.0, z=0.0)
        )
    )
    instance: MockInstance
    try:
        adapter.on_discovered(
            DiscoveryAnnouncement(
                group="probe",
                device_id="UAV-001",
                name="模拟设备一",
                device_type="uav",
                connected=True,
                observed_at=100.0,
                pose=pose,
                battery_percent=88.0,
            )
        )
        instance = cast(MockInstance, host.instances[("fleet_a", "UAV-001")])
        info = instance.to_device_info()
        instance.publish_event(
            DIAGNOSTICS_UID,
            diagnostics_pb2.MockDiagnostics(message="plugin-only"),
        )
        event = cast(diagnostics_pb2.MockDiagnostics, host.events[-1][2])
        device_info = {
            "adapter_name": info.adapter_name,
            "device_id": info.device_id,
            "supported_actions": list(info.supported_actions),
            "supported_events": list(info.supported_events),
            "supported_services": list(info.supported_services),
        }
        event_device_id = event.device_id
        state_update_count = len(host.states)
    finally:
        adapter.close()
        discovery.close()
        transport.close()
    return {
        "active_session_count_after_close": transport.active_session_count,
        "core_available": False,
        "device_info": device_info,
        "entry_points": {
            "command_platform.adapters.mock": adapter_entry.value,
            "command_platform.resources.mock_discovery": discovery_entry.value,
            "command_platform.resources.mock_transport": transport_entry.value,
        },
        "event_device_id": event_device_id,
        "module_origins": {
            "common_geometry_pb2": _site_relative(geometry_pb2.__file__),
            "command_platform_sdk": _site_relative(command_platform_sdk.__file__),
            "device_devkit": _site_relative(device_devkit.__file__),
            "device_pb2": _site_relative(device_pb2.__file__),
            "mock_adapter": _site_relative(mock_adapter.__file__),
        },
        "python_version": platform.python_version(),
        "runtime_available": False,
        "state_update_count": state_update_count,
        "utils_available": False,
        "versions": {
            "command-platform-common-contracts": metadata.version(
                "command-platform-common-contracts"
            ),
            "command-platform-device-contracts": metadata.version(
                "command-platform-device-contracts"
            ),
            "command-platform-device-devkit": metadata.version("command-platform-device-devkit"),
            "command-platform-mock-adapter": metadata.version("command-platform-mock-adapter"),
            "command-platform-sdk": metadata.version("command-platform-sdk"),
            "eclipse-zenoh": metadata.version("eclipse-zenoh"),
            "protobuf": metadata.version("protobuf"),
        },
    }


def main() -> None:
    """Run the public plugin-only probe and print one JSON summary."""
    summary = _run()
    assert summary["active_session_count_after_close"] == 0
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
