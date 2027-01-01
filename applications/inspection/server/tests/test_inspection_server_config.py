"""Configuration validation checks for the standalone inspection example."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from inspection_server.__main__ import parse_args
from inspection_server.config import (
    InspectionServerSettings,
    load_settings,
    settings_from_mapping,
)

pytestmark = pytest.mark.unit


def test_packaged_settings_and_external_override(tmp_path: Path) -> None:
    """The default resource and an external partial file decode to validated settings."""
    packaged = load_settings()
    assert packaged.max_concurrent_goals == 4
    assert packaged.max_goals == 16
    assert packaged.navigation_speed_mps == 1.0

    path = tmp_path / "inspection-server.json"
    path.write_text(json.dumps({"tick_period_ms": 10}), encoding="utf-8")
    assert load_settings(path).tick_period_ms == 10
    assert settings_from_mapping({"max_concurrent_goals": 2, "max_goals": 4}).max_goals == 4


@pytest.mark.parametrize(
    ("value", "error", "message"),
    (
        (cast(Any, ["not-object"]), TypeError, "JSON object"),
        ({1: "bad-key"}, TypeError, "keys must be strings"),
        ({"unknown": 1}, ValueError, "unknown fields"),
        ({"max_concurrent_goals": True}, TypeError, "max_concurrent_goals"),
        ({"max_concurrent_goals": 0}, ValueError, "max_concurrent_goals"),
        ({"max_goals": 4, "max_concurrent_goals": 4}, ValueError, "greater"),
        ({"tick_period_ms": False}, TypeError, "tick_period_ms"),
        ({"tick_period_ms": -1}, ValueError, "tick_period_ms"),
        ({"navigation_speed_mps": "fast"}, TypeError, "navigation_speed_mps"),
        ({"navigation_speed_mps": float("nan")}, ValueError, "navigation_speed_mps"),
    ),
)
def test_invalid_settings_are_rejected(
    value: object,
    error: type[Exception],
    message: str,
) -> None:
    """Wrong types, unknown fields, and non-positive values fail before serving."""
    with pytest.raises(error, match=message):
        settings_from_mapping(value)


def test_missing_or_malformed_file_is_reported(tmp_path: Path) -> None:
    """Filesystem and JSON errors identify configuration loading."""
    with pytest.raises(ValueError, match="cannot load inspection server configuration"):
        load_settings(tmp_path / "missing.json")
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot load inspection server configuration"):
        load_settings(malformed)


def test_direct_settings_type_and_cli_defaults() -> None:
    """Direct settings and the parser reject bad input while CLI flags are optional."""
    with pytest.raises(TypeError, match="positive integer"):
        InspectionServerSettings(max_concurrent_goals=cast(Any, True))
    args = parse_args(["--endpoint", "tcp/127.0.0.1:7447"])
    assert args.endpoint == "tcp/127.0.0.1:7447"
    assert args.config is None
    assert args.ready_file is None
    assert args.xml is None
    with_xml = parse_args(
        [
            "--endpoint",
            "tcp/127.0.0.1:7447",
            "--xml",
            "/opt/command-platform/inspection-tree.xml",
        ]
    )
    assert with_xml.xml == Path("/opt/command-platform/inspection-tree.xml")
