"""Unified ActionServer binding, device routing, and goal parameter checks."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

from google.protobuf import message

from command_platform.common.v1 import task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActionServer, ActionSpec, GoalContext, Node, Outcome
from device_devkit import ActionDeclaration, DeclarationTable, DeviceInstance
from device_manager.index import DeviceIndex

_NAVIGATE_UID = "navigation/navigate"
_GET_LIMITS_UID = "navigation/get_limits"


class _TaskGoal(Protocol):
    header: task_pb2.TaskHeader
    device_id: str


type _DeviceActionHandler = Callable[
    [DeviceInstance, GoalContext[Any, Any]],
    Awaitable[Outcome[Any]],
]


@dataclass(frozen=True, slots=True)
class ActionRoute:
    """Resolved Action declaration and exact online device target."""

    uid: str
    spec: ActionSpec[Any, Any, Any]
    instance: DeviceInstance
    session_generation: int
    handler: _DeviceActionHandler


@dataclass(frozen=True, slots=True)
class ActionRouteFailure:
    """Condition that aborts an Action before any resource acquisition."""

    reason: str


class ActionExecutor(Protocol):
    """Explicit execution boundary receiving routed Actions and cancellation signals."""

    async def execute(
        self,
        route: ActionRoute,
        context: GoalContext[Any, Any],
    ) -> Outcome[Any]:
        """Execute one validated route under the owning arbitration contract."""
        ...

    def cancel(self, context: GoalContext[Any, Any]) -> None:
        """Signal that the accepted Goal has requested cooperative cancellation."""
        ...


def validate_action_submission(goal: message.Message) -> bool:
    """Accept only Action goals with non-empty task_id and device_id."""
    task_goal = cast(_TaskGoal, goal)
    return bool(task_goal.header.task_id.strip()) and bool(task_goal.device_id.strip())


async def route_action(
    uid: str,
    goal: message.Message,
    *,
    index: DeviceIndex,
) -> ActionRoute | ActionRouteFailure:
    """Resolve one Action target and validate action-specific parameters."""
    task_goal = cast(_TaskGoal, goal)
    device_id = task_goal.device_id
    if not device_id.strip():
        return ActionRouteFailure("DEVICE_NOT_FOUND")
    instance = index.get(device_id)
    if instance is None:
        return ActionRouteFailure("DEVICE_NOT_FOUND")
    state = index.get_state(device_id)
    if state is None:
        return ActionRouteFailure("DEVICE_OFFLINE")
    state_failure = _state_action_failure(uid, instance, state)
    if state_failure is not None:
        return state_failure

    generation = instance.session_generation
    validation_failure = await _validate_action_parameters(
        uid=uid,
        goal=goal,
        instance=instance,
        state=state,
    )
    if instance.session_generation != generation:
        return ActionRouteFailure("DEVICE_OFFLINE")
    if validation_failure is not None:
        return validation_failure
    return ActionRoute(
        uid=uid,
        spec=instance.action_spec(uid),
        instance=instance,
        session_generation=generation,
        handler=instance.action_handler(uid),
    )


def _state_action_failure(
    uid: str,
    instance: DeviceInstance,
    state: device_pb2.DeviceState,
) -> ActionRouteFailure | None:
    if not state.connected:
        return ActionRouteFailure("DEVICE_OFFLINE")
    if uid not in instance.supported_actions:
        return ActionRouteFailure("UNSUPPORTED_ACTION")
    return None


def recheck_action_route(
    route: ActionRoute,
    *,
    index: DeviceIndex,
) -> ActionRouteFailure | None:
    """Recheck target identity, online state, and support after acquisition."""
    current = index.get(route.instance.device_id)
    if current is not route.instance:
        return ActionRouteFailure("DEVICE_NOT_FOUND")
    if route.instance.session_generation != route.session_generation:
        return ActionRouteFailure("DEVICE_OFFLINE")
    state = index.get_state(route.instance.device_id)
    if state is None:
        return ActionRouteFailure("DEVICE_OFFLINE")
    return _state_action_failure(route.uid, route.instance, state)


async def _validate_action_parameters(
    *,
    uid: str,
    goal: message.Message,
    instance: DeviceInstance,
    state: device_pb2.DeviceState,
) -> ActionRouteFailure | None:
    if uid != _NAVIGATE_UID:
        return None
    if not isinstance(goal, navigation_pb2.NavigateGoal):
        return ActionRouteFailure("UNSUPPORTED_ACTION")
    return await _validate_navigate_goal(goal, instance=instance, state=state)


def _valid_frame_id(frame_id: str) -> bool:
    return bool(frame_id) and frame_id == frame_id.strip()


async def _validate_navigate_goal(
    goal: navigation_pb2.NavigateGoal,
    *,
    instance: DeviceInstance,
    state: device_pb2.DeviceState,
) -> ActionRouteFailure | None:
    if goal.target.WhichOneof("value") != "local":
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    target = goal.target.local
    if not _valid_frame_id(target.frame_id):
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    if not (math.isfinite(target.x) and math.isfinite(target.y) and math.isfinite(target.z)):
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    if target.z != 0.0:
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    if not state.HasField("pose") or state.pose.position.WhichOneof("value") != "local":
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    current_frame = state.pose.position.local.frame_id
    if not _valid_frame_id(current_frame) or current_frame != target.frame_id:
        return ActionRouteFailure("UNSUPPORTED_FRAME")
    return await _validate_navigation_speed(goal, instance=instance)


async def _validate_navigation_speed(
    goal: navigation_pb2.NavigateGoal,
    *,
    instance: DeviceInstance,
) -> ActionRouteFailure | None:
    speed = goal.speed_mps
    if not math.isfinite(speed) or speed <= 0.0:
        return ActionRouteFailure("INVALID_SPEED")
    if _GET_LIMITS_UID not in instance.supported_services:
        return None
    handler = instance.service_handler(_GET_LIMITS_UID)
    reply = await handler(
        instance,
        navigation_pb2.GetLimitsRequest(device_id=instance.device_id),
    )
    if isinstance(reply, navigation_pb2.GetLimitsReply) and reply.WhichOneof("outcome") == "limits":
        limits = reply.limits
        if not (limits.min_speed_mps <= speed <= limits.max_speed_mps):
            return ActionRouteFailure("INVALID_SPEED")
    return None


def bind_action_servers(
    *,
    node: Node,
    index: DeviceIndex,
    declarations: DeclarationTable,
    executor: ActionExecutor,
    max_goals: int,
    result_timeout: float,
    accepting: Callable[[], bool] | None = None,
) -> dict[str, ActionServer[Any, Any, Any]]:
    """Create one ordinary ActionServer per merged Action UID using an explicit executor."""
    servers: dict[str, ActionServer[Any, Any, Any]] = {}
    for declaration in declarations.entries:
        if not isinstance(declaration, ActionDeclaration):
            continue
        servers[declaration.uid] = _bind_action_server(
            node=node,
            declaration=declaration,
            index=index,
            executor=executor,
            max_goals=max_goals,
            result_timeout=result_timeout,
            accepting=accepting,
        )
    return servers


def _bind_action_server(
    *,
    node: Node,
    declaration: ActionDeclaration,
    index: DeviceIndex,
    executor: ActionExecutor,
    max_goals: int,
    result_timeout: float,
    accepting: Callable[[], bool] | None,
) -> ActionServer[Any, Any, Any]:
    uid = declaration.uid
    can_accept = (lambda: True) if accepting is None else accepting

    def on_submit(goal: Any) -> bool:
        return validate_action_submission(goal) and can_accept()

    def on_cancel(context: GoalContext[Any, Any]) -> bool:
        executor.cancel(context)
        return True

    async def on_execute(context: GoalContext[Any, Any]) -> Outcome[Any]:
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")
        route = await route_action(uid, context.goal, index=index)
        if isinstance(route, ActionRouteFailure):
            return Outcome.aborted(route.reason)
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")
        return await executor.execute(route, context)

    return node.create_action_server(
        uid,
        declaration.spec,
        on_submit=on_submit,
        on_cancel=on_cancel,
        on_execute=on_execute,
        max_goals=max_goals,
        result_timeout=result_timeout,
    )


__all__ = [
    "ActionExecutor",
    "ActionRoute",
    "ActionRouteFailure",
    "bind_action_servers",
    "recheck_action_route",
    "route_action",
    "validate_action_submission",
]
