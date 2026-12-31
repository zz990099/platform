"""Strict Protobuf JSON codec, Any, and Web Gateway domain conversion tests."""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf import any_pb2, duration_pb2, timestamp_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_sdk.platform.contract.v1 import action_pb2
from web_gateway.codec import (
    CodecError,
    InvalidTaskParamsError,
    MessageCodec,
    MessageRegistry,
    TaskTypeCatalog,
    UnknownTaskTypeError,
    UnsupportedTaskTypeError,
    parse_json_document,
    parse_json_object,
    task_status_value,
)
from web_gateway.models import (
    ErrorDetail,
    GeoPositionJson,
    PositionGeoJson,
    PositionLocalJson,
    QuaternionJson,
    ResourceJson,
    SubmitTaskRequestJson,
)
from web_gateway.values import rfc3339_to_timestamp

ROOT = Path(__file__).resolve().parents[4]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"

pytestmark = pytest.mark.unit


def _load_json(name: str) -> Any:
    return json.loads((WEB_FIXTURES / name).read_text(encoding="utf-8"))


def _timestamp(text: str) -> timestamp_pb2.Timestamp:
    return rfc3339_to_timestamp(text)


def _pack_message(value: Any) -> any_pb2.Any:
    packed = any_pb2.Any()
    packed.Pack(value)
    return packed


def _move_to_params() -> move_to_pb2.MoveToParams:
    return move_to_pb2.MoveToParams(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )


def _task_type_infos() -> list[task_control_pb2.TaskTypeInfo]:
    tasks = _load_json("tasks.json")
    raw_types = cast(list[dict[str, Any]], tasks["list_types_response"]["types"])
    return [task_control_pb2.TaskTypeInfo(**raw) for raw in raw_types]


def _catalog(codec: MessageCodec) -> TaskTypeCatalog:
    return codec.task_type_catalog(_task_type_infos())


def _summary(
    *,
    task_id: str,
    status: task_pb2.TaskStatus,
    revision: int,
    created_at: str,
    started_at: str | None = None,
    finished_at: str | None = None,
    reason: str = "",
    feedback: Any | None = None,
) -> task_pb2.TaskSummary:
    summary = task_pb2.TaskSummary(
        task_id=task_id,
        task_type="move_to",
        status=status,
        revision=revision,
        reason=reason,
    )
    summary.created_at.CopyFrom(_timestamp(created_at))
    if started_at is not None:
        summary.started_at.CopyFrom(_timestamp(started_at))
    if finished_at is not None:
        summary.finished_at.CopyFrom(_timestamp(finished_at))
    if feedback is not None:
        summary.feedback.CopyFrom(feedback)
    return summary


def _device_info(
    *,
    device_id: str,
    name: str,
    device_type: str,
    supported_actions: list[str],
    supported_services: list[str],
    supported_events: list[str],
) -> device_pb2.DeviceInfo:
    return device_pb2.DeviceInfo(
        device_id=device_id,
        name=name,
        device_type=device_type,
        adapter_name="fleet_a",
        supported_actions=supported_actions,
        supported_services=supported_services,
        supported_events=supported_events,
    )


def _device_state(
    *,
    device_id: str,
    connected: bool,
    frame_id: str,
    x: float,
    y: float,
    z: float,
    orientation: tuple[float, float, float, float] | None,
    battery_percent: float,
    observed_at: str = "2026-12-26T10:00:00Z",
) -> device_pb2.DeviceState:
    state = device_pb2.DeviceState(
        device_id=device_id,
        connected=connected,
    )
    state.observed_at.CopyFrom(_timestamp(observed_at))
    state.pose.position.local.CopyFrom(geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z))
    if orientation is not None:
        state.pose.orientation.CopyFrom(
            geometry_pb2.Quaternion(
                x=orientation[0],
                y=orientation[1],
                z=orientation[2],
                w=orientation[3],
            )
        )
    state.battery_percent = battery_percent
    return state


