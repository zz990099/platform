"""Device, navigation, and geometry contract round-trip and binding tests."""

from __future__ import annotations

from typing import Any, cast

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, timestamp_pb2

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import (
    DEVICE_CATALOG_SERVICE_BINDINGS,
    DEVICE_GET_UID,
    DEVICE_LIST_UID,
    DEVICE_STATE_UID,
    GET_DEVICE_SPEC,
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
    LIST_DEVICES_SPEC,
    NAVIGATE_SPEC,
    NAVIGATE_UID,
    DeviceCatalogServiceBindings,
    DeviceServiceBinding,
)
from command_platform_sdk import ActionSpec, ContractValidationError, InvalidUidError, ServiceSpec
from command_platform_sdk.platform.contract.v1 import error_pb2

pytestmark = pytest.mark.contract

DEVICE_CATALOG_SERVICE = device_pb2.DESCRIPTOR.services_by_name["DeviceCatalog"]
NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]

LIST_DEVICES_METHOD = DEVICE_CATALOG_SERVICE.methods_by_name["ListDevices"]
GET_DEVICE_METHOD = DEVICE_CATALOG_SERVICE.methods_by_name["GetDevice"]
NAVIGATE_METHOD = NAVIGATION_SERVICE.methods_by_name["Navigate"]
GET_LIMITS_METHOD = NAVIGATION_SERVICE.methods_by_name["GetLimits"]


def test_device_field_numbers_and_bindings_are_frozen() -> None:
    """D01: public device messages keep their frozen field numbers and bindings."""
    assert geometry_pb2.LocalPosition.FRAME_ID_FIELD_NUMBER == 1
    assert geometry_pb2.LocalPosition.X_FIELD_NUMBER == 2
    assert geometry_pb2.LocalPosition.Y_FIELD_NUMBER == 3
    assert geometry_pb2.LocalPosition.Z_FIELD_NUMBER == 4
    assert geometry_pb2.Position.LOCAL_FIELD_NUMBER == 1
    assert geometry_pb2.Position.GEO_FIELD_NUMBER == 2
    assert geometry_pb2.Pose.POSITION_FIELD_NUMBER == 1
    assert geometry_pb2.Pose.ORIENTATION_FIELD_NUMBER == 2
    assert task_pb2.TaskHeader.TASK_ID_FIELD_NUMBER == 1

    assert device_pb2.DeviceInfo.DEVICE_ID_FIELD_NUMBER == 1
    assert device_pb2.DeviceInfo.SUPPORTED_EVENTS_FIELD_NUMBER == 7
    assert device_pb2.DeviceState.CONNECTED_FIELD_NUMBER == 2
    assert device_pb2.DeviceState.OBSERVED_AT_FIELD_NUMBER == 3
    assert device_pb2.DeviceState.POSE_FIELD_NUMBER == 4
    assert device_pb2.DeviceState.BATTERY_PERCENT_FIELD_NUMBER == 5
    assert device_pb2.GetDeviceRequest.DEVICE_ID_FIELD_NUMBER == 1

    assert navigation_pb2.NavigateGoal.HEADER_FIELD_NUMBER == 1
    assert navigation_pb2.NavigateGoal.DEVICE_ID_FIELD_NUMBER == 2
    assert navigation_pb2.NavigateGoal.TARGET_FIELD_NUMBER == 3
    assert navigation_pb2.NavigateGoal.SPEED_MPS_FIELD_NUMBER == 4

    navigate_spec: ActionSpec[
        navigation_pb2.NavigateGoal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    ] = ActionSpec(
        NAVIGATE_METHOD,
        navigation_pb2.NavigateGoal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    )
    assert NAVIGATE_UID == "navigation/navigate"
    assert navigate_spec == NAVIGATE_SPEC
    assert navigate_spec.contract == "command_platform.devices.v1.Navigation.Navigate"

    limits_spec: ServiceSpec[navigation_pb2.GetLimitsRequest, navigation_pb2.GetLimitsReply] = (
        ServiceSpec(
            GET_LIMITS_METHOD,
            navigation_pb2.GetLimitsRequest,
            navigation_pb2.GetLimitsReply,
        )
    )
    assert limits_spec.contract == "command_platform.devices.v1.Navigation.GetLimits"
    assert GET_LIMITS_UID == "navigation/get_limits"
    assert limits_spec == GET_LIMITS_SPEC

    list_spec: ServiceSpec[device_pb2.ListDevicesRequest, device_pb2.ListDevicesReply] = (
        ServiceSpec(
            LIST_DEVICES_METHOD,
            device_pb2.ListDevicesRequest,
            device_pb2.ListDevicesReply,
        )
    )
    assert list_spec.contract == "command_platform.devices.v1.DeviceCatalog.ListDevices"

    get_spec: ServiceSpec[device_pb2.GetDeviceRequest, device_pb2.GetDeviceReply] = ServiceSpec(
        GET_DEVICE_METHOD,
        device_pb2.GetDeviceRequest,
        device_pb2.GetDeviceReply,
    )
    assert get_spec.contract == "command_platform.devices.v1.DeviceCatalog.GetDevice"


