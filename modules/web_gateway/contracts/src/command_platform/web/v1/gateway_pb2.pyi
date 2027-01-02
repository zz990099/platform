from command_platform.common.v1 import geometry_pb2 as _geometry_pb2
from command_platform.devices.v1 import device_pb2 as _device_pb2
from google.protobuf import any_pb2 as _any_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ResourceStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESOURCE_STATUS_UNSPECIFIED: _ClassVar[ResourceStatus]
    RESOURCE_STATUS_FREE: _ClassVar[ResourceStatus]
    RESOURCE_STATUS_OCCUPIED: _ClassVar[ResourceStatus]
    RESOURCE_STATUS_UNKNOWN: _ClassVar[ResourceStatus]
RESOURCE_STATUS_UNSPECIFIED: ResourceStatus
RESOURCE_STATUS_FREE: ResourceStatus
RESOURCE_STATUS_OCCUPIED: ResourceStatus
RESOURCE_STATUS_UNKNOWN: ResourceStatus

class GatewayError(_message.Message):
    __slots__ = ("code", "message", "field", "request_id")
    CODE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    FIELD_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    code: str
    message: str
    field: str
    request_id: str
    def __init__(self, code: _Optional[str] = ..., message: _Optional[str] = ..., field: _Optional[str] = ..., request_id: _Optional[str] = ...) -> None: ...

class ResourceSummary(_message.Message):
    __slots__ = ("status", "owner_task_id", "ref_count")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    OWNER_TASK_ID_FIELD_NUMBER: _ClassVar[int]
    REF_COUNT_FIELD_NUMBER: _ClassVar[int]
    status: ResourceStatus
    owner_task_id: str
    ref_count: int
    def __init__(self, status: _Optional[_Union[ResourceStatus, str]] = ..., owner_task_id: _Optional[str] = ..., ref_count: _Optional[int] = ...) -> None: ...

class DeviceView(_message.Message):
    __slots__ = ("info", "state", "state_error", "resource", "resource_error")
    INFO_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    STATE_ERROR_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_ERROR_FIELD_NUMBER: _ClassVar[int]
    info: _device_pb2.DeviceInfo
    state: _device_pb2.DeviceState
    state_error: GatewayError
    resource: ResourceSummary
    resource_error: GatewayError
    def __init__(self, info: _Optional[_Union[_device_pb2.DeviceInfo, _Mapping]] = ..., state: _Optional[_Union[_device_pb2.DeviceState, _Mapping]] = ..., state_error: _Optional[_Union[GatewayError, _Mapping]] = ..., resource: _Optional[_Union[ResourceSummary, _Mapping]] = ..., resource_error: _Optional[_Union[GatewayError, _Mapping]] = ...) -> None: ...

class ListDevicesResponse(_message.Message):
    __slots__ = ("devices",)
    DEVICES_FIELD_NUMBER: _ClassVar[int]
    devices: _containers.RepeatedCompositeFieldContainer[DeviceView]
    def __init__(self, devices: _Optional[_Iterable[_Union[DeviceView, _Mapping]]] = ...) -> None: ...

class FrameTransform(_message.Message):
    __slots__ = ("parent", "child", "translation", "rotation")
    PARENT_FIELD_NUMBER: _ClassVar[int]
    CHILD_FIELD_NUMBER: _ClassVar[int]
    TRANSLATION_FIELD_NUMBER: _ClassVar[int]
    ROTATION_FIELD_NUMBER: _ClassVar[int]
    parent: str
    child: str
    translation: _geometry_pb2.Vector3
    rotation: _geometry_pb2.Quaternion
    def __init__(self, parent: _Optional[str] = ..., child: _Optional[str] = ..., translation: _Optional[_Union[_geometry_pb2.Vector3, _Mapping]] = ..., rotation: _Optional[_Union[_geometry_pb2.Quaternion, _Mapping]] = ...) -> None: ...

class FramesResponse(_message.Message):
    __slots__ = ("default_frame", "transforms")
    DEFAULT_FRAME_FIELD_NUMBER: _ClassVar[int]
    TRANSFORMS_FIELD_NUMBER: _ClassVar[int]
    default_frame: str
    transforms: _containers.RepeatedCompositeFieldContainer[FrameTransform]
    def __init__(self, default_frame: _Optional[str] = ..., transforms: _Optional[_Iterable[_Union[FrameTransform, _Mapping]]] = ...) -> None: ...

class WorkbenchInfo(_message.Message):
    __slots__ = ("scenario_id", "build_id", "workbench_id", "interaction_types")
    SCENARIO_ID_FIELD_NUMBER: _ClassVar[int]
    BUILD_ID_FIELD_NUMBER: _ClassVar[int]
    WORKBENCH_ID_FIELD_NUMBER: _ClassVar[int]
    INTERACTION_TYPES_FIELD_NUMBER: _ClassVar[int]
    scenario_id: str
    build_id: str
    workbench_id: str
    interaction_types: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, scenario_id: _Optional[str] = ..., build_id: _Optional[str] = ..., workbench_id: _Optional[str] = ..., interaction_types: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayEvent(_message.Message):
    __slots__ = ("event_type", "payload")
    EVENT_TYPE_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    event_type: str
    payload: _any_pb2.Any
    def __init__(self, event_type: _Optional[str] = ..., payload: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...
