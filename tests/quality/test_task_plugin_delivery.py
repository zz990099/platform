"""Boundary and validator checks for the Phase 5 task plugin delivery example."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, cast

import pytest
from scripts.check_task_plugin_delivery import (
    validate_host_summary,
    validate_plugin_summary,
)

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_EXAMPLE = (
    ROOT
    / "examples"
    / "task_control"
    / "example_plugin"
    / "src"
    / "example_task_plugin"
    / "example_move_to.py"
)

pytestmark = pytest.mark.unit


def _goal_summary(task_type: str) -> dict[str, object]:
    return {
        "task_type": task_type,
        "action_uid": "navigation/navigate",
        "device_id": "UAV-001",
        "has_header": False,
        "speed_mps": 1.0,
        "target": {"frame_id": "map2", "x": 20.0, "y": 35.0, "z": 0.0},
    }


def _plugin_summary() -> dict[str, object]:
    return {
        "core_available": {
            "device_manager": False,
            "mock_adapter": False,
            "resource_manager": False,
            "task_control": False,
        },
        "entry_points": {
            "example_move_to": "example_task_plugin.example_move_to:ExampleMoveToTask",
            "move_to": "builtin_tasks.move_to:MoveToTask",
        },
        "builtin_goal": _goal_summary("move_to"),
        "external_goal": _goal_summary("example_move_to"),
        "invalid_target_rejected": True,
        "module_origins": {
            "builtin_tasks": "site-packages/builtin_tasks/__init__.py",
            "common_geometry_pb2": ("site-packages/command_platform/common/v1/geometry_pb2.py"),
            "command_platform_sdk": "site-packages/command_platform_sdk/__init__.py",
            "device_pb2": "site-packages/command_platform/devices/v1/device_pb2.py",
            "example_task_plugin": "site-packages/example_task_plugin/__init__.py",
            "move_to_pb2": ("site-packages/command_platform/builtin_tasks/v1/move_to_pb2.py"),
            "task_devkit": "site-packages/task_devkit/__init__.py",
        },
        "versions": {
            "command-platform-builtin-tasks": "0.1.0",
            "command-platform-builtin-task-contracts": "0.1.0",
            "command-platform-common-contracts": "0.1.0",
            "command-platform-device-contracts": "0.1.0",
            "command-platform-example-task-plugin": "0.1.0",
            "command-platform-sdk": "0.1.0",
            "command-platform-task-devkit": "0.1.0",
        },
    }


def _host_summary() -> dict[str, object]:
    type_info = {
        "display_name": "Display",
        "description": "Description",
        "params_type": "command_platform.builtin_tasks.v1.MoveToParams",
        "feedback_type": "command_platform.devices.v1.NavigateFeedback",
        "result_type": "command_platform.devices.v1.NavigateResult",
    }
    return {
        "core_available": {
            "device_manager": False,
            "mock_adapter": False,
            "resource_manager": False,
        },
        "entry_points": {
            "example_move_to": "example_task_plugin.example_move_to:ExampleMoveToTask",
            "move_to": "builtin_tasks.move_to:MoveToTask",
        },
        "task_types": ["example_move_to", "move_to"],
        "action_specs": {"navigation/navigate": "command_platform.devices.v1.Navigation.Navigate"},
        "type_infos": {
            "example_move_to": dict(type_info),
            "move_to": dict(type_info),
        },
        "goals": {},
        "goals_independent": True,
        "module_origins": {
            "builtin_tasks": "site-packages/builtin_tasks/__init__.py",
            "common_geometry_pb2": ("site-packages/command_platform/common/v1/geometry_pb2.py"),
            "command_platform_sdk": "site-packages/command_platform_sdk/__init__.py",
            "device_navigation_pb2": (
                "site-packages/command_platform/devices/v1/navigation_pb2.py"
            ),
            "example_task_plugin": "site-packages/example_task_plugin/__init__.py",
            "move_to_pb2": ("site-packages/command_platform/builtin_tasks/v1/move_to_pb2.py"),
            "task_control": "site-packages/task_control/__init__.py",
            "task_control_pb2": ("site-packages/command_platform/tasks/v1/task_control_pb2.py"),
            "task_devkit": "site-packages/task_devkit/__init__.py",
        },
        "versions": {
            "command-platform-builtin-tasks": "0.1.0",
            "command-platform-builtin-task-contracts": "0.1.0",
            "command-platform-common-contracts": "0.1.0",
            "command-platform-device-contracts": "0.1.0",
            "command-platform-example-task-plugin": "0.1.0",
            "command-platform-runtime": "0.1.0",
            "command-platform-sdk": "0.1.0",
            "command-platform-task-contracts": "0.1.0",
            "command-platform-task-control": "0.1.0",
            "command-platform-task-devkit": "0.1.0",
        },
    }


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level != 0:
            roots.add(".")
    return roots


def test_task_plugin_example_keeps_public_import_boundaries() -> None:
    """The external example depends only on public contracts, SDK, and Task DevKit."""
    roots = _import_roots(PLUGIN_EXAMPLE)
    assert "tests" not in roots
    assert "." not in roots
    assert "task_control" not in roots
    assert "device_manager" not in roots
    assert "task_devkit" in roots
    assert "command_platform_sdk" in roots
    assert "command_platform" in roots


def test_plugin_summary_validator_requires_isolated_public_installation() -> None:
    """The plugin-only manifest rejects Core leakage and wrong entry points."""
    summary = _plugin_summary()
    validate_plugin_summary(summary)

    leaked: dict[str, Any] = dict(summary)
    leaked["core_available"] = {
        "device_manager": False,
        "mock_adapter": False,
        "resource_manager": False,
        "task_control": True,
    }
    with pytest.raises(RuntimeError, match="unexpectedly provides task_control"):
        validate_plugin_summary(leaked)

    wrong_entry: dict[str, Any] = dict(summary)
    wrong_entry["entry_points"] = {
        "move_to": "builtin_tasks.move_to:MoveToTask",
    }
    with pytest.raises(RuntimeError, match="plugin entry points"):
        validate_plugin_summary(wrong_entry)

    wrong_goal: dict[str, Any] = dict(summary)
    wrong_goal["builtin_goal"] = {
        **_goal_summary("move_to"),
        "has_header": True,
    }
    with pytest.raises(RuntimeError, match="built-in goal summary"):
        validate_plugin_summary(wrong_goal)

    source_path: dict[str, Any] = dict(summary)
    origins = cast(dict[str, object], summary["module_origins"])
    source_path["module_origins"] = {
        **origins,
        "task_devkit": "/home/example/task_devkit/__init__.py",
    }
    with pytest.raises(RuntimeError, match="site-packages"):
        validate_plugin_summary(source_path)


def test_host_summary_validator_requires_shared_contract_and_goal_isolation() -> None:
    """The host manifest rejects missing definitions, contract drift, and shared Goals."""
    summary = _host_summary()
    validate_host_summary(summary)

    wrong_types: dict[str, Any] = dict(summary)
    wrong_types["task_types"] = ["move_to"]
    with pytest.raises(RuntimeError, match="unexpected task types"):
        validate_host_summary(wrong_types)

    wrong_action: dict[str, Any] = dict(summary)
    wrong_action["action_specs"] = {}
    with pytest.raises(RuntimeError, match="unexpected action specs"):
        validate_host_summary(wrong_action)

    shared_goal: dict[str, Any] = dict(summary)
    shared_goal["goals_independent"] = False
    with pytest.raises(RuntimeError, match="shared mutable Goal state"):
        validate_host_summary(shared_goal)

    wrong_info: dict[str, Any] = dict(summary)
    infos = cast(dict[str, object], summary["type_infos"])
    first_info = cast(dict[str, object], infos["move_to"])
    wrong_info["type_infos"] = {
        **infos,
        "move_to": {**first_info, "feedback_type": "wrong.Type"},
    }
    with pytest.raises(RuntimeError, match="unexpected feedback_type"):
        validate_host_summary(wrong_info)

    leaked_core: dict[str, Any] = dict(summary)
    leaked_core["core_available"] = {
        "device_manager": True,
        "mock_adapter": False,
        "resource_manager": False,
    }
    with pytest.raises(RuntimeError, match="unexpectedly provides device_manager"):
        validate_host_summary(leaked_core)