def test_d01_device_messages_round_trip_and_preserve_presence() -> None:
    """D01: discovered, unseen, offline, zero-valued, and error cases round trip."""
    info = device_pb2.DeviceInfo(
        device_id="UAV-001",
        name="模拟设备一",
        device_type="uav",
        adapter_name="fleet_a",
        supported_actions=["navigation/navigate"],
        supported_services=["navigation/get_limits"],
        supported_events=["mock/diagnostics"],
    )
    assert device_pb2.DeviceInfo.FromString(info.SerializeToString()) == info

    empty_list = device_pb2.ListDevicesReply()
    assert list(empty_list.devices) == []
    assert not empty_list.HasField("error")

    unseen_record = device_pb2.DeviceRecord(info=info)
    assert not unseen_record.HasField("state")

    observed = timestamp_pb2.Timestamp(seconds=1_797_800_400, nanos=123_000_000)
    offline_pose = geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=0.0,
                y=0.0,
                z=0.0,
            )
        )
    )
    offline = device_pb2.DeviceState(
        device_id="UAV-001",
        connected=False,
        observed_at=observed,
        pose=offline_pose,
    )
    assert offline.HasField("observed_at")
    assert offline.HasField("pose")
    assert not offline.HasField("battery_percent")
    assert offline.pose.position.WhichOneof("value") == "local"
    assert offline.pose.position.local.frame_id == "map2"
    assert not offline.pose.HasField("orientation")

    zero_battery = device_pb2.DeviceState(
        device_id="UAV-001",
        connected=True,
        battery_percent=0.0,
    )
    assert zero_battery.HasField("battery_percent")
    assert zero_battery.battery_percent == 0.0
    assert not zero_battery.HasField("pose")
    assert not zero_battery.HasField("observed_at")

    geospatial = geometry_pb2.Position(
        geo=geometry_pb2.GeoPosition(
            latitude=31.2304,
            longitude=121.4737,
            altitude=12.5,
        )
    )
    assert geometry_pb2.Position.FromString(geospatial.SerializeToString()) == geospatial
    assert geospatial.WhichOneof("value") == "geo"

    reply = device_pb2.ListDevicesReply(devices=[info])
    assert device_pb2.ListDevicesReply.FromString(reply.SerializeToString()) == reply
    assert not reply.HasField("error")

    failed_reply = device_pb2.ListDevicesReply(
        error=error_pb2.Error(
            code=error_pb2.ERROR_CODE_INTERNAL,
            reason="DETAILS_UNAVAILABLE",
            message="directory snapshot is unavailable",
        )
    )
    assert failed_reply.HasField("error")
    assert not failed_reply.devices
    assert failed_reply.error.reason == "DETAILS_UNAVAILABLE"

    record = device_pb2.DeviceRecord(info=info, state=offline)
    get_reply = device_pb2.GetDeviceReply(device=record)
    assert get_reply.WhichOneof("outcome") == "device"
    assert device_pb2.GetDeviceReply.FromString(get_reply.SerializeToString()) == get_reply

    missing = device_pb2.GetDeviceReply(
        error=error_pb2.Error(
            code=error_pb2.ERROR_CODE_UNSPECIFIED,
            reason="DEVICE_NOT_FOUND",
            message="no device with this identifier",
        )
    )
    assert missing.WhichOneof("outcome") == "error"
    assert missing.error.reason == "DEVICE_NOT_FOUND"


