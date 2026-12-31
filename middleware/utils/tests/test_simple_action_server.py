"""U01-U16 behavior tests for the platform SimpleActionServer."""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID, uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    AcceptedGoal,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    UidConflictError,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from tests.support.synchronization import ControllableSleep, ManualClock

pytestmark = pytest.mark.unit

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
type ComputeContext = GoalContext[ComputeGoal, ComputeFeedback]
type ComputeOutcome = Outcome[ComputeResult]
type ComputeAcceptedGoal = AcceptedGoal[ComputeGoal, ComputeFeedback, ComputeResult]
type ComputeServer = SimpleActionServer[ComputeGoal, ComputeFeedback, ComputeResult]
type ExecuteHandler = Callable[[ComputeContext], Awaitable[ComputeOutcome]]
type PreemptPolicy = Callable[[ComputeAcceptedGoal, ComputeAcceptedGoal], bool]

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
    undeclared: bool = False

    def put(self, _payload: bytes) -> None:
        return None

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("publisher already undeclared")
        self.undeclared = True


@dataclass
class _FakeQueryable:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False
        self.publishers: list[_FakePublisher] = []
        self.queryables: list[_FakeQueryable] = []

    def is_closed(self) -> bool:
        return self.closed

    def declare_publisher(self, uid: object) -> object:
        publisher = _FakePublisher(uid=str(uid))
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
        queryable = _FakeQueryable(uid=str(uid))
        self.queryables.append(queryable)
        return queryable


@dataclass
class _Harness:
    fake_session: _FakeSession
    node: Node
    server: ComputeServer
    clock: ManualClock
    sleeper: ControllableSleep


@dataclass
class _ExecutionLog:
    events: list[str] = field(default_factory=list[str])
    active: int = 0
    peak: int = 0
    counts: Counter[int] = field(default_factory=Counter[int])

    def enter(self, context: ComputeContext) -> None:
        label = _label(context)
        self.counts[context.goal.steps] += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.events.append(f"enter:{label}")

    def exit(self, context: ComputeContext) -> None:
        self.active -= 1
        self.events.append(f"exit:{_label(context)}")


def _label(context: ComputeContext) -> str:
    return chr(ord("A") + context.goal.steps - 1)


def _goal(step: int) -> ComputeGoal:
    return ComputeGoal(steps=step)


async def _make_server(
    execute: ExecuteHandler,
    *,
    allow_preempt: PreemptPolicy | None = None,
    on_submit: Callable[[ComputeGoal], bool] | None = None,
    on_cancel: Callable[[ComputeContext], bool] | None = None,
    handoff_timeout_s: float = 5.0,
    preemption_denied_reason: str = "DEVICE_BUSY",
    max_goals: int | None = None,
    result_timeout: float | None = None,
    clock: ManualClock | None = None,
    sleeper: ControllableSleep | None = None,
) -> _Harness:
    manual_clock = ManualClock(10.0) if clock is None else clock
    manual_sleep = ControllableSleep(manual_clock) if sleeper is None else sleeper
    fake_session = _FakeSession()
    node = Node("simple-action-test", cast(zenoh.Session, fake_session))
    server = SimpleActionServer(
        node,
        uid="test/simple",
        spec=COMPUTE_SPEC,
        execute=execute,
        allow_preempt=allow_preempt,
        on_submit=on_submit,
        on_cancel=on_cancel,
        handoff_timeout_s=handoff_timeout_s,
        preemption_denied_reason=preemption_denied_reason,
        max_goals=max_goals,
        result_timeout=result_timeout,
        clock=manual_clock.now,
        sleep=manual_sleep,
    )
    return _Harness(
        fake_session=fake_session,
        node=node,
        server=server,
        clock=manual_clock,
        sleeper=manual_sleep,
    )


async def _close_harness(harness: _Harness) -> None:
    await harness.server.close()
    await harness.node.close()


async def _yield_turns(count: int = 8) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def _wait_until(predicate: Callable[[], bool], *, turns: int = 40) -> None:
    for _ in range(turns):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")


def _submit(server: ComputeServer, step: int) -> tuple[UUID, action_pb2.SubmitReply]:
    goal_id = uuid4()
    return goal_id, server.submit_goal(goal_id, _goal(step))


