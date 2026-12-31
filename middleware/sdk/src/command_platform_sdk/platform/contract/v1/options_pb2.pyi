from google.protobuf import descriptor_pb2 as _descriptor_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor
ACTION_FIELD_NUMBER: _ClassVar[int]
action: _descriptor.FieldDescriptor

class ActionMethodOptions(_message.Message):
    __slots__ = ("feedback_type",)
    FEEDBACK_TYPE_FIELD_NUMBER: _ClassVar[int]
    feedback_type: str
    def __init__(self, feedback_type: _Optional[str] = ...) -> None: ...
