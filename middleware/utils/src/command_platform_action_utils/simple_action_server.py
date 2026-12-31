"""Single-execution, preemptible ActionServer built on the public SDK API."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from functools import partial
from types import TracebackType
from typing import Self
from uuid import UUID

from google.protobuf import message

from command_platform_action_utils.preemption import (
    DEFAULT_HANDOFF_TIMEOUT_S,
    DEFAULT_PREEMPTION_DENIED_REASON,
    HANDOFF_TIMEOUT_REASON,
    PREDECESSOR_CLEANUP_FAILED_REASON,
    PREEMPT_REASON,
    PREEMPTED_REASON,
    SUPERSEDED_REASON,
    HandoffWindow,
    PreemptionPolicy,
    build_handoff_window,
    evaluate_preemption,
    validate_handoff_timeout,
)
from command_platform_sdk import (
    AcceptedGoal,
    ActionServer,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

type SubmitDecision[GoalT: message.Message] = Callable[[GoalT], bool]
type CancelDecision[
    GoalT: message.Message,
    FeedbackT: message.Message,
] = Callable[[GoalContext[GoalT, FeedbackT]], bool]
type ExecuteHandler[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[[GoalContext[GoalT, FeedbackT]], Awaitable[Outcome[ResultT]]]
type Sleep = Callable[[float], Awaitable[None]]


def _is_async_callable(callback: object) -> bool:
    """Return whether a value is an async function or async callable object."""
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _require_sync_callback(callback: object, *, label: str) -> None:
    """Require a synchronous callable used on the event-loop decision path."""
    if not callable(callback) or _is_async_callable(callback):
        raise TypeError(f"{label} must be a synchronous callable")


def _require_async_callback(callback: object, *, label: str) -> None:
    """Require an asynchronous callable for execution or timer waiting."""
    if not _is_async_callable(callback):
        raise TypeError(f"{label} must be an async callable")


def _require_max_goals(value: object) -> int:
    """Require enough protocol capacity for current, pending, and replacement Goals."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_goals must be an integer of at least 3")
    if value < 3:
        raise ValueError("SimpleActionServer requires max_goals of at least 3")
    return value