def _assert_aborted(
    result: action_pb2.GoalResult | None,
    *,
    reason: str,
    stop_reason: str = "",
) -> None:
    assert result is not None
    assert result.status == action_pb2.GOAL_STATUS_ABORTED
    assert result.reason == reason
    assert result.stop_reason == stop_reason


@pytest.mark.asyncio
async def test_u01_default_device_policy_aborts_incoming_without_stopping_current() -> None:
    """U01: default policy aborts B as DEVICE_BUSY and never starts B."""
    entered = asyncio.Event()
    release = asyncio.Event()
    log = _ExecutionLog()
    contexts: dict[int, ComputeContext] = {}

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute)
    server = harness.server
    a_id, a_reply = _submit(server, 1)
    assert a_reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    b_id, b_reply = _submit(server, 2)
    assert b_reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    _assert_aborted(server.goal_result(b_id), reason="DEVICE_BUSY")
    assert log.counts[2] == 0
    assert not contexts[1].stop_requested
    assert contexts[1].stop_reason is None
    assert server.goal_status(a_id) == action_pb2.GOAL_STATUS_EXECUTING

    release.set()
    a_result = await asyncio.wait_for(server.wait_for_result(a_id), timeout=1.0)
    assert a_result is not None
    assert a_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u02_allowed_preemption_waits_for_cleanup_and_aborts_before_start() -> None:
    """U02: allowed preemption stops A once and starts B only after A exits."""
    entered = asyncio.Event()
    stop_observed = asyncio.Event()
    cleanup_release = asyncio.Event()
    decisions: list[str] = []
    log = _ExecutionLog()
    contexts: dict[int, ComputeContext] = {}

    def allow(current: ComputeAcceptedGoal, incoming: ComputeAcceptedGoal) -> bool:
        decisions.append(f"{_goal_label(current)}>{_goal_label(incoming)}")
        stop_observed.set()
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await stop_observed.wait()
                log.events.append(f"stop:{_label(context)}")
                await cleanup_release.wait()
                assert context.stop_reason == "PREEMPT"
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    server = harness.server
    a_id, _ = _submit(server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(server, 2)
    assert decisions == ["A>B"]
    assert server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED
    await _yield_turns()
    assert log.counts[2] == 0
    assert contexts[1].stop_reason == "PREEMPT"

    cleanup_release.set()
    a_result = await asyncio.wait_for(server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(server.wait_for_result(b_id), timeout=1.0)
    _assert_aborted(a_result, reason="PREEMPTED", stop_reason="PREEMPT")
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.events.index("exit:A") < log.events.index("enter:B")
    assert log.peak == 1
    await _close_harness(harness)

    unstarted_log = _ExecutionLog()

    async def unstarted_execute(context: ComputeContext) -> ComputeOutcome:
        unstarted_log.enter(context)
        try:
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            unstarted_log.exit(context)

    unstarted = await _make_server(
        unstarted_execute,
        allow_preempt=lambda _current, _incoming: True,
    )
    unstarted_a, _ = _submit(unstarted.server, 1)
    unstarted_b, _ = _submit(unstarted.server, 2)
    assert unstarted.server.goal_status(unstarted_a) == action_pb2.GOAL_STATUS_ABORTED
    assert unstarted_log.counts[1] == 0
    await _wait_until(lambda: unstarted_log.counts[2] == 1)
    unstarted_a_result = unstarted.server.goal_result(unstarted_a)
    _assert_aborted(unstarted_a_result, reason="PREEMPTED", stop_reason="PREEMPT")
    unstarted_b_result = await asyncio.wait_for(
        unstarted.server.wait_for_result(unstarted_b),
        timeout=1.0,
    )
    assert (
        unstarted_b_result is not None
        and unstarted_b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    )
    assert unstarted_log.peak == 1
    await _close_harness(unstarted)


def _goal_label(goal: ComputeAcceptedGoal) -> str:
    return chr(ord("A") + goal.goal.steps - 1)


@pytest.mark.asyncio
async def test_u03_replacement_precedes_new_preemption_decision() -> None:
    """U03: B is decided, superseded, and only then C is decided."""
    entered = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []
    log = _ExecutionLog()
    b_id_holder: list[UUID] = []
    server_holder: list[ComputeServer] = []

    def allow(_current: ComputeAcceptedGoal, incoming: ComputeAcceptedGoal) -> bool:
        if incoming.goal.steps == 2:
            order.append("decide:B")
            return True
        assert incoming.goal.steps == 3
        b_result = server_holder[0].goal_result(b_id_holder[0])
        _assert_aborted(b_result, reason="SUPERSEDED")
        order.append("replace:B;decide:C")
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    server_holder.append(harness.server)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    b_id_holder.append(b_id)
    assert order == ["decide:B"]
    c_id, _ = _submit(harness.server, 3)
    assert order == ["decide:B", "replace:B;decide:C"]
    _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")
    assert harness.server.goal_status(c_id) == action_pb2.GOAL_STATUS_ACCEPTED
    assert log.counts[2] == 0

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
    _assert_aborted(a_result, reason="PREEMPTED", stop_reason="PREEMPT")
    assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.counts[2] == 0
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u04_replacement_does_not_extend_stop_or_reset_handoff_deadline() -> None:
    """U04: C replaces B, A stops only once, and only C executes after A exits."""
    entered = asyncio.Event()
    release = asyncio.Event()
    log = _ExecutionLog()
    contexts: dict[int, ComputeContext] = {}

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    assert contexts[1].stop_requested_at == 10.0
    harness.sleeper.advance(2.0)
    c_id, _ = _submit(harness.server, 3)
    _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")
    assert contexts[1].stop_reason == "PREEMPT"
    assert contexts[1].stop_requested_at == 10.0
    assert harness.server.goal_status(c_id) == action_pb2.GOAL_STATUS_ACCEPTED

    release.set()
    await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
    assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.counts[2] == 0
    assert log.events.index("exit:A") < log.events.index("enter:C")
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u05_denied_replacement_leaves_both_pending_goals_aborted() -> None:
    """U05: B is superseded, C is denied, and already-requested A stop remains."""
    entered = asyncio.Event()
    release = asyncio.Event()
    decisions: list[str] = []
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    def allow(_current: ComputeAcceptedGoal, incoming: ComputeAcceptedGoal) -> bool:
        label = chr(ord("A") + incoming.goal.steps - 1)
        decisions.append(label)
        return incoming.goal.steps == 2

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    c_id, _ = _submit(harness.server, 3)
    assert decisions == ["B", "C"]
    _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")
    _assert_aborted(harness.server.goal_result(c_id), reason="DEVICE_BUSY")
    assert contexts[1].stop_reason == "PREEMPT"
    assert log.counts[2] == 0
    assert log.counts[3] == 0
    harness.sleeper.advance(5.0)
    await _yield_turns()
    assert harness.server.unfinished_goal_count == 1

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    _assert_aborted(a_result, reason="PREEMPTED", stop_reason="PREEMPT")
    assert harness.server.unfinished_goal_count == 0
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "advance_to"),
    [
        ("before", 4.9),
        ("exact", 5.0),
        ("after", 5.1),
    ],
)
async def test_u06_handoff_boundary_and_replacement_uses_original_deadline(
    case: str,
    advance_to: float,
) -> None:
    """U06: replacement does not extend the deadline; exact expiry is a timeout."""
    entered = asyncio.Event()
    release = asyncio.Event()
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    harness.sleeper.advance(2.0)
    c_id, _ = _submit(harness.server, 3)
    _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")

    harness.sleeper.advance(advance_to - 2.0)
    await _yield_turns()
    if case == "before":
        assert harness.server.goal_status(c_id) == action_pb2.GOAL_STATUS_ACCEPTED
        release.set()
        c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
        assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    else:
        await _wait_until(lambda: harness.server.goal_result(c_id) is not None)
        _assert_aborted(harness.server.goal_result(c_id), reason="HANDOFF_TIMEOUT")
        assert log.counts[3] == 0
        release.set()
        await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u07_timeout_does_not_restart_goal_or_pollute_next_round() -> None:
    """U07: after timeout A exits, D runs and stale timers cannot affect it."""
    entered = asyncio.Event()
    d_entered = asyncio.Event()
    d_release = asyncio.Event()
    a_release = asyncio.Event()
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await a_release.wait()
                return Outcome.aborted("PREEMPTED")
            if context.goal.steps == 4:
                d_entered.set()
                await d_release.wait()
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    harness.sleeper.advance(5.0)
    await _wait_until(lambda: harness.server.goal_result(b_id) is not None)
    _assert_aborted(harness.server.goal_result(b_id), reason="HANDOFF_TIMEOUT")

    a_release.set()
    await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    d_id, _ = _submit(harness.server, 4)
    await asyncio.wait_for(d_entered.wait(), timeout=1.0)
    assert harness.server.goal_status(d_id) == action_pb2.GOAL_STATUS_EXECUTING
    harness.sleeper.advance(10.0)
    await _yield_turns()
    assert harness.server.goal_status(d_id) == action_pb2.GOAL_STATUS_EXECUTING
    assert log.counts[2] == 0

    d_release.set()
    d_result = await asyncio.wait_for(harness.server.wait_for_result(d_id), timeout=1.0)
    assert d_result is not None and d_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.counts[2] == 0
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["cancel_first", "replace_first"])
async def test_u08_cancel_and_replacement_order_is_preserved(order: str) -> None:
    """U08: the first terminal decision survives and the old pending never executes."""
    entered = asyncio.Event()
    release = asyncio.Event()
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)

    if order == "cancel_first":
        cancel_reply = harness.server.cancel_goal(b_id)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_CANCELED
        c_id, _ = _submit(harness.server, 3)
        b_result = harness.server.goal_result(b_id)
        assert b_result is not None
        assert b_result.status == action_pb2.GOAL_STATUS_CANCELED
        assert harness.server.goal_status(c_id) == action_pb2.GOAL_STATUS_ACCEPTED
    else:
        c_id, _ = _submit(harness.server, 3)
        _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")
        cancel_reply = harness.server.cancel_goal(b_id)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_DENIED
        assert cancel_reply.reason == "GOAL_TERMINAL"
        _assert_aborted(harness.server.goal_result(b_id), reason="SUPERSEDED")

    release.set()
    await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
    assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.counts[2] == 0
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["raise", "non_bool", "coroutine"])
async def test_u09_preemption_exception_and_invalid_return_abort_only_incoming(
    failure_mode: str,
) -> None:
    """U09: policy errors reject only B; async policies fail at registration."""
    entered = asyncio.Event()
    release = asyncio.Event()
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    async def decision() -> bool:
        return True

    def allow(_current: ComputeAcceptedGoal, _incoming: ComputeAcceptedGoal) -> bool:
        if failure_mode == "raise":
            raise RuntimeError("policy failed")
        if failure_mode == "non_bool":
            return cast(bool, 1)
        return cast(bool, decision())

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    _assert_aborted(harness.server.goal_result(b_id), reason="DEVICE_BUSY")
    assert not contexts[1].stop_requested
    assert log.counts[2] == 0

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    assert a_result is not None and a_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    await _close_harness(harness)

    async def bad_policy(
        _current: ComputeAcceptedGoal,
        _incoming: ComputeAcceptedGoal,
    ) -> bool:
        return True

    with pytest.raises(TypeError, match="allow_preempt must be a synchronous callable"):
        await _make_server(
            execute,
            allow_preempt=cast(PreemptPolicy, bad_policy),
        )


