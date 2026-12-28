"""Strict browser JSON model, presence, and shared fixture tests."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import TypeAdapter, ValidationError

from command_platform.common.v1 import geometry_pb2
from web_gateway.models import (
    DeviceJson,
    DevicesResponse,
    DeviceStateJson,
    ErrorDetail,
    ErrorResponse,
    FramesResponse,
    GatewayEvent,
    GeoPositionJson,
    LocalPositionJson,
    PayloadErrorDetail,
    PoseJson,
    PositionGeoJson,
    QuaternionJson,
    ResourceJson,
    SubmitTaskRequestJson,
    TaskInfoJson,
    TaskListResponse,
    TaskSummaryJson,
    TaskTypeJson,
    TaskTypesResponse,
)
from web_gateway.values import (
    UINT64_MAX,
    canonical_utc_rfc3339,
    canonical_uuid,
    format_revision,
    normalize_quaternion_message,
    require_finite_float,
    rfc3339_to_timestamp,
    timestamp_to_rfc3339,
    validate_frame_id,
    validate_identifier,
    validate_revision,
)

ROOT = Path(__file__).resolve().parents[2]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"

pytestmark = pytest.mark.unit


def _load_json(name: str) -> Any:
    return json.loads((WEB_FIXTURES / name).read_text(encoding="utf-8"))


def _local_position(frame_id: str = "map2") -> dict[str, object]:
    return {
        "frame_id": frame_id,
        "x": 0.0,
        "y": 0.0,
        "z": 0.0,
    }


def test_shared_web_fixtures_validate_and_round_trip() -> None:
    """P6-01: all deterministic HTTP and WebSocket samples match strict models."""
    frames = _load_json("frames.json")
    assert (
        FramesResponse.model_validate(frames).model_dump(mode="json", exclude_none=True) == frames
    )

    devices = _load_json("devices.json")
    list_response = cast(dict[str, object], devices["list_response"])
    assert (
        DevicesResponse.model_validate(list_response).model_dump(mode="json", exclude_none=True)
        == list_response
    )
    details = cast(dict[str, object], devices["detail_responses"])
    for detail in details.values():
        parsed_detail = DeviceJson.model_validate(detail)
        assert parsed_detail.model_dump(mode="json", exclude_none=True) == detail

    tasks = _load_json("tasks.json")
    for key in ("list_types_response",):
        expected = cast(dict[str, object], tasks[key])
        assert (
            TaskTypesResponse.model_validate(expected).model_dump(mode="json", exclude_none=True)
            == expected
        )
    submit = cast(dict[str, object], tasks["submit_request"])
    assert (
        SubmitTaskRequestJson.model_validate(submit).model_dump(mode="json", exclude_none=True)
        == submit
    )
    for key in (
        "pending_task_response",
        "running_task_response",
        "finished_task_response",
        "degraded_task_response",
    ):
        expected = cast(dict[str, object], tasks[key])
        assert (
            TaskInfoJson.model_validate(expected).model_dump(mode="json", exclude_none=True)
            == expected
        )
    list_tasks = cast(dict[str, object], tasks["list_response"])
    parsed_list = TaskListResponse.model_validate(list_tasks)
    assert parsed_list.model_dump(mode="json", exclude_none=True) == list_tasks
    revisions = {summary.revision for summary in parsed_list.tasks}
    assert revisions == {"9", "10", "9007199254740993"}
    assert parsed_list.tasks[2].feedback == {"remaining_distance_m": 0.0}

    events = cast(list[dict[str, object]], _load_json("events.json"))
    adapter = TypeAdapter(GatewayEvent)
    for event in events:
        parsed_event = adapter.validate_python(event)
        assert parsed_event.model_dump(mode="json", exclude_none=True) == event
    assert [event["type"] for event in events] == [
        "ready",
        "device.state",
        "task.state",
        "task.state",
        "task.state",
    ]


def test_models_preserve_zero_false_empty_arrays_and_presence() -> None:
    """P6-01: zeros, false, empty arrays, and orientation presence remain distinct."""
    pose = PoseJson.model_validate(
        {
            "position": {"local": _local_position("map3")},
        }
    )
    dump = pose.model_dump(mode="json", exclude_none=True)
    assert dump == {"position": {"local": _local_position("map3")}}
    assert "orientation" not in dump

    state = DeviceStateJson(
        device_id="DOG-001",
        connected=False,
        pose=pose,
        battery_percent=0.0,
    )
    state_dump = state.model_dump(mode="json", exclude_none=True)
    assert state_dump["connected"] is False
    assert state_dump["battery_percent"] == 0.0
    assert "orientation" not in cast(dict[str, object], state_dump["pose"])

    identity = QuaternionJson(x=0.0, y=0.0, z=0.0, w=-1.0)
    assert identity.model_dump() == {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}
    pose_with_orientation = PoseJson.model_validate(
        {
            "position": {"local": _local_position()},
            "orientation": identity.model_dump(),
        }
    )
    assert pose_with_orientation.model_dump(mode="json", exclude_none=True)["orientation"] == {
        "x": 0.0,
        "y": 0.0,
        "z": 0.0,
        "w": 1.0,
    }

    device = DeviceJson.model_validate(
        {
            "device_id": "DOG-001",
            "name": "simulated dog",
            "device_type": "dog",
            "adapter_name": "fleet_a",
            "supported_actions": [],
            "supported_services": [],
            "supported_events": [],
            "resource": {"status": "OCCUPIED"},
        }
    )
    device_dump = device.model_dump(mode="json", exclude_none=True)
    assert device_dump["supported_actions"] == []
    assert device_dump["resource"] == {"status": "OCCUPIED"}


def test_position_and_pose_require_exactly_one_branch() -> None:
    """P6-01: local and geo are exclusive oneof branches."""
    local_pose = PoseJson.model_validate({"position": {"local": _local_position()}})
    assert local_pose.position.__class__.__name__ == "PositionLocalJson"

    geo_pose = PoseJson.model_validate(
        {"position": {"geo": {"latitude": 31.0, "longitude": 121.0, "altitude": 0.0}}}
    )
    assert isinstance(geo_pose.position, PositionGeoJson)
    assert geo_pose.position.geo == GeoPositionJson(
        latitude=31.0,
        longitude=121.0,
        altitude=0.0,
    )

    both = {
        "position": {
            "local": _local_position(),
            "geo": {"latitude": 31.0, "longitude": 121.0, "altitude": 0.0},
        }
    }
    with pytest.raises(ValidationError):
        PoseJson.model_validate(both)
    with pytest.raises(ValidationError):
        PoseJson.model_validate({"position": {}})
    with pytest.raises(ValidationError):
        PoseJson.model_validate({"position": {"local": None}})


def test_scalar_validators_accept_canonical_and_reject_invalid_values() -> None:
    """P6-01: revision, UUID, time, identifier, and number validators are strict."""
    for revision in ("0", "9", "10", "9007199254740993", str(UINT64_MAX)):
        assert validate_revision(revision) == revision
    for revision in ("", "-1", "01", "1.0", " 1", str(UINT64_MAX + 1)):
        with pytest.raises(ValueError):
            validate_revision(revision)
    assert format_revision(2**53 + 1) == "9007199254740993"
    for invalid in (-1, UINT64_MAX + 1):
        with pytest.raises(ValueError, match="uint64"):
            format_revision(invalid)

    canonical = "f4a82459-82ec-49ee-80ca-3ccf7fa98e2e"
    assert canonical_uuid(canonical) == canonical
    for invalid_uuid in ("f4a82459", "F4A82459-82EC-49EE-80CA-3CCF7FA98E2E", "not-a-uuid"):
        with pytest.raises(ValueError, match="canonical"):
            canonical_uuid(invalid_uuid)

    assert canonical_utc_rfc3339("2026-12-26T10:00:00Z") == "2026-12-26T10:00:00Z"
    assert (
        canonical_utc_rfc3339("2026-12-26T10:00:00.123000000+00:00") == "2026-12-26T10:00:00.123Z"
    )
    for invalid_time, message in (
        ("2026-12-26T10:00:00", "UTC RFC 3339"),
        ("2026-12-26T10:00:00+08:00", "UTC RFC 3339"),
        ("2026-02-30T10:00:00Z", "timestamp is invalid"),
        ("2026-12-26T10:00:00.1234567890Z", "UTC RFC 3339"),
    ):
        with pytest.raises(ValueError, match=message):
            canonical_utc_rfc3339(invalid_time)

    parsed = rfc3339_to_timestamp("2026-12-26T10:00:00.000000123Z")
    assert parsed.nanos == 123
    assert timestamp_to_rfc3339(parsed) == "2026-12-26T10:00:00.000000123Z"
    assert timestamp_to_rfc3339(rfc3339_to_timestamp("2026-12-26T10:00:00Z")).endswith("Z")
    for seconds, nanos in ((300_000_000_000, 0), (0, 1_000_000_000)):
        with pytest.raises(ValueError, match="RFC 3339 range"):
            timestamp_to_rfc3339(cast(Any, type(parsed))(seconds=seconds, nanos=nanos))

    assert require_finite_float(0, label="value") == 0.0
    assert require_finite_float(-0.0, label="value") == 0.0
    assert require_finite_float(1.5, label="value") == 1.5
    for invalid_number in (True, "1", math.nan, math.inf):
        with pytest.raises(ValueError):
            require_finite_float(invalid_number, label="value")

    assert validate_identifier("UAV-001") == "UAV-001"
    for invalid_identifier in ("", " UAV-001", "UAV-001 "):
        with pytest.raises(ValueError):
            validate_identifier(invalid_identifier)
    assert validate_frame_id("map2") == "map2"
    with pytest.raises(ValueError):
        validate_frame_id("")


def test_quaternion_helpers_canonicalize_and_reject_invalid_values() -> None:
    """P6-01: q and -q agree, while zero, non-unit, and non-finite are rejected."""
    positive = geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=1.0)
    negative = geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=-1.0)
    assert normalize_quaternion_message(positive) == normalize_quaternion_message(negative)
    for raw, message in (
        (geometry_pb2.Quaternion(), "non-zero length"),
        (geometry_pb2.Quaternion(w=1.01), "exceeds unit tolerance"),
        (geometry_pb2.Quaternion(w=math.nan), "non-finite"),
    ):
        with pytest.raises(ValueError, match=message):
            normalize_quaternion_message(raw)
        with pytest.raises(ValidationError):
            QuaternionJson(x=raw.x, y=raw.y, z=raw.z, w=raw.w)


def test_models_reject_fixture_input_errors_and_invalid_field_shapes() -> None:
    """P6-01: top-level browser requests reject unknown, forged, and malformed fields."""
    invalid = _load_json("invalid-inputs.json")
    for case in cast(list[dict[str, object]], invalid["submit_request_cases"]):
        with pytest.raises(ValidationError):
            SubmitTaskRequestJson.model_validate(case["payload"])

    valid_summary = {
        "task_id": "008e305f-858a-40ff-97ca-367535e997e0",
        "task_type": "move_to",
        "status": "RUNNING",
        "revision": "10",
    }
    for patch, message in (
        ({"revision": 10}, "revision"),
        ({"revision": "010"}, "revision"),
        ({"revision": str(UINT64_MAX + 1)}, "revision"),
        ({"status": "TASK_STATUS_RUNNING"}, "status"),
        ({"task_id": ""}, "identifier"),
        ({"created_at": "2026-12-26T10:00:00"}, "timestamp"),
        ({"feedback": {"remaining_distance_m": math.nan}}, "finite"),
        ({"unexpected": True}, "Extra inputs"),
    ):
        candidate = {**valid_summary, **patch}
        with pytest.raises(ValidationError, match=message):
            TaskSummaryJson.model_validate(candidate)

    with pytest.raises(ValidationError):
        DeviceStateJson.model_validate(
            {
                "device_id": "UAV-001",
                "connected": 1,
            }
        )
    with pytest.raises(ValidationError):
        LocalPositionJson.model_validate(_local_position(""))
    with pytest.raises(ValidationError):
        FramesResponse.model_validate({"default_frame": "map1", "transforms": [], "extra": True})
    with pytest.raises(ValidationError):
        ErrorResponse(code=" ", message="bad")
    with pytest.raises(ValidationError):
        TaskTypeJson(
            task_type="move_to",
            display_name=" ",
            description="",
            params_type="",
            feedback_type="",
            result_type="",
        )
    with pytest.raises(ValidationError):
        TypeAdapter(GatewayEvent).validate_python({"type": "unknown", "data": {}})


def test_models_reject_conflicting_optional_payloads_and_resource_details() -> None:
    """P6-01: optional diagnostics cannot coexist with successful payloads."""
    error = ErrorDetail(code="INVALID_ORIENTATION", message="bad orientation")
    payload_error = PayloadErrorDetail(
        code="PAYLOAD_DECODE_FAILED",
        message="bad payload",
    )
    orientation = QuaternionJson(x=0.0, y=0.0, z=0.0, w=1.0)
    position = cast(Any, {"local": _local_position()})
    with pytest.raises(ValidationError, match="cannot both be set"):
        PoseJson(
            position=position,
            orientation=orientation,
            orientation_error=error,
        )

    summary = TaskSummaryJson.model_validate(
        {
            "task_id": "008e305f-858a-40ff-97ca-367535e997e0",
            "task_type": "move_to",
            "status": "RUNNING",
            "revision": "10",
        }
    )
    with pytest.raises(ValidationError, match="cannot both be set"):
        TaskSummaryJson(
            task_id=summary.task_id,
            task_type=summary.task_type,
            status=summary.status,
            revision=summary.revision,
            feedback={"remaining_distance_m": 1.0},
            feedback_error=payload_error,
        )
    with pytest.raises(ValidationError, match="cannot both be set"):
        TaskInfoJson(
            summary=summary,
            params={"device_id": "UAV-001"},
            params_error=payload_error,
        )
    with pytest.raises(ValidationError, match="cannot both be set"):
        TaskInfoJson(
            summary=summary,
            result={"remaining_distance_m": 0.0},
            result_error=payload_error,
        )

    for bad_resource in (
        {"status": "FREE", "owner_task_id": "task-1", "ref_count": 1},
        {"status": "UNKNOWN", "ref_count": 1},
        {"status": "OCCUPIED", "owner_task_id": "task-1"},
        {"status": "OCCUPIED", "owner_task_id": "task-1", "ref_count": 0},
        {"status": "OCCUPIED", "owner_task_id": " ", "ref_count": 1},
    ):
        with pytest.raises(ValidationError):
            ResourceJson.model_validate(bad_resource)

    occupied = ResourceJson(status="OCCUPIED")
    assert occupied.model_dump(mode="json", exclude_none=True) == {"status": "OCCUPIED"}
