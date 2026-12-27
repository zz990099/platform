"""Generic concurrent ActionServer with an in-memory Goal table."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Self, cast
from uuid import UUID

import zenoh
from google.protobuf import message

from command_platform_sdk.action_state_machine import (
    is_terminal_status,
    require_goal_transition,
)
from command_platform_sdk.callbacks import (
    require_async_callback,
    require_sync_callback,
)
from command_platform_sdk.node import ActiveGoalsError, NodeClosedError, SessionClosedError
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from command_platform_sdk.spec import ActionSpec
from command_platform_sdk.uid import action_endpoints, validate_uid

DEFAULT_ACTION_MAX_GOALS = 64
DEFAULT_ACTION_RESULT_TIMEOUT = 3600.0
DEFAULT_ACTION_RESULT_WAITERS = 64
USER_CANCEL_REASON = "USER_CANCEL"


class GoalTerminalError(RuntimeError):
    """Raised when feedback is published after a Goal has reached a terminal state."""


@dataclass(frozen=True, slots=True)
class Outcome[ResultT: message.Message]:
    """Business completion value returned by ``on_execute``."""

    status: action_pb2.GoalStatus
    reason: str = ""
    result: ResultT | None = None
    stop_reason: str | None = None

    @staticmethod
    def succeeded[ResultValueT: message.Message](
        result: ResultValueT,
        *,
        stop_reason: str | None = None,
    ) -> Outcome[ResultValueT]:
        """Create a successful outcome with a required typed result."""
        return Outcome[ResultValueT](
            status=action_pb2.GOAL_STATUS_SUCCEEDED,
            result=result,
            stop_reason=stop_reason,
        )

    @staticmethod
    def canceled[ResultValueT: message.Message](
        reason: str,
        result: ResultValueT | None = None,
        *,
        stop_reason: str | None = None,
    ) -> Outcome[ResultValueT]:
        """Create a canceled outcome with an optional typed result."""
        return Outcome[ResultValueT](
            status=action_pb2.GOAL_STATUS_CANCELED,
            reason=reason,
            result=result,
            stop_reason=stop_reason,
        )

    @staticmethod
    def aborted[ResultValueT: message.Message](
        reason: str,
        result: ResultValueT | None = None,
        *,
        stop_reason: str | None = None,
    ) -> Outcome[ResultValueT]:
        """Create an aborted outcome with an optional typed result."""
        return Outcome[ResultValueT](
            status=action_pb2.GOAL_STATUS_ABORTED,
            reason=reason,
            result=result,
            stop_reason=stop_reason,
        )


type GoalScheduler[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
] = Callable[[AcceptedGoal[GoalT, FeedbackT, ResultT]], None]


def _require_max_goals(value: object) -> int:
    """Require a positive integer Goal table limit."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_goals must be a positive integer")
    if value <= 0:
        raise ValueError("max_goals must be positive")
    return value


def _require_result_timeout(value: object) -> float:
    """Require a positive finite retention period in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("result_timeout must be a positive finite number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("result_timeout must be a positive finite number")
    return float(value)


def _require_goal_id(goal_id: object) -> UUID:
    """Require the internal Goal identifier type."""
    if not isinstance(goal_id, UUID):
        raise TypeError("goal_id must be a UUID")
    return goal_id


def _require_stop_reason(reason: object) -> str:
    """Require an explicit non-empty stop reason."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("stop reason must be a non-empty string")
    return reason


def _invoke_sync_decision[ArgumentT](
    callback: Callable[[ArgumentT], bool],
    argument: ArgumentT,
) -> tuple[bool, str]:
    """Invoke one synchronous decision without awaiting or trusting coercion."""
    try:
        raw_decision: object = callback(argument)
    except Exception:
        return False, "DECISION_ERROR"
    if inspect.isawaitable(raw_decision):
        if inspect.iscoroutine(raw_decision):
            raw_decision.close()
        return False, "INVALID_DECISION"
    if raw_decision is True:
        return True, ""
    if raw_decision is False:
        return False, "DECISION_FALSE"
    return False, "INVALID_DECISION"


def _try_reply_query(query: zenoh.Query, payload: bytes) -> None:
    """Send one normal Action reply, ignoring a Query already released by the client."""
    with suppress(zenoh.ZError):
        query.reply(query.key_expr, payload)  # pyright: ignore[reportUnknownMemberType]


def _try_reply_query_error(query: zenoh.Query, payload: bytes) -> None:
    """Send one structured error reply, ignoring a dropped Query."""
    with suppress(zenoh.ZError):
        query.reply_err(payload)  # pyright: ignore[reportUnknownMemberType]