@pytest.mark.asyncio
async def test_u10_real_worker_exit_precedes_next_execution() -> None:
    """U10: B cannot enter while A's worker thread is still running."""
    preempt_seen = asyncio.Event()
    local_wait_exited = asyncio.Event()
    thread_started = threading.Event()
    thread_release = threading.Event()
    thread_exited = threading.Event()
    events: list[str] = []
    log = _ExecutionLog()

    def worker() -> None:
        thread_started.set()
        if not thread_release.wait(timeout=5.0):
            raise RuntimeError("test worker was not released")
        thread_exited.set()

    def allow(_current: ComputeAcceptedGoal, _incoming: ComputeAcceptedGoal) -> bool:
        preempt_seen.set()
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                worker_task = asyncio.create_task(asyncio.to_thread(worker))
                await preempt_seen.wait()
                events.append("local_wait_exit")
                local_wait_exited.set()
                await worker_task
                events.append("worker_exit")
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    try:
        a_id, _ = _submit(harness.server, 1)
        assert await asyncio.to_thread(thread_started.wait, 1.0)
        b_id, _ = _submit(harness.server, 2)
        await asyncio.wait_for(local_wait_exited.wait(), timeout=1.0)
        await _yield_turns()
        assert not thread_exited.is_set()
        assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED
        assert log.counts[2] == 0

        thread_release.set()
        a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
        b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
        _assert_aborted(a_result, reason="PREEMPTED", stop_reason="PREEMPT")
        assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert thread_exited.is_set()
        assert events == ["local_wait_exit", "worker_exit"]
        assert log.events.index("exit:A") < log.events.index("enter:B")
        assert log.peak == 1
    finally:
        thread_release.set()
        await _close_harness(harness)


