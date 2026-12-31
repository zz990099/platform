"""Static SE(3) frame graph and normalized spatial message transforms."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Self, cast

import yaml

from command_platform.common.v1 import geometry_pb2

_QUATERNION_TOLERANCE = 1e-6
_ZERO_EPSILON = 1e-12
_ALLOWED_TOP_KEYS = frozenset({"default_frame", "transforms"})
_ALLOWED_EDGE_KEYS = frozenset({"parent", "child", "translation", "rotation_rpy_deg"})
_ALLOWED_COMPONENT_KEYS = frozenset({"x", "y", "z"})
_ALLOWED_RPY_KEYS = frozenset({"roll", "pitch", "yaw"})

type Matrix3 = tuple[
    tuple[float, float, float],
    tuple[float, float, float],
    tuple[float, float, float],
]


class FrameConfigError(ValueError):
    """Raised when a static frame configuration is invalid."""


class InvalidFrameIdError(FrameConfigError):
    """Raised when a frame identifier is empty or has surrounding whitespace."""


class InvalidPositionError(ValueError):
    """Raised when a position is missing, non-local, or contains non-finite values."""


class InvalidQuaternionError(ValueError):
    """Raised when a quaternion is zero, non-finite, or not sufficiently unit length."""


class FrameUnavailable(LookupError):
    """Raised when no static rigid transform connects two frame identifiers."""


@dataclass(frozen=True, slots=True)
class Vec3:
    """Immutable three-dimensional Cartesian vector in meters."""

    x: float
    y: float
    z: float

    def __add__(self, other: Vec3) -> Vec3:
        """Translate this vector by another Cartesian vector."""
        return Vec3(self.x + other.x, self.y + other.y, self.z + other.z)


@dataclass(frozen=True, slots=True)
class QuaternionValue:
    """Immutable xyzw quaternion for one rigid rotation."""

    x: float
    y: float
    z: float
    w: float

    def conjugate(self) -> QuaternionValue:
        """Return the inverse rotation for a unit quaternion."""
        return QuaternionValue(-self.x, -self.y, -self.z, self.w)


@dataclass(frozen=True, slots=True)
class RigidTransform:
    """Static transform that maps coordinates from source into target."""

    rotation: Matrix3
    translation: Vec3
    quaternion: QuaternionValue

    @classmethod
    def identity(cls) -> Self:
        """Return the identity rotation and translation."""
        return cls(
            rotation=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
            translation=Vec3(0.0, 0.0, 0.0),
            quaternion=QuaternionValue(0.0, 0.0, 0.0, 1.0),
        )

    @classmethod
    def from_rpy_degrees(
        cls,
        *,
        translation: Vec3,
        roll: float = 0.0,
        pitch: float = 0.0,
        yaw: float = 0.0,
    ) -> Self:
        """Build a transform from parent-frame roll, pitch, and yaw in degrees."""
        quaternion = _quaternion_from_rpy_degrees(roll, pitch, yaw)
        rotation = _rotation_matrix_from_quaternion(quaternion)
        return cls(
            rotation=rotation,
            translation=translation,
            quaternion=quaternion,
        )

    def compose(self, other: RigidTransform) -> RigidTransform:
        """Return ``self · other`` so that ``other`` is applied first."""
        translation = self.transform_vector(other.translation) + self.translation
        quaternion = _normalize_quaternion_value(
            _quaternion_multiply(self.quaternion, other.quaternion),
            label="composed rotation",
        )
        return RigidTransform(
            rotation=_matrix_multiply(self.rotation, other.rotation),
            translation=translation,
            quaternion=quaternion,
        )

    def inverse(self) -> RigidTransform:
        """Return the inverse rigid transform."""
        rotation = _transpose(self.rotation)
        translation = _scale_vec3(_matrix_vector(rotation, self.translation), -1.0)
        return RigidTransform(
            rotation=rotation,
            translation=translation,
            quaternion=self.quaternion.conjugate(),
        )

    def transform_point(self, point: Vec3) -> Vec3:
        """Transform one point, including translation."""
        return self.transform_vector(point) + self.translation

    def transform_vector(self, vector: Vec3) -> Vec3:
        """Rotate one direction without applying translation."""
        return _matrix_vector(self.rotation, vector)

    def transform_quaternion(self, orientation: QuaternionValue) -> QuaternionValue:
        """Rotate one normalized orientation into this transform's target frame."""
        normalized = _normalize_quaternion_value(orientation, label="orientation")
        return _canonical_quaternion(
            _normalize_quaternion_value(
                _quaternion_multiply(self.quaternion, normalized),
                label="transformed orientation",
            )
        )

    def normalized_quaternion(self) -> QuaternionValue:
        """Return the canonical xyzw rotation for transport."""
        return _canonical_quaternion(
            _normalize_quaternion_value(self.quaternion, label="transform rotation")
        )