def test_move_to_submit_request_matches_p5_generated_message() -> None:
    """P6-01: the fixed browser request encodes exactly to the P5-01 message."""
    codec = MessageCodec()
    tasks = _load_json("tasks.json")
    raw_request = cast(dict[str, Any], tasks["submit_request"])
    request = SubmitTaskRequestJson.model_validate(raw_request)
    actual = codec.encode_submit_request(request, _catalog(codec))

    expected = task_control_pb2.SubmitTaskRequest(
        request_id="f4a82459-82ec-49ee-80ca-3ccf7fa98e2e",
        task_type="move_to",
        params=_pack_message(_move_to_params()),
    )
    assert actual == expected
    assert actual.params.TypeName() == "command_platform.builtin_tasks.v1.MoveToParams"
    assert codec.decode_any(actual.params) == raw_request["params"]
    assert codec.message_to_json(_move_to_params()) == raw_request["params"]

    forbidden = {"task_header", "action_uid", "goal_id", "type_url", "@type"}

    def collect_keys(value: object) -> set[str]:
        if isinstance(value, dict):
            keys = {key for key in cast(dict[object, object], value) if isinstance(key, str)}
            for item in cast(dict[object, object], value).values():
                keys.update(collect_keys(item))
            return keys
        if isinstance(value, list):
            result: set[str] = set()
            for item in cast(list[object], value):
                result.update(collect_keys(item))
            return result
        return set()

    assert collect_keys(raw_request).isdisjoint(forbidden)


def test_submit_request_rejects_invalid_payloads_and_catalog_conditions() -> None:
    """P6-01: invalid params, unknown task types, and unusable registered types differ."""
    codec = MessageCodec()
    catalog = _catalog(codec)
    invalid = _load_json("invalid-inputs.json")
    for case in cast(list[dict[str, Any]], invalid["message_cases"]):
        request = SubmitTaskRequestJson.model_validate(
            {
                "request_id": "f4a82459-82ec-49ee-80ca-3ccf7fa98e2e",
                "task_type": case["task_type"],
                "params": case["params"],
            }
        )
        with pytest.raises(InvalidTaskParamsError) as exc_info:
            codec.encode_submit_request(request, catalog)
        assert exc_info.value.code == "INVALID_TASK_PARAMS"

    unknown_request = SubmitTaskRequestJson(
        request_id="f4a82459-82ec-49ee-80ca-3ccf7fa98e2e",
        task_type="missing",
        params={},
    )
    with pytest.raises(UnknownTaskTypeError) as unknown_exc:
        codec.encode_submit_request(unknown_request, catalog)
    assert unknown_exc.value.code == "UNKNOWN_TASK_TYPE"
    assert str(unknown_exc.value) == "task type 'missing' is not registered"

    for raw_type in cast(list[dict[str, Any]], invalid["task_type_cases"]):
        task_type = str(raw_type["task_type"])
        info = task_control_pb2.TaskTypeInfo(
            task_type=task_type,
            display_name=task_type,
            description="",
            params_type=str(raw_type["params_type"]),
            feedback_type="",
            result_type="",
        )
        unusable = codec.task_type_catalog([info])
        request = SubmitTaskRequestJson(
            request_id="f4a82459-82ec-49ee-80ca-3ccf7fa98e2e",
            task_type=task_type,
            params={},
        )
        with pytest.raises(UnsupportedTaskTypeError) as unsupported_exc:
            codec.encode_submit_request(request, unusable)
        assert unsupported_exc.value.code == "UNSUPPORTED_TASK_TYPE_PARAMS"

    with pytest.raises(CodecError, match="declared more than once") as duplicate_exc:
        codec.task_type_catalog([_task_type_infos()[0], _task_type_infos()[0]])
    assert duplicate_exc.value.code == "DUPLICATE_TASK_TYPE"
    with pytest.raises(CodecError, match="task_type") as invalid_type_exc:
        codec.task_type_catalog([task_control_pb2.TaskTypeInfo(task_type=" ")])
    assert invalid_type_exc.value.code == "INVALID_TASK_TYPE"

    original = _task_type_infos()[0]
    copied_catalog = codec.task_type_catalog([original])
    original.params_type = "mutated.Type"
    assert (
        copied_catalog.task_types[0].params_type == "command_platform.builtin_tasks.v1.MoveToParams"
    )


def test_strict_json_parsing_rejects_nonfinite_duplicates_and_non_objects() -> None:
    """P6-01: raw JSON parsing rejects non-finite numbers and duplicate keys."""
    invalid = _load_json("invalid-inputs.json")
    expected_messages = {
        "non_finite_number": "non-finite JSON number",
        "duplicate_key": "duplicate JSON key",
        "top_level_array": "must be an object",
    }
    for case in cast(list[dict[str, str]], invalid["json_document_cases"]):
        with pytest.raises(CodecError, match=expected_messages[case["name"]]):
            parse_json_object(case["text"])

    assert parse_json_document('{"items":[null,true,1,1.5,"x",{"empty":[]}]}') == {
        "items": [None, True, 1, 1.5, "x", {"empty": []}]
    }
    with pytest.raises(CodecError, match="invalid JSON"):
        parse_json_document("{")
    with pytest.raises(CodecError, match="must be finite"):
        parse_json_document("1e400")


