"""Composed SDK ActionServer with one isolated behavior-tree engine per Goal."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from enum import Enum
from types import MappingProxyType, TracebackType
from typing import Self, cast
from uuid import UUID

from google.protobuf import message
from py_trees.common import Status

from command_platform_behavior_tree.context import (
    EngineNotCreatedError,
    ExecutionContext,
)
from command_platform_behavior_tree.engine import BehaviorTreeEngine
from command_platform_behavior_tree.plugins import assemble_node_registry
from command_platform_behavior_tree.registry import NodeRegistry
from command_platform_behavior_tree.runtime import (
    NODE_RUNTIME_DEPENDENCY,
    NodeRuntime,
)
from command_platform_sdk import (
    ActionServer,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

DEFAULT_TICK_PERIOD_MS = 50
_DEFAULT_MAX_CONCURRENT_GOALS = 1
_DEFAULT_MAX_GOALS = 64
_DEFAULT_RESULT_TIMEOUT_S = 3600.0
_DEFAULT_CLEANUP_TIMEOUT_S = 5.0

type GoalPreparation[GoalT: message.Message] = Callable[
    [ExecutionContext, GoalT],
    Awaitable[None],
]
type FeedbackMapper[FeedbackT: message.Message] = Callable[
    [ExecutionContext],
    Awaitable[FeedbackT | None],
]
type CompletionMapper[ResultT: message.Message] = Callable[
    [ExecutionContext, CompletionDisposition],
    Awaitable[ResultT | None],
]
type Sleep = Callable[[float], Awaitable[None]]


class CompletionDisposition(Enum):
    """Candidate disposition passed to the business completion mapper."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


def _is_async_callable(callback: object) -> bool:
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _require_async_callback(callback: object, *, label: str) -> None:
    if not _is_async_callable(callback):
        raise TypeError(f"{label} must be an async callable")


def _require_sync_callable(callback: object, *, label: str) -> None:
    if not callable(callback) or _is_async_callable(callback):
        raise TypeError(f"{label} must be a synchronous callable")


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be a positive integer")
    if value <= 0:
        raise ValueError(f"{label} must be positive")
    return value


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return converted


