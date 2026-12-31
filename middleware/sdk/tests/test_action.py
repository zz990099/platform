"""Generic ActionServer Goal-table, state-machine, callback, and close tests."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Coroutine, Generator
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID, uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, telemetry_pb2
from command_platform_sdk import (
    AcceptedGoal,
    ActionServer,
    ActionSpec,
    ActiveGoalsError,
    GoalContext,
    GoalScheduler,
    GoalTerminalError,
    InvalidUidError,
    Node,
    NodeClosedError,
    Outcome,
    UidConflictError,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from tests.support.synchronization import ManualClock

pytestmark = pytest.mark.unit

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
type ComputeContext = GoalContext[compute_pb2.ComputeGoal, compute_pb2.ComputeFeedback]
type ComputeOutcome = Outcome[compute_pb2.ComputeResult]
type ComputeServer = ActionServer[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
]
type ComputeAcceptedGoal = AcceptedGoal[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
]
type ExecuteHandler = Callable[[ComputeContext], Awaitable[ComputeOutcome]]

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult] = ActionSpec(
    COMPUTE_METHOD,
    ComputeGoal,
    ComputeFeedback,
    ComputeResult,
)


@dataclass
class _FakePublisher:
    uid: str
    session: _FakeSession
    puts: list[bytes] = field(default_factory=list[bytes])
    undeclared: bool = False

    def put(self, payload: bytes) -> None:
        self.puts.append(bytes(payload))

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("publisher already undeclared")
        self.undeclared = True
        self.session.undeclare_log.append(self.uid)


@dataclass
class _FakeQueryable:
    uid: str
    session: _FakeSession
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True
        self.session.queryable_undeclare_log.append(self.uid)


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False
        self.publishers: list[_FakePublisher] = []
        self.queryables: list[_FakeQueryable] = []
        self.undeclare_log: list[str] = []
        self.queryable_undeclare_log: list[str] = []

    def is_closed(self) -> bool:
        return self.closed

    def declare_publisher(self, uid: object) -> object:
        publisher = _FakePublisher(uid=str(uid), session=self)
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(
        self,
        uid: object,
        _handler: object,
        *,
        complete: bool = False,
    ) -> object:
        assert complete
        queryable = _FakeQueryable(uid=str(uid), session=self)
        self.queryables.append(queryable)
        return queryable


@dataclass
class _EventRecorder:
    feedback: list[action_pb2.FeedbackEvent] = field(default_factory=list[action_pb2.FeedbackEvent])
    status: list[action_pb2.StatusEvent] = field(default_factory=list[action_pb2.StatusEvent])

    def capture_feedback(self, event: action_pb2.FeedbackEvent) -> None:
        self.feedback.append(event)

    def capture_status(self, event: action_pb2.StatusEvent) -> None:
        self.status.append(event)


def _session() -> tuple[_FakeSession, zenoh.Session]:
    fake = _FakeSession()
    return fake, cast(zenoh.Session, fake)


def _allow_submit(_goal: ComputeGoal) -> bool:
    return True


def _allow_cancel(_context: ComputeContext) -> bool:
    return True


async def _default_execute(context: ComputeContext) -> ComputeOutcome:
    return Outcome.succeeded(ComputeResult(done=context.goal.steps))


def _noop() -> None:
    return None


def _make_server(
    clock: ManualClock,
    *,
    events: _EventRecorder | None = None,
    feedback_sink: Callable[[action_pb2.FeedbackEvent], None] | None = None,
    status_sink: Callable[[action_pb2.StatusEvent], None] | None = None,
    max_goals: int = 4,
    result_timeout: float = 2.0,
    on_submit: Callable[[ComputeGoal], bool] = _allow_submit,
    on_cancel: Callable[[ComputeContext], bool] = _allow_cancel,
    on_execute: ExecuteHandler = _default_execute,
    scheduler: GoalScheduler[ComputeGoal, ComputeFeedback, ComputeResult] | None = None,
    on_close: Callable[[], None] = _noop,
) -> ComputeServer:
    return ActionServer(
        uid="test/action",
        spec=COMPUTE_SPEC,
        on_submit=on_submit,
        on_cancel=on_cancel,
        on_execute=on_execute,
        loop=asyncio.get_running_loop(),
        max_goals=max_goals,
        result_timeout=result_timeout,
        on_close=on_close,
        scheduler=scheduler,
        clock=clock.now,
        feedback_sink=(
            feedback_sink
            if feedback_sink is not None
            else (None if events is None else events.capture_feedback)
        ),
        status_sink=(
            status_sink
            if status_sink is not None
            else (None if events is None else events.capture_status)
        ),
    )


async def _run_loop_turns(count: int = 3) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


def _assert_no_result_payload(result: action_pb2.GoalResult) -> None:
    assert not result.HasField("result")


@pytest.mark.asyncio
async def test_a01_state_transitions_feedback_late_and_shared_result() -> None:
    """A01: legal transitions, feedback sequencing, one terminal result, late rejection."""
    clock = ManualClock(10.0)
    events = _EventRecorder()
    entered = asyncio.Event()
    proceed = asyncio.Event()
    goal_id = uuid4()
    contexts: list[ComputeContext] = []
    servers: list[ComputeServer] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        contexts.append(context)
        assert context.goal_id == goal_id
        assert context.goal == ComputeGoal(steps=3)
        assert not context.cancel_requested
        assert not context.stop_requested
        assert context.stop_reason is None
        assert context.stop_requested_at is None
        assert servers[0].goal_status(goal_id) == action_pb2.GOAL_STATUS_EXECUTING
        entered.set()
        await proceed.wait()
        with pytest.raises(TypeError, match="expects feedback"):
            await context.publish_feedback(cast(ComputeFeedback, telemetry_pb2.Telemetry()))
        await context.publish_feedback(ComputeFeedback(done=1))
        await context.publish_feedback(ComputeFeedback(done=2))
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(clock, events=events, on_execute=execute)
    servers.append(server)
    assert server.uid == "test/action"
    assert server.spec is COMPUTE_SPEC
    assert server.max_goals == 4
    assert server.result_timeout == 2.0
    assert not server.is_closed

    goal = ComputeGoal(steps=3)
    reply = server.submit_goal(goal_id, goal)
    goal.steps = 99
    assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_ACCEPTED
    assert server.goal_result(goal_id) is None
    assert server.goal_count == 1
    assert server.unfinished_goal_count == 1
    assert [(event.status, event.revision) for event in events.status] == [
        (action_pb2.GOAL_STATUS_ACCEPTED, 1)
    ]

    await asyncio.wait_for(entered.wait(), timeout=1.0)
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_EXECUTING
    assert [(event.status, event.revision) for event in events.status] == [
        (action_pb2.GOAL_STATUS_ACCEPTED, 1),
        (action_pb2.GOAL_STATUS_EXECUTING, 2),
    ]

    proceed.set()
    first_result, second_result = await asyncio.gather(
        server.wait_for_result(goal_id),
        server.wait_for_result(goal_id),
    )
    assert first_result is not None
    assert second_result is not None
    assert first_result == second_result
    assert first_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert first_result.reason == ""
    assert first_result.stop_reason == ""
    assert first_result.HasField("result")
    assert ComputeResult.FromString(first_result.result) == ComputeResult(done=3)
    assert server.unfinished_goal_count == 0
    assert [(event.status, event.revision) for event in events.status] == [
        (action_pb2.GOAL_STATUS_ACCEPTED, 1),
        (action_pb2.GOAL_STATUS_EXECUTING, 2),
        (action_pb2.GOAL_STATUS_SUCCEEDED, 3),
    ]
    assert [event.sequence for event in events.feedback] == [1, 2]
    assert all(event.goal_id == str(goal_id) for event in events.feedback)
    assert [ComputeFeedback.FromString(event.payload).done for event in events.feedback] == [1, 2]

    context = contexts[0]
    with pytest.raises(GoalTerminalError, match="terminal"):
        await context.publish_feedback(ComputeFeedback(done=9))
    assert len(events.feedback) == 2
    assert not context.request_stop("LATE")
    assert context.stop_reason is None
    cancel = server.cancel_goal(goal_id)
    assert cancel.decision == action_pb2.CANCEL_DECISION_DENIED
    assert cancel.reason == "GOAL_TERMINAL"
    unchanged = server.goal_result(goal_id)
    assert unchanged == first_result
    clock.advance(2.0)
    assert server.goal_count == 0
    with pytest.raises(GoalTerminalError, match="no longer active"):
        await context.publish_feedback(ComputeFeedback(done=10))
    assert len(events.feedback) == 2

    await server.close()
    assert server.is_closed
    await server.close()


@pytest.mark.asyncio
async def test_a01_cancel_before_start_and_deferred_handle_reuse() -> None:
    """A01/A04: pending cancellation skips execute; handles start once and abort once."""
    clock = ManualClock()
    events = _EventRecorder()
    handles: list[ComputeAcceptedGoal] = []
    cancel_contexts: list[ComputeContext] = []
    executions: list[UUID] = []

    def scheduler(handle: ComputeAcceptedGoal) -> None:
        handles.append(handle)

    def on_cancel(context: ComputeContext) -> bool:
        cancel_contexts.append(context)
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executions.append(context.goal_id)
        return Outcome.succeeded(ComputeResult(done=1))

    server = _make_server(
        clock,
        events=events,
        scheduler=scheduler,
        on_cancel=on_cancel,
        on_execute=execute,
    )
    cancelled_id = uuid4()
    accepted = server.submit_goal(cancelled_id, ComputeGoal(steps=4))
    assert accepted.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    assert len(handles) == 1
    handle = handles[0]
    assert handle.goal_id == cancelled_id
    assert handle.goal == ComputeGoal(steps=4)
    assert handle.status == action_pb2.GOAL_STATUS_ACCEPTED
    assert not handle.is_terminal
    assert handle.stop_reason is None
    assert handle.stop_requested_at is None
    assert not handle.stop_requested

    duplicate = server.submit_goal(cancelled_id, ComputeGoal(steps=4))
    assert duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    assert duplicate.reason == "DUPLICATE"
    assert len(handles) == 1

    cancelled = server.cancel_goal(cancelled_id)
    assert cancelled.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert len(cancel_contexts) == 1
    assert cancel_contexts[0].goal_id == cancelled_id
    result = server.goal_result(cancelled_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_CANCELED
    assert result.reason == "USER_CANCEL"
    assert result.stop_reason == "USER_CANCEL"
    _assert_no_result_payload(result)
    assert executions == []
    assert [(event.status, event.revision) for event in events.status] == [
        (action_pb2.GOAL_STATUS_ACCEPTED, 1),
        (action_pb2.GOAL_STATUS_CANCELING, 2),
        (action_pb2.GOAL_STATUS_CANCELED, 3),
    ]
    assert handle.start() is None
    await _run_loop_turns()
    assert executions == []
    assert not handle.abort("LATE")
    assert handle.status == action_pb2.GOAL_STATUS_CANCELED
    assert handle.is_terminal
    assert handle.stop_reason == "USER_CANCEL"
    assert handle.stop_requested_at == 0.0
    assert handle.stop_requested
    clock.advance(2.0)
    assert server.goal_count == 0
    assert handle.status is None
    assert handle.is_terminal
    assert handle.start() is None

    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def blocking_execute(context: ComputeContext) -> ComputeOutcome:
        executions.append(context.goal_id)
        entered.set()
        await proceed.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    second_server = _make_server(
        clock,
        scheduler=scheduler,
        on_execute=blocking_execute,
    )
    second_id = uuid4()
    second_server.submit_goal(second_id, ComputeGoal(steps=1))
    second_handle = handles[1]
    first_task = second_handle.start()
    assert first_task is not None
    assert second_handle.start() is first_task
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    assert second_handle.start() is first_task
    assert not second_handle.abort("NOT_ACCEPTED")
    proceed.set()
    await first_task
    second_result = second_server.goal_result(second_id)
    assert second_result is not None
    assert second_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert second_handle.start() is first_task
    assert not second_handle.request_stop("AFTER_TERMINAL")
    await second_server.close()
    await server.close()


@pytest.mark.asyncio
async def test_a02_registration_rejects_async_and_non_async_handlers() -> None:
    """A02: invalid callback kinds are rejected before any provider remains claimed."""
    _, native_session = _session()
    node = Node("validation-node", native_session)
    uid = "test/action-validation"

    async def async_submit(_goal: ComputeGoal) -> bool:
        return True

    async def async_cancel(_context: ComputeContext) -> bool:
        return True

    async def async_execute(context: ComputeContext) -> ComputeOutcome:
        return await _default_execute(context)

    def sync_execute(_context: ComputeContext) -> ComputeOutcome:
        return Outcome.succeeded(ComputeResult(done=0))

    async def async_scheduler(_handle: ComputeAcceptedGoal) -> None:
        return None

    class AsyncCallable:
        async def __call__(self, _argument: object) -> bool:
            return True

    with pytest.raises(TypeError, match="on_submit must be a synchronous callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=cast(Callable[[ComputeGoal], bool], async_submit),
            on_cancel=_allow_cancel,
            on_execute=async_execute,
        )
    with pytest.raises(TypeError, match="on_submit must be a synchronous callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=cast(Callable[[ComputeGoal], bool], AsyncCallable()),
            on_cancel=_allow_cancel,
            on_execute=async_execute,
        )
    with pytest.raises(TypeError, match="on_cancel must be a synchronous callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=cast(Callable[[ComputeContext], bool], async_cancel),
            on_execute=async_execute,
        )
    with pytest.raises(TypeError, match="on_cancel must be a synchronous callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=cast(Callable[[ComputeContext], bool], object()),
            on_execute=async_execute,
        )
    with pytest.raises(TypeError, match="on_execute must be an async callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=cast(ExecuteHandler, sync_execute),
        )
    with pytest.raises(TypeError, match="goal scheduler must be a synchronous callable"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=async_execute,
            scheduler=cast(
                GoalScheduler[ComputeGoal, ComputeFeedback, ComputeResult],
                async_scheduler,
            ),
        )
    with pytest.raises(ValueError, match="max_goals"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=async_execute,
            max_goals=0,
        )
    with pytest.raises(TypeError, match="result_timeout"):
        node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=async_execute,
            result_timeout=cast(float, "invalid"),
        )

    server = node.create_action_server(
        uid,
        COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=async_execute,
    )
    assert server.uid == uid
    await node.close()


@pytest.mark.asyncio
async def test_a02_submit_rejects_false_error_awaitables_and_non_bool() -> None:
    """A02: only exact True admits a Goal; exceptions and awaitables never start work."""
    clock = ManualClock()
    executions: list[UUID] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executions.append(context.goal_id)
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    def false_submit(_goal: ComputeGoal) -> bool:
        return False

    def raising_submit(_goal: ComputeGoal) -> bool:
        raise RuntimeError("decision failed")

    async def truthy_coroutine() -> bool:
        return True

    created_coroutines: list[Coroutine[object, object, bool]] = []

    def awaitable_submit(_goal: ComputeGoal) -> bool:
        coroutine = truthy_coroutine()
        created_coroutines.append(coroutine)
        return cast(bool, coroutine)

    class AwaitableDecision:
        def __await__(self) -> Generator[object, None, bool]:
            if False:
                yield None
            return True

    def custom_awaitable_submit(_goal: ComputeGoal) -> bool:
        return cast(bool, AwaitableDecision())

    def int_submit(_goal: ComputeGoal) -> bool:
        return cast(bool, 1)

    cases: list[
        tuple[
            Callable[[ComputeGoal], bool],
            str,
        ]
    ] = [
        (false_submit, "REJECTED"),
        (raising_submit, "DECISION_ERROR"),
        (awaitable_submit, "INVALID_DECISION"),
        (custom_awaitable_submit, "INVALID_DECISION"),
        (int_submit, "INVALID_DECISION"),
    ]
    for on_submit, expected_reason in cases:
        server = _make_server(clock, on_submit=on_submit, on_execute=execute)
        reply = server.submit_goal(uuid4(), ComputeGoal(steps=1))
        assert reply.decision == action_pb2.SUBMIT_DECISION_REJECTED
        assert reply.reason == expected_reason
        assert server.goal_count == 0
        assert server.unfinished_goal_count == 0
        assert executions == []
        await server.close()

    assert len(created_coroutines) == 1
    assert inspect.getcoroutinestate(created_coroutines[0]) == inspect.CORO_CLOSED


@pytest.mark.asyncio
async def test_a02_cancel_rejects_false_error_awaitables_and_non_bool() -> None:
    """A02: denied/invalid cancel decisions leave execution untouched and running."""
    clock = ManualClock()

    async def exercise(
        on_cancel: Callable[[ComputeContext], bool],
    ) -> tuple[action_pb2.CancelReply, action_pb2.GoalResult, ComputeContext]:
        entered = asyncio.Event()
        proceed = asyncio.Event()
        contexts: list[ComputeContext] = []

        async def execute(context: ComputeContext) -> ComputeOutcome:
            contexts.append(context)
            entered.set()
            await proceed.wait()
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))

        server = _make_server(
            clock,
            on_cancel=on_cancel,
            on_execute=execute,
        )
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=2))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        reply = server.cancel_goal(goal_id)
        assert server.goal_status(goal_id) in {
            action_pb2.GOAL_STATUS_EXECUTING,
            action_pb2.GOAL_STATUS_CANCELING,
        }
        proceed.set()
        result = await server.wait_for_result(goal_id)
        assert result is not None
        await server.close()
        return reply, result, contexts[0]

    def false_cancel(_context: ComputeContext) -> bool:
        return False

    def raising_cancel(_context: ComputeContext) -> bool:
        raise RuntimeError("cancel decision failed")

    async def truthy_coroutine() -> bool:
        return True

    created_coroutines: list[Coroutine[object, object, bool]] = []

    def awaitable_cancel(_context: ComputeContext) -> bool:
        coroutine = truthy_coroutine()
        created_coroutines.append(coroutine)
        return cast(bool, coroutine)

    class AwaitableDecision:
        def __await__(self) -> Generator[object, None, bool]:
            if False:
                yield None
            return True

    def custom_awaitable_cancel(_context: ComputeContext) -> bool:
        return cast(bool, AwaitableDecision())

    def int_cancel(_context: ComputeContext) -> bool:
        return cast(bool, 1)

    for on_cancel, expected_reason in (
        (false_cancel, "CANCEL_DENIED"),
        (raising_cancel, "DECISION_ERROR"),
        (awaitable_cancel, "INVALID_DECISION"),
        (custom_awaitable_cancel, "INVALID_DECISION"),
        (int_cancel, "INVALID_DECISION"),
    ):
        reply, result, context = await exercise(on_cancel)
        assert reply.decision == action_pb2.CANCEL_DECISION_DENIED
        assert reply.reason == expected_reason
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert not context.cancel_requested
        assert not context.stop_requested
        assert context.stop_reason is None
        assert context.stop_requested_at is None

    assert len(created_coroutines) == 1
    assert inspect.getcoroutinestate(created_coroutines[0]) == inspect.CORO_CLOSED

    accepted_reply, accepted_result, accepted_context = await exercise(_allow_cancel)
    assert accepted_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert accepted_result.status == action_pb2.GOAL_STATUS_CANCELED
    assert accepted_context.cancel_requested
    assert accepted_context.stop_requested
    assert accepted_context.stop_reason == "USER_CANCEL"
    assert accepted_context.stop_requested_at is not None


@pytest.mark.asyncio
async def test_a03_different_goals_run_concurrently() -> None:
    """A03: a second Goal enters execute before the first Goal exits."""
    clock = ManualClock()
    entered_a = asyncio.Event()
    entered_b = asyncio.Event()
    release_a = asyncio.Event()
    release_b = asyncio.Event()
    active = 0
    peak = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if context.goal.steps == 1:
            entered_a.set()
            await release_a.wait()
        else:
            entered_b.set()
            await release_b.wait()
        active -= 1
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(clock, on_execute=execute)
    goal_a = uuid4()
    goal_b = uuid4()
    server.submit_goal(goal_a, ComputeGoal(steps=1))
    await asyncio.wait_for(entered_a.wait(), timeout=1.0)
    assert server.unfinished_goal_count == 1

    server.submit_goal(goal_b, ComputeGoal(steps=2))
    await asyncio.wait_for(entered_b.wait(), timeout=1.0)
    assert active == 2
    assert peak == 2
    assert server.unfinished_goal_count == 2

    release_a.set()
    result_a = await server.wait_for_result(goal_a)
    assert result_a is not None
    assert result_a.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert server.goal_status(goal_b) == action_pb2.GOAL_STATUS_EXECUTING

    release_b.set()
    result_b = await server.wait_for_result(goal_b)
    assert result_b is not None
    assert result_b.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert peak == 2
    assert server.goal_count == 2
    assert server.unfinished_goal_count == 0
    await server.close()


@pytest.mark.asyncio
async def test_a03_duplicate_conflict_capacity_and_expiry_order() -> None:
    """A03: duplicate/conflict precede capacity, no active eviction, expiry is local."""
    clock = ManualClock()
    entered = asyncio.Event()
    release = asyncio.Event()
    executed: list[UUID] = []
    submit_calls = 0

    def on_submit(_goal: ComputeGoal) -> bool:
        nonlocal submit_calls
        submit_calls += 1
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executed.append(context.goal_id)
        if len(executed) == 1:
            entered.set()
            await release.wait()
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(
        clock,
        max_goals=1,
        result_timeout=2.0,
        on_submit=on_submit,
        on_execute=execute,
    )
    first_id = uuid4()
    other_id = uuid4()
    server.submit_goal(first_id, ComputeGoal(steps=1))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    assert submit_calls == 1

    duplicate = server.submit_goal(first_id, ComputeGoal(steps=1))
    assert duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    assert duplicate.reason == "DUPLICATE"
    assert submit_calls == 1

    busy = server.submit_goal(other_id, ComputeGoal(steps=9))
    assert busy.decision == action_pb2.SUBMIT_DECISION_BUSY
    assert busy.reason == "CAPACITY_EXHAUSTED"
    assert submit_calls == 1

    conflict = server.submit_goal(first_id, ComputeGoal(steps=2))
    assert conflict.decision == action_pb2.SUBMIT_DECISION_GOAL_CONFLICT
    assert conflict.reason == "PAYLOAD_MISMATCH"
    assert submit_calls == 1
    assert executed == [first_id]

    release.set()
    first_result = await server.wait_for_result(first_id)
    assert first_result is not None
    assert first_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert server.goal_count == 1

    clock.advance(1.0)
    still_busy = server.submit_goal(other_id, ComputeGoal(steps=1))
    assert still_busy.decision == action_pb2.SUBMIT_DECISION_BUSY
    assert server.goal_count == 1

    clock.advance(1.0)
    readmitted = server.submit_goal(first_id, ComputeGoal(steps=1))
    assert readmitted.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    assert submit_calls == 2
    await _run_loop_turns()
    second_result = await server.wait_for_result(first_id)
    assert second_result is not None
    assert second_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert executed == [first_id, first_id]
    assert server.goal_count == 1

    clock.advance(2.0)
    assert server.goal_count == 0
    assert server.goal_status(first_id) is None
    assert server.goal_result(first_id) is None
    assert await server.wait_for_result(first_id) is None
    unknown_cancel = server.cancel_goal(first_id)
    assert unknown_cancel.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL
    await server.close()


@pytest.mark.asyncio
async def test_a03_deferred_scheduler_abort_and_input_validation() -> None:
    """Deferred handles support stop/abort without execute and reject invalid values."""
    clock = ManualClock()
    events = _EventRecorder()
    handles: list[ComputeAcceptedGoal] = []
    executed: list[UUID] = []

    def scheduler(handle: ComputeAcceptedGoal) -> None:
        handles.append(handle)

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executed.append(context.goal_id)
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(
        clock,
        events=events,
        scheduler=scheduler,
        on_execute=execute,
    )
    first_id = uuid4()
    server.submit_goal(first_id, ComputeGoal(steps=2))
    first_handle = handles[0]
    assert first_handle.request_stop("PREEMPT")
    assert first_handle.stop_requested
    assert first_handle.stop_reason == "PREEMPT"
    assert first_handle.stop_requested_at == 0.0
    assert not first_handle.request_stop("OTHER")
    assert first_handle.stop_reason == "PREEMPT"
    assert first_handle.abort(
        "PREEMPTED",
        result=ComputeResult(done=0),
    )
    assert not first_handle.abort("DUPLICATE")
    result = server.goal_result(first_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_ABORTED
    assert result.reason == "PREEMPTED"
    assert result.stop_reason == "PREEMPT"
    assert result.HasField("result")
    assert ComputeResult.FromString(result.result) == ComputeResult(done=0)
    assert executed == []

    second_id = uuid4()
    server.submit_goal(second_id, ComputeGoal(steps=3))
    second_handle = handles[1]
    with pytest.raises(ValueError, match="stop reason"):
        second_handle.abort("")
    with pytest.raises(TypeError, match="abort result"):
        second_handle.abort(
            "BAD_RESULT",
            result=cast(ComputeResult, telemetry_pb2.Telemetry()),
        )
    assert server.goal_status(second_id) == action_pb2.GOAL_STATUS_ACCEPTED
    assert second_handle.abort("CLEANUP")
    assert server.goal_status(second_id) == action_pb2.GOAL_STATUS_ABORTED

    with pytest.raises(TypeError, match="goal_id must be a UUID"):
        server.submit_goal(cast(UUID, "not-a-uuid"), ComputeGoal(steps=1))
    with pytest.raises(TypeError, match="expects ComputeGoal"):
        server.submit_goal(
            uuid4(),
            cast(ComputeGoal, telemetry_pb2.Telemetry()),
        )
    with pytest.raises(TypeError, match="goal_id must be a UUID"):
        server.cancel_goal(cast(UUID, "not-a-uuid"))
    with pytest.raises(TypeError, match="goal_id must be a UUID"):
        server.goal_status(cast(UUID, "not-a-uuid"))
    with pytest.raises(TypeError, match="goal_id must be a UUID"):
        server.goal_result(cast(UUID, "not-a-uuid"))
    with pytest.raises(TypeError, match="goal_id must be a UUID"):
        await server.wait_for_result(cast(UUID, "not-a-uuid"))
    await server.close()


@pytest.mark.asyncio
async def test_action_server_constructor_and_parameter_validation() -> None:
    """Configuration rejects invalid limits, clocks, specs, UIDs, and scheduler kinds."""
    clock = ManualClock()
    loop = asyncio.get_running_loop()

    with pytest.raises(TypeError, match="spec must be an ActionSpec"):
        ActionServer(
            uid="test/action",
            spec=cast(ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult], object()),
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
            loop=loop,
            max_goals=1,
            result_timeout=1.0,
            on_close=_noop,
        )
    with pytest.raises(InvalidUidError):
        ActionServer(
            uid="bad/",
            spec=COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
            loop=loop,
            max_goals=1,
            result_timeout=1.0,
            on_close=_noop,
        )
    with pytest.raises(TypeError, match="max_goals"):
        _make_server(clock, max_goals=cast(int, True))
    with pytest.raises(TypeError, match="max_goals"):
        _make_server(clock, max_goals=cast(int, "4"))
    with pytest.raises(ValueError, match="max_goals"):
        _make_server(clock, max_goals=0)
    with pytest.raises(ValueError, match="max_goals"):
        _make_server(clock, max_goals=-1)
    with pytest.raises(TypeError, match="result_timeout"):
        _make_server(clock, result_timeout=cast(float, True))
    with pytest.raises(TypeError, match="result_timeout"):
        _make_server(clock, result_timeout=cast(float, "1"))
    for invalid_timeout in (0.0, -0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="result_timeout"):
            _make_server(clock, result_timeout=invalid_timeout)

    with pytest.raises(TypeError, match="clock must be callable"):
        ActionServer(
            uid="test/action",
            spec=COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
            loop=loop,
            max_goals=1,
            result_timeout=1.0,
            on_close=_noop,
            clock=cast(Callable[[], float], object()),
        )

    other_loop = asyncio.new_event_loop()
    try:
        server = ActionServer(
            uid="test/action",
            spec=COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
            loop=other_loop,
            max_goals=1,
            result_timeout=1.0,
            on_close=_noop,
        )
        with pytest.raises(RuntimeError, match="owning event loop"):
            server.submit_goal(uuid4(), ComputeGoal(steps=1))
    finally:
        other_loop.close()


def test_action_server_rejects_operations_without_a_running_loop() -> None:
    """Synchronous callers cannot mutate a server bound to an event-loop owner."""
    loop = asyncio.new_event_loop()
    try:
        server = ActionServer(
            uid="test/action",
            spec=COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
            loop=loop,
            max_goals=1,
            result_timeout=1.0,
            on_close=_noop,
        )
        with pytest.raises(RuntimeError, match="running event loop"):
            server.submit_goal(uuid4(), ComputeGoal(steps=1))
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_a04_auto_executing_and_cooperative_cancel() -> None:
    """A04: SDK enters EXECUTING before user code; accepted cancel is cooperative."""
    clock = ManualClock(10.0)
    events = _EventRecorder()
    entered = asyncio.Event()
    release = asyncio.Event()
    cancel_decisions = 0
    contexts: list[ComputeContext] = []

    def on_cancel(context: ComputeContext) -> bool:
        nonlocal cancel_decisions
        cancel_decisions += 1
        assert server.goal_status(context.goal_id) == action_pb2.GOAL_STATUS_EXECUTING
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        contexts.append(context)
        assert server.goal_status(context.goal_id) == action_pb2.GOAL_STATUS_EXECUTING
        entered.set()
        await release.wait()
        if context.cancel_requested:
            assert context.stop_requested
            assert context.stop_reason == "USER_CANCEL"
            assert context.stop_requested_at == 10.0
            assert not context.request_stop("SECOND_STOP")
            return Outcome.canceled("USER_CANCEL")
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(
        clock,
        events=events,
        on_cancel=on_cancel,
        on_execute=execute,
    )
    normal_id = uuid4()
    server.submit_goal(normal_id, ComputeGoal(steps=1))
    assert server.goal_status(normal_id) == action_pb2.GOAL_STATUS_ACCEPTED
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    assert server.goal_status(normal_id) == action_pb2.GOAL_STATUS_EXECUTING
    release.set()
    normal_result = await server.wait_for_result(normal_id)
    assert normal_result is not None
    assert normal_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert [(event.status, event.revision) for event in events.status] == [
        (action_pb2.GOAL_STATUS_ACCEPTED, 1),
        (action_pb2.GOAL_STATUS_EXECUTING, 2),
        (action_pb2.GOAL_STATUS_SUCCEEDED, 3),
    ]

    entered.clear()
    release.clear()
    cancel_id = uuid4()
    server.submit_goal(cancel_id, ComputeGoal(steps=2))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    first_cancel = server.cancel_goal(cancel_id)
    assert first_cancel.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert server.goal_status(cancel_id) == action_pb2.GOAL_STATUS_CANCELING
    assert contexts[-1].stop_requested_at == 10.0

    clock.advance(5.0)
    repeated_cancel = server.cancel_goal(cancel_id)
    assert repeated_cancel.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert repeated_cancel.reason == "ALREADY_CANCELING"
    assert cancel_decisions == 1
    assert contexts[-1].stop_requested_at == 10.0

    release.set()
    cancel_result = await server.wait_for_result(cancel_id)
    assert cancel_result is not None
    assert cancel_result.status == action_pb2.GOAL_STATUS_CANCELED
    assert cancel_result.reason == "USER_CANCEL"
    assert cancel_result.stop_reason == "USER_CANCEL"
    _assert_no_result_payload(cancel_result)
    assert [event.status for event in events.status] == [
        action_pb2.GOAL_STATUS_ACCEPTED,
        action_pb2.GOAL_STATUS_EXECUTING,
        action_pb2.GOAL_STATUS_SUCCEEDED,
        action_pb2.GOAL_STATUS_ACCEPTED,
        action_pb2.GOAL_STATUS_EXECUTING,
        action_pb2.GOAL_STATUS_CANCELING,
        action_pb2.GOAL_STATUS_CANCELED,
    ]
    await server.close()


@pytest.mark.asyncio
async def test_a04_default_scheduler_cancel_before_task_starts() -> None:
    """A04: a task already queued by the default scheduler never enters execute."""
    clock = ManualClock()
    executions: list[UUID] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executions.append(context.goal_id)
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(clock, on_execute=execute)
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=1))
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_ACCEPTED
    cancelled = server.cancel_goal(goal_id)
    assert cancelled.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_CANCELED
    await _run_loop_turns()
    assert executions == []
    assert server.goal_result(goal_id) == action_pb2.GoalResult(
        status=action_pb2.GOAL_STATUS_CANCELED,
        reason="USER_CANCEL",
        stop_reason="USER_CANCEL",
    )
    await server.close()


@pytest.mark.asyncio
async def test_feedback_without_protocol_sink_still_runs_validation() -> None:
    """The in-memory server remains usable before PR08 attaches LIVE publishers."""
    clock = ManualClock()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        await context.publish_feedback(ComputeFeedback(done=1))
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(clock, on_execute=execute)
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=1))
    result = await server.wait_for_result(goal_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    await server.close()


@pytest.mark.asyncio
async def test_protocol_sink_failures_do_not_corrupt_goal_state() -> None:
    """LIVE sink errors are reported to the loop and never block terminal commit."""
    clock = ManualClock()
    loop_errors: list[dict[str, object]] = []

    def failing_feedback_sink(_event: action_pb2.FeedbackEvent) -> None:
        raise RuntimeError("feedback publisher unavailable")

    def failing_status_sink(_event: action_pb2.StatusEvent) -> None:
        raise RuntimeError("status publisher unavailable")

    async def execute(context: ComputeContext) -> ComputeOutcome:
        await context.publish_feedback(ComputeFeedback(done=1))
        return Outcome.succeeded(ComputeResult(done=1))

    server = _make_server(
        clock,
        feedback_sink=failing_feedback_sink,
        status_sink=failing_status_sink,
        on_execute=execute,
    )
    goal_id = uuid4()
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        reply = server.submit_goal(goal_id, ComputeGoal(steps=1))
        assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        result = await server.wait_for_result(goal_id)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        await server.close()
    finally:
        loop.set_exception_handler(previous_handler)

    exceptions = [
        context.get("exception")
        for context in loop_errors
        if isinstance(context.get("exception"), RuntimeError)
    ]
    assert len(exceptions) == 4
    messages = [str(context.get("message")) for context in loop_errors]
    assert sum("status sink failed" in message for message in messages) == 3
    assert sum("feedback sink failed" in message for message in messages) == 1


@pytest.mark.asyncio
async def test_a04_shared_result_future_survives_one_waiter_cancellation() -> None:
    """A04: each result wait is independent and cancelling one keeps the shared result."""
    clock = ManualClock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        entered.set()
        await release.wait()
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = _make_server(clock, on_execute=execute)
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=5))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    cancelled_waiter = asyncio.create_task(server.wait_for_result(goal_id))
    surviving_waiter = asyncio.create_task(server.wait_for_result(goal_id))
    await _run_loop_turns()
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter
    release.set()
    result = await surviving_waiter
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert ComputeResult.FromString(result.result) == ComputeResult(done=5)
    await server.close()


@pytest.mark.asyncio
async def test_a05_execution_error_retains_stop_reason_and_cancelled_task() -> None:
    """A05: raised execution and task cancellation become ABORTED / EXECUTION_ERROR."""
    clock = ManualClock()
    events = _EventRecorder()
    executed = 0

    async def failing_execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal executed
        executed += 1
        if executed == 1:
            assert context.request_stop("PREEMPT")
        raise RuntimeError("boom")

    server = _make_server(
        clock,
        events=events,
        on_execute=failing_execute,
    )
    first_id = uuid4()
    server.submit_goal(first_id, ComputeGoal(steps=1))
    first_result = await server.wait_for_result(first_id)
    assert first_result is not None
    assert first_result.status == action_pb2.GOAL_STATUS_ABORTED
    assert first_result.reason == "EXECUTION_ERROR"
    assert first_result.stop_reason == "PREEMPT"
    _assert_no_result_payload(first_result)

    second_id = uuid4()
    server.submit_goal(second_id, ComputeGoal(steps=2))
    second_result = await server.wait_for_result(second_id)
    assert second_result is not None
    assert second_result.status == action_pb2.GOAL_STATUS_ABORTED
    assert second_result.reason == "EXECUTION_ERROR"
    assert second_result.stop_reason == ""
    _assert_no_result_payload(second_result)
    assert server.goal_result(first_id) == first_result

    entered = asyncio.Event()
    handles: list[ComputeAcceptedGoal] = []

    def scheduler(handle: ComputeAcceptedGoal) -> None:
        handles.append(handle)

    async def endless_execute(_context: ComputeContext) -> ComputeOutcome:
        entered.set()
        await asyncio.Event().wait()
        return Outcome.succeeded(ComputeResult(done=1))

    cancelled_server = _make_server(
        clock,
        scheduler=scheduler,
        on_execute=endless_execute,
    )
    cancelled_id = uuid4()
    cancelled_server.submit_goal(cancelled_id, ComputeGoal(steps=1))
    task = handles[0].start()
    assert task is not None
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cancelled_result = cancelled_server.goal_result(cancelled_id)
    assert cancelled_result is not None
    assert cancelled_result.status == action_pb2.GOAL_STATUS_ABORTED
    assert cancelled_result.reason == "EXECUTION_ERROR"
    await cancelled_server.close()
    await server.close()


@pytest.mark.asyncio
async def test_a05_cancel_denied_preemption_wins_and_success_race() -> None:
    """A05: denied cancel does not stop work; preemption first blocks later cancel."""
    clock = ManualClock(5.0)
    entered = asyncio.Event()
    release = asyncio.Event()
    cancel_calls = 0

    def on_cancel(_context: ComputeContext) -> bool:
        nonlocal cancel_calls
        cancel_calls += 1
        return False

    async def execute(context: ComputeContext) -> ComputeOutcome:
        entered.set()
        await release.wait()
        assert not context.cancel_requested
        assert not context.stop_requested
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    denied_server = _make_server(
        clock,
        on_cancel=on_cancel,
        on_execute=execute,
    )
    denied_id = uuid4()
    denied_server.submit_goal(denied_id, ComputeGoal(steps=6))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    denied = denied_server.cancel_goal(denied_id)
    assert denied.decision == action_pb2.CANCEL_DECISION_DENIED
    assert denied.reason == "CANCEL_DENIED"
    assert denied_server.goal_status(denied_id) == action_pb2.GOAL_STATUS_EXECUTING
    release.set()
    denied_result = await denied_server.wait_for_result(denied_id)
    assert denied_result is not None
    assert denied_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert cancel_calls == 1
    await denied_server.close()

    race_entered = asyncio.Event()
    race_release = asyncio.Event()
    race_contexts: list[ComputeContext] = []

    async def racing_execute(context: ComputeContext) -> ComputeOutcome:
        race_contexts.append(context)
        race_entered.set()
        await race_release.wait()
        if context.cancel_requested:
            return Outcome.succeeded(ComputeResult(done=7))
        return Outcome.aborted("UNEXPECTED")

    race_server = _make_server(
        clock,
        on_cancel=_allow_cancel,
        on_execute=racing_execute,
    )
    race_id = uuid4()
    race_server.submit_goal(race_id, ComputeGoal(steps=7))
    await asyncio.wait_for(race_entered.wait(), timeout=1.0)
    accepted_cancel = race_server.cancel_goal(race_id)
    assert accepted_cancel.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert race_contexts[0].cancel_requested
    race_release.set()
    race_result = await race_server.wait_for_result(race_id)
    assert race_result is not None
    assert race_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert race_result.stop_reason == "USER_CANCEL"
    assert ComputeResult.FromString(race_result.result) == ComputeResult(done=7)
    late_cancel = race_server.cancel_goal(race_id)
    assert late_cancel.decision == action_pb2.CANCEL_DECISION_DENIED
    assert late_cancel.reason == "GOAL_TERMINAL"
    await race_server.close()

    preempt_entered = asyncio.Event()
    preempt_release = asyncio.Event()
    handles: list[ComputeAcceptedGoal] = []
    preempt_contexts: list[ComputeContext] = []

    def scheduler(handle: ComputeAcceptedGoal) -> None:
        handles.append(handle)

    async def preempted_execute(context: ComputeContext) -> ComputeOutcome:
        preempt_contexts.append(context)
        preempt_entered.set()
        await preempt_release.wait()
        assert context.stop_requested
        assert not context.cancel_requested
        assert context.stop_reason == "PREEMPT"
        return Outcome.aborted("PREEMPTED")

    preempt_server = _make_server(
        clock,
        scheduler=scheduler,
        on_cancel=on_cancel,
        on_execute=preempted_execute,
    )
    preempt_id = uuid4()
    preempt_server.submit_goal(preempt_id, ComputeGoal(steps=1))
    task = handles[0].start()
    assert task is not None
    await asyncio.wait_for(preempt_entered.wait(), timeout=1.0)
    assert handles[0].request_stop("PREEMPT")
    preempt_cancel = preempt_server.cancel_goal(preempt_id)
    assert preempt_cancel.decision == action_pb2.CANCEL_DECISION_DENIED
    assert preempt_cancel.reason == "PREEMPTING"
    assert cancel_calls == 1
    assert preempt_contexts[0].stop_requested_at == 5.0
    preempt_release.set()
    await task
    preempt_result = preempt_server.goal_result(preempt_id)
    assert preempt_result is not None
    assert preempt_result.status == action_pb2.GOAL_STATUS_ABORTED
    assert preempt_result.reason == "PREEMPTED"
    assert preempt_result.stop_reason == "PREEMPT"
    assert not handles[0].request_stop("LATE")
    await preempt_server.close()


async def _non_outcome_execute(context: ComputeContext) -> ComputeOutcome:
    return cast(
        ComputeOutcome,
        ComputeResult(done=context.goal.steps),
    )


async def _missing_success_result(_context: ComputeContext) -> ComputeOutcome:
    return cast(
        ComputeOutcome,
        Outcome(status=action_pb2.GOAL_STATUS_SUCCEEDED, result=None),
    )


async def _wrong_success_result(_context: ComputeContext) -> ComputeOutcome:
    return Outcome(
        status=action_pb2.GOAL_STATUS_SUCCEEDED,
        result=cast(ComputeResult, telemetry_pb2.Telemetry()),
    )


async def _nonterminal_outcome(_context: ComputeContext) -> ComputeOutcome:
    return cast(
        ComputeOutcome,
        Outcome(status=action_pb2.GOAL_STATUS_ACCEPTED),
    )


async def _canceled_wrong_result(_context: ComputeContext) -> ComputeOutcome:
    return Outcome(
        status=action_pb2.GOAL_STATUS_CANCELED,
        reason="BAD_RESULT",
        result=cast(ComputeResult, telemetry_pb2.Telemetry()),
    )


async def _aborted_with_result(_context: ComputeContext) -> ComputeOutcome:
    return Outcome.aborted(
        "DEVICE_BUSY",
        ComputeResult(done=4),
        stop_reason="PREEMPT",
    )


async def _canceled_without_result(_context: ComputeContext) -> ComputeOutcome:
    return Outcome.canceled("USER_CANCEL")


async def _succeeded_default_message(_context: ComputeContext) -> ComputeOutcome:
    return Outcome.succeeded(ComputeResult(done=0))


@pytest.mark.asyncio
async def test_a05_outcome_validation_and_optional_result_presence() -> None:
    """A05: invalid success/result combinations abort; optional valid results persist."""
    clock = ManualClock()
    cases: list[
        tuple[
            ExecuteHandler,
            action_pb2.GoalStatus,
            str,
            str,
            bool,
            int | None,
        ]
    ] = [
        (
            _non_outcome_execute,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            "",
            False,
            None,
        ),
        (
            _missing_success_result,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            "",
            False,
            None,
        ),
        (
            _wrong_success_result,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            "",
            False,
            None,
        ),
        (
            _nonterminal_outcome,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            "",
            False,
            None,
        ),
        (
            _canceled_wrong_result,
            action_pb2.GOAL_STATUS_ABORTED,
            "EXECUTION_ERROR",
            "",
            False,
            None,
        ),
        (
            _aborted_with_result,
            action_pb2.GOAL_STATUS_ABORTED,
            "DEVICE_BUSY",
            "PREEMPT",
            True,
            4,
        ),
        (
            _canceled_without_result,
            action_pb2.GOAL_STATUS_CANCELED,
            "USER_CANCEL",
            "",
            False,
            None,
        ),
        (
            _succeeded_default_message,
            action_pb2.GOAL_STATUS_SUCCEEDED,
            "",
            "",
            True,
            0,
        ),
    ]
    for handler, status, reason, stop_reason, has_result, done in cases:
        server = _make_server(clock, on_execute=handler)
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await server.wait_for_result(goal_id)
        assert result is not None
        assert result.status == status
        assert result.reason == reason
        assert result.stop_reason == stop_reason
        assert result.HasField("result") is has_result
        if done is not None:
            assert ComputeResult.FromString(result.result) == ComputeResult(done=done)
        assert server.goal_result(goal_id) == result
        await server.close()


@pytest.mark.asyncio
async def test_scheduler_failure_aborts_goal_without_leaking_capacity() -> None:
    """An internal scheduler exception commits one terminal error and frees no record."""
    clock = ManualClock()

    def broken_scheduler(_handle: ComputeAcceptedGoal) -> None:
        raise RuntimeError("scheduler failed")

    server = _make_server(
        clock,
        max_goals=1,
        scheduler=broken_scheduler,
    )
    goal_id = uuid4()
    reply = server.submit_goal(goal_id, ComputeGoal(steps=1))
    assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    result = server.goal_result(goal_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_ABORTED
    assert result.reason == "EXECUTION_ERROR"
    assert server.unfinished_goal_count == 0
    assert server.goal_count == 1
    await server.close()


@pytest.mark.asyncio
async def test_terminal_abort_is_not_overwritten_by_scheduler_failure() -> None:
    """A duplicate completion attempt after a terminal abort preserves the first result."""
    clock = ManualClock()
    executions: list[UUID] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executions.append(context.goal_id)
        return Outcome.succeeded(ComputeResult(done=1))

    def abort_then_fail(handle: ComputeAcceptedGoal) -> None:
        assert handle.abort("PREEMPT_DENIED")
        raise RuntimeError("scheduler raised after terminal commit")

    server = _make_server(
        clock,
        scheduler=abort_then_fail,
        on_execute=execute,
    )
    goal_id = uuid4()
    reply = server.submit_goal(goal_id, ComputeGoal(steps=1))
    assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    result = server.goal_result(goal_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_ABORTED
    assert result.reason == "PREEMPT_DENIED"
    assert executions == []
    await server.close()


@pytest.mark.asyncio
async def test_node_close_guard_keeps_all_entities_available_until_goals_finish() -> None:
    """Node close rejects active Goals atomically and succeeds on a later retry."""
    fake, native_session = _session()
    node = Node("action-close-node", native_session)
    publisher = node.create_publisher("test/entity", error_pb2.Error)
    handles: list[ComputeAcceptedGoal] = []

    def scheduler(handle: ComputeAcceptedGoal) -> None:
        handles.append(handle)

    server = node.create_action_server(
        "test/action",
        COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=_default_execute,
        max_goals=2,
        result_timeout=60.0,
        scheduler=scheduler,
    )
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=1))
    with pytest.raises(ActiveGoalsError) as direct_close:
        await server.close()
    assert direct_close.value.active_goals == {"test/action": 1}
    assert not server.is_closed
    with pytest.raises(ActiveGoalsError) as raised:
        await node.close()
    assert raised.value.active_goals == {"test/action": 1}
    assert "unfinished Action Goals" in str(raised.value)
    assert not node.is_closed
    assert not server.is_closed
    assert not publisher.is_closed

    publisher.publish(error_pb2.Error(reason="still-available"))
    assert len(fake.publishers[0].puts) == 1
    cancelled = server.cancel_goal(goal_id)
    assert cancelled.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert not handles[0].abort("LATE")

    await node.close()
    assert node.is_closed
    assert server.is_closed
    assert publisher.is_closed
    assert fake.undeclare_log == [
        "test/action/status",
        "test/action/feedback",
        "test/entity",
    ]
    assert fake.queryable_undeclare_log == [
        "test/action/get_result",
        "test/action/cancel",
        "test/action/submit",
    ]
    assert not native_session.is_closed()
    await node.close()

    with pytest.raises(NodeClosedError, match="closed"):
        server.submit_goal(uuid4(), ComputeGoal(steps=1))
    with pytest.raises(NodeClosedError, match="closed"):
        server.cancel_goal(uuid4())
    with pytest.raises(NodeClosedError, match="closed"):
        server.goal_status(uuid4())
    with pytest.raises(NodeClosedError, match="closed"):
        server.goal_result(uuid4())
    with pytest.raises(NodeClosedError, match="closed"):
        await server.wait_for_result(uuid4())
    with pytest.raises(NodeClosedError, match="closed"):
        _ = server.goal_count
    assert server.unfinished_goal_count == 0


@pytest.mark.asyncio
async def test_node_close_guard_covers_executing_and_canceling_goals() -> None:
    """Rejected close leaves a CANCELING Goal and all resources usable until terminal."""
    _, native_session = _session()
    node = Node("action-canceling-close", native_session)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        entered.set()
        await release.wait()
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    server = node.create_action_server(
        "test/action",
        COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=execute,
        max_goals=2,
        result_timeout=60.0,
    )
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=1))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    with pytest.raises(ActiveGoalsError):
        await node.close()
    assert node.is_closed is False
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_EXECUTING

    accepted = server.cancel_goal(goal_id)
    assert accepted.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_CANCELING
    with pytest.raises(ActiveGoalsError) as raised:
        await node.close()
    assert raised.value.active_goals == {"test/action": 1}
    assert not node.is_closed
    assert not server.is_closed

    release.set()
    result = await server.wait_for_result(goal_id)
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_CANCELED
    await node.close()
    assert node.is_closed
    assert server.is_closed


@pytest.mark.asyncio
async def test_action_server_context_and_provider_conflicts() -> None:
    """Terminal retention does not block close; provider UIDs remain exclusive."""
    clock = ManualClock()
    closed: list[bool] = []
    server = _make_server(clock, on_close=lambda: closed.append(True))
    goal_id = uuid4()
    server.submit_goal(goal_id, ComputeGoal(steps=1))
    result = await server.wait_for_result(goal_id)
    assert result is not None
    assert server.goal_count == 1
    async with server as entered:
        assert entered is server
    assert server.is_closed
    assert closed == [True]
    with pytest.raises(NodeClosedError, match="closed"):
        async with server:
            raise AssertionError("a closed ActionServer must not enter its context")

    _, native_session = _session()
    node = Node("provider-conflict", native_session)
    node.create_action_server(
        "test/conflict",
        COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=_default_execute,
    )
    with pytest.raises(UidConflictError, match="action server"):
        node.create_publisher("test/conflict", error_pb2.Error)
    with pytest.raises(UidConflictError, match="action server"):
        node.create_action_server(
            "test/conflict",
            COMPUTE_SPEC,
            on_submit=_allow_submit,
            on_cancel=_allow_cancel,
            on_execute=_default_execute,
        )
    await node.close()


@pytest.mark.asyncio
async def test_node_created_action_server_uses_default_record_limits() -> None:
    """Node creation omits optional limits and uses the documented defaults."""
    _, native_session = _session()
    node = Node("default-action-limits", native_session)
    server = node.create_action_server(
        "test/defaults",
        COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=_default_execute,
    )
    assert server.max_goals == 64
    assert server.result_timeout == 3600.0
    await node.close()
