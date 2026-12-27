"""Pure preemption decisions and handoff deadlines for SimpleActionServer."""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable
from dataclasses import dataclass

from google.protobuf import message

from command_platform_sdk import AcceptedGoal

PREEMPT_REASON = "PREEMPT"
PREEMPTED_REASON = "PREEMPTED"
SUPERSEDED_REASON = "SUPERSEDED"
HANDOFF_TIMEOUT_REASON = "HANDOFF_TIMEOUT"
PREDECESSOR_CLEANUP_FAILED_REASON = "PREDECESSOR_CLEANUP_FAILED"
DEFAULT_PREEMPTION_DENIED_REASON = "DEVICE_BUSY"
DEFAULT_HANDOFF_TIMEOUT_S = 5.0

type PreemptionPolicy[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[
    [
        AcceptedGoal[GoalT, FeedbackT, ResultT],
        AcceptedGoal[GoalT, FeedbackT, ResultT],
    ],
    bool,
]


@dataclass(frozen=True, slots=True)
class HandoffWindow[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Immutable handoff deadline bound to one original current Goal object."""

    current_goal: AcceptedGoal[GoalT, FeedbackT, ResultT]
    deadline: float

    def matches(
        self,
        current_goal: AcceptedGoal[GoalT, FeedbackT, ResultT] | None,
    ) -> bool:
        """Return whether a later operation still refers to the original current object."""
        return current_goal is self.current_goal

    def remaining(self, now: float) -> float:
        """Return the non-negative time remaining before the handoff deadline."""
        return max(0.0, self.deadline - now)

    def is_expired(self, now: float) -> bool:
        """Return whether the handoff deadline has been reached."""
        return now >= self.deadline


def validate_handoff_timeout(value: object) -> float:
    """Require a positive finite handoff timeout in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("handoff_timeout_s must be a positive finite number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("handoff_timeout_s must be a positive finite number")
    return float(value)


def evaluate_preemption[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](
    policy: PreemptionPolicy[GoalT, FeedbackT, ResultT] | None,
    current: AcceptedGoal[GoalT, FeedbackT, ResultT],
    incoming: AcceptedGoal[GoalT, FeedbackT, ResultT],
) -> bool:
    """Evaluate one synchronous preemption policy; only exact ``True`` allows it."""
    if policy is None:
        return False
    try:
        raw_decision: object = policy(current, incoming)
    except Exception:
        return False
    if inspect.isawaitable(raw_decision):
        if inspect.iscoroutine(raw_decision):
            raw_decision.close()
        return False
    return raw_decision is True


def build_handoff_window[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](
    current_goal: AcceptedGoal[GoalT, FeedbackT, ResultT],
    timeout_s: float,
) -> HandoffWindow[GoalT, FeedbackT, ResultT] | None:
    """Create one deadline from the current Goal's immutable first stop time."""
    requested_at = current_goal.stop_requested_at
    if requested_at is None:
        return None
    return HandoffWindow(
        current_goal=current_goal,
        deadline=requested_at + timeout_s,
    )
