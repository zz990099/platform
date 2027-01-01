from command_platform.common.v1 import geometry_pb2 as _geometry_pb2
from command_platform.common.v1 import task_pb2 as _task_pb2
from command_platform_sdk.platform.contract.v1 import options_pb2 as _options_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class InspectionGoal(_message.Message):
    __slots__ = ("header", "device_id", "first", "second", "behavior_tree_url")
    HEADER_FIELD_NUMBER: _ClassVar[int]
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    FIRST_FIELD_NUMBER: _ClassVar[int]
    SECOND_FIELD_NUMBER: _ClassVar[int]
    BEHAVIOR_TREE_URL_FIELD_NUMBER: _ClassVar[int]
    header: _task_pb2.TaskHeader
    device_id: str
    first: _geometry_pb2.Position
    second: _geometry_pb2.Position
    behavior_tree_url: str
    def __init__(self, header: _Optional[_Union[_task_pb2.TaskHeader, _Mapping]] = ..., device_id: _Optional[str] = ..., first: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., second: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., behavior_tree_url: _Optional[str] = ...) -> None: ...

class InspectionFeedback(_message.Message):
    __slots__ = ("completed_legs", "remaining_distance_m", "active_target")
    COMPLETED_LEGS_FIELD_NUMBER: _ClassVar[int]
    REMAINING_DISTANCE_M_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_TARGET_FIELD_NUMBER: _ClassVar[int]
    completed_legs: int
    remaining_distance_m: float
    active_target: _geometry_pb2.Position
    def __init__(self, completed_legs: _Optional[int] = ..., remaining_distance_m: _Optional[float] = ..., active_target: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ...) -> None: ...

class InspectionResult(_message.Message):
    __slots__ = ("completed", "completed_legs", "final_position", "error_reason")
    COMPLETED_FIELD_NUMBER: _ClassVar[int]
    COMPLETED_LEGS_FIELD_NUMBER: _ClassVar[int]
    FINAL_POSITION_FIELD_NUMBER: _ClassVar[int]
    ERROR_REASON_FIELD_NUMBER: _ClassVar[int]
    completed: bool
    completed_legs: int
    final_position: _geometry_pb2.Position
    error_reason: str
    def __init__(self, completed: _Optional[bool] = ..., completed_legs: _Optional[int] = ..., final_position: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., error_reason: _Optional[str] = ...) -> None: ...
