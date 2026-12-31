"""Unit tests for pure preemption and handoff helpers."""

from __future__ import annotations

import math
from collections.abc import Generator
from dataclasses import dataclass
from typing import cast
from uuid import uuid4

import pytest

from command_platform_action_utils.preemption import (
    HandoffWindow,
    build_handoff_window,
    evaluate_preemption,
    validate_handoff_timeout,
)
from command_platform_sdk import AcceptedGoal
from command_platform_sdk.platform.contract.v1 import action_pb2

pytestmark = pytest.mark.unit

type TestAcceptedGoal = AcceptedGoal[
    action_pb2.SubmitRequest,
    action_pb2.CancelRequest,
    action_pb2.GetResultRequest,
]


@dataclass
class _FakeGoal:
    stop_requested_at: float | None

    @property
    def goal_id(self) -> object:
        return uuid4()

    @property
    def status(self) -> action_pb2.GoalStatus:
        return action_pb2.GOAL_STATUS_ACCEPTED


class _CustomAwaitable:
    def __await__(self) -> Generator[None, None, bool]:
        if False:
            yield None
        return True


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.25, 0.25),
        (5, 5.0),
    ],
)
def test_validate_handoff_timeout_accepts_positive_finite_numbers(
    value: float,
    expected: float,
) -> None:
    assert validate_handoff_timeout(value) == expected


@pytest.mark.parametrize(
    ("value", "exception_type"),
    [
        (True, TypeError),
        ("5", TypeError),
        (None, TypeError),
        (0.0, ValueError),
        (-1.0, ValueError),
        (math.inf, ValueError),
        (math.nan, ValueError),
    ],
)
def test_validate_handoff_timeout_rejects_invalid_values(
    value: object,
    exception_type: type[Exception],
) -> None:
    with pytest.raises(exception_type, match="handoff_timeout_s"):
        validate_handoff_timeout(value)


def test_evaluate_preemption_requires_exact_synchronous_true() -> None:
    current = cast(TestAcceptedGoal, object())
    incoming = cast(TestAcceptedGoal, object())

    assert evaluate_preemption(None, current, incoming) is False
    assert evaluate_preemption(lambda _current, _incoming: True, current, incoming) is True
    assert evaluate_preemption(lambda _current, _incoming: False, current, incoming) is False
    assert (
        evaluate_preemption(
            cast(object, lambda _current, _incoming: 1),  # type: ignore[arg-type]
            current,
            incoming,
        )
        is False
    )


def test_evaluate_preemption_rejects_exception_awaitable_and_coroutine() -> None:
    current = cast(TestAcceptedGoal, object())
    incoming = cast(TestAcceptedGoal, object())

    def raising(_current: object, _incoming: object) -> bool:
        raise RuntimeError("policy failed")

    async def async_policy(_current: object, _incoming: object) -> bool:
        return True

    def returning_coroutine(_current: object, _incoming: object) -> bool:
        return cast(bool, async_policy(None, None))

    def returning_custom(_current: object, _incoming: object) -> bool:
        return cast(bool, _CustomAwaitable())

    assert evaluate_preemption(raising, current, incoming) is False
    assert evaluate_preemption(returning_coroutine, current, incoming) is False
    assert evaluate_preemption(returning_custom, current, incoming) is False


def test_handoff_window_tracks_identity_remaining_and_exact_expiry() -> None:
    current = cast(
        TestAcceptedGoal,
        _FakeGoal(stop_requested_at=10.0),
    )
    other = cast(
        TestAcceptedGoal,
        _FakeGoal(stop_requested_at=10.0),
    )

    window = build_handoff_window(current, 5.0)
    assert window is not None
    assert window.matches(current)
    assert not window.matches(other)
    assert not window.matches(None)
    assert window.remaining(12.0) == 3.0
    assert window.remaining(16.0) == 0.0
    assert not window.is_expired(14.999)
    assert window.is_expired(15.0)
    assert window.is_expired(15.1)

    assert (
        build_handoff_window(
            cast(TestAcceptedGoal, _FakeGoal(stop_requested_at=None)),
            5.0,
        )
        is None
    )
    assert HandoffWindow(current_goal=current, deadline=15.0).deadline == 15.0
