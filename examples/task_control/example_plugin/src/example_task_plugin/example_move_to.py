"""Example external task definition sharing the built-in navigation Action."""

from __future__ import annotations

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec
from task_devkit import InvalidTaskParams, TaskDefinition

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


class ExampleMoveToTask(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    """Third-party example that constructs a NavigateGoal through Task DevKit."""

    task_type = "example_move_to"
    display_name = "示例移动任务"
    description = "通过公共 Task DevKit 注册的第三方示例任务"
    params_type = move_to_pb2.MoveToParams
    action_uid = "navigation/navigate"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        if not params.device_id.strip():
            raise InvalidTaskParams("example_move_to requires a non-empty device_id")
        if not params.HasField("target"):
            raise InvalidTaskParams("example_move_to requires a target")
        goal = navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal
