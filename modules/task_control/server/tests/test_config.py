"""Task Control static configuration parsing tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from task_control import (
    TaskControlConfig,
    TaskControlConfigError,
    load_task_control_config,
    parse_task_control_config,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_CONFIG = ROOT / "examples" / "task_control" / "mock.yaml"


def _valid_mapping() -> dict[str, object]:
    return {
        "router": {"endpoint": "tcp/127.0.0.1:7447"},
        "task_control": {"max_tasks": 100, "result_timeout": 60},
    }


def test_parse_config_accepts_valid_mapping() -> None:
    """Valid fields normalize result retention to a float."""
    assert parse_task_control_config(_valid_mapping()) == TaskControlConfig(
        max_tasks=100,
        result_timeout_s=60.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )


def test_load_config_reads_example_yaml() -> None:
    """The checked-in example loads with the documented limits and endpoint."""
    assert load_task_control_config(EXAMPLE_CONFIG) == TaskControlConfig(
        max_tasks=1000,
        result_timeout_s=3600.0,
        router_endpoint="tcp/127.0.0.1:17447",
    )


def test_parse_config_rejects_invalid_values() -> None:
    """Unknown, missing, wrong-typed, and non-finite fields are rejected."""
    invalid_cases: tuple[tuple[tuple[str, ...], object, str], ...] = (
        (("extra",), True, "unknown fields"),
        (("router",), [], "router must be a mapping"),
        (("router",), {}, "router.endpoint"),
        (("router",), {"endpoint": " ", "extra": 1}, "unknown fields"),
        (("task_control",), [], "task_control must be a mapping"),
        (("task_control",), {}, "task_control.max_tasks"),
        (("task_control",), {"max_tasks": 1, "result_timeout": 1, "extra": 1}, "unknown fields"),
    )
    for path, value, message in invalid_cases:
        raw = _valid_mapping()
        if len(path) == 1:
            raw[path[0]] = value
        else:
            cast(dict[str, object], raw[path[0]])[path[1]] = value
        with pytest.raises(TaskControlConfigError, match=message):
            parse_task_control_config(raw)

    for max_tasks in (True, 0, -1, 1.5, "1"):
        raw = _valid_mapping()
        cast(dict[str, object], raw["task_control"])["max_tasks"] = max_tasks
        with pytest.raises(TaskControlConfigError, match=r"task_control\.max_tasks"):
            parse_task_control_config(raw)

    for timeout in (True, 0, -1.0, float("nan"), float("inf"), "1"):
        raw = _valid_mapping()
        cast(dict[str, object], raw["task_control"])["result_timeout"] = timeout
        with pytest.raises(TaskControlConfigError, match=r"task_control\.result_timeout"):
            parse_task_control_config(raw)


def test_parse_config_rejects_non_mapping_and_non_string_keys() -> None:
    """Top-level configuration must be a string-keyed mapping."""
    with pytest.raises(TaskControlConfigError, match="must be a mapping"):
        parse_task_control_config(cast(Any, []))
    with pytest.raises(TaskControlConfigError, match="keys must be strings"):
        parse_task_control_config(cast(Any, {1: "bad"}))


def test_load_config_rejects_missing_invalid_and_duplicate_yaml(tmp_path: Path) -> None:
    """Unreadable files, malformed YAML, duplicates, and non-mappings fail."""
    with pytest.raises(TaskControlConfigError, match="cannot read config file"):
        load_task_control_config(tmp_path / "missing.yaml")

    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("router: [unterminated\n", encoding="utf-8")
    with pytest.raises(TaskControlConfigError, match="invalid YAML"):
        load_task_control_config(invalid)

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "router:\n"
        "  endpoint: tcp/127.0.0.1:1\n"
        "  endpoint: tcp/127.0.0.1:2\n"
        "task_control: {max_tasks: 1, result_timeout: 1}\n",
        encoding="utf-8",
    )
    with pytest.raises(TaskControlConfigError, match="duplicate key"):
        load_task_control_config(duplicate)

    list_root = tmp_path / "list.yaml"
    list_root.write_text("- item\n", encoding="utf-8")
    with pytest.raises(TaskControlConfigError, match="must be a mapping"):
        load_task_control_config(list_root)
