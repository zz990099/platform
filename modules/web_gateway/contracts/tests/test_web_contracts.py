"""Public Web Gateway message shape, presence, and Any contract tests."""

from __future__ import annotations

import pytest
from google.protobuf import any_pb2, empty_pb2

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.web.v1 import gateway_pb2

pytestmark = pytest.mark.contract


def test_web_gateway_field_numbers_and_enum_values_are_frozen() -> None:
    """Public field numbers and stable enum values do not drift."""
    assert gateway_pb2.GatewayError.CODE_FIELD_NUMBER == 1
    assert gateway_pb2.GatewayError.MESSAGE_FIELD_NUMBER == 2
    assert gateway_pb2.GatewayError.FIELD_FIELD_NUMBER == 3
    assert gateway_pb2.GatewayError.REQUEST_ID_FIELD_NUMBER == 4
    assert gateway_pb2.ResourceSummary.STATUS_FIELD_NUMBER == 1
    assert gateway_pb2.ResourceSummary.OWNER_TASK_ID_FIELD_NUMBER == 2
    assert gateway_pb2.ResourceSummary.REF_COUNT_FIELD_NUMBER == 3
    assert gateway_pb2.DeviceView.INFO_FIELD_NUMBER == 1
    assert gateway_pb2.DeviceView.STATE_FIELD_NUMBER == 2
    assert gateway_pb2.DeviceView.STATE_ERROR_FIELD_NUMBER == 3
    assert gateway_pb2.DeviceView.RESOURCE_FIELD_NUMBER == 4
    assert gateway_pb2.DeviceView.RESOURCE_ERROR_FIELD_NUMBER == 5
    assert gateway_pb2.ListDevicesResponse.DEVICES_FIELD_NUMBER == 1
    assert gateway_pb2.FrameTransform.PARENT_FIELD_NUMBER == 1
    assert gateway_pb2.FrameTransform.CHILD_FIELD_NUMBER == 2
    assert gateway_pb2.FrameTransform.TRANSLATION_FIELD_NUMBER == 3
    assert gateway_pb2.FrameTransform.ROTATION_FIELD_NUMBER == 4
    assert gateway_pb2.FramesResponse.DEFAULT_FRAME_FIELD_NUMBER == 1
    assert gateway_pb2.FramesResponse.TRANSFORMS_FIELD_NUMBER == 2
    assert gateway_pb2.WorkbenchInfo.SCENARIO_ID_FIELD_NUMBER == 1
    assert gateway_pb2.WorkbenchInfo.BUILD_ID_FIELD_NUMBER == 2
    assert gateway_pb2.WorkbenchInfo.WORKBENCH_ID_FIELD_NUMBER == 3
    assert gateway_pb2.WorkbenchInfo.INTERACTION_TYPES_FIELD_NUMBER == 4
    assert gateway_pb2.GatewayEvent.EVENT_TYPE_FIELD_NUMBER == 1
    assert gateway_pb2.GatewayEvent.PAYLOAD_FIELD_NUMBER == 2

    assert gateway_pb2.RESOURCE_STATUS_UNSPECIFIED == 0
    assert gateway_pb2.RESOURCE_STATUS_FREE == 1
    assert gateway_pb2.RESOURCE_STATUS_OCCUPIED == 2
    assert gateway_pb2.RESOURCE_STATUS_UNKNOWN == 3


def test_web_gateway_messages_preserve_presence_errors_and_any() -> None:
    """Optional fields, per-view errors, raw domain state, and Any round trip."""
    error = gateway_pb2.GatewayError(
        code="DEVICE_UNAVAILABLE",
        message="设备暂时不可用",
        field="resource",
        request_id="request-01",
    )
    assert error.HasField("field")
    assert error.HasField("request_id")
    unset_error = gateway_pb2.GatewayError(code="INTERNAL", message="failed")
    assert not unset_error.HasField("field")
    assert not unset_error.HasField("request_id")

    resource = gateway_pb2.ResourceSummary(
        status=gateway_pb2.RESOURCE_STATUS_OCCUPIED,
        owner_task_id="task-01",
        ref_count=2,
    )
    assert resource.HasField("owner_task_id")
    assert resource.HasField("ref_count")
    free = gateway_pb2.ResourceSummary(status=gateway_pb2.RESOURCE_STATUS_FREE)
    assert not free.HasField("owner_task_id")
    assert not free.HasField("ref_count")

    state = device_pb2.DeviceState(
        device_id="UAV-001",
        connected=False,
        pose=geometry_pb2.Pose(
            position=geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(frame_id="map2", x=1.0, y=2.0)
            )
        ),
    )
    view = gateway_pb2.DeviceView(
        info=device_pb2.DeviceInfo(device_id="UAV-001", name="无人机"),
        state=state,
        state_error=error,
        resource=resource,
    )
    assert view.HasField("state")
    assert view.HasField("state_error")
    assert not view.HasField("resource_error")
    assert view.info.device_id == "UAV-001"
    assert view.state.pose.position.local.frame_id == "map2"

    payload = any_pb2.Any()
    payload.Pack(empty_pb2.Empty())
    event = gateway_pb2.GatewayEvent(event_type="ready", payload=payload)
    decoded = gateway_pb2.GatewayEvent.FromString(event.SerializeToString())
    assert decoded == event
    assert decoded.HasField("payload")
    assert decoded.payload.TypeName() == "google.protobuf.Empty"
    assert not gateway_pb2.GatewayEvent(event_type="ready").HasField("payload")

    workbench = gateway_pb2.WorkbenchInfo(
        scenario_id="inspection-default",
        build_id="build-2027-01-02",
        workbench_id="inspection",
    )
    assert list(workbench.interaction_types) == []
    assert workbench.SerializeToString() != b""
