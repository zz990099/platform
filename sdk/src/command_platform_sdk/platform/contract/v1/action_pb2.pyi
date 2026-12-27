from command_platform_sdk.platform.contract.v1 import error_pb2 as _error_pb2
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class GoalStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    GOAL_STATUS_UNSPECIFIED: _ClassVar[GoalStatus]
    GOAL_STATUS_ACCEPTED: _ClassVar[GoalStatus]
    GOAL_STATUS_EXECUTING: _ClassVar[GoalStatus]
    GOAL_STATUS_CANCELING: _ClassVar[GoalStatus]
    GOAL_STATUS_SUCCEEDED: _ClassVar[GoalStatus]
    GOAL_STATUS_CANCELED: _ClassVar[GoalStatus]
    GOAL_STATUS_ABORTED: _ClassVar[GoalStatus]

class SubmitDecision(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SUBMIT_DECISION_UNSPECIFIED: _ClassVar[SubmitDecision]
    SUBMIT_DECISION_ACCEPTED: _ClassVar[SubmitDecision]
    SUBMIT_DECISION_REJECTED: _ClassVar[SubmitDecision]
    SUBMIT_DECISION_BUSY: _ClassVar[SubmitDecision]
    SUBMIT_DECISION_GOAL_CONFLICT: _ClassVar[SubmitDecision]

class CancelDecision(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    CANCEL_DECISION_UNSPECIFIED: _ClassVar[CancelDecision]
    CANCEL_DECISION_ACCEPTED: _ClassVar[CancelDecision]
    CANCEL_DECISION_DENIED: _ClassVar[CancelDecision]
    CANCEL_DECISION_UNKNOWN_GOAL: _ClassVar[CancelDecision]
GOAL_STATUS_UNSPECIFIED: GoalStatus
GOAL_STATUS_ACCEPTED: GoalStatus
GOAL_STATUS_EXECUTING: GoalStatus
GOAL_STATUS_CANCELING: GoalStatus
GOAL_STATUS_SUCCEEDED: GoalStatus
GOAL_STATUS_CANCELED: GoalStatus
GOAL_STATUS_ABORTED: GoalStatus
SUBMIT_DECISION_UNSPECIFIED: SubmitDecision
SUBMIT_DECISION_ACCEPTED: SubmitDecision
SUBMIT_DECISION_REJECTED: SubmitDecision
SUBMIT_DECISION_BUSY: SubmitDecision
SUBMIT_DECISION_GOAL_CONFLICT: SubmitDecision
CANCEL_DECISION_UNSPECIFIED: CancelDecision
CANCEL_DECISION_ACCEPTED: CancelDecision
CANCEL_DECISION_DENIED: CancelDecision
CANCEL_DECISION_UNKNOWN_GOAL: CancelDecision

class SubmitRequest(_message.Message):
    __slots__ = ("goal_id", "contract", "payload")
    GOAL_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    goal_id: str
    contract: str
    payload: bytes
    def __init__(self, goal_id: _Optional[str] = ..., contract: _Optional[str] = ..., payload: _Optional[bytes] = ...) -> None: ...

class SubmitReply(_message.Message):
    __slots__ = ("decision", "reason")
    DECISION_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    decision: SubmitDecision
    reason: str
    def __init__(self, decision: _Optional[_Union[SubmitDecision, str]] = ..., reason: _Optional[str] = ...) -> None: ...

class CancelRequest(_message.Message):
    __slots__ = ("goal_id", "contract")
    GOAL_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_FIELD_NUMBER: _ClassVar[int]
    goal_id: str
    contract: str
    def __init__(self, goal_id: _Optional[str] = ..., contract: _Optional[str] = ...) -> None: ...

class CancelReply(_message.Message):
    __slots__ = ("decision", "reason")
    DECISION_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    decision: CancelDecision
    reason: str
    def __init__(self, decision: _Optional[_Union[CancelDecision, str]] = ..., reason: _Optional[str] = ...) -> None: ...

class GetResultRequest(_message.Message):
    __slots__ = ("goal_id", "contract")
    GOAL_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_FIELD_NUMBER: _ClassVar[int]
    goal_id: str
    contract: str
    def __init__(self, goal_id: _Optional[str] = ..., contract: _Optional[str] = ...) -> None: ...

class GoalResult(_message.Message):
    __slots__ = ("status", "reason", "stop_reason", "result")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    STOP_REASON_FIELD_NUMBER: _ClassVar[int]
    RESULT_FIELD_NUMBER: _ClassVar[int]
    status: GoalStatus
    reason: str
    stop_reason: str
    result: bytes
    def __init__(self, status: _Optional[_Union[GoalStatus, str]] = ..., reason: _Optional[str] = ..., stop_reason: _Optional[str] = ..., result: _Optional[bytes] = ...) -> None: ...

class GetResultReply(_message.Message):
    __slots__ = ("result", "error")
    RESULT_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    result: GoalResult
    error: _error_pb2.Error
    def __init__(self, result: _Optional[_Union[GoalResult, _Mapping]] = ..., error: _Optional[_Union[_error_pb2.Error, _Mapping]] = ...) -> None: ...

class FeedbackEvent(_message.Message):
    __slots__ = ("goal_id", "sequence", "payload")
    GOAL_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    goal_id: str
    sequence: int
    payload: bytes
    def __init__(self, goal_id: _Optional[str] = ..., sequence: _Optional[int] = ..., payload: _Optional[bytes] = ...) -> None: ...

class StatusEvent(_message.Message):
    __slots__ = ("goal_id", "status", "revision")
    GOAL_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    goal_id: str
    status: GoalStatus
    revision: int
    def __init__(self, goal_id: _Optional[str] = ..., status: _Optional[_Union[GoalStatus, str]] = ..., revision: _Optional[int] = ...) -> None: ...