@dataclass(frozen=True, slots=True)
class _FrameEdge:
    """One validated parent-to-child static transform."""

    parent: str
    child: str
    transform: RigidTransform


def validate_frame_id(frame_id: object) -> str:
    """Require a non-empty frame identifier without surrounding whitespace."""
    if not isinstance(frame_id, str):
        raise InvalidFrameIdError("frame identifier must be a string")
    if not frame_id or frame_id != frame_id.strip():
        raise InvalidFrameIdError(
            "frame identifier must be non-empty and have no surrounding whitespace"
        )
    return frame_id


def _require_finite_number(value: object, label: str) -> float:
    """Require one finite numeric scalar, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FrameConfigError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise FrameConfigError(f"{label} must be finite")
    return number


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    """Require a string-keyed mapping."""
    if not isinstance(value, Mapping):
        raise FrameConfigError(f"{label} must be a mapping")
    raw = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in raw):
        raise FrameConfigError(f"{label} keys must be strings")
    return cast(Mapping[str, object], value)


def _check_keys(
    mapping: Mapping[str, object],
    allowed: frozenset[str],
    label: str,
) -> None:
    """Reject unknown configuration keys to avoid silently ignoring typos."""
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise FrameConfigError(f"{label} contains unknown keys: {', '.join(unknown)}")


def _component_vector(
    mapping: Mapping[str, object],
    *,
    label: str,
) -> Vec3:
    """Parse optional x/y/z components with zero defaults."""
    _check_keys(mapping, _ALLOWED_COMPONENT_KEYS, label)
    return Vec3(
        x=_require_finite_number(mapping.get("x", 0.0), f"{label}.x"),
        y=_require_finite_number(mapping.get("y", 0.0), f"{label}.y"),
        z=_require_finite_number(mapping.get("z", 0.0), f"{label}.z"),
    )


def _rotation_rpy_degrees(
    mapping: Mapping[str, object],
    *,
    label: str,
) -> tuple[float, float, float]:
    """Parse optional roll/pitch/yaw components with zero defaults."""
    _check_keys(mapping, _ALLOWED_RPY_KEYS, label)
    return (
        _require_finite_number(mapping.get("roll", 0.0), f"{label}.roll"),
        _require_finite_number(mapping.get("pitch", 0.0), f"{label}.pitch"),
        _require_finite_number(mapping.get("yaw", 0.0), f"{label}.yaw"),
    )


def _quaternion_multiply(left: QuaternionValue, right: QuaternionValue) -> QuaternionValue:
    """Multiply two xyzw quaternions in composition order."""
    return QuaternionValue(
        x=left.w * right.x + left.x * right.w + left.y * right.z - left.z * right.y,
        y=left.w * right.y - left.x * right.z + left.y * right.w + left.z * right.x,
        z=left.w * right.z + left.x * right.y - left.y * right.x + left.z * right.w,
        w=left.w * right.w - left.x * right.x - left.y * right.y - left.z * right.z,
    )


def _quaternion_from_rpy_degrees(
    roll: float,
    pitch: float,
    yaw: float,
) -> QuaternionValue:
    """Build a quaternion using the fixed Rz(yaw) · Ry(pitch) · Rx(roll) order."""
    half_roll = math.radians(roll) * 0.5
    half_pitch = math.radians(pitch) * 0.5
    half_yaw = math.radians(yaw) * 0.5
    qx = QuaternionValue(math.sin(half_roll), 0.0, 0.0, math.cos(half_roll))
    qy = QuaternionValue(0.0, math.sin(half_pitch), 0.0, math.cos(half_pitch))
    qz = QuaternionValue(0.0, 0.0, math.sin(half_yaw), math.cos(half_yaw))
    return _normalize_quaternion_value(
        _quaternion_multiply(_quaternion_multiply(qz, qy), qx),
        label="configured rotation",
    )


def _normalize_quaternion_value(
    quaternion: QuaternionValue,
    *,
    label: str,
) -> QuaternionValue:
    """Validate and normalize one rotation quaternion within the fixed tolerance."""
    components = (quaternion.x, quaternion.y, quaternion.z, quaternion.w)
    if not all(math.isfinite(component) for component in components):
        raise InvalidQuaternionError(f"{label} contains a non-finite component")
    norm = math.sqrt(sum(component * component for component in components))
    if norm <= 0.0:
        raise InvalidQuaternionError(f"{label} must have non-zero length")
    if abs(norm - 1.0) > _QUATERNION_TOLERANCE:
        raise InvalidQuaternionError(
            f"{label} length {norm:.9f} exceeds unit tolerance {_QUATERNION_TOLERANCE:.1e}"
        )
    return QuaternionValue(
        quaternion.x / norm,
        quaternion.y / norm,
        quaternion.z / norm,
        quaternion.w / norm,
    )


def _canonical_quaternion(quaternion: QuaternionValue) -> QuaternionValue:
    """Choose one of q/-q for deterministic transport output."""
    if quaternion.w < -_ZERO_EPSILON:
        quaternion = QuaternionValue(
            -quaternion.x,
            -quaternion.y,
            -quaternion.z,
            -quaternion.w,
        )
    elif abs(quaternion.w) <= _ZERO_EPSILON:
        for component in (quaternion.x, quaternion.y, quaternion.z):
            if abs(component) <= _ZERO_EPSILON:
                continue
            if component < 0.0:
                quaternion = QuaternionValue(
                    -quaternion.x,
                    -quaternion.y,
                    -quaternion.z,
                    -quaternion.w,
                )
            break
    return QuaternionValue(
        _clean_zero(quaternion.x),
        _clean_zero(quaternion.y),
        _clean_zero(quaternion.z),
        _clean_zero(quaternion.w),
    )


def _clean_zero(value: float) -> float:
    """Normalize negative zero for deterministic message and JSON output."""
    return 0.0 if value == 0.0 else value


def _rotation_matrix_from_quaternion(quaternion: QuaternionValue) -> Matrix3:
    """Convert one normalized xyzw quaternion into a 3x3 rotation matrix."""
    x, y, z, w = quaternion.x, quaternion.y, quaternion.z, quaternion.w
    return (
        (
            1.0 - 2.0 * (y * y + z * z),
            2.0 * (x * y - z * w),
            2.0 * (x * z + y * w),
        ),
        (
            2.0 * (x * y + z * w),
            1.0 - 2.0 * (x * x + z * z),
            2.0 * (y * z - x * w),
        ),
        (
            2.0 * (x * z - y * w),
            2.0 * (y * z + x * w),
            1.0 - 2.0 * (x * x + y * y),
        ),
    )


def _matrix_multiply(left: Matrix3, right: Matrix3) -> Matrix3:
    """Multiply two 3x3 matrices."""
    return cast(
        Matrix3,
        tuple(
            tuple(
                sum(left[row][index] * right[index][column] for index in range(3))
                for column in range(3)
            )
            for row in range(3)
        ),
    )


def _transpose(matrix: Matrix3) -> Matrix3:
    """Return the transpose of one 3x3 matrix."""
    return cast(
        Matrix3,
        tuple(tuple(matrix[column][row] for column in range(3)) for row in range(3)),
    )


def _matrix_vector(matrix: Matrix3, vector: Vec3) -> Vec3:
    """Apply one 3x3 matrix to a column vector."""
    return Vec3(
        x=matrix[0][0] * vector.x + matrix[0][1] * vector.y + matrix[0][2] * vector.z,
        y=matrix[1][0] * vector.x + matrix[1][1] * vector.y + matrix[1][2] * vector.z,
        z=matrix[2][0] * vector.x + matrix[2][1] * vector.y + matrix[2][2] * vector.z,
    )


def _scale_vec3(vector: Vec3, scale: float) -> Vec3:
    """Scale one vector by a scalar."""
    return Vec3(vector.x * scale, vector.y * scale, vector.z * scale)


class FrameGraph:
    """Immutable static tree graph with precomputed root-to-frame transforms."""

    def __init__(
        self,
        *,
        default_frame: str,
        edges: tuple[_FrameEdge, ...],
    ) -> None:
        self._default_frame = validate_frame_id(default_frame)
        self._edges = edges
        self._parent_by_child: dict[str, str] = {}
        children: dict[str, list[tuple[str, RigidTransform]]] = {}
        nodes: set[str] = set()

        for index, edge in enumerate(edges):
            parent = validate_frame_id(edge.parent)
            child = validate_frame_id(edge.child)
            label = f"transforms[{index}]"
            if parent == child:
                raise FrameConfigError(f"{label} cannot connect frame {parent!r} to itself")
            existing_parent = self._parent_by_child.get(child)
            if existing_parent is not None:
                if existing_parent == parent:
                    raise FrameConfigError(f"{label} duplicates edge {parent!r} -> {child!r}")
                raise FrameConfigError(
                    f"frame {child!r} has multiple parents: {existing_parent!r} and {parent!r}"
                )
            self._parent_by_child[child] = parent
            children.setdefault(parent, []).append((child, edge.transform))
            nodes.add(parent)
            nodes.add(child)

        self._roots: dict[str, str] = {}
        self._root_transforms: dict[str, RigidTransform] = {}
        visited: set[str] = set()

        def visit(node: str, root: str, root_transform: RigidTransform) -> None:
            visited.add(node)
            self._roots[node] = root
            self._root_transforms[node] = root_transform
            for child, transform in children.get(node, []):
                visit(child, root, root_transform.compose(transform))

        roots = sorted(nodes - set(self._parent_by_child))
        for root in roots:
            visit(root, root, RigidTransform.identity())
        if len(visited) != len(nodes):
            raise FrameConfigError("frame configuration contains a cycle")

    @classmethod
    def from_mapping(cls, config: Mapping[str, object]) -> FrameGraph:
        """Validate and construct a graph from an already parsed mapping."""
        validated = _require_mapping(config, "frame configuration")
        _check_keys(validated, _ALLOWED_TOP_KEYS, "frame configuration")
        if "default_frame" not in validated:
            raise FrameConfigError("frame configuration requires default_frame")
        default_frame = validate_frame_id(validated["default_frame"])
        raw_transforms = validated.get("transforms")
        if not isinstance(raw_transforms, list):
            raise FrameConfigError("frame configuration requires a transforms list")

        edges: list[_FrameEdge] = []
        for index, raw_edge in enumerate(cast(list[object], raw_transforms)):
            label = f"transforms[{index}]"
            edge = _require_mapping(raw_edge, label)
            _check_keys(edge, _ALLOWED_EDGE_KEYS, label)
            parent = validate_frame_id(edge.get("parent"))
            child = validate_frame_id(edge.get("child"))
            raw_translation = edge.get("translation")
            translation = (
                Vec3(0.0, 0.0, 0.0)
                if raw_translation is None
                else _component_vector(
                    _require_mapping(raw_translation, f"{label}.translation"),
                    label=f"{label}.translation",
                )
            )
            raw_rpy = edge.get("rotation_rpy_deg")
            roll, pitch, yaw = (
                (0.0, 0.0, 0.0)
                if raw_rpy is None
                else _rotation_rpy_degrees(
                    _require_mapping(raw_rpy, f"{label}.rotation_rpy_deg"),
                    label=f"{label}.rotation_rpy_deg",
                )
            )
            edges.append(
                _FrameEdge(
                    parent=parent,
                    child=child,
                    transform=RigidTransform.from_rpy_degrees(
                        translation=translation,
                        roll=roll,
                        pitch=pitch,
                        yaw=yaw,
                    ),
                )
            )
        return cls(default_frame=default_frame, edges=tuple(edges))

    @classmethod
    def from_yaml(cls, text: str) -> FrameGraph:
        """Parse and validate one YAML frame configuration document."""
        try:
            raw: object = cast(object, yaml.safe_load(text))
        except yaml.YAMLError as exc:
            raise FrameConfigError(f"frame configuration YAML is invalid: {exc}") from exc
        return cls.from_mapping(_require_mapping(raw, "frame configuration"))

    @classmethod
    def from_file(cls, path: Path) -> FrameGraph:
        """Read and validate a UTF-8 YAML frame configuration file."""
        return cls.from_yaml(path.read_text(encoding="utf-8"))

    @property
    def default_frame(self) -> str:
        """Return the validated initial display frame."""
        return self._default_frame

    def can_transform(self, source: str, target: str) -> bool:
        """Return whether a static transform connects source and target."""
        source_id = validate_frame_id(source)
        target_id = validate_frame_id(target)
        if source_id == target_id:
            return True
        if source_id not in self._roots or target_id not in self._roots:
            return False
        return self._roots[source_id] == self._roots[target_id]

    def lookup_transform(self, source: str, target: str) -> RigidTransform:
        """Return the transform mapping source coordinates into target."""
        source_id = validate_frame_id(source)
        target_id = validate_frame_id(target)
        if source_id == target_id:
            return RigidTransform.identity()
        if not self.can_transform(source_id, target_id):
            raise FrameUnavailable(f"no static transform connects {source_id!r} to {target_id!r}")
        root_from_source = self._root_transforms[source_id]
        root_from_target = self._root_transforms[target_id]
        return root_from_target.inverse().compose(root_from_source)

    def transform_position(
        self,
        position: geometry_pb2.LocalPosition,
        target_frame: str,
    ) -> geometry_pb2.LocalPosition:
        """Return a new local position expressed in target_frame without mutating input."""
        source_frame = validate_frame_id(position.frame_id)
        target = validate_frame_id(target_frame)
        coordinates = Vec3(position.x, position.y, position.z)
        if not all(
            math.isfinite(component) for component in (coordinates.x, coordinates.y, coordinates.z)
        ):
            raise InvalidPositionError("local position coordinates must be finite")
        transformed = self.lookup_transform(source_frame, target).transform_point(coordinates)
        return geometry_pb2.LocalPosition(
            frame_id=target,
            x=transformed.x,
            y=transformed.y,
            z=transformed.z,
        )

    def transform_pose(
        self,
        pose: geometry_pb2.Pose,
        target_frame: str,
    ) -> geometry_pb2.Pose:
        """Return a new pose with local position and optional orientation transformed."""
        position_kind = pose.position.WhichOneof("value")
        if position_kind != "local":
            raise InvalidPositionError("pose must contain a local position")
        source_frame = validate_frame_id(pose.position.local.frame_id)
        target = validate_frame_id(target_frame)
        transform = self.lookup_transform(source_frame, target)
        local = self.transform_position(pose.position.local, target)
        result = geometry_pb2.Pose()
        result.position.local.CopyFrom(local)
        if pose.HasField("orientation"):
            orientation = _normalize_quaternion_value(
                QuaternionValue(
                    x=pose.orientation.x,
                    y=pose.orientation.y,
                    z=pose.orientation.z,
                    w=pose.orientation.w,
                ),
                label="pose orientation",
            )
            transformed = transform.transform_quaternion(orientation)
            result.orientation.CopyFrom(
                geometry_pb2.Quaternion(
                    x=transformed.x,
                    y=transformed.y,
                    z=transformed.z,
                    w=transformed.w,
                )
            )
        return result

    def normalize_quaternion(
        self,
        quaternion: geometry_pb2.Quaternion,
    ) -> geometry_pb2.Quaternion:
        """Validate and return a canonical normalized message quaternion."""
        raw = QuaternionValue(
            x=quaternion.x,
            y=quaternion.y,
            z=quaternion.z,
            w=quaternion.w,
        )
        normalized = _canonical_quaternion(_normalize_quaternion_value(raw, label="quaternion"))
        return geometry_pb2.Quaternion(
            x=normalized.x,
            y=normalized.y,
            z=normalized.z,
            w=normalized.w,
        )

    def to_gateway_dict(self) -> dict[str, object]:
        """Return the canonical JSON-compatible configuration for the Gateway."""
        transforms: list[dict[str, object]] = []
        for edge in self._edges:
            rotation = edge.transform.normalized_quaternion()
            transforms.append(
                {
                    "parent": edge.parent,
                    "child": edge.child,
                    "translation": {
                        "x": edge.transform.translation.x,
                        "y": edge.transform.translation.y,
                        "z": edge.transform.translation.z,
                    },
                    "rotation": {
                        "x": rotation.x,
                        "y": rotation.y,
                        "z": rotation.z,
                        "w": rotation.w,
                    },
                }
            )
        return {
            "default_frame": self._default_frame,
            "transforms": transforms,
        }