@pytest.mark.asyncio
async def test_u11_preemption_wins_later_cancel_and_keeps_first_reason() -> None:
    """U11: later cancellation is denied with PREEMPTING and no second stop is issued."""
    entered = asyncio.Event()
    release = asyncio.Event()
    cancel_calls = 0
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    def deny_cancel(_context: ComputeContext) -> bool:
        nonlocal cancel_calls
        cancel_calls += 1
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(
        execute,
        allow_preempt=lambda _current, _incoming: True,
        on_cancel=deny_cancel,
    )
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    first_stop_at = contexts[1].stop_requested_at
    assert contexts[1].stop_reason == "PREEMPT"

    cancel_reply = harness.server.cancel_goal(a_id)
    assert cancel_reply.decision == action_pb2.CANCEL_DECISION_DENIED
    assert cancel_reply.reason == "PREEMPTING"
    assert cancel_calls == 0
    assert contexts[1].stop_reason == "PREEMPT"
    assert contexts[1].stop_requested_at == first_stop_at
    assert not contexts[1].request_stop("LATE")

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    _assert_aborted(a_result, reason="PREEMPTED", stop_reason="PREEMPT")
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u12_user_cancel_first_keeps_reason_and_waits_for_b() -> None:
    """U12: preemption after accepted user cancellation does not replace USER_CANCEL."""
    entered = asyncio.Event()
    release = asyncio.Event()
    decisions: list[str] = []
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    def allow(_current: ComputeAcceptedGoal, incoming: ComputeAcceptedGoal) -> bool:
        decisions.append(chr(ord("A") + incoming.goal.steps - 1))
        return True

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                assert context.cancel_requested
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    cancel_reply = harness.server.cancel_goal(a_id)
    assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    first_stop_at = contexts[1].stop_requested_at
    assert contexts[1].stop_reason == "USER_CANCEL"

    b_id, _ = _submit(harness.server, 2)
    assert decisions == ["B"]
    assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED
    assert contexts[1].stop_reason == "USER_CANCEL"
    assert contexts[1].stop_requested_at == first_stop_at
    await _yield_turns()
    assert log.counts[2] == 0

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    assert a_result is not None
    assert a_result.status == action_pb2.GOAL_STATUS_CANCELED
    assert a_result.stop_reason == "USER_CANCEL"
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.events.index("exit:A") < log.events.index("enter:B")
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u13_natural_success_before_and_after_stop_remains_valid() -> None:
    """U13: natural success stays SUCCEEDED before and after stop; terminal is immutable."""
    immediate_log = _ExecutionLog()

    async def immediate_execute(context: ComputeContext) -> ComputeOutcome:
        immediate_log.enter(context)
        try:
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            immediate_log.exit(context)

    immediate = await _make_server(
        immediate_execute,
        allow_preempt=lambda _current, _incoming: True,
    )
    a_id, _ = _submit(immediate.server, 1)
    a_result = await asyncio.wait_for(immediate.server.wait_for_result(a_id), timeout=1.0)
    assert a_result is not None and a_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert a_result.stop_reason == ""
    b_id, _ = _submit(immediate.server, 2)
    b_result = await asyncio.wait_for(immediate.server.wait_for_result(b_id), timeout=1.0)
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert immediate_log.peak == 1
    await _close_harness(immediate)

    entered = asyncio.Event()
    release = asyncio.Event()
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    async def stopped_then_success(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                assert context.stop_reason == "PREEMPT"
                return Outcome.succeeded(ComputeResult(done=41))
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    stopped = await _make_server(
        stopped_then_success,
        allow_preempt=lambda _current, _incoming: True,
    )
    stopped_a, _ = _submit(stopped.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    stopped_b, _ = _submit(stopped.server, 2)
    assert contexts[1].stop_reason == "PREEMPT"
    release.set()
    first, second = await asyncio.gather(
        stopped.server.wait_for_result(stopped_a),
        stopped.server.wait_for_result(stopped_a),
    )
    assert first == second
    assert first is not None
    assert first.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert first.stop_reason == "PREEMPT"
    assert ComputeResult.FromString(first.result) == ComputeResult(done=41)
    assert not contexts[1].request_stop("LATE")
    assert contexts[1].stop_reason == "PREEMPT"

    b_result = await asyncio.wait_for(stopped.server.wait_for_result(stopped_b), timeout=1.0)
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert stopped.server.goal_result(stopped_a) == first
    assert not contexts[1].request_stop("AFTER_TERMINAL")
    assert stopped.server.goal_result(stopped_a) == first
    assert log.peak == 1
    await _close_harness(stopped)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition_ok", [True, False])
async def test_u14_clean_business_failure_allows_pending_revalidation(
    condition_ok: bool,
) -> None:
    """U14: A business failure with clean exit preserves A and lets B validate."""
    entered = asyncio.Event()
    release = asyncio.Event()
    b_entered = asyncio.Event()
    dispatch_count = 0
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal dispatch_count
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("BUSINESS_FAILED")
            b_entered.set()
            if condition_ok:
                dispatch_count += 1
                return Outcome.succeeded(ComputeResult(done=1))
            return Outcome.aborted("CONDITION_FAILED")
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    release.set()
    await asyncio.wait_for(b_entered.wait(), timeout=1.0)
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    _assert_aborted(a_result, reason="BUSINESS_FAILED", stop_reason="PREEMPT")
    assert b_result is not None
    if condition_ok:
        assert b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert dispatch_count == 1
    else:
        _assert_aborted(b_result, reason="CONDITION_FAILED")
        assert dispatch_count == 0
    assert log.counts[2] == 1
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_u14_cleanup_error_blocks_pending_then_later_goal_is_independent() -> None:
    """U14: A cleanup error aborts B without execute; later C is judged independently."""
    entered = asyncio.Event()
    release = asyncio.Event()
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                raise RuntimeError("cleanup failed")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=lambda _current, _incoming: True)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    _assert_aborted(a_result, reason="EXECUTION_ERROR", stop_reason="PREEMPT")
    _assert_aborted(b_result, reason="PREDECESSOR_CLEANUP_FAILED")
    assert log.counts[2] == 0

    c_id, _ = _submit(harness.server, 3)
    c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
    assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.counts[3] == 1
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["default_deny", "allow", "timeout"])
async def test_u15_pending_after_user_cancel_obeys_policy_and_original_stop_time(
    variant: str,
) -> None:
    """U15: B after accepted cancel still runs preemption policy without changing A."""
    entered = asyncio.Event()
    release = asyncio.Event()
    policy_calls: list[str] = []
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    def allow(_current: ComputeAcceptedGoal, incoming: ComputeAcceptedGoal) -> bool:
        policy_calls.append(chr(ord("A") + incoming.goal.steps - 1))
        return variant != "default_deny"

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(execute, allow_preempt=allow)
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    cancel_reply = harness.server.cancel_goal(a_id)
    assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    first_stop_at = contexts[1].stop_requested_at
    assert contexts[1].stop_reason == "USER_CANCEL"

    b_id, _ = _submit(harness.server, 2)
    assert policy_calls == ["B"]
    assert contexts[1].stop_reason == "USER_CANCEL"
    assert contexts[1].stop_requested_at == first_stop_at
    if variant == "default_deny":
        _assert_aborted(harness.server.goal_result(b_id), reason="DEVICE_BUSY")
        assert log.counts[2] == 0
    elif variant == "allow":
        assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED
        await _yield_turns()
        assert log.counts[2] == 0
    else:
        assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED
        harness.sleeper.advance(5.0)
        await _wait_until(lambda: harness.server.goal_result(b_id) is not None)
        _assert_aborted(harness.server.goal_result(b_id), reason="HANDOFF_TIMEOUT")
        assert log.counts[2] == 0
        assert contexts[1].stop_reason == "USER_CANCEL"
        assert contexts[1].stop_requested_at == first_stop_at

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    assert a_result is not None
    assert a_result.status == action_pb2.GOAL_STATUS_CANCELED
    assert a_result.stop_reason == "USER_CANCEL"
    if variant == "allow":
        b_result = await asyncio.wait_for(
            harness.server.wait_for_result(b_id),
            timeout=1.0,
        )
        assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    else:
        assert harness.server.goal_status(b_id) in (
            action_pb2.GOAL_STATUS_ABORTED,
            action_pb2.GOAL_STATUS_CANCELED,
        )
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["USER_CANCEL", "PREEMPT"])
async def test_u16_cleanup_error_keeps_claim_boundary_and_terminal_immutable(origin: str) -> None:
    """U16: unconfirmed stop keeps the test Claim; later evidence cannot rewrite Goal."""
    entered = asyncio.Event()
    release = asyncio.Event()
    claim = {"status": "HELD"}
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                claim["status"] = "UNCONFIRMED"
                raise RuntimeError("device stop unconfirmed")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(
        execute,
        allow_preempt=lambda _current, _incoming: True,
    )
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    if origin == "USER_CANCEL":
        cancel_reply = harness.server.cancel_goal(a_id)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        b_id, _ = _submit(harness.server, 2)
    else:
        b_id, _ = _submit(harness.server, 2)
        assert contexts[1].stop_reason == "PREEMPT"

    release.set()
    a_result = await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    _assert_aborted(a_result, reason="EXECUTION_ERROR", stop_reason=origin)
    _assert_aborted(b_result, reason="PREDECESSOR_CLEANUP_FAILED")
    assert claim["status"] == "UNCONFIRMED"
    assert log.counts[2] == 0

    before_a = harness.server.goal_result(a_id)
    before_b = harness.server.goal_result(b_id)
    claim["status"] = "CONFIRMED_STOPPED"
    assert harness.server.goal_result(a_id) == before_a
    assert harness.server.goal_result(b_id) == before_b
    assert log.counts[2] == 0

    c_id, _ = _submit(harness.server, 3)
    c_result = await asyncio.wait_for(harness.server.wait_for_result(c_id), timeout=1.0)
    assert c_result is not None and c_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_constructor_validation_properties_and_context_manager() -> None:
    """Public construction rejects invalid callbacks/parameters and delegates lifecycle."""

    async def execute(_context: ComputeContext) -> ComputeOutcome:
        return Outcome.succeeded(ComputeResult(done=1))

    async def async_callback(*_args: object) -> bool:
        return True

    def sync_callback(*_args: object) -> bool:
        return True

    with pytest.raises(TypeError, match="execute must be an async callable"):
        await _make_server(cast(ExecuteHandler, sync_callback))
    with pytest.raises(TypeError, match="execute must be an async callable"):
        await _make_server(cast(ExecuteHandler, None))
    with pytest.raises(TypeError, match="allow_preempt must be a synchronous callable"):
        await _make_server(execute, allow_preempt=cast(PreemptPolicy, async_callback))
    with pytest.raises(TypeError, match="on_submit must be a synchronous callable"):
        await _make_server(
            execute,
            on_submit=cast(Callable[[ComputeGoal], bool], async_callback),
        )
    with pytest.raises(TypeError, match="on_cancel must be a synchronous callable"):
        await _make_server(
            execute,
            on_cancel=cast(Callable[[ComputeContext], bool], async_callback),
        )
    with pytest.raises(ValueError, match="handoff_timeout_s"):
        await _make_server(execute, handoff_timeout_s=0.0)
    with pytest.raises(ValueError, match="preemption_denied_reason"):
        await _make_server(execute, preemption_denied_reason="")
    with pytest.raises(TypeError, match="max_goals"):
        await _make_server(execute, max_goals=True)
    with pytest.raises(ValueError, match="at least 3"):
        await _make_server(execute, max_goals=2)

    fake_session = _FakeSession()
    node = Node("validation", cast(zenoh.Session, fake_session))
    with pytest.raises(TypeError, match="clock must be a synchronous callable"):
        SimpleActionServer(
            node,
            uid="test/invalid-clock",
            spec=COMPUTE_SPEC,
            execute=execute,
            clock=cast(Callable[[], float], async_callback),
        )
    with pytest.raises(TypeError, match="sleep must be an async callable"):
        SimpleActionServer(
            node,
            uid="test/invalid-sleep",
            spec=COMPUTE_SPEC,
            execute=execute,
            sleep=cast(Callable[[float], Awaitable[None]], sync_callback),
        )

    clock = ManualClock(20.0)
    sleeper = ControllableSleep(clock)
    server = SimpleActionServer(
        node,
        uid="test/lifecycle",
        spec=COMPUTE_SPEC,
        execute=execute,
        max_goals=4,
        result_timeout=2.0,
        clock=clock.now,
        sleep=sleeper,
    )
    assert server.uid == "test/lifecycle"
    assert server.spec is COMPUTE_SPEC
    assert server.max_goals == 4
    assert server.result_timeout == 2.0
    assert not server.is_closed
    assert server.goal_count == 0
    assert server.unfinished_goal_count == 0

    goal_id, reply = _submit(server, 1)
    assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
    result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
    assert result is not None and result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert server.goal_result(goal_id) == result
    assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED

    await server.close()
    assert server.is_closed
    await server.close()
    await node.close()

    with pytest.raises(UidConflictError):
        await _make_server_with_duplicate_provider(execute)