def test_any_pack_unpack_success_and_readable_diagnostics() -> None:
    """P6-01: Any uses official Pack/Unpack with stable per-field diagnostics."""
    codec = MessageCodec()
    params = _move_to_params()
    feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=0.0)
    result = navigation_pb2.NavigateResult(
        final_position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        remaining_distance_m=0.0,
    )
    assert codec.decode_any(_pack_message(params)) == codec.message_to_json(params)
    assert codec.decode_any(_pack_message(feedback)) == {"remaining_distance_m": 0.0}
    assert codec.decode_any(_pack_message(result))["remaining_distance_m"] == 0.0

    with pytest.raises(CodecError, match="no type URL") as missing:
        codec.decode_any(any_pb2.Any())
    assert missing.value.code == "PAYLOAD_TYPE_MISSING"

    with pytest.raises(CodecError, match="not installed") as unavailable:
        codec.decode_any(any_pb2.Any(type_url="type.googleapis.com/example.v1.FuturePayload"))
    assert unavailable.value.code == "PAYLOAD_TYPE_UNAVAILABLE"

    malformed = any_pb2.Any(
        type_url="type.googleapis.com/command_platform.builtin_tasks.v1.MoveToParams",
        value=b"\xff",
    )
    with pytest.raises(CodecError, match="bytes could not be decoded") as bad_bytes:
        codec.decode_any(malformed)
    assert bad_bytes.value.code == "PAYLOAD_DECODE_FAILED"

    nonfinite = _pack_message(navigation_pb2.NavigateFeedback(remaining_distance_m=math.nan))
    with pytest.raises(CodecError, match="finite") as nonfinite_exc:
        codec.decode_any(nonfinite)
    assert nonfinite_exc.value.code == "PAYLOAD_DECODE_FAILED"


def test_message_registry_is_fixed_and_rejects_duplicates() -> None:
    """P6-01: only explicitly installed business payload classes are resolvable."""
    registry = MessageRegistry()
    for full_name in (
        "command_platform.builtin_tasks.v1.MoveToParams",
        "command_platform.devices.v1.NavigateFeedback",
        "command_platform.devices.v1.NavigateResult",
    ):
        assert registry.resolve(full_name) is not None
    assert registry.resolve("command_platform.devices.v1.NavigateGoal") is None

    with pytest.raises(ValueError, match="duplicate registered message type"):
        MessageRegistry(
            [
                move_to_pb2.MoveToParams,
                move_to_pb2.MoveToParams,
            ]
        )
    codec = MessageCodec(registry=registry)
    assert codec.registry is registry


