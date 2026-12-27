from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class MockDiagnostics(_message.Message):
    __slots__ = ("device_id", "message")
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    message: str
    def __init__(self, device_id: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...
