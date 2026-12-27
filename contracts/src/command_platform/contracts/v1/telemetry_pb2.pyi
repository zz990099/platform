from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class Telemetry(_message.Message):
    __slots__ = ("source_id", "value", "sequence")
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    source_id: str
    value: float
    sequence: int
    def __init__(self, source_id: _Optional[str] = ..., value: _Optional[float] = ..., sequence: _Optional[int] = ...) -> None: ...