def _require_reason(value: object) -> str:
    """Require a non-empty reason string for a terminal outcome."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("preemption_denied_reason must be a non-empty string")
    return value


def _allow_all(_argument: object) -> bool:
    """Accept every submission or cancellation when no policy was provided."""
    return True


class SimpleActionServer[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Compose ActionServer with one current slot, one pending slot, and one executor."""

    def __init__(
        self,
        node: Node,
        *,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        execute: ExecuteHandler[GoalT, FeedbackT, ResultT],
        allow_preempt: PreemptionPolicy[GoalT, FeedbackT, ResultT] | None = None,
        on_submit: SubmitDecision[GoalT] | None = None,
        on_cancel: CancelDecision[GoalT, FeedbackT] | None = None,
        handoff_timeout_s: float = DEFAULT_HANDOFF_TIMEOUT_S,
        preemption_denied_reason: str = DEFAULT_PREEMPTION_DENIED_REASON,
        max_goals: int | None = None,
        result_timeout: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        _require_async_callback(execute, label="execute")
        if allow_preempt is not None:
            _require_sync_callback(allow_preempt, label="allow_preempt")
        submit_decision: SubmitDecision[GoalT] = _allow_all if on_submit is None else on_submit
        cancel_decision: CancelDecision[GoalT, FeedbackT] = (
            _allow_all if on_cancel is None else on_cancel
        )
        _require_sync_callback(submit_decision, label="on_submit")
        _require_sync_callback(cancel_decision, label="on_cancel")
        _require_sync_callback(clock, label="clock")
        _require_async_callback(sleep, label="sleep")
        validated_timeout = validate_handoff_timeout(handoff_timeout_s)
        validated_denied_reason = _require_reason(preemption_denied_reason)
        validated_max_goals = None if max_goals is None else _require_max_goals(max_goals)

        self._loop = asyncio.get_running_loop()
        self._execute = execute
        self._allow_preempt = allow_preempt
        self._on_submit = submit_decision
        self._on_cancel_decision = cancel_decision
        self._handoff_timeout_s = validated_timeout
        self._preemption_denied_reason = validated_denied_reason
        self._clock = clock
        self._sleep = sleep
        self._current_goal: AcceptedGoal[GoalT, FeedbackT, ResultT] | None = None
        self._current_task: asyncio.Task[None] | None = None
        self._current_execution_failed = False
        self._pending_goal: AcceptedGoal[GoalT, FeedbackT, ResultT] | None = None
        self._handoff_window: HandoffWindow[GoalT, FeedbackT, ResultT] | None = None
        self._handoff_task: asyncio.Task[None] | None = None

        self._server: ActionServer[GoalT, FeedbackT, ResultT] = node.create_action_server(
            uid,
            spec,
            on_submit=self._accept_submission,
            on_cancel=self._accept_cancellation,
            on_execute=self._execute_goal,
            max_goals=validated_max_goals,
            result_timeout=result_timeout,
            scheduler=self._schedule,
            clock=self._clock,
        )

    @property
    def uid(self) -> str:
        """Return the concrete Action UID."""
        return self._server.uid

    @property
    def spec(self) -> ActionSpec[GoalT, FeedbackT, ResultT]:
        """Return the validated Action binding."""
        return self._server.spec

    @property
    def max_goals(self) -> int:
        """Return the underlying protocol capacity."""
        return self._server.max_goals

    @property
    def result_timeout(self) -> float:
        """Return the terminal result retention period in seconds."""
        return self._server.result_timeout

    @property
    def result_waiter_count(self) -> int:
        """Return the number of active held get_result queries."""
        return self._server.result_waiter_count

    @property
    def result_waiter_capacity(self) -> int:
        """Return the fixed internal capacity for held get_result queries."""
        return self._server.result_waiter_capacity

    @property
    def is_closed(self) -> bool:
        """Return whether the underlying ActionServer has been released."""
        return self._server.is_closed

    @property
    def goal_count(self) -> int:
        """Return the underlying Goal table size after expired terminal cleanup."""
        return self._server.goal_count

    @property
    def unfinished_goal_count(self) -> int:
        """Return how many underlying Goals have not reached a terminal status."""
        return self._server.unfinished_goal_count

    def submit_goal(self, goal_id: UUID, goal: GoalT) -> action_pb2.SubmitReply:
        """Validate and admit one Goal through the underlying ActionServer."""
        return self._server.submit_goal(goal_id, goal)

    def cancel_goal(self, goal_id: UUID) -> action_pb2.CancelReply:
        """Apply one user cancellation through the underlying ActionServer."""
        return self._server.cancel_goal(goal_id)

    def goal_status(self, goal_id: UUID) -> action_pb2.GoalStatus | None:
        """Return one retained Goal status from the underlying server."""
        return self._server.goal_status(goal_id)

    def goal_result(self, goal_id: UUID) -> action_pb2.GoalResult | None:
        """Return one terminal Goal result from the underlying server."""
        return self._server.goal_result(goal_id)

    async def wait_for_result(self, goal_id: UUID) -> action_pb2.GoalResult | None:
        """Wait on the underlying Goal's shared terminal Future."""
        return await self._server.wait_for_result(goal_id)

    async def close(self) -> None:
        """Release the server only after all underlying Goals are terminal."""
        await self._server.close()
        self._cancel_handoff_watch()
        self._current_goal = None
        self._current_task = None
        self._current_execution_failed = False
        self._pending_goal = None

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
        self._cancel_handoff_watch()
        self._current_goal = None
        self._current_task = None
        self._current_execution_failed = False
        self._pending_goal = None

    def _accept_submission(self, goal: GoalT) -> bool:
        """Forward one synchronous submission decision to the caller."""
        return self._on_submit(goal)

    def _accept_cancellation(self, context: GoalContext[GoalT, FeedbackT]) -> bool:
        """Forward cancellation and clear a pending slot only after explicit consent."""
        decision = self._on_cancel_decision(context)
        if decision is True:
            pending = self._pending_goal
            if pending is not None and pending.goal_id == context.goal_id:
                self._pending_goal = None
                self._cancel_handoff_watch()
        return decision

    async def _execute_goal(
        self,
        context: GoalContext[GoalT, FeedbackT],
    ) -> Outcome[ResultT]:
        """Run one user executor and remember whether cleanup raised."""
        self._current_execution_failed = False
        try:
            return await self._execute(context)
        except BaseException:
            self._current_execution_failed = True
            raise

    def _schedule(
        self,
        incoming: AcceptedGoal[GoalT, FeedbackT, ResultT],
    ) -> None:
        """Decide whether one newly admitted Goal starts, queues, or aborts."""
        self._settle_ready_current()
        current = self._current_goal
        if current is None:
            self._start_current(incoming)
            return

        self._supersede_pending()
        if not evaluate_preemption(self._allow_preempt, current, incoming):
            incoming.abort(self._preemption_denied_reason)
            return

        self._pending_goal = incoming
        if not current.stop_requested:
            current.request_stop(PREEMPT_REASON)
        if current.status == action_pb2.GOAL_STATUS_ACCEPTED:
            current.abort(PREEMPTED_REASON)
        self._ensure_handoff_window(current)

    def _supersede_pending(self) -> None:
        """Abort one active previous pending Goal without touching a terminal record."""
        previous = self._pending_goal
        self._pending_goal = None
        if previous is not None:
            previous.abort(SUPERSEDED_REASON)

    def _start_current(
        self,
        goal: AcceptedGoal[GoalT, FeedbackT, ResultT],
    ) -> None:
        """Start one accepted Goal as the sole current execution."""
        self._cancel_handoff_watch()
        self._current_goal = goal
        self._current_task = None
        self._current_execution_failed = False
        try:
            task = goal.start()
        except BaseException:
            if self._current_goal is goal:
                self._current_goal = None
            raise
        if task is None:
            if self._current_goal is goal:
                self._current_goal = None
            return
        self._current_task = task
        task.add_done_callback(partial(self._on_execution_done, goal))

    def _settle_ready_current(self) -> None:
        """Finish a terminal current Goal once its underlying execution task is done."""
        current = self._current_goal
        task = self._current_task
        if current is None or not current.is_terminal:
            return
        self._finish_current(task)

    def _on_execution_done(
        self,
        goal: AcceptedGoal[GoalT, FeedbackT, ResultT],
        task: asyncio.Task[None],
    ) -> None:
        """Handle one completed current execution task without touching a newer round."""
        if self._current_goal is not goal or self._current_task is not task:
            return
        self._finish_current(task)

    def _finish_current(
        self,
        task: asyncio.Task[None] | None,
    ) -> None:
        """Resolve the pending slot after the original execution task has exited."""
        failed = self._current_execution_failed or (task is not None and task.cancelled())

        self._current_goal = None
        self._current_task = None
        self._current_execution_failed = False
        self._cancel_handoff_watch()

        pending = self._pending_goal
        self._pending_goal = None
        if pending is None or pending.is_terminal:
            return
        if failed:
            pending.abort(PREDECESSOR_CLEANUP_FAILED_REASON)
            return
        self._start_current(pending)

    def _ensure_handoff_window(
        self,
        current: AcceptedGoal[GoalT, FeedbackT, ResultT],
    ) -> None:
        """Arm or retain the single deadline derived from the original stop time."""
        existing = self._handoff_window
        if (
            existing is not None
            and existing.matches(current)
            and self._handoff_task is not None
            and not self._handoff_task.done()
        ):
            return

        window = build_handoff_window(current, self._handoff_timeout_s)
        if window is None:
            return
        if window.is_expired(self._clock()):
            self._cancel_handoff_watch()
            self._expire_pending(window)
            return

        self._cancel_handoff_watch()
        self._handoff_window = window
        self._handoff_task = self._loop.create_task(self._watch_handoff(window))

    async def _watch_handoff(
        self,
        window: HandoffWindow[GoalT, FeedbackT, ResultT],
    ) -> None:
        """Expire only the pending Goal that belongs to the original current object."""
        try:
            while True:
                remaining = window.remaining(self._clock())
                if remaining <= 0:
                    self._expire_pending(window)
                    return
                await self._sleep(remaining)
        except asyncio.CancelledError:
            return
        finally:
            task = asyncio.current_task()
            if self._handoff_task is task:
                self._handoff_task = None
                self._handoff_window = None

    def _expire_pending(
        self,
        window: HandoffWindow[GoalT, FeedbackT, ResultT],
    ) -> None:
        """Abort the pending Goal only when the current slot still matches the window."""
        if not window.matches(self._current_goal):
            return
        pending = self._pending_goal
        self._pending_goal = None
        if pending is not None:
            pending.abort(HANDOFF_TIMEOUT_REASON)

    def _cancel_handoff_watch(self) -> None:
        """Cancel and detach the current handoff timer, if any."""
        task = self._handoff_task
        self._handoff_task = None
        self._handoff_window = None
        if task is not None and not task.done():
            task.cancel()