def test_generic_message_codec_preserves_scalars_presence_and_arrays() -> None:
    """P6-01: descriptor-driven JSON preserves zeros, false, arrays, and timestamps."""
    codec = MessageCodec()
    state = device_pb2.DeviceState(device_id="UAV-001", connected=False)
    state.observed_at.CopyFrom(_timestamp("2026-12-26T10:00:00.000000123Z"))
    state.pose.position.local.CopyFrom(
        geometry_pb2.LocalPosition(frame_id="map2", x=0.0, y=5.0, z=0.0)
    )
    state.pose.orientation.w = 1.0
    state.battery_percent = 0.0
    encoded_state = codec.message_to_json(state)
    assert encoded_state == {
        "device_id": "UAV-001",
        "connected": False,
        "observed_at": "2026-12-26T10:00:00.000000123Z",
        "pose": {
            "position": {"local": {"frame_id": "map2", "x": 0.0, "y": 5.0, "z": 0.0}},
            "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
        "battery_percent": 0.0,
    }
    assert codec.message_from_json(device_pb2.DeviceState, encoded_state) == state

    minimal_state = device_pb2.DeviceState(device_id="DOG-001", connected=False)
    minimal_encoded = codec.message_to_json(minimal_state)
    assert minimal_encoded == {"device_id": "DOG-001", "connected": False}
    assert codec.message_from_json(device_pb2.DeviceState, minimal_encoded) == minimal_state

    info = device_pb2.DeviceInfo(
        device_id="DOG-001",
        name="dog",
        device_type="dog",
        adapter_name="fleet_a",
        supported_services=["navigation/get_limits"],
    )
    info_encoded = codec.message_to_json(info)
    assert info_encoded["supported_actions"] == []
    assert info_encoded["supported_events"] == []
    assert codec.message_from_json(device_pb2.DeviceInfo, info_encoded) == info

    reply = device_pb2.ListDevicesReply()
    reply.devices.add().CopyFrom(info)
    reply_encoded = codec.message_to_json(reply)
    assert len(cast(list[object], reply_encoded["devices"])) == 1
    assert codec.message_from_json(device_pb2.ListDevicesReply, reply_encoded) == reply


def test_generic_codec_handles_64_bit_enums_bytes_and_strict_input_errors() -> None:
    """P6-01: strict descriptors reject wrong types, unknown fields, and forged Any."""
    codec = MessageCodec()
    summary = codec.message_from_json(
        task_pb2.TaskSummary,
        {
            "task_id": "task-1",
            "task_type": "move_to",
            "status": "RUNNING",
            "revision": "9007199254740993",
            "reason": "MOVING",
            "created_at": "2026-12-26T10:00:00Z",
        },
    )
    assert summary.status == task_pb2.TASK_STATUS_RUNNING
    assert summary.revision == 9007199254740993
    summary_json = codec.message_to_json(summary)
    assert summary_json["revision"] == "9007199254740993"
    assert summary_json["status"] == "RUNNING"
    assert summary_json["created_at"] == "2026-12-26T10:00:00Z"
    with pytest.raises(CodecError, match="unknown enum value") as unknown_enum:
        codec.message_to_json(task_pb2.TaskSummary(status=cast(Any, 99)))
    assert unknown_enum.value.code == "INVALID_MESSAGE_VALUE"

    with pytest.raises(CodecError, match="domain-specific Any"):
        codec.message_to_json(
            task_pb2.TaskSummary(
                task_id="task-1",
                task_type="move_to",
                feedback=_pack_message(navigation_pb2.NavigateFeedback(remaining_distance_m=1.0)),
            )
        )

    list_request = codec.message_from_json(
        task_control_pb2.ListTasksRequest,
        {"status": "CANCELING", "task_type": "move_to", "limit": 5},
    )
    assert list_request.status == task_pb2.TASK_STATUS_CANCELING
    assert list_request.limit == 5
    empty_list_request = codec.message_from_json(task_control_pb2.ListTasksRequest, {})
    assert codec.message_to_json(empty_list_request) == {"limit": 0}

    request_action = action_pb2.SubmitRequest(
        goal_id="goal-1",
        contract="contract",
        payload=b"payload",
    )
    action_json = codec.message_to_json(request_action)
    assert action_json["payload"] == base64.b64encode(b"payload").decode("ascii")
    assert codec.message_from_json(action_pb2.SubmitRequest, action_json) == request_action

    duration = codec.message_from_json(
        duration_pb2.Duration,
        {"seconds": "5", "nanos": 1},
    )
    assert duration.seconds == 5
    assert codec.message_to_json(duration) == {"seconds": "5", "nanos": 1}
    assert codec.message_from_json(duration_pb2.Duration, {"seconds": 5}) == (
        duration_pb2.Duration(seconds=5)
    )

    invalid_payloads: list[tuple[type[object], Mapping[str, object], str]] = [
        (move_to_pb2.MoveToParams, {"unknown": 1}, "unknown fields"),
        (move_to_pb2.MoveToParams, {"target": 1}, "must be an object"),
        (move_to_pb2.MoveToParams, {"speed_mps": math.nan}, "finite"),
        (
            move_to_pb2.MoveToParams,
            {"target": {"local": {"frame_id": "", "x": 0.0, "y": 0.0, "z": 0.0}}},
            "frame identifier",
        ),
        (device_pb2.DeviceState, {"connected": "false"}, "must be a boolean"),
        (device_pb2.DeviceInfo, {"name": 1}, "must be a string"),
        (device_pb2.ListDevicesReply, {"devices": {}}, "must be an array"),
        (device_pb2.ListDevicesReply, {"devices": [1]}, "items must be objects"),
        (task_control_pb2.ListTasksRequest, {"status": 1}, "business enum name"),
        (task_control_pb2.ListTasksRequest, {"status": "BOGUS"}, "unknown enum value"),
        (task_control_pb2.ListTasksRequest, {"limit": -1}, "integer range"),
        (action_pb2.SubmitRequest, {"payload": "***"}, "valid base64"),
        (action_pb2.SubmitRequest, {"payload": 1}, "base64 string"),
        (duration_pb2.Duration, {"seconds": "05"}, "canonical decimal string"),
        (duration_pb2.Duration, {"seconds": True}, "must be an integer"),
        (duration_pb2.Duration, {"seconds": 1.5}, "must be an integer"),
        (duration_pb2.Duration, {"seconds": 2**70}, "integer range"),
        (device_pb2.DeviceState, {"observed_at": 1}, "RFC 3339 string"),
        (device_pb2.DeviceState, {"observed_at": "bad"}, "RFC 3339"),
    ]
    for message_type, payload, message in invalid_payloads:
        with pytest.raises(CodecError, match=message):
            codec.message_from_json(
                cast(type[Any], message_type),
                payload,
            )

    with pytest.raises(CodecError, match="keys must be strings"):
        codec.message_from_json(
            move_to_pb2.MoveToParams,
            cast(Mapping[str, object], {1: "bad"}),
        )
    with pytest.raises(CodecError, match="cannot be supplied by a browser") as any_error:
        codec.message_from_json(
            task_pb2.TaskInfo,
            {"summary": {}, "params": {}},
        )
    assert any_error.value.code == "FORBIDDEN_MESSAGE_FIELD"


def test_device_state_encoding_preserves_orientation_semantics_and_failures() -> None:
    """G05: absent, identity, invalid, and geo poses remain distinguishable."""
    codec = MessageCodec()
    minimal = codec.encode_device_state(
        device_pb2.DeviceState(device_id="EMPTY-001", connected=False)
    )
    assert minimal.pose is None
    assert minimal.model_dump(mode="json", exclude_none=True) == {
        "device_id": "EMPTY-001",
        "connected": False,
    }

    base = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    base.observed_at.CopyFrom(_timestamp("2026-12-26T10:00:00Z"))
    base.pose.position.local.CopyFrom(
        geometry_pb2.LocalPosition(frame_id="map2", x=0.0, y=0.0, z=0.0)
    )
    base.battery_percent = 0.0

    missing = codec.encode_device_state(base)
    assert missing.pose is not None
    assert missing.pose.orientation is None
    assert missing.pose.orientation_error is None
    assert "orientation" not in cast(
        dict[str, object],
        missing.model_dump(mode="json", exclude_none=True)["pose"],
    )

    identity = device_pb2.DeviceState()
    identity.CopyFrom(base)
    identity.pose.orientation.w = 1.0
    with_identity = codec.encode_device_state(identity)
    assert with_identity.pose is not None
    assert with_identity.pose.orientation == QuaternionJson(x=0.0, y=0.0, z=0.0, w=1.0)
    assert with_identity.battery_percent == 0.0

    for orientation in (
        geometry_pb2.Quaternion(),
        geometry_pb2.Quaternion(w=1.01),
        geometry_pb2.Quaternion(w=math.nan),
    ):
        invalid = device_pb2.DeviceState()
        invalid.CopyFrom(base)
        invalid.pose.orientation.CopyFrom(orientation)
        encoded = codec.encode_device_state(invalid)
        assert encoded.pose is not None
        position = encoded.pose.position
        assert isinstance(position, PositionLocalJson)
        assert position.local.frame_id == "map2"
        assert encoded.pose.orientation is None
        assert encoded.pose.orientation_error is not None
        assert encoded.pose.orientation_error.code == "INVALID_ORIENTATION"

    geo = device_pb2.DeviceState(device_id="GEO-001", connected=True)
    geo.pose.position.geo.CopyFrom(
        geometry_pb2.GeoPosition(latitude=31.0, longitude=121.0, altitude=0.0)
    )
    encoded_geo = codec.encode_device_state(geo)
    assert encoded_geo.pose is not None
    geo_position = encoded_geo.pose.position
    assert isinstance(geo_position, PositionGeoJson)
    assert geo_position.geo == GeoPositionJson(
        latitude=31.0,
        longitude=121.0,
        altitude=0.0,
    )

    invalid_state = device_pb2.DeviceState(device_id="", connected=True)
    with pytest.raises(CodecError, match="device_id") as invalid_id:
        codec.encode_device_state(invalid_state)
    assert invalid_id.value.code == "INVALID_DEVICE_STATE"

    no_position = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    no_position.pose.SetInParent()
    with pytest.raises(CodecError, match="select the local or geo branch"):
        codec.encode_device_state(no_position)

    bad_frame = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    bad_frame.pose.position.local.frame_id = ""
    with pytest.raises(CodecError, match="frame identifier"):
        codec.encode_device_state(bad_frame)

    nonfinite = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    nonfinite.pose.position.local.frame_id = "map2"
    nonfinite.pose.position.local.x = math.nan
    with pytest.raises(CodecError, match="finite"):
        codec.encode_device_state(nonfinite)

    invalid_geo = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    invalid_geo.pose.position.geo.latitude = math.inf
    with pytest.raises(CodecError, match="finite"):
        codec.encode_device_state(invalid_geo)

    bad_battery = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    bad_battery.battery_percent = math.nan
    with pytest.raises(CodecError, match="battery_percent"):
        codec.encode_device_state(bad_battery)

    bad_timestamp = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    bad_timestamp.observed_at.seconds = 300_000_000_000
    with pytest.raises(CodecError) as timestamp_exc:
        codec.encode_device_state(bad_timestamp)
    assert timestamp_exc.value.code == "INVALID_TIMESTAMP"
    with pytest.raises(CodecError) as generic_timestamp_exc:
        codec.message_to_json(bad_timestamp)
    assert generic_timestamp_exc.value.code == "INVALID_TIMESTAMP"


def test_device_and_resource_conversions_match_shared_fixtures() -> None:
    """G02: descriptor conversion reproduces the fixed device list and details."""
    codec = MessageCodec()
    devices = _load_json("devices.json")
    expected_list = cast(dict[str, Any], devices["list_response"])
    expected = cast(list[dict[str, Any]], expected_list["devices"])

    robot_info = _device_info(
        device_id="ROBOT-001",
        name="地面机器人",
        device_type="robot",
        supported_actions=["navigation/navigate"],
        supported_services=["navigation/get_limits"],
        supported_events=[],
    )
    robot_state = _device_state(
        device_id="ROBOT-001",
        connected=True,
        frame_id="map1",
        x=10.0,
        y=10.0,
        z=0.0,
        orientation=(0.0, 0.0, 0.0, 1.0),
        battery_percent=91.0,
    )
    robot_resource = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_OCCUPIED)
    robot_resource.owner_task_id = "008e305f-858a-40ff-97ca-367535e997e0"
    robot_resource.ref_count = 1

    uav_info = _device_info(
        device_id="UAV-001",
        name="模拟无人机",
        device_type="uav",
        supported_actions=["navigation/navigate"],
        supported_services=["navigation/get_limits"],
        supported_events=["mock/diagnostics"],
    )
    uav_state = _device_state(
        device_id="UAV-001",
        connected=True,
        frame_id="map2",
        x=10.0,
        y=5.0,
        z=0.0,
        orientation=(0.0, 0.0, 0.0, 1.0),
        battery_percent=88.0,
    )
    uav_resource = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)

    dog_info = _device_info(
        device_id="DOG-001",
        name="模拟机器狗",
        device_type="dog",
        supported_actions=[],
        supported_services=[],
        supported_events=[],
    )
    dog_state = _device_state(
        device_id="DOG-001",
        connected=False,
        frame_id="map3",
        x=20.0,
        y=30.0,
        z=0.0,
        orientation=None,
        battery_percent=0.0,
    )

    encoded = [
        codec.encode_device_record(
            robot_info,
            state=codec.encode_device_state(robot_state),
            resource=codec.encode_resource_summary(robot_resource),
        ),
        codec.encode_device_record(
            uav_info,
            state=codec.encode_device_state(uav_state),
            resource=codec.encode_resource_summary(uav_resource),
        ),
        codec.encode_device_record(
            dog_info,
            state=codec.encode_device_state(dog_state),
            resource=ResourceJson(status="UNKNOWN"),
        ),
    ]
    assert [item.model_dump(mode="json", exclude_none=True) for item in encoded] == expected

    detail_expected = cast(
        dict[str, Any],
        cast(dict[str, Any], devices["detail_responses"])["DOG-001"],
    )
    detail = codec.encode_device_record(
        dog_info,
        resource=ResourceJson(status="UNKNOWN"),
        state_error=ErrorDetail(
            code="UNAVAILABLE",
            message="device state unavailable",
        ),
        resource_error=ErrorDetail(
            code="TIMEOUT",
            message="resource summary timed out",
        ),
    )
    assert detail.model_dump(mode="json", exclude_none=True) == detail_expected

    with pytest.raises(CodecError, match="device_id") as info_error:
        codec.encode_device_record(
            device_pb2.DeviceInfo(),
            resource=ResourceJson(status="FREE"),
        )
    assert info_error.value.code == "INVALID_DEVICE_INFO"


