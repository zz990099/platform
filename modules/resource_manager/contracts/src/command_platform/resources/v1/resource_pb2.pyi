from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ResourceKey(_message.Message):
    __slots__ = ("site_id", "resource_id")
    SITE_ID_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    site_id: str
    resource_id: str
    def __init__(self, site_id: _Optional[str] = ..., resource_id: _Optional[str] = ...) -> None: ...

class Claim(_message.Message):
    __slots__ = ("resource", "task_id", "claim_id")
    RESOURCE_FIELD_NUMBER: _ClassVar[int]
    TASK_ID_FIELD_NUMBER: _ClassVar[int]
    CLAIM_ID_FIELD_NUMBER: _ClassVar[int]
    resource: ResourceKey
    task_id: str
    claim_id: str
    def __init__(self, resource: _Optional[_Union[ResourceKey, _Mapping]] = ..., task_id: _Optional[str] = ..., claim_id: _Optional[str] = ...) -> None: ...

class AcquireRequest(_message.Message):
    __slots__ = ("claim",)
    CLAIM_FIELD_NUMBER: _ClassVar[int]
    claim: Claim
    def __init__(self, claim: _Optional[_Union[Claim, _Mapping]] = ...) -> None: ...

class ReleaseRequest(_message.Message):
    __slots__ = ("claim",)
    CLAIM_FIELD_NUMBER: _ClassVar[int]
    claim: Claim
    def __init__(self, claim: _Optional[_Union[Claim, _Mapping]] = ...) -> None: ...

class WithdrawRequest(_message.Message):
    __slots__ = ("claim",)
    CLAIM_FIELD_NUMBER: _ClassVar[int]
    claim: Claim
    def __init__(self, claim: _Optional[_Union[Claim, _Mapping]] = ...) -> None: ...

class GetRequest(_message.Message):
    __slots__ = ("resource", "claim")
    RESOURCE_FIELD_NUMBER: _ClassVar[int]
    CLAIM_FIELD_NUMBER: _ClassVar[int]
    resource: ResourceKey
    claim: Claim
    def __init__(self, resource: _Optional[_Union[ResourceKey, _Mapping]] = ..., claim: _Optional[_Union[Claim, _Mapping]] = ...) -> None: ...

class AcquireResponse(_message.Message):
    __slots__ = ("status",)
    class Status(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATUS_UNSPECIFIED: _ClassVar[AcquireResponse.Status]
        STATUS_GRANTED: _ClassVar[AcquireResponse.Status]
        STATUS_BUSY: _ClassVar[AcquireResponse.Status]
        STATUS_CLOSED: _ClassVar[AcquireResponse.Status]
    STATUS_UNSPECIFIED: AcquireResponse.Status
    STATUS_GRANTED: AcquireResponse.Status
    STATUS_BUSY: AcquireResponse.Status
    STATUS_CLOSED: AcquireResponse.Status
    STATUS_FIELD_NUMBER: _ClassVar[int]
    status: AcquireResponse.Status
    def __init__(self, status: _Optional[_Union[AcquireResponse.Status, str]] = ...) -> None: ...

class ReleaseResponse(_message.Message):
    __slots__ = ("status",)
    class Status(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATUS_UNSPECIFIED: _ClassVar[ReleaseResponse.Status]
        STATUS_RELEASED: _ClassVar[ReleaseResponse.Status]
        STATUS_MISMATCH: _ClassVar[ReleaseResponse.Status]
    STATUS_UNSPECIFIED: ReleaseResponse.Status
    STATUS_RELEASED: ReleaseResponse.Status
    STATUS_MISMATCH: ReleaseResponse.Status
    STATUS_FIELD_NUMBER: _ClassVar[int]
    status: ReleaseResponse.Status
    def __init__(self, status: _Optional[_Union[ReleaseResponse.Status, str]] = ...) -> None: ...

class WithdrawResponse(_message.Message):
    __slots__ = ("status",)
    class Status(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATUS_UNSPECIFIED: _ClassVar[WithdrawResponse.Status]
        STATUS_CLOSED: _ClassVar[WithdrawResponse.Status]
    STATUS_UNSPECIFIED: WithdrawResponse.Status
    STATUS_CLOSED: WithdrawResponse.Status
    STATUS_FIELD_NUMBER: _ClassVar[int]
    status: WithdrawResponse.Status
    def __init__(self, status: _Optional[_Union[WithdrawResponse.Status, str]] = ...) -> None: ...

class GetResponse(_message.Message):
    __slots__ = ("status", "owner_task_id", "ref_count")
    class Status(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATUS_UNSPECIFIED: _ClassVar[GetResponse.Status]
        STATUS_FREE: _ClassVar[GetResponse.Status]
        STATUS_OCCUPIED: _ClassVar[GetResponse.Status]
        STATUS_GRANTED: _ClassVar[GetResponse.Status]
        STATUS_BUSY: _ClassVar[GetResponse.Status]
        STATUS_CLOSED: _ClassVar[GetResponse.Status]
        STATUS_NOT_FOUND: _ClassVar[GetResponse.Status]
    STATUS_UNSPECIFIED: GetResponse.Status
    STATUS_FREE: GetResponse.Status
    STATUS_OCCUPIED: GetResponse.Status
    STATUS_GRANTED: GetResponse.Status
    STATUS_BUSY: GetResponse.Status
    STATUS_CLOSED: GetResponse.Status
    STATUS_NOT_FOUND: GetResponse.Status
    STATUS_FIELD_NUMBER: _ClassVar[int]
    OWNER_TASK_ID_FIELD_NUMBER: _ClassVar[int]
    REF_COUNT_FIELD_NUMBER: _ClassVar[int]
    status: GetResponse.Status
    owner_task_id: str
    ref_count: int
    def __init__(self, status: _Optional[_Union[GetResponse.Status, str]] = ..., owner_task_id: _Optional[str] = ..., ref_count: _Optional[int] = ...) -> None: ...