async def _make_server_with_duplicate_provider(execute: ExecuteHandler) -> None:
    fake_session = _FakeSession()
    node = Node("duplicate", cast(zenoh.Session, fake_session))
    SimpleActionServer(
        node,
        uid="test/duplicate",
        spec=COMPUTE_SPEC,
        execute=execute,
    )
    try:
        SimpleActionServer(
            node,
            uid="test/duplicate",
            spec=COMPUTE_SPEC,
            execute=execute,
        )
    finally:
        await node.close()


@pytest.mark.asyncio
async def test_async_context_manager_and_preemption_denied_reason_override() -> None:
    """Async context closes cleanly and generic tools can map denial to PREEMPT_DENIED."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        if context.goal.steps == 1:
            entered.set()
            await release.wait()
        return Outcome.succeeded(ComputeResult(done=context.goal.steps))

    fake_session = _FakeSession()
    node = Node("context", cast(zenoh.Session, fake_session))
    async with SimpleActionServer(
        node,
        uid="test/context",
        spec=COMPUTE_SPEC,
        execute=execute,
        preemption_denied_reason="PREEMPT_DENIED",
    ) as server:
        a_id, _ = _submit(server, 1)
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        b_id, _ = _submit(server, 2)
        _assert_aborted(server.goal_result(b_id), reason="PREEMPT_DENIED")
        release.set()
        await asyncio.wait_for(server.wait_for_result(a_id), timeout=1.0)
    assert server.is_closed
    await node.close()


@pytest.mark.asyncio
async def test_denied_cancel_keeps_pending_goal_for_normal_execution() -> None:
    """A rejected user cancel leaves the pending Goal eligible to run after A."""
    entered = asyncio.Event()
    release = asyncio.Event()
    cancel_calls = 0
    log = _ExecutionLog()

    def deny_cancel(_context: ComputeContext) -> bool:
        nonlocal cancel_calls
        cancel_calls += 1
        return False

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(
        execute,
        allow_preempt=lambda _current, _incoming: True,
        on_cancel=deny_cancel,
    )
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    b_id, _ = _submit(harness.server, 2)
    cancel_reply = harness.server.cancel_goal(b_id)
    assert cancel_reply.decision == action_pb2.CANCEL_DECISION_DENIED
    assert cancel_calls == 1
    assert harness.server.goal_status(b_id) == action_pb2.GOAL_STATUS_ACCEPTED

    release.set()
    b_result = await asyncio.wait_for(harness.server.wait_for_result(b_id), timeout=1.0)
    assert b_result is not None and b_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert harness.server.goal_result(a_id) is not None
    assert log.peak == 1
    await _close_harness(harness)


@pytest.mark.asyncio
async def test_pending_after_deadline_is_aborted_without_resetting_timer() -> None:
    """A pending Goal admitted after A's original deadline expires immediately."""
    entered = asyncio.Event()
    release = asyncio.Event()
    contexts: dict[int, ComputeContext] = {}
    log = _ExecutionLog()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        log.enter(context)
        contexts[context.goal.steps] = context
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(ComputeResult(done=context.goal.steps))
        finally:
            log.exit(context)

    harness = await _make_server(
        execute,
        allow_preempt=lambda _current, _incoming: True,
    )
    a_id, _ = _submit(harness.server, 1)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    cancel_reply = harness.server.cancel_goal(a_id)
    assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
    first_stop_at = contexts[1].stop_requested_at
    harness.sleeper.advance(5.0)

    b_id, _ = _submit(harness.server, 2)
    _assert_aborted(harness.server.goal_result(b_id), reason="HANDOFF_TIMEOUT")
    assert contexts[1].stop_reason == "USER_CANCEL"
    assert contexts[1].stop_requested_at == first_stop_at
    assert log.counts[2] == 0
    release.set()
    await asyncio.wait_for(harness.server.wait_for_result(a_id), timeout=1.0)
    await _close_harness(harness)