def test_resource_summary_conversion_rejects_non_summary_branches() -> None:
    """P6-02 contract baseline: only FREE/OCCUPIED summaries are accepted."""
    for response in (
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE),
        resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_OCCUPIED),
    ):
        assert MessageCodec.encode_resource_summary(response).status in {"FREE", "OCCUPIED"}

    occupied = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_OCCUPIED)
    occupied.owner_task_id = "task-1"
    occupied.ref_count = 2
    assert MessageCodec.encode_resource_summary(occupied).model_dump() == {
        "status": "OCCUPIED",
        "owner_task_id": "task-1",
        "ref_count": 2,
    }

    invalid = [
        (
            resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_BUSY),
            "INVALID_STATUS",
        ),
    ]
    free_with_owner = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
    free_with_owner.owner_task_id = "task-1"
    invalid.append((free_with_owner, "INVALID_SUMMARY_FIELDS"))
    occupied_without_count = resource_pb2.GetResponse(
        status=resource_pb2.GetResponse.STATUS_OCCUPIED
    )
    occupied_without_count.owner_task_id = "task-1"
    invalid.append((occupied_without_count, "INVALID_SUMMARY_FIELDS"))
    for response, code in invalid:
        with pytest.raises(CodecError) as exc_info:
            MessageCodec.encode_resource_summary(response)
        assert exc_info.value.code == code


