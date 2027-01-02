"""Standard Navigate, GetLimits, and WaitDeviceState descriptor bindings."""

from __future__ import annotations

import math
from collections.abc import Mapping

from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import (
    DEVICE_STATE_UID,
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
    NAVIGATE_SPEC,
    NAVIGATE_UID,
)
from command_platform_behavior_tree import (
    DEFAULT_ACTION_READINESS_POLL_S,
    DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
    NodeRegistry,
    NodeSpec,
    PortSpec,
    bind_action,
    bind_service,
    bind_wait_event,
)

NAVIGATE_NODE_ID = "Navigate"
GET_LIMITS_NODE_ID = "GetLimits"
WAIT_DEVICE_STATE_NODE_ID = "WaitDeviceState"
DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S = 60.0
DEFAULT_DEVICE_SERVICE_TIMEOUT_S = 5.0


def _positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0.0:
        raise ValueError(f"{label} must be a positive finite number")
    return converted


def _limits_available(response: navigation_pb2.GetLimitsReply) -> bool:
    return response.WhichOneof("outcome") == "limits"


def _matches_device_state(
    message: device_pb2.DeviceState,
    inputs: Mapping[str, object],
) -> bool:
    device_id = inputs.get("device_id")
    return isinstance(device_id, str) and message.device_id == device_id


def create_navigate_spec(
    *,
    submit_timeout_s: float = DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
    result_timeout_s: float = DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S,
    readiness_poll_s: float = DEFAULT_ACTION_READINESS_POLL_S,
) -> NodeSpec:
    """Create the fixed-UID Navigate Action binding."""
    return bind_action(
        name=NAVIGATE_NODE_ID,
        uid=NAVIGATE_UID,
        spec=NAVIGATE_SPEC,
        inputs=("header", "device_id", "target", "speed_mps"),
        outputs={"feedback": "feedback", "result": "result"},
        submit_timeout_s=_positive_finite(submit_timeout_s, label="submit_timeout_s"),
        result_timeout_s=_positive_finite(result_timeout_s, label="result_timeout_s"),
        readiness_poll_s=_positive_finite(readiness_poll_s, label="readiness_poll_s"),
    )


def create_get_limits_spec(
    *,
    timeout_s: float = DEFAULT_DEVICE_SERVICE_TIMEOUT_S,
) -> NodeSpec:
    """Create the fixed-UID GetLimits binding with oneof-based success."""
    return bind_service(
        name=GET_LIMITS_NODE_ID,
        uid=GET_LIMITS_UID,
        spec=GET_LIMITS_SPEC,
        inputs=("device_id",),
        outputs={"response": "response"},
        is_success=_limits_available,
        timeout_s=_positive_finite(timeout_s, label="timeout_s"),
    )


def create_wait_device_state_spec() -> NodeSpec:
    """Create the LIVE devices/state wait filtered by exact device_id."""
    return bind_wait_event(
        name=WAIT_DEVICE_STATE_NODE_ID,
        uid=DEVICE_STATE_UID,
        message_type=device_pb2.DeviceState,
        inputs=(PortSpec("device_id", str, required=True),),
        filter=_matches_device_state,
    )


def create_device_node_specs(
    *,
    service_timeout_s: float = DEFAULT_DEVICE_SERVICE_TIMEOUT_S,
    submit_timeout_s: float = DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
    result_timeout_s: float = DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S,
    readiness_poll_s: float = DEFAULT_ACTION_READINESS_POLL_S,
) -> tuple[NodeSpec, NodeSpec, NodeSpec]:
    """Create the complete standard device-domain node set."""
    return (
        create_navigate_spec(
            submit_timeout_s=submit_timeout_s,
            result_timeout_s=result_timeout_s,
            readiness_poll_s=readiness_poll_s,
        ),
        create_get_limits_spec(timeout_s=service_timeout_s),
        create_wait_device_state_spec(),
    )


def register_nodes(registry: NodeRegistry) -> None:
    """Register the standard device-domain behavior-tree nodes."""
    for spec in create_device_node_specs():
        registry.register(spec)


__all__ = [
    "DEFAULT_DEVICE_ACTION_RESULT_TIMEOUT_S",
    "DEFAULT_DEVICE_SERVICE_TIMEOUT_S",
    "GET_LIMITS_NODE_ID",
    "NAVIGATE_NODE_ID",
    "WAIT_DEVICE_STATE_NODE_ID",
    "create_device_node_specs",
    "create_get_limits_spec",
    "create_navigate_spec",
    "create_wait_device_state_spec",
    "register_nodes",
]
