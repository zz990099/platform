"""Public inspection contract metadata and serialization checks."""

from __future__ import annotations

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.inspection.v1 import bindings, inspection_pb2

pytestmark = pytest.mark.unit


def test_inspection_action_binding_and_messages_round_trip() -> None:
    """The example root uses its own public Action contract."""
    assert bindings.INSPECTION_EXECUTE_UID == "inspection/execute"
    assert bindings.INSPECTION_EXECUTE_SPEC.contract == (
        "command_platform.inspection.v1.Inspection.Execute"
    )
    assert bindings.INSPECTION_EXECUTE_SPEC.method.name == "Execute"
    assert bindings.INSPECTION_EXECUTE_SPEC.goal_type is inspection_pb2.InspectionGoal
    assert bindings.INSPECTION_EXECUTE_SPEC.feedback_type is inspection_pb2.InspectionFeedback
    assert bindings.INSPECTION_EXECUTE_SPEC.result_type is inspection_pb2.InspectionResult

    first = geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=0.0)
    )
    second = geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map1", x=3.0, y=4.0, z=0.0)
    )
    goal = inspection_pb2.InspectionGoal(
        header=task_pb2.TaskHeader(task_id="inspection-contract-task"),
        device_id="UAV-001",
        first=first,
        second=second,
        behavior_tree_url="/opt/command-platform/inspection-tree.xml",
    )
    assert inspection_pb2.InspectionGoal.FromString(goal.SerializeToString()) == goal
    assert goal.header.task_id == "inspection-contract-task"
    assert goal.HasField("first")
    assert goal.HasField("second")
    assert goal.behavior_tree_url == "/opt/command-platform/inspection-tree.xml"

    feedback = inspection_pb2.InspectionFeedback(
        completed_legs=1,
        remaining_distance_m=0.5,
        active_target=second,
    )
    assert inspection_pb2.InspectionFeedback.FromString(feedback.SerializeToString()) == feedback

    result = inspection_pb2.InspectionResult(
        completed=True,
        completed_legs=2,
        final_position=second,
        error_reason="",
    )
    assert inspection_pb2.InspectionResult.FromString(result.SerializeToString()) == result
