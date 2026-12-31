"""Strict browser-facing JSON models for Web Gateway HTTP and WebSocket payloads."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from command_platform.common.v1 import geometry_pb2
from web_gateway.values import (
    canonical_utc_rfc3339,
    canonical_uuid,
    normalize_quaternion_message,
    validate_identifier,
    validate_revision,
)

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]


def _require_non_empty(value: str) -> str:
    if not value.strip():
        raise ValueError("must be a non-empty string")
    return value


NonEmptyString = Annotated[str, AfterValidator(_require_non_empty)]
IdentifierString = Annotated[str, AfterValidator(validate_identifier)]
UtcTimestamp = Annotated[str, AfterValidator(canonical_utc_rfc3339)]
RevisionString = Annotated[str, AfterValidator(validate_revision)]
RequestIdString = Annotated[str, AfterValidator(canonical_uuid)]


class StrictJsonModel(BaseModel):
    """Base model rejecting extra fields, coercion, and non-finite numbers."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
    )


class ErrorDetail(StrictJsonModel):
    """One structured error attached to a partial HTTP or WebSocket response."""

    code: IdentifierString
    message: NonEmptyString
    field: IdentifierString | None = None


class PayloadErrorDetail(StrictJsonModel):
    """Readable diagnostic for a business payload that could not be unpacked."""

    code: IdentifierString
    message: NonEmptyString
    type_name: NonEmptyString | None = None


class ErrorResponse(StrictJsonModel):
    """Common HTTP error body."""

    code: IdentifierString
    message: NonEmptyString
    field: IdentifierString | None = None


class Vector3Json(StrictJsonModel):
    """Finite three-dimensional vector in meters."""

    x: float
    y: float
    z: float


