"""Boundary and validator checks for the P2-06 delivery examples and manifest."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, cast

import pytest
from scripts.check_phase2_delivery import (
    validate_host_round_trip_result,
    validate_plugin_probe_result,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "phase2"

pytestmark = pytest.mark.unit


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level != 0:
            roots.add(".")
    return roots


def _plugin_probe_summary() -> dict[str, object]:
    return {
        "active_session_count_after_close": 0,
        "core_available": False,
        "device_info": {
            "adapter_name": "fleet_a",
            "device_id": "UAV-001",
            "supported_actions": ["navigation/navigate"],
            "supported_events": ["mock/diagnostics"],
            "supported_services": ["navigation/get_limits"],
        },
        "entry_points": {
            "command_platform.adapters.mock": "mock_adapter.adapter:MockAdapter",
            "command_platform.resources.mock_discovery": ("mock_adapter.resources:MockDiscovery"),
            "command_platform.resources.mock_transport": ("mock_adapter.resources:MockTransport"),
        },
        "event_device_id": "UAV-001",
        "module_origins": {
            "common_geometry_pb2": ("site-packages/command_platform/common/v1/geometry_pb2.py"),
            "command_platform_sdk": "site-packages/command_platform_sdk/__init__.py",
            "device_devkit": "site-packages/device_devkit/__init__.py",
            "device_pb2": "site-packages/command_platform/devices/v1/device_pb2.py",
            "mock_adapter": "site-packages/mock_adapter/__init__.py",
        },
        "runtime_available": False,
        "state_update_count": 1,
        "utils_available": False,
        "versions": {
            "command-platform-common-contracts": "0.1.0",
            "command-platform-device-contracts": "0.1.0",
            "command-platform-device-devkit": "0.1.0",
            "command-platform-mock-adapter": "0.1.0",
            "command-platform-sdk": "0.1.0",
        },
    }


def _host_summary() -> dict[str, object]:
    return {
        "action_endpoint_matching": False,
        "action_submission_reason": "NO_MATCHING_ACTION",
        "active_sessions_after_close": 0,
        "adapter_types": ["mock_adapter.adapter.MockAdapter"],
        "command_dispatch_count": 0,
        "device_ids": ["UAV-001", "UAV-002"],
        "diagnostics_device_id": "UAV-001",
        "discovery_closed": True,
        "discovery_type": "mock_adapter.resources.MockDiscovery",
        "limits_max_speeds": [2.0, 2.0],
        "module_origins": {
            "common_geometry_pb2": ("site-packages/command_platform/common/v1/geometry_pb2.py"),
            "command_platform_sdk": "site-packages/command_platform_sdk/__init__.py",
            "device_devkit": "site-packages/device_devkit/__init__.py",
            "device_manager": "site-packages/device_manager/__init__.py",
            "device_pb2": "site-packages/command_platform/devices/v1/device_pb2.py",
            "mock_adapter": "site-packages/mock_adapter/__init__.py",
            "resource_pb2": "site-packages/command_platform/resources/v1/resource_pb2.py",
        },
        "node_closed": True,
        "offline_reason": "DEVICE_OFFLINE",
        "offline_snapshot": {
            "battery_percent": 88.0,
            "connected": False,
            "device_id": "UAV-001",
            "observed_at": 100.0,
            "pose": {"frame_id": "map2", "x": 10.0, "y": 5.0, "z": 0.0},
        },
        "runtime_closed": True,
        "session_open_after_runtime_close": True,
        "snapshots": {
            "UAV-001": {
                "battery_percent": 90.0,
                "connected": True,
                "device_id": "UAV-001",
                "observed_at": 300.0,
                "pose": {"frame_id": "map2", "x": 20.0, "y": 6.0, "z": 0.0},
            },
            "UAV-002": {
                "battery_percent": 77.0,
                "connected": True,
                "device_id": "UAV-002",
                "observed_at": 101.0,
                "pose": {"frame_id": "map1", "x": 10.0, "y": 10.0, "z": 0.0},
            },
        },
        "transport_closed": True,
        "transport_type": "mock_adapter.resources.MockTransport",
        "utils_available": False,
        "versions": {
            "command-platform-common-contracts": "0.1.0",
            "command-platform-device-contracts": "0.1.0",
            "command-platform-device-devkit": "0.1.0",
            "command-platform-device-manager": "0.1.0",
            "command-platform-mock-adapter": "0.1.0",
            "command-platform-resource-contracts": "0.1.0",
            "command-platform-sdk": "0.1.0",
        },
    }


def test_phase2_examples_keep_public_import_boundaries() -> None:
    """Public examples stay repo-independent and plugin-only code excludes Core."""
    plugin_roots = _import_roots(EXAMPLES / "plugin_probe.py")
    host_roots = _import_roots(EXAMPLES / "host_round_trip.py")
    assert "tests" not in plugin_roots
    assert "tests" not in host_roots
    assert "." not in plugin_roots
    assert "." not in host_roots
    assert "device_manager" not in plugin_roots
    assert "device_manager" in host_roots
    assert "mock_adapter" in plugin_roots
    assert "mock_adapter" in host_roots


def test_plugin_probe_validator_accepts_public_deps_and_rejects_core() -> None:
    """The plugin manifest proves public-only installation and rejects Core leakage."""
    summary = _plugin_probe_summary()
    validate_plugin_probe_result(summary)

    with_core = dict(summary)
    with_core["core_available"] = True
    with pytest.raises(RuntimeError, match="core_available"):
        validate_plugin_probe_result(with_core)

    with_runtime = dict(summary)
    with_runtime["runtime_available"] = True
    with pytest.raises(RuntimeError, match="runtime_available"):
        validate_plugin_probe_result(with_runtime)

    wrong_capability: dict[str, Any] = dict(summary)
    wrong_capability["device_info"] = {
        "device_id": "UAV-001",
        "supported_actions": [],
        "supported_services": ["navigation/get_limits"],
        "supported_events": ["mock/diagnostics"],
    }
    with pytest.raises(RuntimeError, match="supported_actions"):
        validate_plugin_probe_result(wrong_capability)


def test_host_validator_rejects_command_dispatch_leaks_and_bad_origins() -> None:
    """The host manifest proves read-only behavior, cleanup, and site-packages origin."""
    summary = _host_summary()
    validate_host_round_trip_result(summary)

    dispatched = dict(summary)
    dispatched["command_dispatch_count"] = 1
    with pytest.raises(RuntimeError, match="dispatched"):
        validate_host_round_trip_result(dispatched)

    writable = dict(summary)
    writable["action_endpoint_matching"] = True
    with pytest.raises(RuntimeError, match="action_endpoint_matching"):
        validate_host_round_trip_result(writable)

    leaked = dict(summary)
    leaked["active_sessions_after_close"] = 1
    with pytest.raises(RuntimeError, match="active Mock session"):
        validate_host_round_trip_result(leaked)

    source_path: dict[str, Any] = dict(summary)
    origins = cast(dict[str, object], summary["module_origins"])
    source_path["module_origins"] = {
        **origins,
        "mock_adapter": "/home/example/mock_adapter/__init__.py",
    }
    with pytest.raises(RuntimeError, match="site-packages"):
        validate_host_round_trip_result(source_path)