def _drop_query(query: zenoh.Query) -> None:
    """Release one native Query exactly once."""
    with suppress(zenoh.ZError):
        query.drop()  # pyright: ignore[reportUnknownMemberType]


def _encode_error(code: error_pb2.ErrorCode, reason: str, detail: str) -> bytes:
    """Serialize one structured Platform Error for a native query error reply."""
    return error_pb2.Error(code=code, reason=reason, message=detail).SerializeToString()


@dataclass(slots=True)
class _StopState:
    """First stop reason and monotonic timestamp shared by one Goal's views."""

    reason: str | None = None
    requested_at: float | None = None


class GoalContext[GoalT: message.Message, FeedbackT: message.Message]:
    """Per-Goal view passed to synchronous decisions and the async executor."""

    __slots__ = (
        "_goal",
        "_goal_id",
        "_publish_feedback",
        "_request_stop",
        "_stop_state",
    )

    def __init__(
        self,
        *,
        goal_id: UUID,
        goal: GoalT,
        stop_state: _StopState,
        request_stop: Callable[[str], bool],
        publish_feedback: Callable[[FeedbackT], None],
    ) -> None:
        self._goal_id = goal_id
        self._goal = goal
        self._stop_state = stop_state
        self._request_stop = request_stop
        self._publish_feedback = publish_feedback

    @property
    def goal_id(self) -> UUID:
        """Return the immutable Goal identifier."""
        return self._goal_id

    @property
    def goal(self) -> GoalT:
        """Return the accepted, immutable Goal request message."""
        return self._goal

    @property
    def cancel_requested(self) -> bool:
        """Return whether an accepted user cancellation owns the first stop reason."""
        return self._stop_state.reason == USER_CANCEL_REASON

    @property
    def stop_requested(self) -> bool:
        """Return whether any cooperative stop reason has been recorded."""
        return self._stop_state.reason is not None

    @property
    def stop_reason(self) -> str | None:
        """Return the first immutable stop reason, if any."""
        return self._stop_state.reason

    @property
    def stop_requested_at(self) -> float | None:
        """Return the monotonic time assigned to the first stop request."""
        return self._stop_state.requested_at

    def request_stop(self, reason: str) -> bool:
        """Record one cooperative stop request; later calls do not replace it."""
        return self._request_stop(reason)

    async def publish_feedback(self, feedback: FeedbackT) -> None:
        """Validate and emit one feedback message while the Goal remains active."""
        self._publish_feedback(feedback)


