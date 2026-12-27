"""Static delivery-boundary checks for the standalone Phase 1 examples."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "phase1"

pytestmark = pytest.mark.unit


def _import_roots(path: Path) -> set[str]:
    """Return top-level imported module roots for one Python source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _call_attributes(path: Path) -> set[str]:
    """Return attribute names invoked by one Python source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


def test_standard_example_depends_only_on_sdk_and_contracts() -> None:
    """I01: the standard example imports no utils, Core, or test helpers."""
    path = EXAMPLES / "standard_round_trip.py"
    roots = _import_roots(path)
    assert "command_platform_sdk" in roots
    assert "command_platform" in roots
    assert "command_platform_utils" not in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert {"send_goal", "result"} <= _call_attributes(path)


def test_preemption_example_adds_utils_only_for_server() -> None:
    """I02: the preemption example keeps the ActionClient flow and adds utils."""
    standard = EXAMPLES / "standard_round_trip.py"
    preemption = EXAMPLES / "preemptible_round_trip.py"
    roots = _import_roots(preemption)
    assert "command_platform_utils" in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert "ActionClient" in preemption.read_text(encoding="utf-8")
    assert "SimpleActionServer" in preemption.read_text(encoding="utf-8")
    assert {"send_goal", "result"} <= _call_attributes(preemption)
    assert {"send_goal", "result"} <= _call_attributes(standard)