class QuaternionJson(StrictJsonModel):
    """Canonical unit quaternion in xyzw order."""

    x: float
    y: float
    z: float
    w: float

    @model_validator(mode="after")
    def _canonicalize(self) -> Self:
        try:
            normalized = normalize_quaternion_message(
                geometry_pb2.Quaternion(x=self.x, y=self.y, z=self.z, w=self.w)
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        self.x = normalized.x
        self.y = normalized.y
        self.z = normalized.z
        self.w = normalized.w
        return self


class LocalPositionJson(StrictJsonModel):
    """Position in one explicitly named local frame."""

    frame_id: IdentifierString
    x: float
    y: float
    z: float


class GeoPositionJson(StrictJsonModel):
    """WGS84 geodetic position."""

    latitude: float
    longitude: float
    altitude: float


class PositionLocalJson(StrictJsonModel):
    """The local branch of the public Position oneof."""

    local: LocalPositionJson


class PositionGeoJson(StrictJsonModel):
    """The geo branch of the public Position oneof."""

    geo: GeoPositionJson


type PositionJson = PositionLocalJson | PositionGeoJson


class PoseJson(StrictJsonModel):
    """Pose preserving absent, valid, and invalid orientation states."""

    position: PositionJson
    orientation: QuaternionJson | None = None
    orientation_error: ErrorDetail | None = None

    @model_validator(mode="after")
    def _validate_orientation(self) -> Self:
        if self.orientation is not None and self.orientation_error is not None:
            raise ValueError("orientation and orientation_error cannot both be set")
        return self


class DeviceStateJson(StrictJsonModel):
    """One raw device state snapshot with optional fields preserved."""

    device_id: IdentifierString
    connected: bool
    observed_at: UtcTimestamp | None = None
    pose: PoseJson | None = None
    battery_percent: float | None = None


type ResourceStatus = Literal["FREE", "OCCUPIED", "UNKNOWN"]


class ResourceJson(StrictJsonModel):
    """Read-only resource summary; only the resource service may confirm FREE."""

    status: ResourceStatus
    owner_task_id: IdentifierString | None = None
    ref_count: int | None = None

    @model_validator(mode="after")
    def _validate_summary_fields(self) -> Self:
        has_owner = self.owner_task_id is not None
        has_count = self.ref_count is not None
        if self.status == "OCCUPIED":
            if has_owner != has_count:
                raise ValueError("owner_task_id and ref_count must be present together")
            if has_count and (self.ref_count is None or self.ref_count <= 0):
                raise ValueError("ref_count must be positive")
            return self
        if has_owner or has_count:
            raise ValueError(f"{self.status} resource summary cannot include occupancy details")
        return self


class DeviceJson(StrictJsonModel):
    """Device description, optional raw state, and read-only resource summary."""

    device_id: IdentifierString
    name: str
    device_type: str
    adapter_name: str
    supported_actions: list[IdentifierString]
    supported_services: list[IdentifierString]
    supported_events: list[IdentifierString]
    state: DeviceStateJson | None = None
    state_error: ErrorDetail | None = None
    resource: ResourceJson
    resource_error: ErrorDetail | None = None


class DevicesResponse(StrictJsonModel):
    """Response body for GET /api/v1/devices."""

    devices: list[DeviceJson]


type TaskStatusName = Literal[
    "PENDING",
    "RUNNING",
    "CANCELING",
    "SUCCEEDED",
    "FAILED",
    "CANCELED",
    "UNKNOWN",
]


class TaskSummaryJson(StrictJsonModel):
    """Browser representation of TaskSummary with large revision preserved as a string."""

    task_id: IdentifierString
    task_type: IdentifierString
    status: TaskStatusName
    revision: RevisionString
    reason: NonEmptyString | None = None
    feedback: JsonObject | None = None
    feedback_error: PayloadErrorDetail | None = None
    created_at: UtcTimestamp | None = None
    started_at: UtcTimestamp | None = None
    finished_at: UtcTimestamp | None = None

    @model_validator(mode="after")
    def _validate_feedback(self) -> Self:
        if self.feedback is not None and self.feedback_error is not None:
            raise ValueError("feedback and feedback_error cannot both be set")
        return self


class TaskInfoJson(StrictJsonModel):
    """Browser representation of TaskInfo with field-level payload diagnostics."""

    summary: TaskSummaryJson
    params: JsonObject | None = None
    params_error: PayloadErrorDetail | None = None
    result: JsonObject | None = None
    result_error: PayloadErrorDetail | None = None

    @model_validator(mode="after")
    def _validate_payload_pairs(self) -> Self:
        if self.params is not None and self.params_error is not None:
            raise ValueError("params and params_error cannot both be set")
        if self.result is not None and self.result_error is not None:
            raise ValueError("result and result_error cannot both be set")
        return self


class TaskTypeJson(StrictJsonModel):
    """Browser representation of one registered task type."""

    task_type: IdentifierString
    display_name: NonEmptyString
    description: str
    params_type: str
    feedback_type: str
    result_type: str


class TaskTypesResponse(StrictJsonModel):
    """Response body for GET /api/v1/task-types."""

    types: list[TaskTypeJson]


class TaskListResponse(StrictJsonModel):
    """Response body for GET /api/v1/tasks."""

    tasks: list[TaskSummaryJson]


class SubmitTaskRequestJson(StrictJsonModel):
    """Strict browser task intent containing only business JSON."""

    request_id: RequestIdString
    task_type: IdentifierString
    params: JsonObject


class ReadyData(StrictJsonModel):
    """Empty payload for the WebSocket ready frame."""


class ReadyEvent(StrictJsonModel):
    """WebSocket control frame confirming the broadcast channel is ready."""

    type: Literal["ready"]
    data: ReadyData


class DeviceStateEvent(StrictJsonModel):
    """WebSocket device-state event."""

    type: Literal["device.state"]
    data: DeviceStateJson


class TaskStateEvent(StrictJsonModel):
    """WebSocket task-summary event."""

    type: Literal["task.state"]
    data: TaskSummaryJson


type GatewayEvent = Annotated[
    ReadyEvent | DeviceStateEvent | TaskStateEvent,
    Field(discriminator="type"),
]


class TransformJson(StrictJsonModel):
    """One normalized parent-to-child rigid transform using xyzw quaternion order."""

    parent: IdentifierString
    child: IdentifierString
    translation: Vector3Json
    rotation: QuaternionJson


class FramesResponse(StrictJsonModel):
    """Canonical GET /api/v1/frames response generated from the static FrameGraph."""

    default_frame: IdentifierString
    transforms: list[TransformJson]


__all__ = [
    "DeviceJson",
    "DeviceStateEvent",
    "DeviceStateJson",
    "DevicesResponse",
    "ErrorDetail",
    "ErrorResponse",
    "FramesResponse",
    "GatewayEvent",
    "GeoPositionJson",
    "IdentifierString",
    "JsonObject",
    "JsonValue",
    "LocalPositionJson",
    "NonEmptyString",
    "PayloadErrorDetail",
    "PoseJson",
    "PositionGeoJson",
    "PositionJson",
    "PositionLocalJson",
    "QuaternionJson",
    "ReadyData",
    "ReadyEvent",
    "RequestIdString",
    "ResourceJson",
    "ResourceStatus",
    "RevisionString",
    "StrictJsonModel",
    "SubmitTaskRequestJson",
    "TaskInfoJson",
    "TaskListResponse",
    "TaskStateEvent",
    "TaskStatusName",
    "TaskSummaryJson",
    "TaskTypeJson",
    "TaskTypesResponse",
    "TransformJson",
    "UtcTimestamp",
    "Vector3Json",
]
