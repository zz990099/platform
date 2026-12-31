"""Static frame graph validation, transforms, and shared geometry vectors."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from command_platform.common.v1 import geometry_pb2
from command_platform_spatial import (
    FrameConfigError,
    FrameGraph,
    FrameUnavailable,
    InvalidFrameIdError,
    InvalidPositionError,
    InvalidQuaternionError,
    QuaternionValue,
    RigidTransform,
    Vec3,
    validate_frame_id,
)

ROOT = Path(__file__).resolve().parents[4]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "geometry" / "transforms.json"
CONFIG_PATH = ROOT / "configs" / "frames.yaml"

pytestmark = pytest.mark.unit


def _mapping(value: object, label: str = "value") -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise AssertionError(f"{label} must be a mapping")
    raw = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in raw):
        raise AssertionError(f"{label} keys must be strings")
    return cast(Mapping[str, object], value)


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AssertionError(f"expected numeric value, got {type(value).__name__}")
    return float(value)


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError(f"expected string value, got {type(value).__name__}")
    return value


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise AssertionError(f"expected list value, got {type(value).__name__}")
    return cast(list[object], value)


def _load_fixture() -> dict[str, object]:
    raw: object = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return dict(_mapping(raw, "geometry fixture"))


def _vec3(value: object, label: str) -> Vec3:
    mapping = _mapping(value, label)
    return Vec3(
        _number(mapping["x"]),
        _number(mapping["y"]),
        _number(mapping["z"]),
    )


def _assert_vec3_close(actual: Vec3, expected: object, label: str) -> None:
    expected_vec = _vec3(expected, label)
    assert math.isclose(actual.x, expected_vec.x, rel_tol=0.0, abs_tol=1e-9)
    assert math.isclose(actual.y, expected_vec.y, rel_tol=0.0, abs_tol=1e-9)
    assert math.isclose(actual.z, expected_vec.z, rel_tol=0.0, abs_tol=1e-9)


def _quaternion_value(quaternion: geometry_pb2.Quaternion) -> QuaternionValue:
    return QuaternionValue(quaternion.x, quaternion.y, quaternion.z, quaternion.w)


def _assert_quaternion_equivalent(
    actual: QuaternionValue,
    expected: QuaternionValue,
) -> None:
    dot = (
        actual.x * expected.x
        + actual.y * expected.y
        + actual.z * expected.z
        + actual.w * expected.w
    )
    assert math.isclose(abs(dot), 1.0, rel_tol=0.0, abs_tol=1e-9)


def _forward_vector(quaternion: QuaternionValue) -> Vec3:
    x, y, z, w = quaternion.x, quaternion.y, quaternion.z, quaternion.w
    return Vec3(
        x=1.0 - 2.0 * (y * y + z * z),
        y=2.0 * (x * y + z * w),
        z=2.0 * (x * z - y * w),
    )


def test_g01_same_unconfigured_frame_is_identity_and_other_frames_unreachable() -> None:
    """G01: same valid IDs are identity; disconnected or unknown distinct IDs fail."""
    graph = FrameGraph.from_mapping({"default_frame": "map1", "transforms": []})
    assert graph.default_frame == "map1"
    assert graph.can_transform("map3", "map3")
    identity = graph.lookup_transform("map3", "map3")
    assert identity.transform_point(Vec3(4.0, -2.0, 7.0)) == Vec3(4.0, -2.0, 7.0)
    assert not graph.can_transform("map3", "map1")
    with pytest.raises(FrameUnavailable, match="no static transform"):
        graph.lookup_transform("map3", "map1")

    unchanged = geometry_pb2.LocalPosition(frame_id="map3", x=0.0, y=0.0, z=0.0)
    transformed = graph.transform_position(unchanged, "map3")
    assert transformed == unchanged
    assert transformed is not unchanged

    assert validate_frame_id("UAV_Frame-1") == "UAV_Frame-1"
    for invalid in ("", " ", " map1", "map1 ", "\tframe"):
        with pytest.raises(InvalidFrameIdError):
            validate_frame_id(invalid)
    with pytest.raises(InvalidFrameIdError):
        validate_frame_id(cast(object, 1))
    with pytest.raises(InvalidFrameIdError):
        graph.can_transform("", "map1")


def test_g02_static_transforms_match_shared_vectors() -> None:
    """G02: map1/map2 forward, inverse, zero values, and yaw match shared vectors."""
    fixture = _load_fixture()
    graph = FrameGraph.from_mapping(_mapping(fixture["base_config"], "base_config"))
    file_graph = FrameGraph.from_file(CONFIG_PATH)
    yaml_graph = FrameGraph.from_yaml(CONFIG_PATH.read_text(encoding="utf-8"))
    assert file_graph.to_gateway_dict() == graph.to_gateway_dict()
    assert yaml_graph.to_gateway_dict() == graph.to_gateway_dict()

    map2_to_map1 = graph.lookup_transform("map2", "map1")
    _assert_vec3_close(
        map2_to_map1.transform_point(Vec3(10.0, 5.0, 0.0)),
        {"x": 95.0, "y": 30.0, "z": 5.0},
        "UAV in map1",
    )
    map1_to_map2 = graph.lookup_transform("map1", "map2")
    _assert_vec3_close(
        map1_to_map2.transform_point(Vec3(10.0, 10.0, 0.0)),
        {"x": -10.0, "y": 90.0, "z": -5.0},
        "ROBOT in map2",
    )
    round_trip = map2_to_map1.compose(map2_to_map1.inverse())
    _assert_vec3_close(
        round_trip.transform_point(Vec3(2.0, 3.0, 4.0)),
        {"x": 2.0, "y": 3.0, "z": 4.0},
        "round trip",
    )

    gateway = _mapping(graph.to_gateway_dict(), "gateway config")
    expected_gateway = _mapping(fixture["base_gateway"], "base_gateway")
    assert gateway["default_frame"] == expected_gateway["default_frame"]
    actual_edges = _list(gateway["transforms"])
    expected_edges = _list(expected_gateway["transforms"])
    assert len(actual_edges) == len(expected_edges) == 1
    actual_edge = _mapping(actual_edges[0], "actual edge")
    expected_edge = _mapping(expected_edges[0], "expected edge")
    assert actual_edge["parent"] == expected_edge["parent"]
    assert actual_edge["child"] == expected_edge["child"]
    _assert_vec3_close(
        _vec3(actual_edge["translation"], "actual translation"),
        expected_edge["translation"],
        "expected translation",
    )
    expected_quaternion = _mapping(expected_edge["rotation"], "expected rotation")
    actual_quaternion = _mapping(actual_edge["rotation"], "actual rotation")
    for component in ("x", "y", "z", "w"):
        assert math.isclose(
            _number(actual_quaternion[component]),
            _number(expected_quaternion[component]),
            rel_tol=0.0,
            abs_tol=1e-12,
        )

    for raw_device in _list(fixture["devices"]):
        device = _mapping(raw_device, "device vector")
        source = _string(device["source_frame"])
        position = _vec3(device["position"], f"{source} position")
        source_orientation = RigidTransform.from_rpy_degrees(
            translation=Vec3(0.0, 0.0, 0.0),
            yaw=_number(device["yaw_deg"]),
        ).quaternion
        expected_targets = _mapping(device["expected"], "expected targets")
        for target in ("map1", "map2", "map3"):
            expected = expected_targets[target]
            if expected is None:
                assert not graph.can_transform(source, target)
                with pytest.raises(FrameUnavailable):
                    graph.lookup_transform(source, target)
                continue

            expected_values = _mapping(expected, f"{source}->{target}")
            local = geometry_pb2.LocalPosition(
                frame_id=source,
                x=position.x,
                y=position.y,
                z=position.z,
            )
            original_bytes = local.SerializeToString()
            transformed = graph.transform_position(local, target)
            assert transformed.frame_id == target
            _assert_vec3_close(
                Vec3(transformed.x, transformed.y, transformed.z),
                expected_values,
                f"{source}->{target} position",
            )
            assert local.SerializeToString() == original_bytes

            pose = geometry_pb2.Pose()
            pose.position.local.CopyFrom(local)
            pose.orientation.x = source_orientation.x
            pose.orientation.y = source_orientation.y
            pose.orientation.z = source_orientation.z
            pose.orientation.w = source_orientation.w
            pose_bytes = pose.SerializeToString()
            transformed_pose = graph.transform_pose(pose, target)
            assert transformed_pose.position.WhichOneof("value") == "local"
            assert transformed_pose.position.local.frame_id == target
            assert transformed_pose.HasField("orientation")
            expected_orientation = RigidTransform.from_rpy_degrees(
                translation=Vec3(0.0, 0.0, 0.0),
                yaw=_number(expected_values["yaw_deg"]),
            ).quaternion
            _assert_quaternion_equivalent(
                _quaternion_value(transformed_pose.orientation),
                expected_orientation,
            )
            assert pose.SerializeToString() == pose_bytes


def test_g03_extended_tree_multi_hop_and_inverse_origin() -> None:
    """G03: map2->dock composes to the expected map1 origin and inverse."""
    fixture = _load_fixture()
    graph = FrameGraph.from_mapping(_mapping(fixture["extended_config"], "extended"))
    assert graph.can_transform("dock", "map1")
    dock_to_map1 = graph.lookup_transform("dock", "map1")
    _assert_vec3_close(
        dock_to_map1.transform_point(Vec3(0.0, 0.0, 0.0)),
        fixture["dock_origin_in_map1"],
        "dock origin",
    )
    map1_to_dock = graph.lookup_transform("map1", "dock")
    _assert_vec3_close(
        map1_to_dock.transform_point(_vec3(fixture["dock_origin_in_map1"], "dock origin in map1")),
        {"x": 0.0, "y": 0.0, "z": 0.0},
        "maptransformed dock origin",
    )
    _assert_vec3_close(
        dock_to_map1.transform_point(map1_to_dock.transform_point(Vec3(3.0, -4.0, 1.0))),
        {"x": 3.0, "y": -4.0, "z": 1.0},
        "multi-hop round trip",
    )


def test_g04_tilted_transform_preserves_three_dimensions_and_inverse() -> None:
    """G04: pitch-30 preserves height and exact 3D round-trip."""
    fixture = _load_fixture()
    graph = FrameGraph.from_mapping(_mapping(fixture["tilted_config"], "tilted"))
    vector = _mapping(fixture["tilted_point"], "tilted point")
    source = _string(vector["source_frame"])
    target = _string(vector["target_frame"])
    point = _vec3(vector["input"], "tilted input")
    forward = graph.lookup_transform(source, target)
    transformed = forward.transform_point(point)
    _assert_vec3_close(transformed, vector["expected"], "tilted expected")
    assert transformed.z != 0.0

    inverse = graph.lookup_transform(target, source)
    _assert_vec3_close(
        inverse.transform_point(transformed),
        {"x": 2.0, "y": 2.0, "z": 0.0},
        "tilted inverse",
    )
    gateway_edge = _mapping(
        _list(_mapping(graph.to_gateway_dict(), "gateway")["transforms"])[0],
        "tilted gateway edge",
    )
    rotation = _mapping(gateway_edge["rotation"], "tilted rotation")
    expected = QuaternionValue(
        0.0,
        math.sin(math.radians(30.0) / 2.0),
        0.0,
        math.cos(math.radians(30.0) / 2.0),
    )
    _assert_quaternion_equivalent(
        QuaternionValue(
            _number(rotation["x"]),
            _number(rotation["y"]),
            _number(rotation["z"]),
            _number(rotation["w"]),
        ),
        expected,
    )


def test_g05_orientation_missing_zero_sign_and_vertical_forward() -> None:
    """G05: missing orientation stays missing; zero fails; q/-q agree; pitch90 is vertical."""
    fixture = _load_fixture()
    graph = FrameGraph.from_mapping(_mapping(fixture["pitch_90_config"], "pitch90"))
    local = geometry_pb2.LocalPosition(frame_id="vertical", x=1.0, y=2.0, z=3.0)

    pose_without_orientation = geometry_pb2.Pose()
    pose_without_orientation.position.local.CopyFrom(local)
    transformed_missing = graph.transform_pose(pose_without_orientation, "parent")
    assert not transformed_missing.HasField("orientation")

    pose_with_zero = geometry_pb2.Pose()
    pose_with_zero.position.local.CopyFrom(local)
    pose_with_zero.orientation.SetInParent()
    with pytest.raises(InvalidQuaternionError, match="non-zero length"):
        graph.transform_pose(pose_with_zero, "parent")

    outputs: list[geometry_pb2.Quaternion] = []
    for w in (1.0, -1.0):
        pose = geometry_pb2.Pose()
        pose.position.local.CopyFrom(local)
        pose.orientation.w = w
        transformed = graph.transform_pose(pose, "parent")
        assert transformed.HasField("orientation")
        outputs.append(transformed.orientation)
    assert outputs[0] == outputs[1]
    forward = _forward_vector(_quaternion_value(outputs[0]))
    assert math.isclose(forward.x, 0.0, rel_tol=0.0, abs_tol=1e-10)
    assert math.isclose(forward.y, 0.0, rel_tol=0.0, abs_tol=1e-10)
    assert math.isclose(forward.z, -1.0, rel_tol=0.0, abs_tol=1e-10)

    accepted = graph.normalize_quaternion(
        geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=1.0 + 5e-7)
    )
    assert math.isclose(accepted.w, 1.0, rel_tol=0.0, abs_tol=1e-10)
    with pytest.raises(InvalidQuaternionError, match="exceeds unit tolerance"):
        graph.normalize_quaternion(geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=1.01))
    with pytest.raises(InvalidQuaternionError, match="non-finite"):
        graph.normalize_quaternion(geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=math.nan))

    assert graph.normalize_quaternion(geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=-1.0)) == (
        geometry_pb2.Quaternion(x=0.0, y=0.0, z=0.0, w=1.0)
    )
    assert graph.normalize_quaternion(geometry_pb2.Quaternion(x=-1.0, y=0.0, z=0.0, w=0.0)) == (
        geometry_pb2.Quaternion(x=1.0, y=0.0, z=0.0, w=0.0)
    )
    assert graph.normalize_quaternion(geometry_pb2.Quaternion(x=1.0, y=0.0, z=0.0, w=0.0)) == (
        geometry_pb2.Quaternion(x=1.0, y=0.0, z=0.0, w=0.0)
    )
    assert graph.normalize_quaternion(geometry_pb2.Quaternion(x=0.0, y=0.0, z=1.0, w=0.0)) == (
        geometry_pb2.Quaternion(x=0.0, y=0.0, z=1.0, w=0.0)
    )

    geospatial_pose = geometry_pb2.Pose(
        position=geometry_pb2.Position(geo=geometry_pb2.GeoPosition(latitude=31.0, longitude=121.0))
    )
    with pytest.raises(InvalidPositionError, match="local position"):
        graph.transform_pose(geospatial_pose, "parent")
    with pytest.raises(InvalidPositionError, match="local position"):
        graph.transform_pose(geometry_pb2.Pose(), "parent")
    with pytest.raises(InvalidPositionError, match="finite"):
        graph.transform_position(
            geometry_pb2.LocalPosition(frame_id="vertical", x=math.inf, y=0.0, z=0.0),
            "parent",
        )

    unit = RigidTransform.identity()
    assert unit.normalized_quaternion() == QuaternionValue(0.0, 0.0, 0.0, 1.0)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"transforms": []}, "default_frame"),
        ({"default_frame": "", "transforms": []}, "non-empty"),
        ({"default_frame": " map1", "transforms": []}, "surrounding whitespace"),
        ({"default_frame": "map1"}, "transforms list"),
        ({"default_frame": "map1", "transforms": "bad"}, "transforms list"),
        (
            {
                "default_frame": "map1",
                "transforms": [],
                "unexpected": True,
            },
            "unknown keys",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [{"parent": "map1"}],
            },
            "frame identifier",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [{"parent": "map1", "child": "map1"}],
            },
            "itself",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {"parent": "map1", "child": "map2"},
                    {"parent": "map1", "child": "map2"},
                ],
            },
            "duplicates edge",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {"parent": "map1", "child": "map2"},
                    {"parent": "map3", "child": "map2"},
                ],
            },
            "multiple parents",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {"parent": "map1", "child": "map2"},
                    {"parent": "map2", "child": "map3"},
                    {"parent": "map3", "child": "map1"},
                ],
            },
            "cycle",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "extra": 1,
                    }
                ],
            },
            "unknown keys",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "translation": "bad",
                    }
                ],
            },
            "must be a mapping",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "translation": {"x": True},
                    }
                ],
            },
            "finite number",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "translation": {"x": math.inf},
                    }
                ],
            },
            "finite",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "translation": {"x": "1"},
                    }
                ],
            },
            "finite number",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "translation": {"w": 1},
                    }
                ],
            },
            "unknown keys",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "rotation_rpy_deg": "bad",
                    }
                ],
            },
            "must be a mapping",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "rotation_rpy_deg": {"pitch": 1e309},
                    }
                ],
            },
            "finite",
        ),
        (
            {
                "default_frame": "map1",
                "transforms": [
                    {
                        "parent": "map1",
                        "child": "map2",
                        "rotation_rpy_deg": {"bad": 1},
                    }
                ],
            },
            "unknown keys",
        ),
    ],
)
def test_g06_invalid_configuration_fails_closed(
    config: object,
    message: str,
) -> None:
    """G06: invalid IDs, topology, values, and unknown keys fail at construction."""
    with pytest.raises(FrameConfigError, match=message):
        FrameGraph.from_mapping(cast(Mapping[str, object], config))


def test_g06_invalid_yaml_and_mapping_shapes_fail_closed() -> None:
    """G06: malformed YAML and non-string-key mappings are rejected."""
    with pytest.raises(FrameConfigError, match="keys must be strings"):
        FrameGraph.from_mapping(cast(Mapping[str, object], {1: "map1"}))
    with pytest.raises(FrameConfigError, match="must be a mapping"):
        FrameGraph.from_mapping(cast(Mapping[str, object], []))
    with pytest.raises(FrameConfigError, match="YAML is invalid"):
        FrameGraph.from_yaml("default_frame: [")
    with pytest.raises(FrameConfigError, match="must be a mapping"):
        FrameGraph.from_yaml("- map1\n")
