"""Descriptor and registration tests for the device-domain behavior-tree plugin."""

from __future__ import annotations

# Predicate coverage uses the plugin's private helpers without exporting them.
# pyright: reportPrivateUsage=false
import math
from typing import Any

import pytest

import command_platform_device_bt_nodes.nodes as nodes_module
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    NodeCategory,
    NodeRegistry,
    PortDirection,
)
from command_platform_device_bt_nodes import (
    DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S,
    DEFAULT_DEVICE_SERVICE_TIMEOUT_S,
    GET_LIMITS_NODE_ID,
    NAVIGATE_NODE_ID,
    WAIT_DEVICE_STATE_NODE_ID,
    __version__,
    create_device_node_specs,
    create_get_limits_spec,
    create_navigate_spec,
    create_wait_device_state_spec,
    register_nodes,
)
from command_platform_sdk.platform.contract.v1 import error_pb2

pytestmark = pytest.mark.unit


def test_package_exports_version_and_node_ids() -> None:
    """The installable package exposes stable version and node labels."""
    assert __version__ == "0.1.0"
    assert DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S == 60.0
    assert DEFAULT_DEVICE_SERVICE_TIMEOUT_S == 5.0
    assert NAVIGATE_NODE_ID == "Navigate"
    assert GET_LIMITS_NODE_ID == "GetLimits"
    assert WAIT_DEVICE_STATE_NODE_ID == "WaitDeviceState"


def test_navigate_spec_declares_explicit_descriptor_ports() -> None:
    """Navigate exposes only the four explicit Goal fields and optional outputs."""
    spec = create_navigate_spec()
    assert spec.node_id == "Navigate"
    assert spec.category is NodeCategory.ACTION
    assert spec.dependencies == ("node",)
    assert spec.min_children == spec.max_children == 0
    assert [port.name for port in spec.ports] == [
        "header",
        "device_id",
        "target",
        "speed_mps",
        "feedback",
        "result",
    ]
    assert spec.ports[0].value_type is task_pb2.TaskHeader
    assert spec.ports[1].value_type is str
    assert spec.ports[2].value_type is geometry_pb2.Position
    assert spec.ports[3].value_type is float
    assert [port.direction for port in spec.ports] == [
        PortDirection.IN,
        PortDirection.IN,
        PortDirection.IN,
        PortDirection.IN,
        PortDirection.OUT,
        PortDirection.OUT,
    ]
    assert [port.required for port in spec.ports] == [True, True, True, True, False, False]
    assert spec.ports[4].value_type is navigation_pb2.NavigateFeedback
    assert spec.ports[5].value_type is navigation_pb2.NavigateResult


def test_get_limits_spec_binds_device_id_and_reply() -> None:
    """GetLimits uses fixed service ports and the server-scoped NodeRuntime."""
    spec = create_get_limits_spec()
    assert spec.node_id == "GetLimits"
    assert spec.category is NodeCategory.SERVICE
    assert spec.dependencies == (NODE_RUNTIME_DEPENDENCY,)
    assert [(port.name, port.value_type, port.direction, port.required) for port in spec.ports] == [
        ("device_id", str, PortDirection.IN, True),
        (
            "response",
            navigation_pb2.GetLimitsReply,
            PortDirection.OUT,
            False,
        ),
    ]


def test_wait_device_state_spec_filters_explicit_device_and_timeout() -> None:
    """WaitDeviceState declares required device_id, timeout, and full-message output."""
    spec = create_wait_device_state_spec()
    assert spec.node_id == "WaitDeviceState"
    assert spec.category is NodeCategory.EVENT
    assert spec.dependencies == ("node",)
    assert [(port.name, port.value_type, port.direction, port.required) for port in spec.ports] == [
        ("device_id", str, PortDirection.IN, True),
        ("wait_timeout_ms", int, PortDirection.IN, True),
        ("message", device_pb2.DeviceState, PortDirection.OUT, False),
    ]


def test_create_device_node_specs_returns_complete_set() -> None:
    """The public helper returns Navigate, GetLimits, and WaitDeviceState once."""
    specs = create_device_node_specs(
        service_timeout_s=1.5,
        submit_timeout_s=2.5,
        result_timeout_s=3.5,
        readiness_poll_s=0.02,
    )
    assert [spec.node_id for spec in specs] == [
        "Navigate",
        "GetLimits",
        "WaitDeviceState",
    ]


def test_register_nodes_registers_exact_labels() -> None:
    """Registration publishes the official device labels without duplication."""
    registry = NodeRegistry()
    register_nodes(registry)
    assert registry.node_ids == {"Navigate", "GetLimits", "WaitDeviceState"}
    registry.freeze()
    assert registry.get_node_spec("Navigate").category is NodeCategory.ACTION
    assert registry.get_node_spec("GetLimits").category is NodeCategory.SERVICE
    assert registry.get_node_spec("WaitDeviceState").category is NodeCategory.EVENT


def test_limits_and_device_filters_accept_exact_business_values() -> None:
    """GetLimits checks oneof limits and WaitDeviceState requires exact device_id."""
    limits = navigation_pb2.GetLimitsReply(
        limits=navigation_pb2.NavigationLimits(min_speed_mps=0.1, max_speed_mps=2.0)
    )
    error = navigation_pb2.GetLimitsReply(error=error_pb2.Error(reason="DEVICE_OFFLINE"))
    assert nodes_module._limits_available(limits) is True
    assert nodes_module._limits_available(error) is False
    assert (
        nodes_module._matches_device_state(
            device_pb2.DeviceState(device_id="UAV-001"),
            {"device_id": "UAV-001"},
        )
        is True
    )
    assert (
        nodes_module._matches_device_state(
            device_pb2.DeviceState(device_id="UAV-002"),
            {"device_id": "UAV-001"},
        )
        is False
    )
    assert (
        nodes_module._matches_device_state(
            device_pb2.DeviceState(device_id="UAV-001"),
            {},
        )
        is False
    )


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        0,
        -1.0,
        math.inf,
        math.nan,
        "5",
        None,
    ],
)
def test_timeout_validation_rejects_nonpositive_nonfinite_and_wrong_types(
    value: Any,
) -> None:
    """Every configured timeout must be a positive finite number."""
    with pytest.raises((TypeError, ValueError)):
        create_navigate_spec(submit_timeout_s=value)
    with pytest.raises((TypeError, ValueError)):
        create_navigate_spec(result_timeout_s=value)
    with pytest.raises((TypeError, ValueError)):
        create_navigate_spec(readiness_poll_s=value)
    with pytest.raises((TypeError, ValueError)):
        create_get_limits_spec(timeout_s=value)