class BtActionServer[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Compose the public SDK ActionServer with per-Goal behavior-tree execution."""

    def __init__(
        self,
        node: Node,
        action_spec: ActionSpec[GoalT, FeedbackT, ResultT],
        action_uid: str,
        on_goal: GoalPreparation[GoalT],
        on_completion: CompletionMapper[ResultT],
        *,
        on_loop: FeedbackMapper[FeedbackT] | None = None,
        max_concurrent_goals: int = _DEFAULT_MAX_CONCURRENT_GOALS,
        max_goals: int = _DEFAULT_MAX_GOALS,
        result_timeout: float = _DEFAULT_RESULT_TIMEOUT_S,
        tick_period_ms: int = DEFAULT_TICK_PERIOD_MS,
        cleanup_timeout_s: float = _DEFAULT_CLEANUP_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        node_registry: NodeRegistry | None = None,
        bt_plugins: Sequence[str] | None = None,
        dependencies: Mapping[str, object] | None = None,
    ) -> None:
        if not isinstance(node, Node):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("node must be a command_platform_sdk.Node")
        _require_async_callback(on_goal, label="on_goal")
        _require_async_callback(on_completion, label="on_completion")
        if on_loop is not None:
            _require_async_callback(on_loop, label="on_loop")
        if node_registry is not None and not isinstance(node_registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("node_registry must be a NodeRegistry")
        if dependencies is not None and not isinstance(dependencies, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("dependencies must be a mapping")
        _require_sync_callable(clock, label="clock")
        _require_async_callback(sleep, label="sleep")

        validated_max_concurrent = _require_positive_int(
            max_concurrent_goals,
            label="max_concurrent_goals",
        )
        validated_max_goals = _require_positive_int(max_goals, label="max_goals")
        if validated_max_concurrent >= validated_max_goals:
            raise ValueError("max_goals must be greater than max_concurrent_goals")
        validated_result_timeout = _require_positive_finite(
            result_timeout,
            label="result_timeout",
        )
        validated_tick_period_ms = _require_positive_int(
            tick_period_ms,
            label="tick_period_ms",
        )
        validated_cleanup_timeout = _require_positive_finite(
            cleanup_timeout_s,
            label="cleanup_timeout_s",
        )
        validated_dependencies: dict[str, object] = {}
        raw_dependencies: Mapping[object, object] = (
            {} if dependencies is None else cast(Mapping[object, object], dependencies)
        )
        for raw_name, value in raw_dependencies.items():
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ValueError("dependency names must be non-empty strings")
            if raw_name in {"node", NODE_RUNTIME_DEPENDENCY}:
                raise ValueError(f"dependency name {raw_name!r} is reserved by BtActionServer")
            validated_dependencies[raw_name] = value

        _ = asyncio.get_running_loop()
        self._node = node
        self._node_runtime = NodeRuntime(node)
        self._dependencies = MappingProxyType(validated_dependencies)
        self._action_spec = action_spec
        self._on_goal = on_goal
        self._on_completion = on_completion
        self._on_loop = on_loop
        self._node_registry = assemble_node_registry(
            local_registry=node_registry,
            bt_plugins=bt_plugins,
        )
        self._max_concurrent_goals = validated_max_concurrent
        self._tick_period_ms = validated_tick_period_ms
        self._cleanup_timeout_s = validated_cleanup_timeout
        self._clock = clock
        self._sleep = sleep
        self._executions: dict[UUID, ExecutionContext] = {}
        self._retained_tasks: set[asyncio.Task[object]] = set()
        self._server: ActionServer[GoalT, FeedbackT, ResultT] = node.create_action_server(
            action_uid,
            action_spec,
            on_submit=self._accept_submission,
            on_cancel=self._accept_cancellation,
            on_execute=self._execute_goal,
            max_goals=validated_max_goals,
            result_timeout=validated_result_timeout,
            clock=self._clock,
        )

    @property
    def uid(self) -> str:
        """Return the concrete Action UID."""
        return self._server.uid

    @property
    def spec(self) -> ActionSpec[GoalT, FeedbackT, ResultT]:
        """Return the validated root Action binding."""
        return self._server.spec

    @property
    def max_goals(self) -> int:
        """Return the SDK record-table capacity, including retained terminal records."""
        return self._server.max_goals

    @property
    def max_concurrent_goals(self) -> int:
        """Return the business cap on unfinished root Goals."""
        return self._max_concurrent_goals

    @property
    def result_timeout(self) -> float:
        """Return the terminal result retention period in seconds."""
        return self._server.result_timeout

    @property
    def tick_period_ms(self) -> int:
        """Return the configured monotonic tick period."""
        return self._tick_period_ms

    @property
    def cleanup_timeout_s(self) -> float:
        """Return the root cleanup budget in seconds."""
        return self._cleanup_timeout_s

    @property
    def node_registry(self) -> NodeRegistry:
        """Return this server's frozen node registry."""
        return self._node_registry

    @property
    def result_waiter_count(self) -> int:
        """Return active SDK result waiters."""
        return self._server.result_waiter_count

    @property
    def result_waiter_capacity(self) -> int:
        """Return the SDK fixed result-waiter capacity."""
        return self._server.result_waiter_capacity

    @property
    def is_closed(self) -> bool:
        """Return whether the underlying ActionServer has been released."""
        return self._server.is_closed

    @property
    def goal_count(self) -> int:
        """Return the current underlying Goal-record count."""
        return self._server.goal_count

    @property
    def unfinished_goal_count(self) -> int:
        """Return how many root Goals have not reached a terminal state."""
        return self._server.unfinished_goal_count

    def submit_goal(self, goal_id: UUID, goal: GoalT) -> action_pb2.SubmitReply:
        """Admit one Goal through the SDK's serialized submission path."""
        return self._server.submit_goal(goal_id, goal)

    def cancel_goal(self, goal_id: UUID) -> action_pb2.CancelReply:
        """Accept and wake cancellation through the SDK path."""
        return self._server.cancel_goal(goal_id)

    def goal_status(self, goal_id: UUID) -> action_pb2.GoalStatus | None:
        """Return the SDK Goal status."""
        return self._server.goal_status(goal_id)

    def goal_result(self, goal_id: UUID) -> action_pb2.GoalResult | None:
        """Return a retained terminal SDK Goal result."""
        return self._server.goal_result(goal_id)

    async def wait_for_result(self, goal_id: UUID) -> action_pb2.GoalResult | None:
        """Wait for the SDK Goal's shared terminal result."""
        return await self._server.wait_for_result(goal_id)

    async def close(self) -> None:
        """Close the underlying server after all root Goals have terminated."""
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

    def _accept_submission(self, _goal: GoalT) -> bool:
        return self._server.unfinished_goal_count < self._max_concurrent_goals

    def _accept_cancellation(
        self,
        context: GoalContext[GoalT, FeedbackT],
    ) -> bool:
        execution = self._executions.get(context.goal_id)
        if execution is not None:
            execution.request_stop()
        return True

    async def _execute_goal(
        self,
        goal_context: GoalContext[GoalT, FeedbackT],
    ) -> Outcome[ResultT]:
        goal_id = goal_context.goal_id
        execution = ExecutionContext(
            goal_id=goal_id,
            loop=asyncio.get_running_loop(),
            clock=self._clock,
            dependencies={
                "node": self._node,
                NODE_RUNTIME_DEPENDENCY: self._node_runtime,
                **self._dependencies,
            },
            cleanup_timeout_s=self._cleanup_timeout_s,
            external_stop_requested=lambda: goal_context.stop_requested,
            node_registry=self._node_registry,
        )
        root_operation = execution.scope.open_operation(label="root")
        self._executions[goal_id] = execution
        prepare_task: asyncio.Task[None] | None = None
        engine: BehaviorTreeEngine | None = None
        tree_status: Status | None = None
        root_failed = False
        stopped = False
        try:
            prepare_task = root_operation.spawn(
                self._run_goal_hook(self._on_goal, execution, goal_context.goal)
            )
            stopped = await self._wait_for_task_or_stop(
                prepare_task,
                execution,
                goal_context,
            )
            if stopped:
                self._cancel_task(prepare_task)
            else:
                try:
                    prepare_task.result()
                except asyncio.CancelledError:
                    root_failed = True
                except Exception:
                    root_failed = True
            root_operation.stop()

            try:
                engine = execution.engine
            except EngineNotCreatedError:
                if not stopped:
                    root_failed = True
                engine = execution._take_invalidated_engine()  # pyright: ignore[reportPrivateUsage]

            if not stopped and not root_failed and engine is not None:
                next_tick = self._clock()
                tree_status = Status.RUNNING
                while True:
                    if self._stop_observed(execution, goal_context):
                        stopped = True
                        break
                    try:
                        tree_status = engine.tick()
                    except Exception:
                        root_failed = True
                        tree_status = Status.INVALID
                        break
                    if tree_status is not Status.RUNNING:
                        break
                    feedback_ok = await self._run_optional_feedback(
                        execution,
                        goal_context,
                    )
                    if feedback_ok is None:
                        stopped = self._stop_observed(execution, goal_context)
                        break
                    if not feedback_ok:
                        root_failed = True
                        break
                    next_tick = self._next_tick_deadline(next_tick)
                    if await self._wait_until_or_stop(next_tick, execution, goal_context):
                        stopped = True
                        break

            if self._stop_observed(execution, goal_context):
                stopped = True
            if stopped and not goal_context.stop_requested:
                root_failed = True

            stop_requested_at = goal_context.stop_requested_at
            cleanup_deadline = (
                stop_requested_at if stop_requested_at is not None else self._clock()
            ) + self._cleanup_timeout_s
            execution.request_stop(deadline=cleanup_deadline)
            cleanup_failed = False
            if engine is not None and tree_status not in (None, Status.SUCCESS, Status.FAILURE):
                try:
                    engine.stop()
                except Exception:
                    root_failed = True
                    cleanup_failed = True
            self._cancel_task(prepare_task)

            cleanup_ok = await execution.scope.wait_cleanup(deadline=cleanup_deadline)
            completion_result: ResultT | None = None
            completion_failed = False
            if cleanup_ok and not cleanup_failed:
                disposition = self._completion_disposition(
                    goal_context,
                    root_failed=root_failed,
                    tree_status=tree_status,
                )
                completion_task = root_operation._spawn_business_after_stop(  # pyright: ignore[reportPrivateUsage]
                    self._run_completion_hook(
                        self._on_completion,
                        execution,
                        disposition,
                    )
                )
                cleanup_ok = await execution.scope.wait_cleanup(deadline=cleanup_deadline)
                if cleanup_ok:
                    if completion_task.cancelled():
                        completion_failed = True
                    else:
                        completion_error = completion_task.exception()
                        if completion_error is not None:
                            completion_failed = True
                        else:
                            raw_result: object = completion_task.result()
                            if raw_result is None:
                                completion_result = None
                            elif isinstance(
                                raw_result,
                                self._action_spec.result_type,
                            ):
                                completion_result = raw_result
                            else:
                                completion_failed = True
            if engine is not None:
                engine.shutdown()
                if execution.scope.cleanup_failure_reason is not None:
                    cleanup_ok = False
            if not cleanup_ok:
                self._retain_pending_tasks(execution)

            stop_reason = goal_context.stop_reason
            if not cleanup_ok:
                cleanup_reason = execution.scope.cleanup_failure_reason or "CLEANUP_TIMEOUT"
                diagnostic = execution.scope.cleanup_diagnostic
                if diagnostic is not None and diagnostic not in cleanup_reason:
                    cleanup_reason = f"{cleanup_reason}|{diagnostic}"
                return Outcome.aborted(
                    cleanup_reason,
                    result=completion_result,
                    stop_reason=stop_reason,
                )
            if cleanup_failed:
                return Outcome.aborted(
                    "CLEANUP_FAILED",
                    result=completion_result,
                    stop_reason=stop_reason,
                )
            if stop_reason is not None:
                return Outcome.canceled(
                    stop_reason,
                    result=completion_result,
                    stop_reason=stop_reason,
                )
            if (
                root_failed
                or tree_status is not Status.SUCCESS
                or completion_failed
                or completion_result is None
            ):
                return Outcome.aborted(
                    "EXECUTION_ERROR",
                    result=completion_result,
                )
            return Outcome.succeeded(completion_result)
        except BaseException:
            execution.scope.stop()
            self._cancel_task(prepare_task)
            if engine is None:
                engine = execution._take_engine_for_cleanup()  # pyright: ignore[reportPrivateUsage]
            if engine is not None:
                with suppress(Exception):
                    engine.stop()
                engine.shutdown()
            self._retain_pending_tasks(execution)
            raise
        finally:
            self._executions.pop(goal_id, None)

    async def _run_goal_hook(
        self,
        callback: GoalPreparation[GoalT],
        execution: ExecutionContext,
        goal: GoalT,
    ) -> None:
        await callback(execution, goal)

    async def _run_loop_hook(
        self,
        callback: FeedbackMapper[FeedbackT],
        execution: ExecutionContext,
    ) -> FeedbackT | None:
        return await callback(execution)

    async def _run_completion_hook(
        self,
        callback: CompletionMapper[ResultT],
        execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ResultT | None:
        return await callback(execution, disposition)

    async def _run_optional_feedback(
        self,
        execution: ExecutionContext,
        goal_context: GoalContext[GoalT, FeedbackT],
    ) -> bool | None:
        callback = self._on_loop
        if callback is None:
            return True
        loop_operation = execution.scope.open_operation(label="on_loop")
        loop_task = loop_operation.spawn(self._run_loop_hook(callback, execution))
        if await self._wait_for_task_or_stop(loop_task, execution, goal_context):
            self._cancel_task(loop_task)
            return None
        try:
            feedback = await loop_task
        except Exception:
            return False
        finally:
            loop_operation.stop()
        if feedback is None:
            return True
        if not isinstance(feedback, self._action_spec.feedback_type):
            return False
        if self._stop_observed(execution, goal_context):
            return None
        await goal_context.publish_feedback(feedback)
        return True

    def _stop_observed(
        self,
        execution: ExecutionContext,
        goal_context: GoalContext[GoalT, FeedbackT],
    ) -> bool:
        if goal_context.stop_requested:
            stop_requested_at = goal_context.stop_requested_at
            cleanup_deadline = (
                stop_requested_at if stop_requested_at is not None else self._clock()
            ) + self._cleanup_timeout_s
            execution.request_stop(deadline=cleanup_deadline)
            return True
        return execution.stop_requested

    async def _wait_for_task_or_stop[TaskResultT](
        self,
        task: asyncio.Task[TaskResultT],
        execution: ExecutionContext,
        goal_context: GoalContext[GoalT, FeedbackT],
    ) -> bool:
        if self._stop_observed(execution, goal_context):
            return True
        if task.done():
            return False
        stop_task = asyncio.create_task(execution.wait_for_stop())
        try:
            await asyncio.wait(
                (task, stop_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not stop_task.done():
                stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        return self._stop_observed(execution, goal_context)

    async def _wait_until_or_stop(
        self,
        deadline: float,
        execution: ExecutionContext,
        goal_context: GoalContext[GoalT, FeedbackT],
    ) -> bool:
        if self._stop_observed(execution, goal_context):
            return True
        remaining = deadline - self._clock()
        if remaining <= 0:
            return False
        timer_task = asyncio.create_task(self._sleep_once(remaining))
        stop_task = asyncio.create_task(execution.wait_for_stop())
        try:
            await asyncio.wait(
                (timer_task, stop_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (timer_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(timer_task, stop_task, return_exceptions=True)
        return self._stop_observed(execution, goal_context)

    async def _sleep_once(self, delay: float) -> None:
        await self._sleep(delay)

    def _next_tick_deadline(self, previous_deadline: float) -> float:
        period = self._tick_period_ms / 1000.0
        next_deadline = previous_deadline + period
        now = self._clock()
        if now > next_deadline:
            skipped_periods = int((now - next_deadline) // period) + 1
            next_deadline += skipped_periods * period
        return next_deadline

    def _completion_disposition(
        self,
        goal_context: GoalContext[GoalT, FeedbackT],
        *,
        root_failed: bool,
        tree_status: Status | None,
    ) -> CompletionDisposition:
        if goal_context.stop_requested:
            return CompletionDisposition.CANCELED
        if root_failed or tree_status is not Status.SUCCESS:
            return CompletionDisposition.FAILED
        return CompletionDisposition.SUCCEEDED

    @staticmethod
    def _cancel_task[TaskResultT](
        task: asyncio.Task[TaskResultT] | None,
    ) -> None:
        if task is not None and not task.done():
            task.cancel()

    def _retain_pending_tasks(self, execution: ExecutionContext) -> None:
        for task in execution.scope.pending_tasks():
            self._retained_tasks.add(task)
            task.add_done_callback(self._retained_tasks.discard)