@dataclass(eq=False, slots=True)
class _GoalRecord[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    goal_id: UUID
    goal: GoalT
    payload: bytes
    context: GoalContext[GoalT, FeedbackT]
    stop_state: _StopState
    result_future: asyncio.Future[action_pb2.GoalResult]
    status: action_pb2.GoalStatus = action_pb2.GOAL_STATUS_ACCEPTED
    revision: int = 1
    feedback_sequence: int = 0
    reason: str = ""
    completed_at: float | None = None
    expires_at: float | None = None
    result_present: bool = False
    result_payload: bytes = b""
    terminal_stop_reason: str | None = None
    execution_task: asyncio.Task[None] | None = None


class AcceptedGoal[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Supported handoff handle for toolkits controlling Goal start and abort."""

    __slots__ = (
        "_abort",
        "_goal",
        "_goal_id",
        "_request_stop",
        "_start",
        "_status",
        "_stop_reason",
        "_stop_requested_at",
    )

    def __init__(
        self,
        *,
        goal_id: UUID,
        goal: GoalT,
        status: Callable[[], action_pb2.GoalStatus | None],
        stop_reason: Callable[[], str | None],
        stop_requested_at: Callable[[], float | None],
        request_stop: Callable[[str], bool],
        start: Callable[[], asyncio.Task[None] | None],
        abort: Callable[[str, ResultT | None], bool],
    ) -> None:
        self._goal_id = goal_id
        self._goal = goal
        self._status = status
        self._stop_reason = stop_reason
        self._stop_requested_at = stop_requested_at
        self._request_stop = request_stop
        self._start = start
        self._abort = abort

    @property
    def goal_id(self) -> UUID:
        """Return the immutable Goal identifier."""
        return self._goal_id

    @property
    def goal(self) -> GoalT:
        """Return the original accepted Goal request."""
        return self._goal

    @property
    def status(self) -> action_pb2.GoalStatus | None:
        """Return the current or retained terminal status, or None once expired."""
        return self._status()

    @property
    def is_terminal(self) -> bool:
        """Return whether this handle no longer refers to an active Goal."""
        status = self.status
        return status is None or is_terminal_status(status)

    @property
    def stop_reason(self) -> str | None:
        """Return the first recorded cooperative stop reason, if any."""
        return self._stop_reason()

    @property
    def stop_requested_at(self) -> float | None:
        """Return the monotonic time assigned to the first stop request."""
        return self._stop_requested_at()

    @property
    def stop_requested(self) -> bool:
        """Return whether any cooperative stop reason has been recorded."""
        return self.stop_reason is not None

    def request_stop(self, reason: str) -> bool:
        """Record one cooperative stop request without replacing the first reason."""
        return self._request_stop(reason)

    def start(self) -> asyncio.Task[None] | None:
        """Schedule execution through the SDK; repeated calls reuse one task."""
        return self._start()

    def abort(
        self,
        reason: str,
        *,
        result: ResultT | None = None,
    ) -> bool:
        """Commit ABORTED without invoking user execution for an accepted Goal."""
        return self._abort(reason, result)


class ActionServer[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """A Node-owned concurrent ActionServer with one in-memory Goal table."""

    def __init__(
        self,
        *,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        on_submit: Callable[[GoalT], bool],
        on_cancel: Callable[[GoalContext[GoalT, FeedbackT]], bool],
        on_execute: Callable[
            [GoalContext[GoalT, FeedbackT]],
            Awaitable[Outcome[ResultT]],
        ],
        loop: asyncio.AbstractEventLoop,
        max_goals: int,
        result_timeout: float,
        on_close: Callable[[], None],
        scheduler: GoalScheduler[GoalT, FeedbackT, ResultT] | None = None,
        clock: Callable[[], float] = time.monotonic,
        feedback_sink: Callable[[action_pb2.FeedbackEvent], None] | None = None,
        status_sink: Callable[[action_pb2.StatusEvent], None] | None = None,
        session: zenoh.Session | None = None,
    ) -> None:
        if not isinstance(spec, ActionSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be an ActionSpec")
        require_sync_callback(on_submit, label="on_submit")
        require_sync_callback(on_cancel, label="on_cancel")
        require_async_callback(on_execute, label="on_execute")
        if scheduler is not None:
            require_sync_callback(scheduler, label="goal scheduler")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if session is not None and (feedback_sink is None or status_sink is None):
            raise ValueError("native ActionServer requires feedback_sink and status_sink")

        self._uid = validate_uid(uid)
        self._spec = spec
        self._on_submit = on_submit
        self._on_cancel = on_cancel
        self._on_execute = on_execute
        self._loop = loop
        self._max_goals = _require_max_goals(max_goals)
        self._result_timeout = _require_result_timeout(result_timeout)
        self._on_close = on_close
        self._scheduler: GoalScheduler[GoalT, FeedbackT, ResultT] = (
            self._default_scheduler if scheduler is None else scheduler
        )
        self._clock = clock
        self._feedback_sink = feedback_sink
        self._status_sink = status_sink
        self._goals: dict[UUID, _GoalRecord[GoalT, FeedbackT, ResultT]] = {}
        self._queryables: list[zenoh.Queryable[object]] = []
        self._result_wait_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        if session is not None:
            if session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                raise SessionClosedError(
                    f"cannot construct ActionServer {self._uid!r} with a closed Zenoh Session"
                )
            self._declare_endpoints(session)

    @property
    def uid(self) -> str:
        """Return the concrete Action UID."""
        return self._uid

    @property
    def spec(self) -> ActionSpec[GoalT, FeedbackT, ResultT]:
        """Return the validated Action binding."""
        return self._spec

    @property
    def max_goals(self) -> int:
        """Return the maximum active plus retained terminal Goal count."""
        return self._max_goals

    @property
    def result_timeout(self) -> float:
        """Return the terminal result retention period in seconds."""
        return self._result_timeout

    @property
    def result_waiter_count(self) -> int:
        """Return the number of active held get_result queries."""
        self._ensure_loop()
        return self._active_result_waiter_count()

    @property
    def result_waiter_capacity(self) -> int:
        """Return the fixed internal capacity for held get_result queries."""
        return DEFAULT_ACTION_RESULT_WAITERS

    @property
    def is_closed(self) -> bool:
        """Return whether this ActionServer has released its resources."""
        return self._closed

    def _declare_endpoints(self, session: zenoh.Session) -> None:
        """Declare the three Action Queryables for one Node-owned server."""
        endpoints = action_endpoints(self._uid)
        declared: list[zenoh.Queryable[object]] = []
        try:
            for uid, callback in (
                (endpoints.submit, self._on_submit_query),
                (endpoints.cancel, self._on_cancel_query),
                (endpoints.get_result, self._on_get_result_query),
            ):
                queryable = cast(
                    zenoh.Queryable[object],
                    session.declare_queryable(
                        uid,
                        zenoh.handlers.Callback(callback, indirect=False),
                        complete=True,
                    ),
                )
                declared.append(queryable)
        except BaseException:
            for queryable in reversed(declared):
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
            raise
        self._queryables = declared

    def _dispatch_query(
        self,
        handler: Callable[[zenoh.Query], None],
        query: zenoh.Query,
    ) -> None:
        """Move one native Query onto the owning event loop."""
        try:
            self._loop.call_soon_threadsafe(handler, query)
        except RuntimeError:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_SERVER_CLOSING,
                "SERVER_CLOSING",
                "action server event loop is closed",
            )
            _drop_query(query)

    def _on_submit_query(self, query: zenoh.Query) -> None:
        """Native callback delegating one submit Query to the Action loop."""
        self._dispatch_query(self._handle_submit_query, query)

    def _on_cancel_query(self, query: zenoh.Query) -> None:
        """Native callback delegating one cancel Query to the Action loop."""
        self._dispatch_query(self._handle_cancel_query, query)

    def _on_get_result_query(self, query: zenoh.Query) -> None:
        """Native callback delegating one get_result Query to the Action loop."""
        self._dispatch_query(self._handle_get_result_query, query)

    def _send_query_error(
        self,
        query: zenoh.Query,
        code: error_pb2.ErrorCode,
        reason: str,
        detail: str,
    ) -> None:
        """Reply with one structured native error without raising on a dropped Query."""
        _try_reply_query_error(query, _encode_error(code, reason, detail))

    def _reply_normal(self, query: zenoh.Query, payload: bytes) -> None:
        """Send one normal Action reply through the server reply boundary."""
        _try_reply_query(query, payload)

    def _handle_submit_query(self, query: zenoh.Query) -> None:
        """Decode, contract-check, admit, and reply to one submit Query."""
        try:
            if self._closed:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_SERVER_CLOSING,
                    "SERVER_CLOSING",
                    "action server is closing",
                )
                return
            payload = query.payload
            if payload is None:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "submit request payload is missing",
                )
                return
            try:
                request = action_pb2.SubmitRequest.FromString(bytes(payload))
            except message.DecodeError:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "submit request payload is invalid",
                )
                return
            if request.contract != self._spec.contract:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "CONTRACT_MISMATCH",
                    "action contract does not match",
                )
                return
            try:
                goal_id = UUID(request.goal_id)
                goal = self._spec.goal_type.FromString(request.payload)
            except (ValueError, message.DecodeError):
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "submit goal_id or goal payload is invalid",
                )
                return
            reply = self.submit_goal(goal_id, goal)
            self._reply_normal(query, reply.SerializeToString())
        except NodeClosedError:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_SERVER_CLOSING,
                "SERVER_CLOSING",
                "action server is closing",
            )
        except Exception as exc:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_INTERNAL,
                "INTERNAL",
                type(exc).__name__,
            )
        finally:
            _drop_query(query)

    def _handle_cancel_query(self, query: zenoh.Query) -> None:
        """Decode, contract-check, decide, and reply to one cancel Query."""
        try:
            if self._closed:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_SERVER_CLOSING,
                    "SERVER_CLOSING",
                    "action server is closing",
                )
                return
            payload = query.payload
            if payload is None:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "cancel request payload is missing",
                )
                return
            try:
                request = action_pb2.CancelRequest.FromString(bytes(payload))
            except message.DecodeError:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "cancel request payload is invalid",
                )
                return
            if request.contract != self._spec.contract:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "CONTRACT_MISMATCH",
                    "action contract does not match",
                )
                return
            try:
                goal_id = UUID(request.goal_id)
            except ValueError:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "cancel goal_id is invalid",
                )
                return
            reply = self.cancel_goal(goal_id)
            self._reply_normal(query, reply.SerializeToString())
        except NodeClosedError:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_SERVER_CLOSING,
                "SERVER_CLOSING",
                "action server is closing",
            )
        except Exception as exc:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_INTERNAL,
                "INTERNAL",
                type(exc).__name__,
            )
        finally:
            _drop_query(query)

    def _handle_get_result_query(self, query: zenoh.Query) -> None:
        """Decode, contract-check, and either reply now or await the shared Future."""
        try:
            if self._closed:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_SERVER_CLOSING,
                    "SERVER_CLOSING",
                    "action server is closing",
                )
                _drop_query(query)
                return
            payload = query.payload
            if payload is None:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "get_result request payload is missing",
                )
                _drop_query(query)
                return
            try:
                request = action_pb2.GetResultRequest.FromString(bytes(payload))
            except message.DecodeError:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "get_result request payload is invalid",
                )
                _drop_query(query)
                return
            if request.contract != self._spec.contract:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "CONTRACT_MISMATCH",
                    "action contract does not match",
                )
                _drop_query(query)
                return
            try:
                goal_id = UUID(request.goal_id)
            except ValueError:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "get_result goal_id is invalid",
                )
                _drop_query(query)
                return
            self._purge_expired(self._clock())
            record = self._goals.get(goal_id)
            if record is None:
                self._reply_normal(
                    query,
                    action_pb2.GetResultReply(
                        error=error_pb2.Error(
                            code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
                            reason="UNKNOWN_GOAL",
                            message="goal is unknown or expired",
                        )
                    ).SerializeToString(),
                )
                _drop_query(query)
                return
            if is_terminal_status(record.status):
                self._reply_normal(
                    query,
                    action_pb2.GetResultReply(
                        result=self._build_goal_result(record)
                    ).SerializeToString(),
                )
                _drop_query(query)
                return
            if self._active_result_waiter_count() >= DEFAULT_ACTION_RESULT_WAITERS:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_BUSY,
                    "RESULT_WAITERS_EXHAUSTED",
                    "action result waiter capacity is exhausted",
                )
                _drop_query(query)
                return
            task = self._loop.create_task(
                self._wait_and_reply_get_result(query, record.result_future)
            )
            self._result_wait_tasks.add(task)
            task.add_done_callback(self._result_wait_tasks.discard)
        except Exception as exc:
            self._send_query_error(
                query,
                error_pb2.ERROR_CODE_INTERNAL,
                "INTERNAL",
                type(exc).__name__,
            )
            _drop_query(query)

    async def _wait_and_reply_get_result(
        self,
        query: zenoh.Query,
        result_future: asyncio.Future[action_pb2.GoalResult],
    ) -> None:
        """Wait on the shared Goal Future and reply to one held get_result Query."""
        try:
            terminal = await asyncio.shield(result_future)
            if not self._closed:
                reply = action_pb2.GetResultReply(
                    result=action_pb2.GoalResult.FromString(terminal.SerializeToString())
                )
                self._reply_normal(query, reply.SerializeToString())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed:
                self._send_query_error(
                    query,
                    error_pb2.ERROR_CODE_INTERNAL,
                    "INTERNAL",
                    type(exc).__name__,
                )
        finally:
            _drop_query(query)

    @property
    def goal_count(self) -> int:
        """Return the current Goal table size after expired terminal cleanup."""
        self._ensure_loop()
        self._require_open()
        self._purge_expired(self._clock())
        return len(self._goals)

    @property
    def unfinished_goal_count(self) -> int:
        """Return how many Goals have not reached a terminal status."""
        self._ensure_loop()
        return sum(1 for record in self._goals.values() if not is_terminal_status(record.status))

    def submit_goal(self, goal_id: UUID, goal: GoalT) -> action_pb2.SubmitReply:
        """Validate, de-duplicate, admit, and schedule one Goal synchronously."""
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        if not isinstance(goal, self._spec.goal_type):
            raise TypeError(
                f"action server {self._uid!r} expects "
                f"{self._spec.goal_type.__name__}, got {type(goal).__name__}"
            )

        payload = goal.SerializeToString()
        self._purge_expired(self._clock())
        existing = self._goals.get(validated_goal_id)
        if existing is not None:
            if existing.payload == payload:
                return action_pb2.SubmitReply(
                    decision=action_pb2.SUBMIT_DECISION_ACCEPTED,
                    reason="DUPLICATE",
                )
            return action_pb2.SubmitReply(
                decision=action_pb2.SUBMIT_DECISION_GOAL_CONFLICT,
                reason="PAYLOAD_MISMATCH",
            )

        if len(self._goals) >= self._max_goals:
            return action_pb2.SubmitReply(
                decision=action_pb2.SUBMIT_DECISION_BUSY,
                reason="CAPACITY_EXHAUSTED",
            )

        accepted, decision_reason = _invoke_sync_decision(self._on_submit, goal)
        if not accepted:
            reason = "REJECTED" if decision_reason == "DECISION_FALSE" else decision_reason
            return action_pb2.SubmitReply(
                decision=action_pb2.SUBMIT_DECISION_REJECTED,
                reason=reason,
            )

        stop_state = _StopState()

        def stop_handler(reason: str) -> bool:
            return self._request_stop_for_goal(
                validated_goal_id,
                reason,
            )

        def feedback_handler(feedback: FeedbackT) -> None:
            self._publish_feedback_for_goal(validated_goal_id, feedback)

        admitted_goal = self._spec.goal_type.FromString(payload)
        context = GoalContext[GoalT, FeedbackT](
            goal_id=validated_goal_id,
            goal=admitted_goal,
            stop_state=stop_state,
            request_stop=stop_handler,
            publish_feedback=feedback_handler,
        )
        record = _GoalRecord[GoalT, FeedbackT, ResultT](
            goal_id=validated_goal_id,
            goal=admitted_goal,
            payload=payload,
            context=context,
            stop_state=stop_state,
            result_future=self._loop.create_future(),
        )
        self._goals[validated_goal_id] = record
        self._emit_status(record)

        accepted_goal = AcceptedGoal[GoalT, FeedbackT, ResultT](
            goal_id=validated_goal_id,
            goal=admitted_goal,
            status=lambda: self.goal_status(validated_goal_id),
            stop_reason=lambda: self._goal_stop_reason(validated_goal_id),
            stop_requested_at=lambda: self._goal_stop_requested_at(validated_goal_id),
            request_stop=stop_handler,
            start=lambda: self._start_accepted_goal(validated_goal_id),
            abort=lambda reason, result: self._abort_accepted_goal(
                validated_goal_id,
                reason,
                result=result,
            ),
        )
        try:
            self._scheduler(accepted_goal)
        except Exception:
            self._commit_execution_error(record)
        return action_pb2.SubmitReply(
            decision=action_pb2.SUBMIT_DECISION_ACCEPTED,
        )

    def cancel_goal(self, goal_id: UUID) -> action_pb2.CancelReply:
        """Apply one synchronous cancellation decision to an existing Goal."""
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        self._purge_expired(self._clock())
        record = self._goals.get(validated_goal_id)
        if record is None:
            return action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
                reason="UNKNOWN_GOAL",
            )
        if is_terminal_status(record.status):
            return action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason="GOAL_TERMINAL",
            )

        existing_stop = record.stop_state.reason
        if existing_stop is not None:
            if (
                existing_stop == USER_CANCEL_REASON
                and record.status == action_pb2.GOAL_STATUS_CANCELING
            ):
                return action_pb2.CancelReply(
                    decision=action_pb2.CANCEL_DECISION_ACCEPTED,
                    reason="ALREADY_CANCELING",
                )
            reason = "PREEMPTING" if existing_stop == "PREEMPT" else "STOP_ALREADY_REQUESTED"
            return action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason=reason,
            )

        accepted, decision_reason = _invoke_sync_decision(
            self._on_cancel,
            record.context,
        )
        if not accepted:
            reason = "CANCEL_DENIED" if decision_reason == "DECISION_FALSE" else decision_reason
            return action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason=reason,
            )

        self._request_stop_for_goal(validated_goal_id, USER_CANCEL_REASON)
        canceled_before_start = record.status == action_pb2.GOAL_STATUS_ACCEPTED
        require_goal_transition(
            record.status,
            action_pb2.GOAL_STATUS_CANCELING,
        )
        record.status = action_pb2.GOAL_STATUS_CANCELING
        record.revision += 1
        self._emit_status(record)
        if canceled_before_start:
            # No user execute callback has started for a pre-execution cancel.
            self._commit_terminal(
                record,
                action_pb2.GOAL_STATUS_CANCELED,
                USER_CANCEL_REASON,
                None,
                None,
            )
        return action_pb2.CancelReply(
            decision=action_pb2.CANCEL_DECISION_ACCEPTED,
        )

    def goal_status(self, goal_id: UUID) -> action_pb2.GoalStatus | None:
        """Return the current or retained terminal status for one Goal."""
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        self._purge_expired(self._clock())
        record = self._goals.get(validated_goal_id)
        return None if record is None else record.status

    def goal_result(self, goal_id: UUID) -> action_pb2.GoalResult | None:
        """Return a retained terminal result without waiting for active execution."""
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        self._purge_expired(self._clock())
        record = self._goals.get(validated_goal_id)
        if record is None or not is_terminal_status(record.status):
            return None
        return self._build_goal_result(record)

    async def wait_for_result(
        self,
        goal_id: UUID,
    ) -> action_pb2.GoalResult | None:
        """Wait on the Goal's shared terminal Future without exposing it to callers."""
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        self._purge_expired(self._clock())
        record = self._goals.get(validated_goal_id)
        if record is None:
            return None
        if is_terminal_status(record.status):
            return self._build_goal_result(record)
        shared_result = await asyncio.shield(record.result_future)
        return action_pb2.GoalResult.FromString(shared_result.SerializeToString())

    async def close(self) -> None:
        """Release this server after all active Goals have reached terminal states."""
        self._ensure_loop()
        if self._closed:
            return
        unfinished = self.unfinished_goal_count
        if unfinished:
            raise ActiveGoalsError({self._uid: unfinished})
        self._closed = True
        try:
            for queryable in reversed(self._queryables):
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
            tasks = list(self._result_wait_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._queryables.clear()
            self._goals.clear()
            self._result_wait_tasks.clear()
        finally:
            self._on_close()

    async def __aenter__(self) -> Self:
        self._ensure_loop()
        self._require_open()
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise NodeClosedError(f"action server {self._uid!r} is closed")

    def _ensure_loop(self) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "ActionServer operations require the owning running event loop"
            ) from exc
        if running_loop is not self._loop:
            raise RuntimeError("ActionServer operations must run in the owning event loop")

    def _purge_expired(self, now: float) -> None:
        expired = [
            goal_id
            for goal_id, record in self._goals.items()
            if record.expires_at is not None and now >= record.expires_at
        ]
        for goal_id in expired:
            self._goals.pop(goal_id, None)

    def _active_result_waiter_count(self) -> int:
        """Count held Query reply tasks that have not completed yet."""
        return sum(not task.done() for task in self._result_wait_tasks)

    def _default_scheduler(
        self,
        accepted_goal: AcceptedGoal[GoalT, FeedbackT, ResultT],
    ) -> None:
        accepted_goal.start()

    def _start_accepted_goal(self, goal_id: UUID) -> asyncio.Task[None] | None:
        self._ensure_loop()
        self._require_open()
        record = self._goals.get(goal_id)
        if record is None:
            return None
        if record.execution_task is not None:
            return record.execution_task
        if record.status != action_pb2.GOAL_STATUS_ACCEPTED:
            return None
        task = self._loop.create_task(self._run_goal(goal_id))
        record.execution_task = task
        return task

    def _abort_accepted_goal(
        self,
        goal_id: UUID,
        reason: str,
        *,
        result: ResultT | None,
    ) -> bool:
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        validated_reason = _require_stop_reason(reason)
        if result is not None and not isinstance(result, self._spec.result_type):
            raise TypeError(f"abort result must be {self._spec.result_type.__name__}")
        record = self._goals.get(validated_goal_id)
        if record is None or record.status != action_pb2.GOAL_STATUS_ACCEPTED:
            return False
        return self._commit_terminal(
            record,
            action_pb2.GOAL_STATUS_ABORTED,
            validated_reason,
            result,
            None,
        )

    async def _run_goal(self, goal_id: UUID) -> None:
        self._ensure_loop()
        record = self._goals.get(goal_id)
        if record is None or record.status != action_pb2.GOAL_STATUS_ACCEPTED:
            return

        require_goal_transition(
            record.status,
            action_pb2.GOAL_STATUS_EXECUTING,
        )
        record.status = action_pb2.GOAL_STATUS_EXECUTING
        record.revision += 1
        self._emit_status(record)

        try:
            raw_outcome: object = await self._on_execute(record.context)
        except asyncio.CancelledError:
            self._commit_execution_error(record)
            raise
        except Exception:
            self._commit_execution_error(record)
            return

        self._complete_from_outcome(record, raw_outcome)

    def _complete_from_outcome(
        self,
        record: _GoalRecord[GoalT, FeedbackT, ResultT],
        raw_outcome: object,
    ) -> None:
        if not isinstance(raw_outcome, Outcome):
            self._commit_execution_error(record)
            return
        outcome = cast(Outcome[ResultT], raw_outcome)
        result = outcome.result
        if outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED:
            if result is None or not isinstance(result, self._spec.result_type):
                self._commit_execution_error(record)
                return
            self._commit_terminal(
                record,
                outcome.status,
                outcome.reason,
                result,
                outcome.stop_reason,
            )
            return
        if outcome.status in (
            action_pb2.GOAL_STATUS_CANCELED,
            action_pb2.GOAL_STATUS_ABORTED,
        ):
            if result is not None and not isinstance(result, self._spec.result_type):
                self._commit_execution_error(record)
                return
            self._commit_terminal(
                record,
                outcome.status,
                outcome.reason,
                result,
                outcome.stop_reason,
            )
            return
        self._commit_execution_error(record)

    def _commit_execution_error(
        self,
        record: _GoalRecord[GoalT, FeedbackT, ResultT],
    ) -> None:
        self._commit_terminal(
            record,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            None,
            None,
        )

    def _commit_terminal(
        self,
        record: _GoalRecord[GoalT, FeedbackT, ResultT],
        status: action_pb2.GoalStatus,
        reason: str,
        result: ResultT | None,
        outcome_stop_reason: str | None,
    ) -> bool:
        if is_terminal_status(record.status):
            return False
        require_goal_transition(record.status, status)
        now = self._clock()
        record.status = status
        record.reason = reason
        record.result_present = result is not None
        record.result_payload = result.SerializeToString() if result is not None else b""
        record.terminal_stop_reason = (
            record.stop_state.reason
            if record.stop_state.reason is not None
            else outcome_stop_reason
        )
        record.completed_at = now
        record.expires_at = now + self._result_timeout
        record.revision += 1
        terminal_result = self._build_goal_result(record)
        record.result_future.set_result(terminal_result)
        self._emit_status(record)
        return True

    def _build_goal_result(
        self,
        record: _GoalRecord[GoalT, FeedbackT, ResultT],
    ) -> action_pb2.GoalResult:
        result_message = action_pb2.GoalResult(
            status=record.status,
            reason=record.reason,
            stop_reason=record.terminal_stop_reason or "",
        )
        if record.result_present:
            result_message.result = record.result_payload
        return result_message

    def _emit_status(
        self,
        record: _GoalRecord[GoalT, FeedbackT, ResultT],
    ) -> None:
        if self._status_sink is None:
            return
        event = action_pb2.StatusEvent(
            goal_id=str(record.goal_id),
            status=record.status,
            revision=record.revision,
        )
        try:
            self._status_sink(event)
        except Exception as exc:
            self._loop.call_exception_handler(
                {
                    "message": f"action status sink failed for {self._uid!r}",
                    "exception": exc,
                }
            )

    def _goal_stop_reason(self, goal_id: UUID) -> str | None:
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        record = self._goals.get(validated_goal_id)
        return None if record is None else record.stop_state.reason

    def _goal_stop_requested_at(self, goal_id: UUID) -> float | None:
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        record = self._goals.get(validated_goal_id)
        return None if record is None else record.stop_state.requested_at

    def _request_stop_for_goal(self, goal_id: UUID, reason: str) -> bool:
        self._ensure_loop()
        self._require_open()
        validated_goal_id = _require_goal_id(goal_id)
        validated_reason = _require_stop_reason(reason)
        record = self._goals.get(validated_goal_id)
        if (
            record is None
            or is_terminal_status(record.status)
            or record.stop_state.reason is not None
        ):
            return False
        record.stop_state.reason = validated_reason
        record.stop_state.requested_at = self._clock()
        return True

    def _publish_feedback_for_goal(
        self,
        goal_id: UUID,
        feedback: FeedbackT,
    ) -> None:
        self._ensure_loop()
        validated_goal_id = _require_goal_id(goal_id)
        record = self._goals.get(validated_goal_id)
        if record is None:
            raise GoalTerminalError(f"Goal {validated_goal_id} is no longer active")
        if not isinstance(feedback, self._spec.feedback_type):
            raise TypeError(
                f"action server {self._uid!r} expects feedback "
                f"{self._spec.feedback_type.__name__}, got {type(feedback).__name__}"
            )
        if is_terminal_status(record.status):
            raise GoalTerminalError(f"Goal {validated_goal_id} has reached a terminal status")
        record.feedback_sequence += 1
        if self._feedback_sink is not None:
            event = action_pb2.FeedbackEvent(
                goal_id=str(record.goal_id),
                sequence=record.feedback_sequence,
                payload=feedback.SerializeToString(),
            )
            try:
                self._feedback_sink(event)
            except Exception as exc:
                self._loop.call_exception_handler(
                    {
                        "message": f"action feedback sink failed for {self._uid!r}",
                        "exception": exc,
                    }
                )
