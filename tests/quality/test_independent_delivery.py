"""Static delivery-boundary checks for the standalone Phase 1 examples."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from scripts.check_contract_install import validate_standard_result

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
    """I01: the standard example imports no optional utility, Core, or test helpers."""
    path = EXAMPLES / "standard_round_trip.py"
    roots = _import_roots(path)
    assert "command_platform_sdk" in roots
    assert "command_platform" in roots
    assert "command_platform_action_utils" not in roots
    assert "command_platform_spatial" not in roots
    assert "command_platform_utils" not in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert {"send_goal", "result"} <= _call_attributes(path)


def test_preemption_example_adds_action_utils_only_for_server() -> None:
    """I02: the preemption example keeps the ActionClient flow and adds action-utils."""
    standard = EXAMPLES / "standard_round_trip.py"
    preemption = EXAMPLES / "preemptible_round_trip.py"
    roots = _import_roots(preemption)
    assert "command_platform_action_utils" in roots
    assert "command_platform_spatial" not in roots
    assert "command_platform_utils" not in roots
    assert "tests" not in roots
    assert "device_manager" not in roots
    assert "task_control" not in roots
    assert "ActionClient" in preemption.read_text(encoding="utf-8")
    assert "SimpleActionServer" in preemption.read_text(encoding="utf-8")
    assert {"send_goal", "result"} <= _call_attributes(preemption)
    assert {"send_goal", "result"} <= _call_attributes(standard)


def _standard_summary(feedback: list[int]) -> dict[str, object]:
    """Build one successful standard-example summary for validator tests."""
    return {
        "action_done": 3,
        "action_feedback": feedback,
        "action_status": "SUCCEEDED",
        "live_sequence": 2,
        "service_reply": "pong:delivery",
    }


@pytest.mark.parametrize("feedback", [[], [3], [2, 3], [1, 2, 3]])
def test_standard_delivery_accepts_lossy_action_feedback(feedback: list[int]) -> None:
    """LIVE Action feedback may be absent or arrive as any ordered subset."""
    validate_standard_result(_standard_summary(feedback))


@pytest.mark.parametrize("feedback", [[0], [4], [1, 1], [3, 2], [1, 4]])
def test_standard_delivery_rejects_invalid_action_feedback(feedback: list[int]) -> None:
    """Observed feedback must remain in range without duplicates or reordering."""
    with pytest.raises(RuntimeError, match="ordered subset"):
        validate_standard_result(_standard_summary(feedback))
