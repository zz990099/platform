"""Standalone Inspection root Action server composed on public behavior-tree primitives."""

from __future__ import annotations

import math
from collections.abc import Callable
from types import TracebackType
from typing import Self

import py_trees
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform.inspection.v1.bindings import (
    INSPECTION_EXECUTE_SPEC,
    INSPECTION_EXECUTE_UID,
)
from command_platform_behavior_tree import (
    ActionNode,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
)
from command_platform_sdk import ActionClient, ActionSpec, Node
from inspection_server.config import InspectionServerSettings

NAVIGATION_UID = "navigation/navigate"
_NAVIGATION_METHODS = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_METHODS["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)

_GOAL_KEY = "goal"
_VALIDATION_ERROR_KEY = "validation_error"
_LAST_FEEDBACK_KEY = "last_feedback"
_LEG_KEYS = (
    ("first_feedback", "first_result", "first_failure"),
    ("second_feedback", "second_result", "second_failure"),
)

type NavigationGoalFactory = Callable[[ExecutionContext], navigation_pb2.NavigateGoal]
type NavigationClient = ActionClient[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]


class _InspectionActionNode(
    ActionNode[
        navigation_pb2.NavigateGoal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    ]
):
    """ActionNode that publishes its local failure diagnostic to the Goal Blackboard."""

    def __init__(
        self,
        name: str,
        *,
        context: ExecutionContext,
        goal: NavigationGoalFactory,
        feedback_key: str,
        result_key: str,
        failure_key: str,
        client: NavigationClient | None,
        submit_timeout_s: float,
        result_timeout_s: float,
        cleanup_timeout_s: float,
    ) -> None:
        super().__init__(
            name,
            context=context,
            spec=NAVIGATE_SPEC,
            goal=goal,
            action_uid=NAVIGATION_UID,
            client=client,
            feedback_key=feedback_key,
            result_key=result_key,
            submit_timeout_s=submit_timeout_s,
            result_timeout_s=result_timeout_s,
            cleanup_timeout_s=cleanup_timeout_s,
        )
        self._blackboard = context.blackboard
        self._failure_key = failure_key

    def update(self) -> Status:
        status = super().update()
        if status is Status.FAILURE:
            self._blackboard.set_shared(
                self._failure_key,
                self.last_failure_reason or "NAVIGATION_FAILED",
            )
        return status


def _validate_position(position: geometry_pb2.Position, *, label: str) -> None:
    if not position.HasField("local"):
        raise ValueError(f"{label} must contain a local position")
    local = position.local
    if not local.frame_id.strip():
        raise ValueError(f"{label}.local.frame_id must be non-empty")
    if not all(math.isfinite(value) for value in (local.x, local.y, local.z)):
        raise ValueError(f"{label}.local coordinates must be finite")


def _validate_goal(goal: inspection_pb2.InspectionGoal) -> None:
    if not goal.header.task_id.strip():
        raise ValueError("goal.header.task_id must be non-empty")
    if not goal.device_id.strip():
        raise ValueError("goal.device_id must be non-empty")
    if not goal.HasField("first"):
        raise ValueError("goal.first is required")
    _validate_position(goal.first, label="goal.first")
    if goal.HasField("second"):
        _validate_position(goal.second, label="goal.second")


def _inspection_goal(execution: ExecutionContext) -> inspection_pb2.InspectionGoal | None:
    raw = execution.blackboard.get_shared(_GOAL_KEY, None)
    if not isinstance(raw, inspection_pb2.InspectionGoal):
        return None
    return raw


def _navigate_result(
    execution: ExecutionContext,
    key: str,
) -> navigation_pb2.NavigateResult | None:
    raw = execution.blackboard.get(key, None)
    if not isinstance(raw, navigation_pb2.NavigateResult):
        return None
    return raw


def _navigate_feedback(
    execution: ExecutionContext,
    key: str,
) -> navigation_pb2.NavigateFeedback | None:
    raw = execution.blackboard.get(key, None)
    if not isinstance(raw, navigation_pb2.NavigateFeedback):
        return None
    return raw


def _goal_for_leg(
    execution: ExecutionContext,
    leg_index: int,
    *,
    speed_mps: float,
) -> navigation_pb2.NavigateGoal:
    goal = _inspection_goal(execution)
    if goal is None:
        raise RuntimeError("inspection Goal data is missing from the Blackboard")
    target = goal.second if leg_index == 1 else goal.first
    return navigation_pb2.NavigateGoal(
        header=goal.header,
        device_id=goal.device_id,
        target=target,
        speed_mps=speed_mps,
    )


def _copy_position(source: geometry_pb2.Position) -> geometry_pb2.Position:
    copied = geometry_pb2.Position()
    copied.CopyFrom(source)
    return copied


class InspectionServer:
    """Inspection root business service; construction needs no XML or prebuilt tree."""

    def __init__(
        self,
        node: Node,
        settings: InspectionServerSettings | None = None,
    ) -> None:
        if settings is not None and not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
            settings,
            InspectionServerSettings,
        ):
            raise TypeError("settings must be InspectionServerSettings")
        self._settings = InspectionServerSettings() if settings is None else settings
        self._server: BtActionServer[
            inspection_pb2.InspectionGoal,
            inspection_pb2.InspectionFeedback,
            inspection_pb2.InspectionResult,
        ] = BtActionServer(
            node=node,
            action_spec=INSPECTION_EXECUTE_SPEC,
            action_uid=INSPECTION_EXECUTE_UID,
            on_goal=self._prepare_goal,
            on_loop=self._map_feedback,
            on_completion=self._complete_goal,
            max_concurrent_goals=self._settings.max_concurrent_goals,
            max_goals=self._settings.max_goals,
            result_timeout=self._settings.result_timeout_s,
            tick_period_ms=self._settings.tick_period_ms,
            cleanup_timeout_s=self._settings.cleanup_timeout_s,
        )

    @property
    def settings(self) -> InspectionServerSettings:
        """Return the validated business settings."""
        return self._settings

    @property
    def uid(self) -> str:
        """Return the root Action UID."""
        return self._server.uid

    @property
    def unfinished_goal_count(self) -> int:
        """Return the number of active root Goals."""
        return self._server.unfinished_goal_count

    @property
    def is_closed(self) -> bool:
        """Return whether the root server has been released."""
        return self._server.is_closed

    async def close(self) -> None:
        """Close the composed root server after all Goals have terminated."""
        await self._server.close()

    async def __aenter__(self) -> Self:
        await self._server.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._server.__aexit__(exc_type, exc, traceback)

    async def _prepare_goal(
        self,
        execution: ExecutionContext,
        goal: inspection_pb2.InspectionGoal,
    ) -> None:
        execution.blackboard.set_shared(_GOAL_KEY, goal)
        try:
            _validate_goal(goal)
        except ValueError as exc:
            execution.blackboard.set_shared(_VALIDATION_ERROR_KEY, str(exc))
            raise

        def build_tree(
            context: ExecutionContext,
            _blackboard: object,
        ) -> Behaviour:
            first = self._new_navigation_node(
                name="InspectFirst",
                execution=context,
                leg_index=0,
            )
            if not goal.HasField("second"):
                return first
            second = self._new_navigation_node(
                name="InspectSecond",
                execution=context,
                leg_index=1,
            )
            return py_trees.composites.Sequence(
                name="Inspection",
                memory=True,
                children=[first, second],
            )

        execution.create_engine(build_tree)

    def _new_navigation_node(
        self,
        *,
        name: str,
        execution: ExecutionContext,
        leg_index: int,
        client: NavigationClient | None = None,
    ) -> ActionNode[
        navigation_pb2.NavigateGoal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    ]:
        feedback_key, result_key, failure_key = _LEG_KEYS[leg_index]
        speed_mps = self._settings.navigation_speed_mps
        return _InspectionActionNode(
            name,
            context=execution,
            goal=lambda context: _goal_for_leg(
                context,
                leg_index,
                speed_mps=speed_mps,
            ),
            feedback_key=feedback_key,
            result_key=result_key,
            failure_key=failure_key,
            client=client,
            submit_timeout_s=self._settings.navigation_submit_timeout_s,
            result_timeout_s=self._settings.navigation_result_timeout_s,
            cleanup_timeout_s=self._settings.cleanup_timeout_s,
        )

    async def _map_feedback(
        self,
        execution: ExecutionContext,
    ) -> inspection_pb2.InspectionFeedback | None:
        goal = _inspection_goal(execution)
        if goal is None:
            return None
        first_result = _navigate_result(execution, _LEG_KEYS[0][1])
        second_result = _navigate_result(execution, _LEG_KEYS[1][1])
        completed_legs = int(first_result is not None) + int(second_result is not None)
        active_leg = 1 if first_result is not None else 0
        expected_legs = 2 if goal.HasField("second") else 1
        if completed_legs >= expected_legs:
            return None
        active_feedback = _navigate_feedback(execution, _LEG_KEYS[active_leg][0])
        if active_feedback is None:
            return None
        target = goal.second if active_leg == 1 else goal.first
        feedback = inspection_pb2.InspectionFeedback(
            completed_legs=completed_legs,
            remaining_distance_m=active_feedback.remaining_distance_m,
            active_target=_copy_position(target),
        )
        encoded = feedback.SerializeToString()
        previous = execution.blackboard.get_shared(_LAST_FEEDBACK_KEY, None)
        if previous == encoded:
            return None
        execution.blackboard.set_shared(_LAST_FEEDBACK_KEY, encoded)
        return feedback

    async def _complete_goal(
        self,
        execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> inspection_pb2.InspectionResult:
        goal = _inspection_goal(execution)
        first_result = _navigate_result(execution, _LEG_KEYS[0][1])
        second_result = _navigate_result(execution, _LEG_KEYS[1][1])
        completed_legs = int(first_result is not None) + int(second_result is not None)
        expected_legs = 0 if goal is None else (2 if goal.HasField("second") else 1)
        final_position = geometry_pb2.Position()
        latest_result = second_result if second_result is not None else first_result
        if latest_result is not None and latest_result.HasField("final_position"):
            final_position.CopyFrom(latest_result.final_position)
        completed = (
            disposition is CompletionDisposition.SUCCEEDED
            and goal is not None
            and completed_legs == expected_legs
        )
        error_reason = ""
        if not completed:
            if disposition is CompletionDisposition.CANCELED:
                error_reason = "CANCELED"
            else:
                raw_validation_error = execution.blackboard.get_shared(
                    _VALIDATION_ERROR_KEY,
                    None,
                )
                failures = [
                    raw
                    for key in (_LEG_KEYS[0][2], _LEG_KEYS[1][2])
                    if isinstance(
                        (raw := execution.blackboard.get_shared(key, None)),
                        str,
                    )
                ]
                if isinstance(raw_validation_error, str):
                    error_reason = raw_validation_error
                elif failures:
                    error_reason = "; ".join(failures)
                else:
                    error_reason = "NAVIGATION_FAILED"
        return inspection_pb2.InspectionResult(
            completed=completed,
            completed_legs=completed_legs,
            final_position=final_position,
            error_reason=error_reason,
        )


__all__ = [
    "NAVIGATE_SPEC",
    "NAVIGATION_UID",
    "InspectionServer",
]
