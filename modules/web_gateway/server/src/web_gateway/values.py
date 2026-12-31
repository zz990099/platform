"""Strict scalar validation shared by Web Gateway models and message codecs."""

from __future__ import annotations

import calendar
import math
import re
from datetime import UTC, datetime
from uuid import UUID

from google.protobuf import timestamp_pb2

from command_platform.common.v1 import geometry_pb2
from command_platform_spatial import (
    FrameGraph,
    InvalidFrameIdError,
    InvalidQuaternionError,
)
from command_platform_spatial import validate_frame_id as command_validate_frame_id

UINT32_MAX = 2**32 - 1
UINT64_MAX = 2**64 - 1
_MIN_TIMESTAMP_SECONDS = -62_135_596_800
_MAX_TIMESTAMP_SECONDS = 253_402_300_799
_REVISION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)$")
_RFC3339_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?(Z|\+00:00)$"
)
_QUATERNION_GRAPH = FrameGraph.from_mapping(
    {"default_frame": "__web_gateway_quaternion__", "transforms": []}
)


def require_finite_float(value: object, *, label: str) -> float:
    """Require a finite non-boolean numeric scalar and normalize negative zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return 0.0 if number == 0.0 else number


def validate_identifier(value: str) -> str:
    """Require a non-empty identifier without surrounding whitespace."""
    if not value or value != value.strip():
        raise ValueError("identifier must be non-empty and have no surrounding whitespace")
    return value


def validate_frame_id(value: str) -> str:
    """Validate a frame identifier through the shared spatial utility."""
    try:
        return command_validate_frame_id(value)
    except InvalidFrameIdError as exc:
        raise ValueError(str(exc)) from None


def validate_revision(value: str) -> str:
    """Require one canonical unsigned 64-bit decimal revision string."""
    if _REVISION_PATTERN.fullmatch(value) is None:
        raise ValueError("revision must be a canonical unsigned decimal string")
    if int(value) > UINT64_MAX:
        raise ValueError("revision must fit in uint64")
    return value


def canonical_uuid(value: str) -> str:
    """Require a canonical lowercase hyphenated UUID string."""
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("must be a canonical UUID string") from None
    canonical = str(parsed)
    if canonical != value:
        raise ValueError("must be a canonical lowercase UUID string")
    return canonical


def canonical_utc_rfc3339(value: str) -> str:
    """Validate one UTC RFC 3339 timestamp and return its canonical Z form."""
    match = _RFC3339_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError("timestamp must be UTC RFC 3339")
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    try:
        datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError as exc:
        raise ValueError(f"timestamp is invalid: {exc}") from None
    fraction = match.group(7) or ""
    suffix = f".{fraction.rstrip('0')}" if fraction.rstrip("0") else ""
    return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}{suffix}Z"


def timestamp_to_rfc3339(value: timestamp_pb2.Timestamp) -> str:
    """Convert one Protobuf Timestamp into canonical UTC RFC 3339."""
    if (
        value.seconds < _MIN_TIMESTAMP_SECONDS
        or value.seconds > _MAX_TIMESTAMP_SECONDS
        or value.nanos < 0
        or value.nanos >= 1_000_000_000
    ):
        raise ValueError("timestamp is outside the RFC 3339 range")
    moment = datetime.fromtimestamp(value.seconds, UTC)
    base = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if value.nanos == 0:
        return f"{base}Z"
    fraction = f"{value.nanos:09d}".rstrip("0")
    return f"{base}.{fraction}Z"


def rfc3339_to_timestamp(value: str) -> timestamp_pb2.Timestamp:
    """Parse one UTC RFC 3339 timestamp into a Protobuf Timestamp."""
    canonical = canonical_utc_rfc3339(value)
    date_part, time_part = canonical[:-1].split("T", 1)
    seconds_part, separator, fraction = time_part.partition(".")
    parsed = datetime.strptime(f"{date_part}T{seconds_part}", "%Y-%m-%dT%H:%M:%S")
    nanos = int(fraction.ljust(9, "0")) if separator else 0
    return timestamp_pb2.Timestamp(
        seconds=calendar.timegm(parsed.timetuple()),
        nanos=nanos,
    )


def format_revision(value: int) -> str:
    """Render a Protobuf uint64 revision as a decimal string."""
    if not 0 <= value <= UINT64_MAX:
        raise ValueError("revision must fit in uint64")
    return str(value)


def normalize_quaternion_message(
    value: geometry_pb2.Quaternion,
) -> geometry_pb2.Quaternion:
    """Validate and canonicalize one geometry quaternion through FrameGraph."""
    try:
        return _QUATERNION_GRAPH.normalize_quaternion(value)
    except InvalidQuaternionError as exc:
        raise ValueError(str(exc)) from None


__all__ = [
    "UINT32_MAX",
    "UINT64_MAX",
    "canonical_utc_rfc3339",
    "canonical_uuid",
    "format_revision",
    "normalize_quaternion_message",
    "require_finite_float",
    "rfc3339_to_timestamp",
    "timestamp_to_rfc3339",
    "validate_frame_id",
    "validate_identifier",
    "validate_revision",
]
