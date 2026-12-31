"""Static FrameGraph and Gateway configuration validation tests."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import cast

import pytest

from web_gateway.config import (
    GatewayConfigError,
    load_frame_graph,
    load_gateway_config,
    parse_gateway_config,
)

ROOT = Path(__file__).resolve().parents[4]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"
VALID_FRAMES = """\
default_frame: map1
transforms:
  - parent: map1
    child: map2
    translation: {x: 100.0, y: 20.0, z: 5.0}
    rotation_rpy_deg: {roll: 0.0, pitch: 0.0, yaw: 90.0}
"""

pytestmark = pytest.mark.unit


def _write_frames(tmp_path: Path, text: str = VALID_FRAMES) -> Path:
    path = tmp_path / "frames.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _valid_gateway_mapping() -> dict[str, object]:
    return {
        "site_id": "site-a",
        "router": {"endpoint": "tcp/127.0.0.1:17447"},
        "frames_file": "frames.yaml",
        "device_queries": {
            "max_concurrency": 8,
            "single_timeout_ms": 500,
            "total_timeout_ms": 2000,
        },
        "websocket": {"queue_capacity": 128},
    }


def test_example_gateway_config_matches_shared_frames_fixture() -> None:
    """Example config resolves the canonical graph and preserves limits."""
    config = load_gateway_config(ROOT / "examples" / "web_gateway" / "mock.yaml")
    assert config.site_id == "site-a"
    assert config.router_endpoint == "tcp/127.0.0.1:17447"
    assert config.frames_file == (ROOT / "configs" / "frames.yaml").resolve()
    assert config.frames.default_frame == "map1"
    assert config.device_queries.max_concurrency == 8
    assert config.device_queries.single_timeout_s == 0.5
    assert config.device_queries.total_timeout_s == 2.0
    assert config.websocket.queue_capacity == 128
    expected: object = json.loads((WEB_FIXTURES / "frames.json").read_text(encoding="utf-8"))
    assert config.frames_response().model_dump(mode="json", exclude_none=True) == expected


def test_empty_transforms_and_standalone_default_frame_are_valid(tmp_path: Path) -> None:
    """G01/G06: an empty relation list is valid and keeps a standalone frame."""
    _write_frames(tmp_path, "default_frame: map3\ntransforms: []\n")
    graph = load_frame_graph(tmp_path / "frames.yaml")
    assert graph.default_frame == "map3"
    assert not graph.can_transform("map3", "map1")

    config = parse_gateway_config(_valid_gateway_mapping(), base_dir=tmp_path)
    assert config.frames.to_gateway_dict() == {"default_frame": "map3", "transforms": []}

    gateway_path = tmp_path / "gateway.yaml"
    gateway_path.write_text(
        "site_id: site-a\n"
        "router: {endpoint: tcp/127.0.0.1:17447}\n"
        "frames_file: frames.yaml\n"
        "device_queries: {max_concurrency: 2, single_timeout_ms: 25, total_timeout_ms: 100}\n"
        "websocket: {queue_capacity: 4}\n",
        encoding="utf-8",
    )
    loaded = load_gateway_config(gateway_path)
    assert loaded.frames_response().model_dump(mode="json") == {
        "default_frame": "map3",
        "transforms": [],
    }
    assert loaded.device_queries.single_timeout_s == 0.025


def test_static_dir_config_resolves_and_requires_index(tmp_path: Path) -> None:
    """The optional static directory resolves relative paths and fails closed."""
    _write_frames(tmp_path)
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<html></html>\n", encoding="utf-8")

    valid = _valid_gateway_mapping()
    valid["static_dir"] = "web"
    config = parse_gateway_config(valid, base_dir=tmp_path)
    assert config.static_dir == web.resolve()

    not_directory = tmp_path / "file.txt"
    not_directory.write_text("not a directory", encoding="utf-8")
    invalid_cases: list[tuple[object, str]] = [
        ("", "static_dir must be a non-empty string"),
        (" ", "static_dir must be a non-empty string"),
        (1, "static_dir must be a non-empty string"),
        ("missing", "static_dir must be an existing directory"),
        ("file.txt", "static_dir must be an existing directory"),
    ]
    empty = tmp_path / "empty"
    empty.mkdir()
    invalid_cases.append(("empty", "static_dir must contain index.html"))

    for value, message in invalid_cases:
        candidate = _valid_gateway_mapping()
        candidate["static_dir"] = value
        with pytest.raises(GatewayConfigError, match=message):
            parse_gateway_config(candidate, base_dir=tmp_path)


@pytest.mark.parametrize(
    ("name", "yaml_text", "message"),
    [
        (
            "duplicate_top_key",
            "default_frame: map1\ndefault_frame: map2\ntransforms: []\n",
            "duplicate key",
        ),
        (
            "duplicate_nested_key",
            "default_frame: map1\n"
            "transforms:\n"
            "  - parent: map1\n"
            "    child: map2\n"
            "    translation: {x: 1.0, x: 2.0}\n",
            "duplicate key",
        ),
        (
            "self_loop",
            "default_frame: map1\ntransforms:\n  - {parent: map1, child: map1}\n",
            "itself",
        ),
        (
            "long_cycle",
            "default_frame: map1\n"
            "transforms:\n"
            "  - {parent: map1, child: map2}\n"
            "  - {parent: map2, child: map3}\n"
            "  - {parent: map3, child: map1}\n",
            "cycle",
        ),
        (
            "multiple_parents",
            "default_frame: map1\n"
            "transforms:\n"
            "  - {parent: map1, child: map2}\n"
            "  - {parent: map3, child: map2}\n",
            "multiple parents",
        ),
        (
            "duplicate_edge",
            "default_frame: map1\n"
            "transforms:\n"
            "  - {parent: map1, child: map2}\n"
            "  - {parent: map1, child: map2}\n",
            "duplicates edge",
        ),
        (
            "empty_frame_id",
            "default_frame: ''\ntransforms: []\n",
            "non-empty",
        ),
        (
            "surrounding_whitespace",
            "default_frame: ' map1'\ntransforms: []\n",
            "surrounding whitespace",
        ),
        (
            "non_string_frame_id",
            "default_frame: map1\ntransforms:\n  - {parent: 1, child: map2}\n",
            "frame identifier must be a string",
        ),
        (
            "non_finite_translation",
            "default_frame: map1\n"
            "transforms:\n"
            "  - parent: map1\n"
            "    child: map2\n"
            "    translation: {x: .nan}\n",
            "finite",
        ),
        (
            "boolean_translation",
            "default_frame: map1\n"
            "transforms:\n"
            "  - parent: map1\n"
            "    child: map2\n"
            "    translation: {x: true}\n",
            "finite number",
        ),
        (
            "unknown_top_key",
            "default_frame: map1\ntransforms: []\nextra: true\n",
            "unknown keys",
        ),
        (
            "missing_default_frame",
            "transforms: []\n",
            "requires default_frame",
        ),
        (
            "transforms_not_list",
            "default_frame: map1\ntransforms: {}\n",
            "transforms list",
        ),
        ("invalid_yaml", "default_frame: [\n", "invalid YAML"),
        ("non_mapping_root", "- map1\n", "must be a mapping"),
    ],
)
def test_invalid_frame_yaml_fails_closed(
    tmp_path: Path,
    name: str,
    yaml_text: str,
    message: str,
) -> None:
    """G06: duplicate keys, bad topology, and invalid values fail before startup."""
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(GatewayConfigError, match=message):
        load_frame_graph(path)


def test_gateway_config_rejects_invalid_values(tmp_path: Path) -> None:
    """All Gateway local limits fail closed with explicit field errors."""
    _write_frames(tmp_path)
    invalid_cases: list[tuple[dict[str, object], str]] = []

    unknown = _valid_gateway_mapping()
    unknown["unexpected"] = True
    invalid_cases.append((unknown, "unknown fields"))

    blank_site = _valid_gateway_mapping()
    blank_site["site_id"] = " "
    invalid_cases.append((blank_site, "site_id must be a non-empty string"))

    bad_router = _valid_gateway_mapping()
    bad_router["router"] = []
    invalid_cases.append((bad_router, "router must be a mapping"))

    unknown_router = _valid_gateway_mapping()
    unknown_router["router"] = {"endpoint": "tcp/127.0.0.1:17447", "extra": 1}
    invalid_cases.append((unknown_router, "router contains unknown fields"))

    blank_endpoint = _valid_gateway_mapping()
    blank_endpoint["router"] = {"endpoint": " "}
    invalid_cases.append((blank_endpoint, "router.endpoint must be a non-empty string"))

    blank_frames_file = _valid_gateway_mapping()
    blank_frames_file["frames_file"] = " "
    invalid_cases.append((blank_frames_file, "frames_file must be a non-empty string"))

    bad_queries = _valid_gateway_mapping()
    bad_queries["device_queries"] = []
    invalid_cases.append((bad_queries, "device_queries must be a mapping"))

    unknown_query = _valid_gateway_mapping()
    unknown_query["device_queries"] = {
        "max_concurrency": 8,
        "single_timeout_ms": 500,
        "total_timeout_ms": 2000,
        "extra": 1,
    }
    invalid_cases.append((unknown_query, "device_queries contains unknown fields"))

    for key, value, message in (
        ("max_concurrency", 0, "positive integer"),
        ("max_concurrency", True, "positive integer"),
        ("single_timeout_ms", 0, "positive finite"),
        ("single_timeout_ms", math.inf, "positive finite"),
        ("single_timeout_ms", "500", "positive finite"),
        ("total_timeout_ms", -1, "positive finite"),
    ):
        candidate = _valid_gateway_mapping()
        queries = cast(dict[str, object], candidate["device_queries"])
        queries[key] = value
        invalid_cases.append((candidate, message))

    over_budget = _valid_gateway_mapping()
    cast(dict[str, object], over_budget["device_queries"])["single_timeout_ms"] = 3000
    invalid_cases.append((over_budget, "must not exceed"))

    bad_websocket = _valid_gateway_mapping()
    bad_websocket["websocket"] = "bad"
    invalid_cases.append((bad_websocket, "websocket must be a mapping"))

    unknown_websocket = _valid_gateway_mapping()
    unknown_websocket["websocket"] = {"queue_capacity": 128, "extra": 1}
    invalid_cases.append((unknown_websocket, "websocket contains unknown fields"))

    for capacity in (0, False):
        bad_capacity = _valid_gateway_mapping()
        bad_capacity["websocket"] = {"queue_capacity": capacity}
        invalid_cases.append((bad_capacity, "queue_capacity must be a positive integer"))

    for mapping, message in invalid_cases:
        with pytest.raises(GatewayConfigError, match=message):
            parse_gateway_config(mapping, base_dir=tmp_path)

    with pytest.raises(GatewayConfigError, match="must be a mapping"):
        parse_gateway_config(cast(dict[str, object], []), base_dir=tmp_path)
    with pytest.raises(GatewayConfigError, match="keys must be strings"):
        parse_gateway_config(cast(dict[str, object], {1: "frames.yaml"}), base_dir=tmp_path)


def test_gateway_config_loader_rejects_duplicate_and_bad_yaml(tmp_path: Path) -> None:
    """Gateway YAML itself also rejects duplicate keys, bad syntax, and missing files."""
    _write_frames(tmp_path)
    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "site_id: site-a\n"
        "router: {endpoint: tcp/127.0.0.1:17447}\n"
        "frames_file: frames.yaml\n"
        "websocket: {queue_capacity: 4}\n"
        "websocket: {queue_capacity: 8}\n",
        encoding="utf-8",
    )
    with pytest.raises(GatewayConfigError, match="duplicate key"):
        load_gateway_config(duplicate)

    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("frames_file: [\n", encoding="utf-8")
    with pytest.raises(GatewayConfigError, match="invalid YAML"):
        load_gateway_config(malformed)

    non_mapping = tmp_path / "non-mapping.yaml"
    non_mapping.write_text("- item\n", encoding="utf-8")
    with pytest.raises(GatewayConfigError, match="must be a mapping"):
        load_gateway_config(non_mapping)

    missing = tmp_path / "missing.yaml"
    missing_mapping = _valid_gateway_mapping()
    missing_mapping["frames_file"] = "not-there.yaml"
    with pytest.raises(GatewayConfigError, match="cannot read frame configuration"):
        parse_gateway_config(missing_mapping, base_dir=tmp_path)
    with pytest.raises(GatewayConfigError, match="cannot read Gateway configuration"):
        load_gateway_config(missing)


def test_gateway_config_copies_are_independent(tmp_path: Path) -> None:
    """Validated config retains immutable quaternion and transform values."""
    _write_frames(tmp_path)
    mapping = copy.deepcopy(_valid_gateway_mapping())
    config = parse_gateway_config(mapping, base_dir=tmp_path)
    first = config.frames_response()
    second = config.frames_response()
    assert first == second
    assert first is not second
    assert math.isclose(
        first.transforms[0].rotation.w,
        0.7071067811865476,
        rel_tol=0.0,
        abs_tol=1e-12,
    )
