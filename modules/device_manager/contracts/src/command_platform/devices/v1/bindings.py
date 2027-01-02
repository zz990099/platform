"""Public DeviceCatalog/navigation bindings and LIVE state event UID."""

from __future__ import annotations

from dataclasses import dataclass

from google.protobuf import message

from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import (
    ActionSpec,
    ContractValidationError,
    ServiceSpec,
    validate_uid,
)

DEVICE_LIST_UID = "devices/list"
DEVICE_GET_UID = "devices/get"
DEVICE_STATE_UID = validate_uid("devices/state")
NAVIGATE_UID = validate_uid("navigation/navigate")
GET_LIMITS_UID = validate_uid("navigation/get_limits")

_DEVICE_CATALOG_SERVICE = device_pb2.DESCRIPTOR.services_by_name["DeviceCatalog"]
LIST_DEVICES_SPEC: ServiceSpec[
    device_pb2.ListDevicesRequest,
    device_pb2.ListDevicesReply,
] = ServiceSpec(
    _DEVICE_CATALOG_SERVICE.methods_by_name["ListDevices"],
    device_pb2.ListDevicesRequest,
    device_pb2.ListDevicesReply,
)
GET_DEVICE_SPEC: ServiceSpec[
    device_pb2.GetDeviceRequest,
    device_pb2.GetDeviceReply,
] = ServiceSpec(
    _DEVICE_CATALOG_SERVICE.methods_by_name["GetDevice"],
    device_pb2.GetDeviceRequest,
    device_pb2.GetDeviceReply,
)
_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    _NAVIGATION_SERVICE.methods_by_name["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)


@dataclass(frozen=True, slots=True)
class DeviceServiceBinding[
    RequestT: message.Message,
    ResponseT: message.Message,
]:
    """One validated DeviceCatalog Service UID and typed contract binding."""

    uid: str
    spec: ServiceSpec[RequestT, ResponseT]

    def __post_init__(self) -> None:
        validate_uid(self.uid)


@dataclass(frozen=True, slots=True)
class DeviceCatalogServiceBindings:
    """The two unique DeviceCatalog Service bindings and one LIVE state event UID."""

    list: DeviceServiceBinding[
        device_pb2.ListDevicesRequest,
        device_pb2.ListDevicesReply,
    ]
    get: DeviceServiceBinding[
        device_pb2.GetDeviceRequest,
        device_pb2.GetDeviceReply,
    ]

    def __post_init__(self) -> None:
        bindings = (("ListDevices", self.list), ("GetDevice", self.get))
        if len({binding.uid for _, binding in bindings}) != len(bindings):
            raise ContractValidationError("device Service UIDs must be distinct")
        if DEVICE_STATE_UID in {binding.uid for _, binding in bindings}:
            raise ContractValidationError("device state event UID must differ from Service UIDs")
        expected_service = "command_platform.devices.v1.DeviceCatalog"
        for method_name, binding in bindings:
            method = binding.spec.method
            if (
                method.name != method_name
                or method.containing_service.full_name != expected_service
            ):
                raise ContractValidationError(
                    f"device binding {binding.uid!r} must bind {expected_service}.{method_name}"
                )

    @property
    def state_uid(self) -> str:
        """Return the fixed LIVE DeviceState UID."""
        return DEVICE_STATE_UID


DEVICE_CATALOG_SERVICE_BINDINGS = DeviceCatalogServiceBindings(
    list=DeviceServiceBinding(DEVICE_LIST_UID, LIST_DEVICES_SPEC),
    get=DeviceServiceBinding(DEVICE_GET_UID, GET_DEVICE_SPEC),
)

__all__ = [
    "DEVICE_CATALOG_SERVICE_BINDINGS",
    "DEVICE_GET_UID",
    "DEVICE_LIST_UID",
    "DEVICE_STATE_UID",
    "GET_DEVICE_SPEC",
    "GET_LIMITS_SPEC",
    "GET_LIMITS_UID",
    "LIST_DEVICES_SPEC",
    "NAVIGATE_SPEC",
    "NAVIGATE_UID",
    "DeviceCatalogServiceBindings",
    "DeviceServiceBinding",
]
