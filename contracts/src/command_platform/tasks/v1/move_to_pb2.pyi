from command_platform.common.v1 import geometry_pb2 as _geometry_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class MoveToParams(_message.Message):
    __slots__ = ("device_id", "target", "speed_mps")
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    SPEED_MPS_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    target: _geometry_pb2.Position
    speed_mps: float
    def __init__(self, device_id: _Optional[str] = ..., target: _Optional[_Union[_geometry_pb2.Position, _Mapping]] = ..., speed_mps: _Optional[float] = ...) -> None: ...
