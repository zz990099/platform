"""Public TaskDefinition behavior and typing-constraint tests."""

from __future__ import annotations

from typing import Any, cast

import pytest

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec
from task_devkit import InvalidTaskParams, TaskDefinition

pytestmark = pytest.mark.unit

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


class _ExampleDefinition(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    task_type = "example"
    display_name = "Example"
    description = "Example task definition"
    params_type = move_to_pb2.MoveToParams
    action_uid = "navigation/navigate"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        return navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            target=geometry_pb2.Position(local=geometry_pb2.LocalPosition(x=params.speed_mps)),
        )


def test_task_definition_is_abstract_and_rejects_missing_build_goal() -> None:
    """A plugin class must implement build_goal before it can be instantiated."""
    with pytest.raises(TypeError):
        cast(Any, TaskDefinition)()


def test_concrete_task_definition_builds_a_goal() -> None:
    """A stateless subclass supplies declarations and synchronous Goal construction."""
    definition = _ExampleDefinition()
    goal = definition.build_goal(move_to_pb2.MoveToParams(device_id="UAV-001", speed_mps=1.5))

    assert definition.task_type == "example"
    assert definition.params_type is move_to_pb2.MoveToParams
    assert goal.device_id == "UAV-001"
    assert goal.target.local.x == 1.5


def test_invalid_task_params_is_a_value_error() -> None:
    """Plugins can report parameter rejection through the public exception type."""
    assert issubclass(InvalidTaskParams, ValueError)
    with pytest.raises(InvalidTaskParams, match="subject rejected"):
        raise InvalidTaskParams("subject rejected")