def test_p602_public_device_catalog_bindings_and_negative_cases() -> None:
    """P6-02: Device Manager and Gateway share one fixed DeviceCatalog binding."""
    assert DEVICE_LIST_UID == "devices/list"
    assert DEVICE_GET_UID == "devices/get"
    assert DEVICE_STATE_UID == "devices/state"
    assert DEVICE_CATALOG_SERVICE_BINDINGS.list.uid == DEVICE_LIST_UID
    assert DEVICE_CATALOG_SERVICE_BINDINGS.get.uid == DEVICE_GET_UID
    assert DEVICE_CATALOG_SERVICE_BINDINGS.state_uid == DEVICE_STATE_UID
    assert DEVICE_CATALOG_SERVICE_BINDINGS.list.spec is LIST_DEVICES_SPEC
    assert DEVICE_CATALOG_SERVICE_BINDINGS.get.spec is GET_DEVICE_SPEC
    assert LIST_DEVICES_SPEC.contract == "command_platform.devices.v1.DeviceCatalog.ListDevices"
    assert GET_DEVICE_SPEC.contract == "command_platform.devices.v1.DeviceCatalog.GetDevice"

    with pytest.raises(InvalidUidError):
        DeviceServiceBinding(" ", LIST_DEVICES_SPEC)
    with pytest.raises(ContractValidationError, match="must be distinct"):
        DeviceCatalogServiceBindings(
            list=DEVICE_CATALOG_SERVICE_BINDINGS.list,
            get=cast(Any, DEVICE_CATALOG_SERVICE_BINDINGS.list),
        )
    with pytest.raises(ContractValidationError, match="state event UID"):
        DeviceCatalogServiceBindings(
            list=DeviceServiceBinding(DEVICE_STATE_UID, LIST_DEVICES_SPEC),
            get=DEVICE_CATALOG_SERVICE_BINDINGS.get,
        )
    with pytest.raises(ContractValidationError, match="must bind"):
        DeviceCatalogServiceBindings(
            list=cast(Any, DeviceServiceBinding(DEVICE_LIST_UID, GET_DEVICE_SPEC)),
            get=DEVICE_CATALOG_SERVICE_BINDINGS.get,
        )


def test_d01_navigation_and_limits_messages_round_trip() -> None:
    """D01: TaskHeader and device_id stay separate through navigation messages."""
    goal = navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id="task-17"),
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )
    decoded = navigation_pb2.NavigateGoal.FromString(goal.SerializeToString())
    assert decoded == goal
    assert decoded.header.task_id == "task-17"
    assert decoded.device_id == "UAV-001"
    assert decoded.target.local.frame_id == "map2"

    feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=12.25)
    assert navigation_pb2.NavigateFeedback.FromString(feedback.SerializeToString()) == feedback

    result = navigation_pb2.NavigateResult(
        final_position=goal.target,
        remaining_distance_m=0.0,
    )
    assert navigation_pb2.NavigateResult.FromString(result.SerializeToString()) == result
    assert result.HasField("final_position")

    limits = navigation_pb2.GetLimitsReply(
        limits=navigation_pb2.NavigationLimits(
            min_speed_mps=0.1,
            max_speed_mps=2.0,
        )
    )
    assert limits.WhichOneof("outcome") == "limits"
    assert navigation_pb2.GetLimitsReply.FromString(limits.SerializeToString()) == limits

    unavailable = navigation_pb2.GetLimitsReply(
        error=error_pb2.Error(
            code=error_pb2.ERROR_CODE_UNAVAILABLE,
            reason="DEVICE_OFFLINE",
            message="device is offline",
        )
    )
    assert unavailable.WhichOneof("outcome") == "error"

    request = navigation_pb2.GetLimitsRequest(device_id="UAV-001")
    assert navigation_pb2.GetLimitsRequest.FromString(request.SerializeToString()) == request


def test_d01_same_shape_different_name_is_not_type_equivalence() -> None:
    """D01/Z3: identical wire shape still does not prove descriptor identity."""
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "tests/fake/v1/vector.proto"
    file_proto.package = "tests.fake.v1"
    file_proto.syntax = "proto3"
    message_proto = file_proto.message_type.add()
    message_proto.name = "Vector3"
    for number, name in enumerate(("x", "y", "z"), start=1):
        field = message_proto.field.add()
        field.name = name
        field.number = number
        field.type = descriptor_pb2.FieldDescriptorProto.TYPE_DOUBLE
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file_proto)
    same_shape_descriptor = pool.FindMessageTypeByName("tests.fake.v1.Vector3")
    assert same_shape_descriptor.full_name == "tests.fake.v1.Vector3"
    assert same_shape_descriptor.full_name != geometry_pb2.Vector3.DESCRIPTOR.full_name

    same_shape_class = cast(
        type[geometry_pb2.Vector3],
        message_factory.GetMessageClass(same_shape_descriptor),
    )
    same_shape = same_shape_class(x=1.0, y=2.0, z=3.0)
    decoded = geometry_pb2.Vector3.FromString(same_shape.SerializeToString())
    assert (decoded.x, decoded.y, decoded.z) == (1.0, 2.0, 3.0)
    assert decoded.DESCRIPTOR.full_name == "command_platform.common.v1.Vector3"