def test_task_codecs_match_shared_fixtures_and_isolate_bad_payloads() -> None:
    """P6-01: TaskInfo/TaskSummary conversion preserves revisions and degrades Any."""
    codec = MessageCodec()
    tasks = _load_json("tasks.json")
    types_response = task_control_pb2.ListTaskTypesResponse(types=_task_type_infos())
    assert (
        codec.encode_task_types(types_response).model_dump(mode="json", exclude_none=True)
        == tasks["list_types_response"]
    )
    incomplete_type = task_control_pb2.TaskTypeInfo(
        task_type="future_task",
        display_name="Future",
        description="",
        params_type="",
        feedback_type="",
        result_type="",
    )
    assert codec.encode_task_type(incomplete_type).params_type == ""

    params_any = _pack_message(_move_to_params())
    pending_summary = _summary(
        task_id="008e305f-858a-40ff-97ca-367535e997e0",
        status=task_pb2.TASK_STATUS_PENDING,
        revision=1,
        created_at="2026-12-26T10:00:01Z",
    )
    pending = codec.encode_task_info(task_pb2.TaskInfo(summary=pending_summary, params=params_any))
    assert pending.model_dump(mode="json", exclude_none=True) == tasks["pending_task_response"]

    running_feedback = _pack_message(
        navigation_pb2.NavigateFeedback(remaining_distance_m=31.622776601683793)
    )
    running_summary = _summary(
        task_id="008e305f-858a-40ff-97ca-367535e997e0",
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=10,
        created_at="2026-12-26T10:00:01Z",
        started_at="2026-12-26T10:00:02Z",
        feedback=running_feedback,
    )
    running = codec.encode_task_info(task_pb2.TaskInfo(summary=running_summary, params=params_any))
    assert running.model_dump(mode="json", exclude_none=True) == tasks["running_task_response"]

    zero_feedback = _pack_message(navigation_pb2.NavigateFeedback(remaining_distance_m=0.0))
    finished_summary = _summary(
        task_id="008e305f-858a-40ff-97ca-367535e997e0",
        status=task_pb2.TASK_STATUS_SUCCEEDED,
        revision=10,
        created_at="2026-12-26T10:00:01Z",
        started_at="2026-12-26T10:00:02Z",
        finished_at="2026-12-26T10:00:05Z",
        feedback=zero_feedback,
    )
    result_message = navigation_pb2.NavigateResult(
        final_position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        remaining_distance_m=0.0,
    )
    finished = codec.encode_task_info(
        task_pb2.TaskInfo(
            summary=finished_summary,
            params=params_any,
            result=_pack_message(result_message),
        )
    )
    assert finished.model_dump(mode="json", exclude_none=True) == tasks["finished_task_response"]

    unknown_summary = _summary(
        task_id="d4e8c7b9-2a6f-4e18-8c1a-6d9f0b2e3333",
        status=task_pb2.TASK_STATUS_UNKNOWN,
        revision=9007199254740993,
        created_at="2026-12-26T10:00:20Z",
        reason="SUBMISSION_UNKNOWN",
    )
    second_running = _summary(
        task_id="7b2e8a55-3bbd-4f0e-9c7e-2b8f64a1d111",
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=9,
        created_at="2026-12-26T10:00:10Z",
        started_at="2026-12-26T10:00:11Z",
        feedback=_pack_message(navigation_pb2.NavigateFeedback(remaining_distance_m=12.5)),
    )
    task_list = codec.encode_task_list(
        task_control_pb2.ListTasksResponse(
            tasks=[unknown_summary, second_running, finished_summary]
        )
    )
    assert task_list.model_dump(mode="json", exclude_none=True) == tasks["list_response"]

    degraded_summary = _summary(
        task_id="d4e8c7b9-2a6f-4e18-8c1a-6d9f0b2e3333",
        status=task_pb2.TASK_STATUS_UNKNOWN,
        revision=9007199254740993,
        created_at="2026-12-26T10:00:20Z",
        reason="RESULT_UNAVAILABLE",
        feedback=any_pb2.Any(type_url="type.googleapis.com/example.v1.FutureFeedback"),
    )
    degraded = codec.encode_task_info(
        task_pb2.TaskInfo(
            summary=degraded_summary,
            params=any_pb2.Any(type_url="type.googleapis.com/example.v1.FutureParams"),
            result=any_pb2.Any(
                type_url="type.googleapis.com/command_platform.devices.v1.NavigateResult",
                value=b"\xff",
            ),
        )
    )
    assert degraded.model_dump(mode="json", exclude_none=True) == tasks["degraded_task_response"]
    assert (
        codec.encode_task_list(task_control_pb2.ListTasksResponse(tasks=[degraded_summary]))
        .tasks[0]
        .feedback_error
        is not None
    )

    missing_params = codec.encode_task_info(task_pb2.TaskInfo(summary=pending_summary))
    assert missing_params.params is None
    assert missing_params.params_error is not None
    assert missing_params.params_error.code == "PAYLOAD_MISSING"

    with pytest.raises(CodecError, match="summary is required") as missing_summary:
        codec.encode_task_info(task_pb2.TaskInfo())
    assert missing_summary.value.code == "INVALID_TASK_INFO"

    with pytest.raises(CodecError, match="unsupported status") as invalid_status:
        codec.encode_task_summary(
            task_pb2.TaskSummary(
                task_id="task-1",
                task_type="move_to",
                status=task_pb2.TASK_STATUS_UNSPECIFIED,
            )
        )
    assert invalid_status.value.code == "INVALID_TASK_STATUS"

    bad_timestamp = _summary(
        task_id="task-1",
        status=task_pb2.TASK_STATUS_PENDING,
        revision=1,
        created_at="2026-12-26T10:00:01Z",
    )
    bad_timestamp.created_at.seconds = 300_000_000_000
    with pytest.raises(CodecError) as timestamp_exc:
        codec.encode_task_summary(bad_timestamp)
    assert timestamp_exc.value.code == "INVALID_TIMESTAMP"


def test_task_status_value_maps_business_names_and_rejects_unknown_values() -> None:
    """P6-03: list filters resolve canonical browser status names only."""
    assert task_status_value("PENDING") == task_pb2.TASK_STATUS_PENDING
    assert task_status_value("RUNNING") == task_pb2.TASK_STATUS_RUNNING
    assert task_status_value("CANCELING") == task_pb2.TASK_STATUS_CANCELING
    assert task_status_value("SUCCEEDED") == task_pb2.TASK_STATUS_SUCCEEDED
    assert task_status_value("FAILED") == task_pb2.TASK_STATUS_FAILED
    assert task_status_value("CANCELED") == task_pb2.TASK_STATUS_CANCELED
    assert task_status_value("UNKNOWN") == task_pb2.TASK_STATUS_UNKNOWN
    with pytest.raises(CodecError) as exc_info:
        task_status_value(cast(Any, "TASK_STATUS_RUNNING"))
    assert exc_info.value.code == "INVALID_TASK_STATUS"
