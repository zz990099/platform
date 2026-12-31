"""Built-in MoveToTask declaration, validation, and copy-isolation tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from builtin_tasks import MoveToTask
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from task_devkit import InvalidTaskParams

pytestmark = pytest.mark.unit


def _params(*, device_id: str = "UAV-001") -> move_to_pb2.MoveToParams:
    return move_to_pb2.MoveToParams(
        device_id=device_id,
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


def test_move_to_declaration_matches_frozen_task_contract() -> None:
    """MoveToTask binds the public params and exact navigation Action."""
    task = MoveToTask()
    assert task.task_type == "move_to"
    assert task.display_name == "前往目标位置"
    assert task.description == "控制指定设备前往给定坐标"
    assert task.params_type is move_to_pb2.MoveToParams
    assert task.action_uid == "navigation/navigate"
    assert task.action_spec.contract == "command_platform.devices.v1.Navigation.Navigate"
    assert task.action_spec.goal_type is navigation_pb2.NavigateGoal
    assert task.action_spec.feedback_type is navigation_pb2.NavigateFeedback
    assert task.action_spec.result_type is navigation_pb2.NavigateResult


def test_move_to_builds_an_independent_goal_without_writing_header() -> None:
    """The plugin copies business input and leaves task identity to TaskManager."""
    params = _params()
    goal = MoveToTask().build_goal(params)

    assert not goal.HasField("header")
    assert goal.device_id == "UAV-001"
    assert goal.speed_mps == 1.0
    assert goal.target == params.target
    assert goal.target is not params.target

    goal.target.local.x = 99.0
    goal.device_id = "UAV-999"
    assert params.target.local.x == 20.0
    assert params.device_id == "UAV-001"

    params.target.local.y = -5.0
    assert goal.target.local.y == 35.0


@pytest.mark.parametrize("device_id", ["", "   "])
def test_move_to_rejects_missing_device_id(device_id: str) -> None:
    """A concrete task plugin rejects a blank target device before submission."""
    with pytest.raises(InvalidTaskParams, match="device_id"):
        MoveToTask().build_goal(_params(device_id=device_id))


def test_move_to_rejects_missing_target() -> None:
    """The target Position message must be present, including an explicit default."""
    with pytest.raises(InvalidTaskParams, match="target"):
        MoveToTask().build_goal(move_to_pb2.MoveToParams(device_id="UAV-001"))


def test_parallel_move_to_constructions_do_not_share_goal_or_params() -> None:
    """Two concurrent builders keep their Goal messages and inputs isolated."""
    barrier = Barrier(2)

    def build(device_id: str) -> tuple[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]:
        params = _params(device_id=device_id)
        barrier.wait(timeout=5)
        return params, MoveToTask().build_goal(params)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(build, "UAV-001")
        second_future = executor.submit(build, "UAV-002")
        first_params, first_goal = first_future.result(timeout=10)
        second_params, second_goal = second_future.result(timeout=10)

    assert first_goal is not second_goal
    assert first_goal.target is not second_goal.target
    first_goal.target.local.x = 111.0
    assert second_goal.target.local.x == 20.0
    assert first_params.device_id == "UAV-001"
    assert second_params.device_id == "UAV-002"
