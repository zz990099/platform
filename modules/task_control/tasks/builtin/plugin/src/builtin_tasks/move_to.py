"""Built-in task that navigates one device to a local target."""

from __future__ import annotations

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import ActionSpec
from task_devkit import InvalidTaskParams, TaskDefinition

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


class MoveToTask(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    """Translate MoveToParams into one NavigateGoal without setting its task header."""

    task_type = "move_to"
    display_name = "前往目标位置"
    description = "控制指定设备前往给定坐标"
    params_type = move_to_pb2.MoveToParams
    action_uid = "navigation/navigate"
    action_spec = NAVIGATE_SPEC

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        if not params.device_id.strip():
            raise InvalidTaskParams("move_to requires a non-empty device_id")
        if not params.HasField("target"):
            raise InvalidTaskParams("move_to requires a target")
        goal = navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal
