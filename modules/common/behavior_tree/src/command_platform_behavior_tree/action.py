"""Asynchronous Action leaf with bounded submission, result, and cleanup handling."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, cast

from google.protobuf import message
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree.blackboard import Blackboard
from command_platform_behavior_tree.context import ExecutionContext
from command_platform_behavior_tree.lifecycle import (
    Activation,
    ActivationClosedError,
    Operation,
    Scope,
    ScopeClosedError,
    require_running_loop,
)
from command_platform_sdk import (
    ActionClient,
    ActionMultipleRepliesError,
    ActionNotAcceptedError,
    ActionProtocolError,
    ActionResultTimeoutError,
    ActionServerError,
    ActionSpec,
    ActionUnknownGoalError,
    GoalHandle,
    Node,
    Outcome,
    SubmissionUnknown,
    validate_uid,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

DEFAULT_ACTION_SUBMIT_TIMEOUT_S = 5.0
DEFAULT_ACTION_RESULT_TIMEOUT_S = 3600.0
DEFAULT_ACTION_READINESS_POLL_S = 0.01

_TERMINAL_GOAL_STATUSES = frozenset(
    {
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    }
)
_TERMINAL_OUTCOME_STATUSES = frozenset(
    {
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_CANCELED,
        action_pb2.GOAL_STATUS_ABORTED,
    }
)

type GoalSource[GoalT: message.Message] = GoalT | Callable[[ExecutionContext], GoalT]
type ActionClientFactory[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[
    [], ActionClient[GoalT, FeedbackT, ResultT] | Awaitable[ActionClient[GoalT, FeedbackT, ResultT]]
]
type ActionNodeFactory[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[[str, ActionSpec[GoalT, FeedbackT, ResultT]], Node]
type Sleep = Callable[[float], Awaitable[None]]


class _ActionState(Enum):
    INACTIVE = "INACTIVE"
    WAITING_READY = "WAITING_READY"
    SUBMITTING = "SUBMITTING"
    WAITING_RESULT = "WAITING_RESULT"
    CLEANING = "CLEANING"
    ENDED = "ENDED"


@dataclass(slots=True)
class _Activation[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    generation: int
    scope: Scope
    operation: Operation
    deadline: float
    goal: GoalT
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    submit_settled: asyncio.Event = field(default_factory=asyncio.Event)
    feedback_error_event: asyncio.Event = field(default_factory=asyncio.Event)
    cleanup_done: asyncio.Event = field(default_factory=asyncio.Event)
    state: _ActionState = _ActionState.WAITING_READY
    client: ActionClient[GoalT, FeedbackT, ResultT] | None = None
    close_client: Callable[[], Awaitable[None] | None] | None = None
    close_task: asyncio.Task[None] | None = None
    work_task: asyncio.Task[None] | None = None
    cleanup_task: asyncio.Task[None] | None = None
    result_task: asyncio.Task[Outcome[ResultT]] | None = None
    cancel_task: asyncio.Task[bool] | None = None
    handle: GoalHandle[GoalT, FeedbackT, ResultT] | None = None
    terminal_outcome: Outcome[ResultT] | None = None
    result_error: Exception | None = None
    feedback_error: str | None = None
    failure_reason: str | None = None
    completion: Status | None = None
    result_queries: int = 0
    submit_started: bool = False
    submit_in_flight: bool = False
    stopping: bool = False
    interrupted: bool = False
    local_finalizing: bool = False
    cleanup_requested: bool = False
    cleanup_incomplete: bool = False
    cancel_attempted: bool = False


def _is_async_callable(callback: object) -> bool:
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _require_async_callable(callback: object, *, label: str) -> None:
    if not _is_async_callable(callback):
        raise TypeError(f"{label} must be an async callable")


def _require_positive_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return converted


def _require_optional_key(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a non-empty string")
    if not value:
        raise ValueError(f"{label} must not be empty")
    return value


def _is_terminal_goal_status(status: object) -> bool:
    return status in _TERMINAL_GOAL_STATUSES


def _is_client_like(value: object) -> bool:
    if isinstance(value, ActionClient):
        return True
    if not callable(getattr(value, "send_goal", None)):
        return False
    return hasattr(type(value), "is_matching") or hasattr(value, "is_matching")


def _is_handle_like(value: object) -> bool:
    return all(
        hasattr(value, attribute)
        for attribute in (
            "accepted",
            "decision",
            "reason",
            "status",
            "result",
            "cancel",
        )
    )


class ActionNode[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
](Behaviour):
    """One reusable asynchronous SDK Action invocation per activation."""

    def __init__(
        self,
        name: str,
        *,
        context: ExecutionContext,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        goal: GoalSource[GoalT],
        action_uid: str | None = None,
        client: ActionClient[GoalT, FeedbackT, ResultT] | None = None,
        client_factory: ActionClientFactory[GoalT, FeedbackT, ResultT] | None = None,
        node_factory: ActionNodeFactory[GoalT, FeedbackT, ResultT] | None = None,
        feedback_key: str | None = None,
        result_key: str | None = None,
        blackboard: Blackboard | None = None,
        submit_timeout_s: float = DEFAULT_ACTION_SUBMIT_TIMEOUT_S,
        result_timeout_s: float = DEFAULT_ACTION_RESULT_TIMEOUT_S,
        cleanup_timeout_s: float | None = None,
        readiness_poll_s: float = DEFAULT_ACTION_READINESS_POLL_S,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        raw_name: object = name
        if not isinstance(raw_name, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("name must be a string")
        name = raw_name
        if not name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(context, ExecutionContext):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("context must be an ExecutionContext")
        if not isinstance(spec, ActionSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be an ActionSpec")
        if _is_async_callable(goal):
            raise TypeError("goal factory must be a synchronous callable")
        if not callable(goal) and not isinstance(goal, spec.goal_type):
            raise TypeError(f"goal must be {spec.goal_type.__name__} or a synchronous factory")
        providers = sum(provider is not None for provider in (client, client_factory, node_factory))
        if providers > 1:
            raise ValueError("specify at most one of client, client_factory, and node_factory")
        if action_uid is not None:
            validate_uid(action_uid)
        if (
            client is None
            and client_factory is None
            and node_factory is None
            and action_uid is None
        ):
            raise ValueError("action_uid is required when ActionNode creates the client")
        if client is not None and not _is_client_like(client):
            raise TypeError("client must provide is_matching and send_goal")
        if isinstance(client, ActionClient):
            if client.spec != spec:
                raise ValueError("client ActionSpec does not match spec")
            if action_uid is not None and client.uid != action_uid:
                raise ValueError("client UID does not match action_uid")
        if client_factory is not None and not callable(client_factory):
            raise TypeError("client_factory must be callable")
        if node_factory is not None:
            if not callable(node_factory) or _is_async_callable(node_factory):
                raise TypeError("node_factory must be a synchronous callable")
            if action_uid is None:
                raise ValueError("action_uid is required when node_factory is provided")
        validated_feedback_key = _require_optional_key(feedback_key, label="feedback_key")
        validated_result_key = _require_optional_key(result_key, label="result_key")
        if blackboard is not None and not isinstance(blackboard, Blackboard):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("blackboard must be a Blackboard")
        if blackboard is not None and not blackboard.belongs_to(context.scope):
            raise ValueError("blackboard must belong to this execution context")
        validated_submit_timeout = _require_positive_finite(
            submit_timeout_s,
            label="submit_timeout_s",
        )
        validated_result_timeout = _require_positive_finite(
            result_timeout_s,
            label="result_timeout_s",
        )
        validated_cleanup_timeout = (
            context.cleanup_timeout_s
            if cleanup_timeout_s is None
            else _require_positive_finite(cleanup_timeout_s, label="cleanup_timeout_s")
        )
        validated_readiness_poll = _require_positive_finite(
            readiness_poll_s,
            label="readiness_poll_s",
        )
        _require_async_callable(sleep, label="sleep")

        super().__init__(name)
        self._context = context
        self._spec = spec
        self._goal_source = goal
        self._action_uid = action_uid
        self._client = client
        self._client_factory = client_factory
        self._node_factory = node_factory
        self._feedback_key = validated_feedback_key
        self._result_key = validated_result_key
        self._blackboard = context.blackboard if blackboard is None else blackboard
        self._submit_timeout_s = validated_submit_timeout
        self._result_timeout_s = validated_result_timeout
        self._cleanup_timeout_s = validated_cleanup_timeout
        self._readiness_poll_s = validated_readiness_poll
        self._sleep = sleep
        self._activation: _Activation[GoalT, FeedbackT, ResultT] | None = None
        self._next_generation = 0
        self._state = _ActionState.INACTIVE
        self._blocked = False
        self._last_failure_reason: str | None = None

    @property
    def last_failure_reason(self) -> str | None:
        """Return the current or most recent local failure diagnostic."""
        activation = self._activation
        if activation is not None and activation.failure_reason is not None:
            return activation.failure_reason
        return self._last_failure_reason

    def update(self) -> Status:
        """Start one activation or observe its non-blocking progress."""
        require_running_loop(self._context.loop)
        if self._blocked:
            return Status.FAILURE
        activation = self._activation
        if activation is None:
            return self._start_activation()
        if activation.completion is not None:
            return activation.completion
        if activation.interrupted:
            if activation.cleanup_incomplete:
                self._blocked = True
                self._last_failure_reason = activation.failure_reason or "CLEANUP_FAILED"
                self._activation = None
                return Status.FAILURE
            if not activation.cleanup_done.is_set():
                return Status.RUNNING
            if activation.work_task is not None and not activation.work_task.done():
                return Status.RUNNING
            self._activation = None
            return self._start_activation()
        if (
            activation.work_task is not None
            and activation.work_task.done()
            and activation.completion is None
        ):
            if activation.stopping or self._context.stop_requested:
                if activation.cleanup_task is not None and not activation.cleanup_task.done():
                    return Status.RUNNING
                if activation.cleanup_incomplete:
                    self._blocked = True
                    self._last_failure_reason = activation.failure_reason or "CLEANUP_FAILED"
                    self._activation = None
                    return Status.FAILURE
                return Status.RUNNING
            self._last_failure_reason = activation.failure_reason or "EXECUTION_ERROR"
            return Status.FAILURE
        return Status.RUNNING

    def terminate(self, new_status: Status) -> None:
        """Schedule bounded cleanup when stopped before reaching a terminal status."""
        activation = self._activation
        if activation is None:
            return
        if activation.completion is not None:
            self._last_failure_reason = activation.failure_reason
            if activation.cleanup_incomplete:
                self._blocked = True
            self._activation = None
            return
        if activation.interrupted:
            if activation.local_finalizing:
                activation.stop_event.set()
                return
            if activation.cleanup_task is None:
                self._schedule_cleanup(activation, reason="STOPPED")
            return
        if new_status in (Status.SUCCESS, Status.FAILURE):
            activation.interrupted = True
            self._schedule_cleanup(activation, reason="STOPPED")
            return
        activation.interrupted = True
        if activation.local_finalizing:
            activation.stop_event.set()
            return
        self._schedule_cleanup(activation, reason="STOPPED")

    def shutdown(self) -> None:
        """Ensure an active activation is scheduled for cleanup during tree teardown."""
        activation = self._activation
        if (
            activation is not None
            and activation.completion is None
            and not activation.cleanup_requested
        ):
            activation.interrupted = True
            self._schedule_cleanup(activation, reason="SHUTDOWN")

    def _start_activation(self) -> Status:
        self._next_generation += 1
        self._state = _ActionState.WAITING_READY
        try:
            goal = self._snapshot_goal()
        except Exception as exc:
            self._state = _ActionState.ENDED
            self._last_failure_reason = f"INPUT_ERROR:{type(exc).__name__}"
            return Status.FAILURE
        try:
            activation_scope = self._context.current_scope.create_child()
            operation = activation_scope.open_operation(label=f"action:{self.name}")
        except ScopeClosedError:
            self._state = _ActionState.ENDED
            self._last_failure_reason = "SCOPE_CLOSED"
            return Status.FAILURE
        activation = _Activation[GoalT, FeedbackT, ResultT](
            generation=self._next_generation,
            scope=activation_scope,
            operation=operation,
            deadline=self._context.clock() + self._submit_timeout_s,
            goal=goal,
        )
        self._activation = activation
        activation.work_task = operation.spawn(self._run_activation(activation))
        return Status.RUNNING

    def _snapshot_goal(self) -> GoalT:
        source = self._goal_source
        raw: object
        if callable(source):
            raw = source(self._context)
            if inspect.isawaitable(raw):
                if inspect.iscoroutine(raw):
                    raw.close()
                raise TypeError("goal factory must return synchronously")
        else:
            raw = source
        if not isinstance(raw, self._spec.goal_type):
            raise TypeError(f"goal must be {self._spec.goal_type.__name__}")
        clone = self._spec.goal_type()
        clone.CopyFrom(raw)
        return clone

    async def _run_activation(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> None:
        try:
            if self._dispatch_closed(activation):
                return
            await self._acquire_client(activation)
            if self._dispatch_closed(activation):
                if activation.cleanup_done.is_set():
                    self._ensure_close_task(activation)
                return
            ready = await self._wait_until_ready(activation)
            if ready is None:
                return
            if not ready:
                await self._finish_local(activation, Status.FAILURE, "READY_TIMEOUT")
                return

            remaining = activation.deadline - self._context.clock()
            if not self._can_dispatch(activation):
                return
            if remaining <= 0:
                await self._finish_local(
                    activation,
                    Status.FAILURE,
                    "SUBMISSION_TIMEOUT",
                )
                return

            client = self._acquired_client(activation)
            feedback_callback = self._feedback_callback(activation)
            activation.state = _ActionState.SUBMITTING
            activation.submit_started = True
            activation.submit_in_flight = True
            try:
                raw_handle = await client.send_goal(
                    activation.goal,
                    feedback=feedback_callback,
                    timeout=remaining,
                )
                if not _is_handle_like(raw_handle):
                    raise TypeError("client.send_goal returned an invalid GoalHandle")
                activation.handle = raw_handle
            except SubmissionUnknown as exc:
                activation.failure_reason = f"SUBMISSION_UNKNOWN:{exc.reason}"
                if not activation.stopping and not self._context.stop_requested:
                    await self._finish_local(
                        activation,
                        Status.FAILURE,
                        activation.failure_reason,
                    )
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                activation.failure_reason = f"SUBMISSION_ERROR:{type(exc).__name__}"
                if not activation.stopping and not self._context.stop_requested:
                    await self._finish_local(
                        activation,
                        Status.FAILURE,
                        activation.failure_reason,
                    )
                return
            finally:
                activation.submit_in_flight = False
                activation.submit_settled.set()

            if self._dispatch_closed(activation):
                return
            handle = activation.handle
            assert handle is not None
            if not handle.accepted:
                reason = handle.reason or "SUBMISSION_REJECTED"
                await self._finish_local(activation, Status.FAILURE, reason)
                return
            await self._wait_for_result(activation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = activation.failure_reason or f"EXECUTION_ERROR:{type(exc).__name__}"
            activation.failure_reason = reason
            if activation.stopping or self._context.stop_requested:
                return
            handle = activation.handle
            if handle is not None and handle.accepted:
                await self._cleanup_after_failure(activation, reason)
            else:
                await self._finish_local(activation, Status.FAILURE, reason)

    async def _acquire_client(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> None:
        if self._client is not None:
            activation.client = self._client
            return
        if self._client_factory is not None:
            raw = self._client_factory()
            if inspect.isawaitable(raw):
                client = await raw
            else:
                client = raw
            try:
                self._validate_acquired_client(client)
            except BaseException:
                close = getattr(client, "close", None)
                if callable(close):
                    await self._invoke_close(cast(Callable[[], Awaitable[None] | None], close))
                raise
            activation.client = client
            close = getattr(client, "close", None)
            if callable(close):
                activation.close_client = cast(
                    Callable[[], Awaitable[None] | None],
                    close,
                )
            return

        assert self._action_uid is not None
        node: Node
        if self._node_factory is not None:
            raw_node: object = self._node_factory(
                self._node_name(activation),
                self._spec,
            )
            if not isinstance(raw_node, Node):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise TypeError("node_factory must return a command_platform_sdk.Node")
            node = raw_node
        else:
            dependency = self._context.dependencies.get("node")
            if not isinstance(dependency, Node):
                raise RuntimeError(
                    "ActionNode requires ExecutionContext dependency 'node' to borrow its Session"
                )
            node = Node(self._node_name(activation), dependency.session)
        try:
            client = node.create_action_client(self._action_uid, self._spec)
        except BaseException:
            await node.close()
            raise
        try:
            self._validate_acquired_client(client)
        except BaseException:
            await node.close()
            raise
        activation.client = client
        activation.close_client = node.close

    def _node_name(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> str:
        return f"{self.name}:{activation.generation}"

    def _validate_acquired_client(
        self,
        client: object,
    ) -> ActionClient[GoalT, FeedbackT, ResultT]:
        if not _is_client_like(client):
            raise TypeError("client provider must return an ActionClient-like object")
        if isinstance(client, ActionClient):
            typed_client = cast(ActionClient[Any, Any, Any], client)
            if typed_client.spec != self._spec:
                raise ValueError("acquired client ActionSpec does not match spec")
            if self._action_uid is not None and typed_client.uid != self._action_uid:
                raise ValueError("acquired client UID does not match action_uid")
        else:
            spec_value = getattr(client, "spec", None)
            if isinstance(spec_value, ActionSpec) and spec_value != self._spec:
                raise ValueError("acquired client ActionSpec does not match spec")
            uid_value = getattr(client, "uid", None)
            if (
                self._action_uid is not None
                and isinstance(uid_value, str)
                and uid_value != self._action_uid
            ):
                raise ValueError("acquired client UID does not match action_uid")
        return cast(ActionClient[GoalT, FeedbackT, ResultT], client)

    def _acquired_client(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> ActionClient[GoalT, FeedbackT, ResultT]:
        client = activation.client
        if client is None:
            raise RuntimeError("Action client was not acquired")
        return client

    async def _wait_until_ready(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> bool | None:
        client = self._acquired_client(activation)
        while True:
            if self._dispatch_closed(activation):
                return None
            remaining = activation.deadline - self._context.clock()
            if remaining <= 0:
                return False
            if client.is_matching:
                return True
            delay = min(self._readiness_poll_s, remaining)
            if await self._wait_for_stop_or_sleep(activation, delay):
                return None

    async def _wait_for_stop_or_sleep(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        delay: float,
    ) -> bool:
        if activation.stop_event.is_set():
            return True
        sleep_task = asyncio.create_task(self._sleep_once(delay))
        stop_task = asyncio.create_task(activation.stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                (sleep_task, stop_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (sleep_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sleep_task, stop_task, return_exceptions=True)
        if sleep_task in done and not sleep_task.cancelled():
            error = sleep_task.exception()
            if error is not None:
                raise error
        return activation.stop_event.is_set() or self._dispatch_closed(activation)

    async def _sleep_once(self, delay: float) -> None:
        await self._sleep(delay)

    async def _wait_for_result(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> None:
        activation.state = _ActionState.WAITING_RESULT
        activation.result_queries += 1
        result_task = self._operation(activation).spawn(
            self._query_result_once(activation, self._result_timeout_s)
        )
        activation.result_task = result_task
        feedback_wait: asyncio.Task[bool] | None = None
        if self._feedback_key is not None:
            feedback_wait = asyncio.create_task(activation.feedback_error_event.wait())
        wait_set: set[asyncio.Task[Any]] = {result_task}
        if feedback_wait is not None:
            wait_set.add(feedback_wait)
        try:
            done, _pending = await asyncio.wait(
                wait_set,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if feedback_wait is not None and not feedback_wait.done():
                feedback_wait.cancel()
            if feedback_wait is not None:
                await asyncio.gather(feedback_wait, return_exceptions=True)

        if result_task in done:
            if result_task.cancelled():
                return
            error = result_task.exception()
            if error is not None:
                if not isinstance(error, Exception):
                    raise error
                activation.result_error = error
                if activation.stopping or self._context.stop_requested:
                    return
                await self._cleanup_after_failure(
                    activation,
                    self._result_error_reason(error),
                )
                return
            outcome = result_task.result()
            activation.terminal_outcome = outcome
            if self._dispatch_closed(activation):
                return
            await self._finish_from_outcome(activation, outcome)
            return

        if activation.stopping or self._context.stop_requested:
            return
        await self._cleanup_after_failure(
            activation,
            activation.feedback_error or "FEEDBACK_ERROR",
        )

    async def _query_result_once(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        timeout: float,
    ) -> Outcome[ResultT]:
        handle = activation.handle
        if handle is None:
            raise RuntimeError("cannot query a result without a GoalHandle")
        return await handle.result(timeout=timeout)

    def _feedback_callback(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> Callable[[FeedbackT], None] | None:
        if not self._captures_feedback():
            return None

        def receive(feedback: FeedbackT) -> None:
            token = self._operation(activation).activation
            try:
                if not isinstance(feedback, self._spec.feedback_type):
                    raise TypeError(f"feedback must be {self._spec.feedback_type.__name__}")
                self._write_feedback_output(token, feedback)
            except ActivationClosedError:
                return
            except Exception as exc:
                activation.feedback_error = f"FEEDBACK_OUTPUT_ERROR:{type(exc).__name__}"
                activation.feedback_error_event.set()

        return receive

    def _captures_feedback(self) -> bool:
        """Return whether this node has a destination for valid Feedback."""
        return self._feedback_key is not None

    def _write_feedback_output(
        self,
        activation: Activation,
        feedback: FeedbackT,
    ) -> None:
        key = self._feedback_key
        if key is not None:
            self._blackboard.set(key, feedback, activation=activation)

    def _write_result_output(
        self,
        activation: Activation,
        result: ResultT,
    ) -> None:
        key = self._result_key
        if key is not None:
            self._blackboard.set(key, result, activation=activation)

    async def _finish_from_outcome(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        outcome: Outcome[ResultT],
    ) -> None:
        raw_outcome: object = outcome
        if not isinstance(raw_outcome, Outcome):  # pyright: ignore[reportUnnecessaryIsInstance]
            await self._finish_local(
                activation,
                Status.FAILURE,
                "INVALID_OUTCOME",
            )
            return
        outcome = raw_outcome
        if outcome.status not in _TERMINAL_OUTCOME_STATUSES:
            await self._finish_local(
                activation,
                Status.FAILURE,
                "NON_TERMINAL_OUTCOME",
            )
            return
        result = outcome.result
        if result is not None and not isinstance(result, self._spec.result_type):
            await self._finish_local(
                activation,
                Status.FAILURE,
                "INVALID_RESULT",
            )
            return
        if outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED and result is None:
            await self._finish_local(
                activation,
                Status.FAILURE,
                "MISSING_SUCCESS_RESULT",
            )
            return
        if result is not None:
            try:
                self._write_result_output(
                    self._operation(activation).activation,
                    result,
                )
            except ActivationClosedError:
                return
            except Exception:
                await self._finish_local(
                    activation,
                    Status.FAILURE,
                    "RESULT_OUTPUT_ERROR",
                )
                return
        if activation.feedback_error is not None:
            await self._finish_local(
                activation,
                Status.FAILURE,
                activation.feedback_error,
            )
            return
        if outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED:
            await self._finish_local(activation, Status.SUCCESS, None)
            return
        status_name = action_pb2.GoalStatus.Name(outcome.status).removeprefix("GOAL_STATUS_")
        await self._finish_local(
            activation,
            Status.FAILURE,
            f"ACTION_{status_name}",
        )

    async def _finish_local(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        status: Status,
        reason: str | None,
    ) -> None:
        if self._dispatch_closed(activation):
            return
        activation.local_finalizing = True
        activation.state = _ActionState.CLEANING
        self._state = _ActionState.CLEANING
        if reason is not None:
            activation.failure_reason = reason
            self._last_failure_reason = reason

        deadline = self._context.clock() + self._cleanup_timeout_s
        existing = activation.scope.cleanup_deadline
        if existing is not None:
            deadline = min(deadline, existing)
        activation.scope.set_cleanup_deadline(deadline)
        activation.scope.stop()
        self._operation(activation).stop()

        closed = await self._close_owned_until(activation, deadline)
        if not closed:
            activation.cleanup_incomplete = True
            activation.scope.mark_cleanup_incomplete("CLEANUP_FAILED")
            if status is Status.SUCCESS:
                status = Status.FAILURE
                reason = "LOCAL_CLEANUP_FAILED"
                activation.failure_reason = reason
                self._last_failure_reason = reason

        activation.state = _ActionState.ENDED
        self._state = _ActionState.ENDED
        if activation.interrupted:
            activation.cleanup_done.set()
            return
        activation.completion = status

    async def _cleanup_after_failure(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        reason: str,
    ) -> None:
        activation.failure_reason = reason
        task = self._schedule_cleanup(
            activation,
            deadline=self._context.clock() + self._cleanup_timeout_s,
            reason=reason,
        )
        await task
        if activation.interrupted or self._context.stop_requested:
            return
        activation.state = _ActionState.ENDED
        self._state = _ActionState.ENDED
        activation.completion = Status.FAILURE
        self._last_failure_reason = reason

    def _schedule_cleanup(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        *,
        deadline: float | None = None,
        reason: str | None,
    ) -> asyncio.Task[None]:
        if deadline is not None:
            activation.scope.set_cleanup_deadline(deadline)
        elif activation.scope.cleanup_deadline is None:
            activation.scope.set_cleanup_deadline(self._context.clock() + self._cleanup_timeout_s)
        if activation.failure_reason is None and reason is not None:
            activation.failure_reason = reason
        if activation.cleanup_task is not None:
            return activation.cleanup_task
        activation.cleanup_requested = True
        activation.stopping = True
        activation.stop_event.set()
        activation.scope.stop()
        self._operation(activation).stop()
        activation.state = _ActionState.CLEANING
        self._state = _ActionState.CLEANING
        cleanup_task = self._operation(activation).spawn_cleanup(
            self._cleanup_activation(activation)
        )
        activation.cleanup_task = cleanup_task
        return cleanup_task

    async def _cleanup_activation(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> None:
        deadline = (
            activation.scope.cleanup_deadline or self._context.clock() + self._cleanup_timeout_s
        )
        remote_deadline = self._remote_deadline(deadline)
        timed_out = False
        try:
            if not activation.submit_settled.is_set():
                if activation.submit_started:
                    settled = await self._wait_event_until(
                        activation.submit_settled,
                        remote_deadline,
                    )
                else:
                    work_task = activation.work_task
                    settled = (
                        True
                        if work_task is None
                        else await self._wait_task_until(work_task, remote_deadline)
                    )
                if not settled:
                    self._cancel_local_task(activation.work_task)
                    await self._close_owned_until(activation, deadline)
                    self._mark_cleanup_incomplete(activation, "CLEANUP_TIMEOUT")
                    return

            handle = activation.handle
            if handle is None or not handle.accepted:
                if not await self._close_owned_until(activation, deadline):
                    self._mark_cleanup_incomplete(activation, "CLEANUP_FAILED")
                return

            resolved = self._terminal_known(activation)
            original = activation.result_task
            original_consumed = False
            if original is not None and original.done():
                original_consumed = True
                if self._consume_result_task(activation, original):
                    resolved = True
            cancel_task: asyncio.Task[bool] | None = None
            if not resolved and not activation.cancel_attempted:
                timeout = self._cleanup_call_timeout(remote_deadline)
                if timeout > 0:
                    activation.cancel_attempted = True
                    cancel_task = self._operation(activation).spawn_cleanup(
                        self._cancel_once(handle, timeout)
                    )
                    activation.cancel_task = cancel_task
                else:
                    timed_out = True

            if original is not None and not original.done():
                if resolved:
                    original.cancel()
                else:
                    while not resolved and not original.done():
                        wait_set: set[asyncio.Task[Any]] = {original}
                        if cancel_task is not None and not cancel_task.done():
                            wait_set.add(cancel_task)
                        completed = await self._wait_tasks_until(
                            wait_set,
                            remote_deadline,
                        )
                        if not completed:
                            timed_out = True
                            break
                        if (
                            cancel_task is not None
                            and cancel_task in completed
                            and self._cancel_unknown(cancel_task)
                        ):
                            resolved = True
                            break
            if (
                original is not None
                and original.done()
                and not original_consumed
                and self._consume_result_task(activation, original)
            ):
                resolved = True

            if (
                not resolved
                and not self._terminal_known(activation)
                and self._can_query_result(activation)
            ):
                timeout = self._cleanup_call_timeout(remote_deadline)
                if timeout > 0:
                    activation.result_queries += 1
                    probe_task = self._operation(activation)._spawn_business_after_stop(  # pyright: ignore[reportPrivateUsage]
                        self._query_result_once(activation, timeout)
                    )
                    while not resolved and not probe_task.done():
                        wait_set = {probe_task}
                        if cancel_task is not None and not cancel_task.done():
                            wait_set.add(cancel_task)
                        completed = await self._wait_tasks_until(
                            wait_set,
                            remote_deadline,
                        )
                        if not completed:
                            timed_out = True
                            break
                        if (
                            cancel_task is not None
                            and cancel_task in completed
                            and self._cancel_unknown(cancel_task)
                        ):
                            resolved = True
                            break
                    if probe_task.done():
                        if self._consume_result_task(activation, probe_task):
                            resolved = True
                        if isinstance(
                            activation.result_error,
                            ActionUnknownGoalError,
                        ):
                            resolved = True
                    else:
                        probe_task.cancel()

            while not resolved and cancel_task is not None and not cancel_task.done():
                completed = await self._wait_tasks_until(
                    {cancel_task},
                    remote_deadline,
                )
                if not completed:
                    timed_out = True
                    break
                if self._cancel_unknown(cancel_task):
                    resolved = True

            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
            if original is not None and not original.done():
                original.cancel()
            resolved = resolved or self._terminal_known(activation)

            closed = await self._close_owned_until(activation, deadline)
            if not closed:
                self._mark_cleanup_incomplete(activation, "CLEANUP_FAILED")
            elif not resolved:
                reason = (
                    "CLEANUP_TIMEOUT"
                    if timed_out or self._context.clock() >= deadline
                    else "CLEANUP_FAILED"
                )
                self._mark_cleanup_incomplete(activation, reason)
        except asyncio.CancelledError:
            self._mark_cleanup_incomplete(activation, "CLEANUP_TIMEOUT")
            raise
        except Exception:
            await self._close_owned_until(activation, deadline)
            self._mark_cleanup_incomplete(activation, "CLEANUP_FAILED")
        finally:
            activation.state = _ActionState.ENDED
            self._state = _ActionState.ENDED
            activation.cleanup_done.set()

    async def _cancel_once(
        self,
        handle: GoalHandle[GoalT, FeedbackT, ResultT],
        timeout: float,
    ) -> bool:
        try:
            reply = await handle.cancel(timeout=timeout)
            return reply.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL
        except asyncio.CancelledError:
            raise
        except ActionUnknownGoalError:
            return True
        except Exception:
            return False

    def _cancel_unknown(
        self,
        task: asyncio.Task[bool],
    ) -> bool:
        if not task.done() or task.cancelled():
            return False
        return task.result()

    def _consume_result_task(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        task: asyncio.Task[Outcome[ResultT]],
    ) -> bool:
        if task.cancelled():
            return False
        error = task.exception()
        if error is not None:
            if not isinstance(error, Exception):
                raise error
            activation.result_error = error
            return False
        outcome = task.result()
        raw_outcome: object = outcome
        if not isinstance(raw_outcome, Outcome):  # pyright: ignore[reportUnnecessaryIsInstance]
            activation.result_error = TypeError("result wait returned an invalid Outcome")
            return False
        outcome = raw_outcome
        if outcome.status not in _TERMINAL_OUTCOME_STATUSES:
            activation.result_error = ActionProtocolError("NON_TERMINAL_RESULT")
            return False
        activation.terminal_outcome = outcome
        return True

    def _terminal_known(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> bool:
        if activation.terminal_outcome is not None:
            return True
        handle = activation.handle
        return handle is not None and _is_terminal_goal_status(handle.status)

    def _can_query_result(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> bool:
        if activation.result_queries == 0:
            return True
        if activation.result_queries >= 2 or activation.result_error is None:
            return False
        error = activation.result_error
        if isinstance(
            error,
            (
                ActionUnknownGoalError,
                ActionProtocolError,
                ActionMultipleRepliesError,
                ActionNotAcceptedError,
            ),
        ):
            return False
        return not (
            isinstance(error, ActionServerError) and error.reason == "RESULT_WAITERS_EXHAUSTED"
        )

    def _remote_deadline(self, deadline: float) -> float:
        remaining = deadline - self._context.clock()
        if remaining <= 0:
            return deadline
        reserve = min(0.05, remaining * 0.1)
        return deadline - reserve

    def _cleanup_call_timeout(self, remote_deadline: float) -> float:
        return max(0.0, remote_deadline - self._context.clock())

    def _mark_cleanup_incomplete(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        reason: str,
    ) -> None:
        activation.cleanup_incomplete = True
        activation.scope.mark_cleanup_incomplete(reason)

    def _dispatch_closed(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> bool:
        return (
            activation.stopping
            or self._context.stop_requested
            or not activation.scope.is_open
            or not self._operation(activation).activation.is_active
            or self._operation(activation).is_stopped
        )

    def _can_dispatch(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> bool:
        return not self._dispatch_closed(activation)

    def _operation(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> Operation:
        return activation.operation

    def _ensure_close_task(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
    ) -> asyncio.Task[None] | None:
        if activation.close_client is None:
            return None
        if activation.close_task is None:
            activation.close_task = self._operation(activation).spawn_cleanup(
                self._invoke_close(activation.close_client)
            )
        return activation.close_task

    async def _invoke_close(
        self,
        close: Callable[[], Awaitable[None] | None],
    ) -> None:
        raw = close()
        if inspect.isawaitable(raw):
            await raw

    async def _close_owned_until(
        self,
        activation: _Activation[GoalT, FeedbackT, ResultT],
        deadline: float,
    ) -> bool:
        task = self._ensure_close_task(activation)
        if task is None:
            return True
        if not await self._wait_task_until(task, deadline):
            task.cancel()
            return False
        if task.cancelled():
            return False
        return task.exception() is None

    async def _wait_task_until(
        self,
        task: asyncio.Task[Any],
        deadline: float,
    ) -> bool:
        if task.done():
            return True
        remaining = deadline - self._context.clock()
        if remaining <= 0:
            await asyncio.sleep(0)
            return task.done()
        done, _pending = await asyncio.wait((task,), timeout=remaining)
        return task in done

    async def _wait_event_until(
        self,
        event: asyncio.Event,
        deadline: float,
    ) -> bool:
        if event.is_set():
            return True
        remaining = deadline - self._context.clock()
        if remaining <= 0:
            await asyncio.sleep(0)
            return event.is_set()
        wait_task = asyncio.create_task(event.wait())
        try:
            done, _pending = await asyncio.wait((wait_task,), timeout=remaining)
            return wait_task in done and event.is_set()
        finally:
            if not wait_task.done():
                wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)

    async def _wait_tasks_until(
        self,
        tasks: set[asyncio.Task[Any]],
        deadline: float,
    ) -> set[asyncio.Task[Any]]:
        completed = {task for task in tasks if task.done()}
        pending = tasks - completed
        if not pending:
            return completed
        remaining = deadline - self._context.clock()
        if remaining <= 0:
            await asyncio.sleep(0)
            return completed | {task for task in pending if task.done()}
        done, _pending = await asyncio.wait(
            pending,
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )
        return completed | done

    @staticmethod
    def _cancel_local_task(task: asyncio.Task[Any] | None) -> None:
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _result_error_reason(error: Exception) -> str:
        if isinstance(error, ActionResultTimeoutError):
            return "RESULT_TIMEOUT"
        if isinstance(error, ActionUnknownGoalError):
            return "RESULT_UNKNOWN_GOAL"
        if isinstance(error, ActionProtocolError):
            return "RESULT_PROTOCOL_ERROR"
        if isinstance(error, ActionMultipleRepliesError):
            return "RESULT_MULTIPLE_REPLIES"
        if isinstance(error, ActionServerError):
            return f"RESULT_SERVER:{error.reason or error.code}"
        return f"RESULT_ERROR:{type(error).__name__}"
