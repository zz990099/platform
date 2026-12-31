"""Pure Goal status transition tests for the generic ActionServer."""

from __future__ import annotations

from typing import cast

import pytest

from command_platform_sdk.action_state_machine import (
    InvalidGoalTransition,
    is_terminal_status,
    require_goal_transition,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

pytestmark = pytest.mark.unit

_ALLOWED_TRANSITIONS: dict[
    action_pb2.GoalStatus,
    tuple[action_pb2.GoalStatus, ...],
] = {
    action_pb2.GOAL_STATUS_ACCEPTED: (
        action_pb2.GOAL_STATUS_EXECUTING,
        action_pb2.GOAL_STATUS_CANCELING,
        action_pb2.GOAL_STATUS_ABORTED,
    ),
    action_pb2.GOAL_STATUS_EXECUTING: (
        action_pb2.GOAL_STATUS_CANCELING,
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    ),
    action_pb2.GOAL_STATUS_CANCELING: (
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    ),
}

_ALL_STATUSES = (
    action_pb2.GOAL_STATUS_UNSPECIFIED,
    action_pb2.GOAL_STATUS_ACCEPTED,
    action_pb2.GOAL_STATUS_EXECUTING,
    action_pb2.GOAL_STATUS_CANCELING,
    action_pb2.GOAL_STATUS_SUCCEEDED,
    action_pb2.GOAL_STATUS_CANCELED,
    action_pb2.GOAL_STATUS_ABORTED,
)


@pytest.mark.parametrize(
    ("current", "targets"),
    tuple(_ALLOWED_TRANSITIONS.items()),
)
def test_allowed_goal_transitions_return_the_target(
    current: action_pb2.GoalStatus,
    targets: tuple[action_pb2.GoalStatus, ...],
) -> None:
    """Every directed edge in the frozen state graph is accepted."""
    for target in targets:
        assert require_goal_transition(current, target) == target


@pytest.mark.parametrize("status", _ALL_STATUSES)
def test_terminal_status_classification_covers_every_status(
    status: action_pb2.GoalStatus,
) -> None:
    """Only SUCCEEDED, CANCELED, and ABORTED are terminal."""
    expected = status in {
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    }
    assert is_terminal_status(status) is expected


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (action_pb2.GOAL_STATUS_ACCEPTED, action_pb2.GOAL_STATUS_ACCEPTED),
        (action_pb2.GOAL_STATUS_ACCEPTED, action_pb2.GOAL_STATUS_SUCCEEDED),
        (action_pb2.GOAL_STATUS_ACCEPTED, action_pb2.GOAL_STATUS_CANCELED),
        (action_pb2.GOAL_STATUS_EXECUTING, action_pb2.GOAL_STATUS_ACCEPTED),
        (action_pb2.GOAL_STATUS_EXECUTING, action_pb2.GOAL_STATUS_EXECUTING),
        (action_pb2.GOAL_STATUS_CANCELING, action_pb2.GOAL_STATUS_ACCEPTED),
        (action_pb2.GOAL_STATUS_CANCELING, action_pb2.GOAL_STATUS_EXECUTING),
        (action_pb2.GOAL_STATUS_SUCCEEDED, action_pb2.GOAL_STATUS_ABORTED),
        (action_pb2.GOAL_STATUS_CANCELED, action_pb2.GOAL_STATUS_SUCCEEDED),
        (action_pb2.GOAL_STATUS_ABORTED, action_pb2.GOAL_STATUS_CANCELED),
        (action_pb2.GOAL_STATUS_UNSPECIFIED, action_pb2.GOAL_STATUS_ACCEPTED),
    ],
)
def test_invalid_goal_transitions_fail_with_structured_details(
    current: action_pb2.GoalStatus,
    target: action_pb2.GoalStatus,
) -> None:
    """Self, backward, terminal, and unspecified transitions are rejected."""
    with pytest.raises(InvalidGoalTransition) as raised:
        require_goal_transition(current, target)
    assert raised.value.current == current
    assert raised.value.target == target
    assert "invalid Goal transition" in str(raised.value)


def test_unknown_status_values_are_rejected_without_mutating_state() -> None:
    """The state machine fails closed for runtime values outside the enum."""
    unknown = cast(action_pb2.GoalStatus, 999)
    assert not is_terminal_status(unknown)
    with pytest.raises(InvalidGoalTransition):
        require_goal_transition(unknown, action_pb2.GOAL_STATUS_EXECUTING)
    with pytest.raises(InvalidGoalTransition):
        require_goal_transition(
            action_pb2.GOAL_STATUS_ACCEPTED,
            cast(action_pb2.GoalStatus, 999),
        )
