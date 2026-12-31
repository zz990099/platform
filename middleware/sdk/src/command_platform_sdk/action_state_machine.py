"""Pure Goal status transition rules for the generic ActionServer."""

from __future__ import annotations

from command_platform_sdk.platform.contract.v1 import action_pb2

_TERMINAL_STATUSES = frozenset[action_pb2.GoalStatus](
    (
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    )
)

_ALLOWED_TRANSITIONS: dict[
    action_pb2.GoalStatus,
    frozenset[action_pb2.GoalStatus],
] = {
    action_pb2.GOAL_STATUS_ACCEPTED: frozenset(
        (
            action_pb2.GOAL_STATUS_EXECUTING,
            action_pb2.GOAL_STATUS_CANCELING,
            action_pb2.GOAL_STATUS_ABORTED,
        )
    ),
    action_pb2.GOAL_STATUS_EXECUTING: frozenset(
        (
            action_pb2.GOAL_STATUS_CANCELING,
            action_pb2.GOAL_STATUS_SUCCEEDED,
            action_pb2.GOAL_STATUS_CANCELED,
            action_pb2.GOAL_STATUS_ABORTED,
        )
    ),
    action_pb2.GOAL_STATUS_CANCELING: frozenset(
        (
            action_pb2.GOAL_STATUS_SUCCEEDED,
            action_pb2.GOAL_STATUS_CANCELED,
            action_pb2.GOAL_STATUS_ABORTED,
        )
    ),
}


class InvalidGoalTransition(RuntimeError):
    """Raised when a Goal attempts a transition outside the frozen state graph."""

    def __init__(
        self,
        current: action_pb2.GoalStatus,
        target: action_pb2.GoalStatus,
    ) -> None:
        super().__init__(f"invalid Goal transition: {int(current)} -> {int(target)}")
        self.current = current
        self.target = target


def is_terminal_status(status: action_pb2.GoalStatus) -> bool:
    """Return whether a Goal status is one of the three immutable terminal states."""
    return status in _TERMINAL_STATUSES


def require_goal_transition(
    current: action_pb2.GoalStatus,
    target: action_pb2.GoalStatus,
) -> action_pb2.GoalStatus:
    """Validate and return one directed Goal status transition."""
    allowed = _ALLOWED_TRANSITIONS.get(current)
    if allowed is None:
        raise InvalidGoalTransition(current, target)
    if target not in allowed:
        raise InvalidGoalTransition(current, target)
    return target
