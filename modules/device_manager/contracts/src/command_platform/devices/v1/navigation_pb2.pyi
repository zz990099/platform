from command_platform.common.v1 import geometry_pb2 as _geometry_pb2
from command_platform.common.v1 import task_pb2 as _task_pb2
from command_platform_sdk.platform.contract.v1 import error_pb2 as _error_pb2
from command_platform_sdk.platform.contract.v1 import options_pb2 as _options_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class NavigateGoal(_message.Message):
    __slots__ = ("header", "device_id", "target", "speed_mps")
    HEADER_FIELD_NUMBER: _ClassVar[int]
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    SPEED_MPS_FIELD_NUMBER: _ClassVar[int]
    header: _task_pb2.TaskHeader
    device_id: str
    target: _geometry_pb2.Position
    speed_mps: float
    def __init__(self, header: _Optional[_Union[_task_pb2.TaskHeader, _Mapping]] = ..., device_id: _Optional[str] = ..., target: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., speed_mps: _Optional[float] = ...) -> None: ...

class NavigateFeedback(_message.Message):
    __slots__ = ("remaining_distance_m",)
    REMAINING_DISTANCE_M_FIELD_NUMBER: _ClassVar[int]
    remaining_distance_m: float
    def __init__(self, remaining_distance_m: _Optional[float] = ...) -> None: ...

class NavigateResult(_message.Message):
    __slots__ = ("final_position", "remaining_distance_m")
    FINAL_POSITION_FIELD_NUMBER: _ClassVar[int]
    REMAINING_DISTANCE_M_FIELD_NUMBER: _ClassVar[int]
    final_position: _geometry_pb2.Position
    remaining_distance_m: float
    def __init__(self, final_position: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., remaining_distance_m: _Optional[float] = ...) -> None: ...

class NavigationLimits(_message.Message):
    __slots__ = ("min_speed_mps", "max_speed_mps")
    MIN_SPEED_MPS_FIELD_NUMBER: _ClassVar[int]
    MAX_SPEED_MPS_FIELD_NUMBER: _ClassVar[int]
    min_speed_mps: float
    max_speed_mps: float
    def __init__(self, min_speed_mps: _Optional[float] = ..., max_speed_mps: _Optional[float] = ...) -> None: ...

class GetLimitsRequest(_message.Message):
    __slots__ = ("device_id",)
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    def __init__(self, device_id: _Optional[str] = ...) -> None: ...

class GetLimitsReply(_message.Message):
    __slots__ = ("limits", "error")
    LIMITS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    limits: NavigationLimits
    error: _error_pb2.Error
    def __init__(self, limits: _Optional[_Union[NavigationLimits, _Mapping]] = ..., error: _Optional[_Union[_error_pb2.Error, _Mapping]] = ...) -> None: ...
