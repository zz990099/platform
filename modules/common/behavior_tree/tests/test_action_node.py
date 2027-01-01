"""Asynchronous Action leaf lifecycle, race, and bounded cleanup tests."""

from __future__ import annotations

# The action lifecycle states are intentionally testable through private activation state.
# pyright: reportPrivateUsage=false
import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import py_trees
import pytest
from py_trees.common import Status

from command_platform.examples.v1 import compute_pb2
from command_platform_behavior_tree import (
    ActionNode,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
    ParallelAny,
)
from command_platform_behavior_tree.action import _Activation
from command_platform_sdk import (
    ActionClient,
    ActionMultipleRepliesError,
    ActionProtocolError,
    ActionResultTimeoutError,
    ActionServerError,
    ActionSpec,
    ActionUnavailableError,
    ActionUnknownGoalError,
    GoalHandle,
    Node,
    Outcome,
    SubmissionUnknown,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from tests.support.synchronization import ControllableSleep, ManualClock

pytestmark = pytest.mark.unit

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult] = ActionSpec(
    COMPUTE_METHOD,
    ComputeGoal,
    ComputeFeedback,
    ComputeResult,
)

type HandleResult = Callable[[float], Awaitable[object]]
type HandleCancel = Callable[[float], Awaitable[action_pb2.CancelReply]]
type ClientSendHook = Callable[["FakeClient", "FakeHandle"], None]


def _copy_goal(goal: ComputeGoal) -> ComputeGoal:
    cloned = ComputeGoal()
    cloned.CopyFrom(goal)
    return cloned


def _accepted_reply() -> action_pb2.CancelReply:
    return action_pb2.CancelReply(
        decision=action_pb2.CANCEL_DECISION_ACCEPTED,
    )


def _denied_reply() -> action_pb2.CancelReply:
    return action_pb2.CancelReply(
        decision=action_pb2.CANCEL_DECISION_DENIED,
        reason="CANCEL_DENIED",
    )


def _tick(node: ActionNode[ComputeGoal, ComputeFeedback, ComputeResult]) -> Status:
    for _ in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 1.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0)


async def _wait_completion(
    node: ActionNode[ComputeGoal, ComputeFeedback, ComputeResult],
    *,
    timeout: float = 1.0,
) -> None:
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        ),  # pyright: ignore[reportPrivateUsage]
        timeout=timeout,
    )


class FakeHandle:
    """Public-GoalHandle-shaped deterministic test double."""

    def __init__(
        self,
        *,
        accepted: bool = True,
        reason: str = "",
        result_handler: HandleResult | None = None,
        cancel_handler: HandleCancel | None = None,
        client: FakeClient | None = None,
    ) -> None:
        self.accepted = accepted
        self.decision = (
            action_pb2.SUBMIT_DECISION_ACCEPTED if accepted else action_pb2.SUBMIT_DECISION_REJECTED
        )
        self.reason = reason
        self.status: int | None = (
            action_pb2.GOAL_STATUS_ACCEPTED if accepted else action_pb2.GOAL_STATUS_UNSPECIFIED
        )
        self._result_handler = result_handler
        self._cancel_handler = cancel_handler
        self._client = client
        self.result_calls = 0
        self.result_timeouts: list[float] = []
        self.cancel_calls = 0
        self.cancel_timeouts: list[float] = []
        self.result_entered = asyncio.Event()
        self.cancel_entered = asyncio.Event()
        self._terminal_reported = False

    def bind_client(self, client: FakeClient) -> None:
        self._client = client

    def report_terminal(self, status: int) -> None:
        self.status = status
        if self._terminal_reported:
            return
        self._terminal_reported = True
        self._unregister_route()

    def _unregister_route(self) -> None:
        if self._client is not None:
            self._client.unregister_route()

    async def result(self, *, timeout: float) -> Outcome[ComputeResult]:
        self.result_calls += 1
        self.result_timeouts.append(timeout)
        self.result_entered.set()
        handler = self._result_handler
        raw_outcome: object
        try:
            if handler is None:
                raw_outcome = Outcome.succeeded(ComputeResult(done=1))
            else:
                raw_outcome = await handler(timeout)
        except ActionUnknownGoalError:
            self._unregister_route()
            raise
        if isinstance(raw_outcome, Outcome):
            self.report_terminal(raw_outcome.status)
        return cast(Outcome[ComputeResult], raw_outcome)

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        self.cancel_calls += 1
        self.cancel_timeouts.append(timeout)
        self.cancel_entered.set()
        handler = self._cancel_handler
        try:
            if handler is None:
                return _accepted_reply()
            reply = await handler(timeout)
        except ActionUnknownGoalError:
            self._unregister_route()
            raise
        if reply.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL:
            self._unregister_route()
        return reply


@dataclass
class FakeClient:
    """SDK ActionClient test double exposing call counts and controlled barriers."""

    matching: bool = True
    handles: list[FakeHandle] = field(default_factory=list[FakeHandle])
    send_gate: asyncio.Event | None = None
    send_error: BaseException | None = None
    on_send: ClientSendHook | None = None
    close_gate: asyncio.Event | None = None
    close_resists_cancel: bool = False
    close_error: Exception | None = None
    send_calls: int = 0
    sent_goals: list[ComputeGoal] = field(default_factory=list[ComputeGoal])
    send_timeouts: list[float] = field(default_factory=list[float])
    close_calls: int = 0
    active_route_count: int = 0
    is_closed: bool = False
    send_entered: asyncio.Event = field(default_factory=asyncio.Event)
    close_entered: asyncio.Event = field(default_factory=asyncio.Event)
    feedback_callback: Callable[[ComputeFeedback], None] | None = None

    @property
    def is_matching(self) -> bool:
        return self.matching and not self.is_closed

    async def send_goal(
        self,
        goal: ComputeGoal,
        *,
        feedback: Callable[[ComputeFeedback], None] | None = None,
        timeout: float,
    ) -> GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult]:
        self.send_calls += 1
        self.sent_goals.append(_copy_goal(goal))
        self.send_timeouts.append(timeout)
        self.feedback_callback = feedback
        self.send_entered.set()
        if self.send_gate is not None:
            await self.send_gate.wait()
        if self.send_error is not None:
            raise self.send_error
        handle = self.handles.pop(0) if self.handles else FakeHandle()
        handle.bind_client(self)
        if handle.accepted:
            self.active_route_count += 1
        if self.on_send is not None:
            self.on_send(self, handle)
        return cast(GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult], handle)

    def emit_feedback(self, feedback: object) -> None:
        if self.feedback_callback is not None:
            self.feedback_callback(cast(ComputeFeedback, feedback))

    def unregister_route(self) -> None:
        self.active_route_count = max(0, self.active_route_count - 1)

    async def close(self) -> None:
        self.close_calls += 1
        self.close_entered.set()
        try:
            if self.close_gate is not None:
                await self.close_gate.wait()
        except asyncio.CancelledError:
            if not self.close_resists_cancel or self.close_gate is None:
                raise
            await self.close_gate.wait()
        self.is_closed = True
        self.active_route_count = 0
        if self.close_error is not None:
            raise self.close_error


class MatchingErrorClient(FakeClient):
    """Client whose public visibility probe raises."""

    @property
    def is_matching(self) -> bool:
        raise RuntimeError("visibility failed")


@dataclass
class FakeNativeQuerier:
    uid: str
    matching: bool = True
    undeclared: bool = False

    @property
    def matching_status(self) -> SimpleNamespace:
        return SimpleNamespace(matching=self.matching)

    def undeclare(self) -> None:
        self.undeclared = True


@dataclass
class FakeNativeSubscriber:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        self.undeclared = True


class FakeNativeSession:
    """Minimal native Session surface for constructing real SDK ActionClient objects."""

    def __init__(self, *, fail_querier: bool = False) -> None:
        self.closed = False
        self.fail_querier = fail_querier
        self.queriers: list[FakeNativeQuerier] = []
        self.subscribers: list[FakeNativeSubscriber] = []

    def is_closed(self) -> bool:
        return self.closed

    def declare_querier(self, uid: object, **_kwargs: object) -> object:
        if self.fail_querier:
            raise RuntimeError("querier declaration failed")
        querier = FakeNativeQuerier(str(uid))
        self.queriers.append(querier)
        return querier

    def declare_subscriber(self, uid: object, _handler: object) -> object:
        subscriber = FakeNativeSubscriber(str(uid))
        self.subscribers.append(subscriber)
        return subscriber


async def _async_goal_factory(_execution: ExecutionContext) -> None:
    return None


def _bad_node_factory(_name: str, _spec: ActionSpec[Any, Any, Any]) -> object:
    return object()


def _sync_sleep(_delay: float) -> None:
    return None


def _context(
    *,
    clock: Callable[[], float] = time.monotonic,
    cleanup_timeout_s: float = 0.5,
    external_stop_requested: Callable[[], bool] | None = None,
    dependencies: dict[str, object] | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        clock=clock,
        cleanup_timeout_s=cleanup_timeout_s,
        external_stop_requested=external_stop_requested,
        dependencies=dependencies,
    )


def _node(
    context: ExecutionContext,
    client: FakeClient | None = None,
    *,
    client_factory: Callable[
        [], Awaitable[ActionClient[ComputeGoal, ComputeFeedback, ComputeResult]]
    ]
    | None = None,
    goal: ComputeGoal | Callable[[ExecutionContext], ComputeGoal] | None = None,
    **kwargs: object,
) -> ActionNode[ComputeGoal, ComputeFeedback, ComputeResult]:
    provider: dict[str, object] = {}
    if client is not None:
        provider["client"] = cast(
            ActionClient[ComputeGoal, ComputeFeedback, ComputeResult],
            client,
        )
    if client_factory is not None:
        provider["client_factory"] = cast(Any, client_factory)
    return ActionNode(
        "Action",
        context=context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=5) if goal is None else goal,
        action_uid="test/action",
        **provider,
        **cast(dict[str, Any], kwargs),
    )


@pytest.mark.parametrize(
    ("kwargs", "error", "message"),
    (
        ({"name": cast(Any, 1)}, TypeError, "name"),
        ({"name": ""}, ValueError, "name"),
        ({"context": cast(Any, object())}, TypeError, "context"),
        ({"spec": cast(Any, object())}, TypeError, "spec"),
        ({"goal": cast(Any, object())}, TypeError, "goal"),
        ({"goal": cast(Any, _async_goal_factory)}, TypeError, "goal"),
        (
            {"client": cast(Any, object()), "action_uid": "test/action"},
            TypeError,
            "client",
        ),
        (
            {"client_factory": cast(Any, 3), "action_uid": "test/action"},
            TypeError,
            "client_factory",
        ),
        (
            {"node_factory": cast(Any, 3), "action_uid": "test/action"},
            TypeError,
            "node_factory",
        ),
        (
            {
                "node_factory": cast(Any, _bad_node_factory),
                "action_uid": None,
            },
            ValueError,
            "action_uid",
        ),
        ({"action_uid": None, "client": None}, ValueError, "action_uid"),
        ({"feedback_key": cast(Any, 1), "client": FakeClient()}, TypeError, "feedback_key"),
        ({"feedback_key": "", "client": FakeClient()}, ValueError, "feedback_key"),
        ({"result_key": cast(Any, 1), "client": FakeClient()}, TypeError, "result_key"),
        ({"result_key": "", "client": FakeClient()}, ValueError, "result_key"),
        ({"blackboard": cast(Any, object()), "client": FakeClient()}, TypeError, "blackboard"),
        ({"submit_timeout_s": 0.0, "client": FakeClient()}, ValueError, "submit_timeout_s"),
        ({"result_timeout_s": math.inf, "client": FakeClient()}, ValueError, "result_timeout_s"),
        ({"cleanup_timeout_s": math.nan, "client": FakeClient()}, ValueError, "cleanup_timeout_s"),
        (
            {"readiness_poll_s": cast(Any, "fast"), "client": FakeClient()},
            TypeError,
            "readiness_poll_s",
        ),
        ({"sleep": cast(Any, _sync_sleep), "client": FakeClient()}, TypeError, "sleep"),
    ),
)
@pytest.mark.asyncio
async def test_constructor_rejects_invalid_arguments(
    kwargs: dict[str, object],
    error: type[Exception],
    message: str,
) -> None:
    """Public arguments fail before any background work is registered."""
    context = _context()
    name = cast(str, kwargs.pop("name", "Action"))
    spec = cast(ActionSpec[Any, Any, Any], kwargs.pop("spec", COMPUTE_SPEC))
    goal = kwargs.pop("goal", ComputeGoal(steps=1))
    action_uid = kwargs.pop("action_uid", "test/action")
    with pytest.raises(error, match=message):
        ActionNode(
            name,
            context=cast(ExecutionContext, kwargs.pop("context", context)),
            spec=cast(ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult], spec),
            goal=cast(Any, goal),
            action_uid=cast(str | None, action_uid),
            **cast(dict[str, Any], kwargs),
        )


@pytest.mark.asyncio
async def test_action_node_uses_injected_scope_blackboard_for_outputs() -> None:
    """Outputs stay in the injected subtree namespace instead of the Goal root view."""
    context = _context()
    scope = context.scope.create_child()
    board = context.blackboard.for_scope(scope)
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=8))

    client = FakeClient(handles=[FakeHandle(result_handler=result)])
    node = _node(
        context,
        client=client,
        feedback_key="feedback",
        result_key="result",
        blackboard=board,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(client.send_entered.wait(), timeout=1.0)
    client.emit_feedback(ComputeFeedback(done=2))
    assert board.get("feedback") == ComputeFeedback(done=2)
    assert not context.blackboard.exists("feedback")
    result_gate.set()
    await _wait_completion(node)
    assert _tick(node) is Status.SUCCESS
    assert board.get("result") == ComputeResult(done=8)
    assert not context.blackboard.exists("result")

    foreign = _context()
    with pytest.raises(ValueError, match="belong"):
        _node(
            context,
            client=FakeClient(),
            blackboard=foreign.blackboard,
        )


@pytest.mark.asyncio
async def test_parallel_any_stops_action_before_delayed_client_can_dispatch() -> None:
    """Early control cleanup closes the ActionNode scope before queued preparation ends."""
    context = _context()
    client = FakeClient(handles=[FakeHandle()])
    factory_started = asyncio.Event()
    factory_release = asyncio.Event()

    class SecondTickSuccess(py_trees.behaviour.Behaviour):
        def __init__(self) -> None:
            super().__init__("sibling")
            self.ticks = 0

        def update(self) -> Status:
            self.ticks += 1
            return Status.RUNNING if self.ticks == 1 else Status.SUCCESS

    async def delayed_client() -> FakeClient:
        factory_started.set()
        await factory_release.wait()
        return client

    node = _node(
        context,
        client_factory=cast(Any, delayed_client),
    )
    root = ParallelAny(
        "parallel",
        execution=context,
        children=[node, SecondTickSuccess()],
    )
    engine = context.create_engine(lambda _context, _board: root)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(factory_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    assert client.send_calls == 0
    factory_release.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert client.send_calls == 0
    assert client.close_calls == 1
    assert engine.tick() is Status.SUCCESS
    engine.stop()


@pytest.mark.asyncio
async def test_constructor_rejects_multiple_client_providers_and_bad_uid() -> None:
    """Only one ownership source is allowed and explicit UIDs are validated."""
    context = _context()
    with pytest.raises(ValueError, match="at most one"):
        ActionNode(
            "Action",
            context=context,
            spec=COMPUTE_SPEC,
            goal=ComputeGoal(steps=1),
            action_uid="test/action",
            client=cast(ActionClient[ComputeGoal, ComputeFeedback, ComputeResult], FakeClient()),
            client_factory=cast(Any, lambda: FakeClient()),
        )
    with pytest.raises(ValueError):
        ActionNode(
            "Action",
            context=context,
            spec=COMPUTE_SPEC,
            goal=ComputeGoal(steps=1),
            action_uid="invalid/",
            client=cast(ActionClient[ComputeGoal, ComputeFeedback, ComputeResult], FakeClient()),
        )


@pytest.mark.asyncio
async def test_running_node_snapshots_input_observes_progress_and_reactivates_explicitly() -> None:
    """One activation submits once and explicit reentry creates a fresh activation."""
    loop = asyncio.get_running_loop()
    context = _context(clock=loop.time)
    source_goal = ComputeGoal(steps=7)
    first_result_gate = asyncio.Event()
    first_send_gate = asyncio.Event()

    async def first_result(_timeout: float) -> Outcome[ComputeResult]:
        await first_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=7))

    first_handle = FakeHandle(result_handler=first_result)
    first_client = FakeClient(
        handles=[first_handle],
        send_gate=first_send_gate,
    )
    second_result_gate = asyncio.Event()

    async def second_result(_timeout: float) -> Outcome[ComputeResult]:
        await second_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=8))

    second_client = FakeClient(
        handles=[FakeHandle(result_handler=second_result)],
    )
    clients = [first_client, second_client]

    def next_client() -> FakeClient:
        return clients.pop(0)

    node = _node(
        context,
        client_factory=cast(Any, lambda: next_client()),
        goal=source_goal,
        feedback_key="feedback",
        result_key="result",
        submit_timeout_s=2.0,
        result_timeout_s=2.0,
    )

    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(first_client.send_entered.wait(), timeout=1.0)
    first_send_gate.set()
    source_goal.steps = 99
    context.blackboard.set_shared("steps", 123)
    assert first_client.sent_goals[0].steps == 7
    assert _tick(node) is Status.RUNNING
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(first_handle.result_entered.wait(), timeout=1.0)
    assert first_client.send_calls == 1
    assert first_handle.result_calls == 1

    first_client.emit_feedback(ComputeFeedback(done=4))
    assert context.blackboard.get("feedback") == ComputeFeedback(done=4)
    assert not context.blackboard.exists("result")

    first_result_gate.set()
    await _wait_completion(node)
    assert first_client.is_closed
    assert _tick(node) is Status.SUCCESS
    assert context.blackboard.get("result") == ComputeResult(done=7)
    assert first_client.close_calls == 1
    assert first_client.active_route_count == 0

    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(second_client.send_entered.wait(), timeout=1.0)
    assert context.blackboard.get("result") == ComputeResult(done=7)
    second_result_gate.set()
    await _wait_completion(node)
    assert second_client.is_closed
    assert _tick(node) is Status.SUCCESS
    assert context.blackboard.get("result") == ComputeResult(done=8)
    assert first_client.send_calls == 1
    assert second_client.send_calls == 1


@pytest.mark.parametrize(
    ("outcome", "expected_status", "writes_result", "reason"),
    (
        (
            Outcome.succeeded(ComputeResult(done=3)),
            Status.SUCCESS,
            True,
            None,
        ),
        (
            Outcome.succeeded(cast(ComputeResult, cast(Any, None))),
            Status.FAILURE,
            False,
            "MISSING_SUCCESS_RESULT",
        ),
        (
            Outcome.aborted("DEVICE_BUSY", ComputeResult(done=4)),
            Status.FAILURE,
            True,
            "ACTION_ABORTED",
        ),
        (
            cast(Outcome[ComputeResult], Outcome.canceled("CHILD_CANCEL")),
            Status.FAILURE,
            False,
            "ACTION_CANCELED",
        ),
        (
            Outcome.succeeded(cast(ComputeResult, cast(Any, ComputeFeedback(done=1)))),
            Status.FAILURE,
            False,
            "INVALID_RESULT",
        ),
        (
            Outcome(
                status=action_pb2.GOAL_STATUS_EXECUTING,
                result=ComputeResult(done=9),
            ),
            Status.FAILURE,
            False,
            "NON_TERMINAL_OUTCOME",
        ),
    ),
)
@pytest.mark.asyncio
async def test_outcome_mapping_and_result_output(
    outcome: Outcome[ComputeResult],
    expected_status: Status,
    writes_result: bool,
    reason: str | None,
) -> None:
    """Terminal business outcomes map explicitly and valid results precede failure delivery."""
    context = _context()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        return outcome

    client = FakeClient(handles=[FakeHandle(result_handler=result)])
    node = _node(
        context,
        client=client,
        result_key="result",
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: node._activation is not None and node._activation.completion is not None
    )  # pyright: ignore[reportPrivateUsage]
    assert _tick(node) is expected_status
    assert context.blackboard.exists("result") is writes_result
    assert node.last_failure_reason == reason


@pytest.mark.asyncio
async def test_invalid_outcome_object_maps_to_failure() -> None:
    """Runtime-corrupted client output cannot become a successful node terminal."""
    context = _context()

    async def result(_timeout: float) -> object:
        return cast(Outcome[ComputeResult], cast(Any, ComputeFeedback(done=1)))

    client = FakeClient(handles=[FakeHandle(result_handler=result)])
    node = _node(context, client=client)
    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(node) is Status.FAILURE
    assert node.last_failure_reason == "INVALID_OUTCOME"


@pytest.mark.asyncio
async def test_readiness_waits_until_matching_using_shared_submission_budget() -> None:
    """Readiness is polled with the injected clock and never sends after expiry."""
    clock = ManualClock(0.0)
    sleep = ControllableSleep(clock)
    context = _context(clock=clock.now, cleanup_timeout_s=2.0)
    client = FakeClient(matching=False)
    node = _node(
        context,
        client=client,
        submit_timeout_s=0.2,
        readiness_poll_s=0.05,
        sleep=sleep,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: sleep.pending_count == 1)
    assert _tick(node) is Status.RUNNING
    assert client.send_calls == 0

    clock.advance(0.2)
    sleep.wake_due()
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(node) is Status.FAILURE
    assert node.last_failure_reason == "READY_TIMEOUT"
    assert client.send_calls == 0
    assert client.active_route_count == 0

    clock2 = ManualClock(0.0)
    sleep2 = ControllableSleep(clock2)
    ready_context = _context(clock=clock2.now)
    late_client = FakeClient(matching=False)
    ready_node = _node(
        ready_context,
        client=late_client,
        submit_timeout_s=1.0,
        readiness_poll_s=0.05,
        sleep=sleep2,
    )
    assert _tick(ready_node) is Status.RUNNING
    await _wait_until(lambda: sleep2.pending_count == 1)
    late_client.matching = True
    clock2.advance(0.05)
    sleep2.wake_due()
    await _wait_until(lambda: late_client.send_calls == 1)
    await _wait_until(
        lambda: (
            ready_node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and ready_node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(ready_node) is Status.SUCCESS


@pytest.mark.asyncio
async def test_cancel_before_send_uses_barrier_and_never_submits() -> None:
    """A stopped activation closes dispatch before matching and has zero downstream sends."""
    clock = ManualClock(0.0)
    sleep = ControllableSleep(clock)
    context = _context(clock=clock.now)
    client = FakeClient(matching=False)
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        submit_timeout_s=5.0,
        readiness_poll_s=0.1,
        sleep=sleep,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: sleep.pending_count == 1)
    node.stop(Status.INVALID)
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert client.is_closed
    assert client.send_calls == 0
    assert client.active_route_count == 0


@pytest.mark.asyncio
async def test_external_stop_is_rechecked_after_readiness_before_send() -> None:
    """The root stop callback is checked at the actual submission point."""
    external_stop = False

    def stopped() -> bool:
        return external_stop

    clock = ManualClock(0.0)
    sleep = ControllableSleep(clock)
    context = _context(
        clock=clock.now,
        external_stop_requested=stopped,
    )
    client = FakeClient(matching=False)
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        submit_timeout_s=2.0,
        sleep=sleep,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: sleep.pending_count == 1)
    external_stop = True
    client.matching = True
    clock.advance(0.01)
    sleep.wake_due()
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert client.send_calls == 0
    node.stop(Status.INVALID)
    await _wait_until(lambda: client.is_closed)
    assert client.send_calls == 0


@pytest.mark.asyncio
async def test_stop_during_submit_keeps_task_and_cancels_late_accepted_handle_once() -> None:
    """Stop while submit is in flight still handles one later accepted GoalHandle."""
    context = _context()
    submit_gate = asyncio.Event()
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("UPSTREAM_CANCEL")

    handle = FakeHandle(result_handler=result)
    client = FakeClient(send_gate=submit_gate, handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
        cleanup_timeout_s=2.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(client.send_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    node.stop(Status.INVALID)
    assert _tick(node) is Status.RUNNING
    assert client.send_calls == 1

    submit_gate.set()
    await asyncio.wait_for(handle.cancel_entered.wait(), timeout=1.0)
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1
    assert _tick(node) is Status.RUNNING

    result_gate.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert client.send_calls == 1
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1


@pytest.mark.asyncio
async def test_stop_after_send_acceptance_before_result_wait_starts_one_result_probe() -> None:
    """Stop between submit return and result startup creates exactly one initial result wait."""
    context = _context()
    stopped_inside_send = False
    node_ref: list[ActionNode[ComputeGoal, ComputeFeedback, ComputeResult]] = []

    def stop_on_send(
        _client: FakeClient,
        _handle: FakeHandle,
    ) -> None:
        nonlocal stopped_inside_send
        stopped_inside_send = True
        node_ref[0].stop(Status.INVALID)

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        return Outcome.canceled("UPSTREAM_CANCEL")

    handle = FakeHandle(result_handler=result)
    client = FakeClient(handles=[handle], on_send=stop_on_send)
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=2.0,
        cleanup_timeout_s=1.0,
    )
    node_ref.append(node)
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert stopped_inside_send
    assert client.send_calls == 1
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1


@pytest.mark.parametrize(
    "cancel_decision",
    (
        action_pb2.CANCEL_DECISION_ACCEPTED,
        action_pb2.CANCEL_DECISION_DENIED,
    ),
)
@pytest.mark.asyncio
async def test_stop_reuses_in_flight_result_and_cancel_receipt_is_not_terminal(
    cancel_decision: action_pb2.CancelDecision,
) -> None:
    """Cancel receipt does not finish the node; the original result wait determines terminal."""
    context = _context()
    result_gate = asyncio.Event()
    cancel_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("USER_CANCEL")

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        await cancel_gate.wait()
        return action_pb2.CancelReply(
            decision=cancel_decision,
            reason=(
                "CANCEL_DENIED" if cancel_decision == action_pb2.CANCEL_DECISION_DENIED else ""
            ),
        )

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
        cleanup_timeout_s=2.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    await asyncio.wait_for(handle.cancel_entered.wait(), timeout=1.0)
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1

    cancel_gate.set()
    await asyncio.sleep(0)
    assert not client.is_closed
    assert _tick(node) is Status.RUNNING
    node.stop(Status.INVALID)
    assert handle.cancel_calls == 1

    result_gate.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1


@pytest.mark.asyncio
async def test_terminal_status_skips_cancel_during_cleanup() -> None:
    """A terminal status already observed through the public handle suppresses cancel."""
    context = _context()
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    handle = FakeHandle(result_handler=result)
    handle.status = action_pb2.GOAL_STATUS_SUCCEEDED
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert handle.cancel_calls == 0
    assert handle.result_calls == 1


@pytest.mark.asyncio
async def test_cancel_unknown_goal_resolves_cleanup_without_result_retry() -> None:
    """UNKNOWN_GOAL is definitive and does not append another result query."""
    context = _context()
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        return action_pb2.CancelReply(
            decision=action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
            reason="UNKNOWN_GOAL",
        )

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
        cleanup_timeout_s=1.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert handle.cancel_calls == 1
    assert handle.result_calls == 1
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_result_timeout_verifies_original_handle_once_then_preserves_failure() -> None:
    """A timeout can add one verification query, but a late terminal remains a node failure."""
    context = _context()
    attempts = 0

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        return Outcome.succeeded(ComputeResult(done=6))

    handle = FakeHandle(result_handler=result)
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_key="result",
        result_timeout_s=0.1,
        cleanup_timeout_s=0.5,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_completion(node)
    assert node.last_failure_reason == "RESULT_TIMEOUT"
    assert _tick(node) is Status.FAILURE
    assert handle.result_calls == 2
    assert handle.cancel_calls == 1
    assert context.scope.cleanup_failure_reason is None
    assert node.last_failure_reason == "RESULT_TIMEOUT"
    assert not context.blackboard.exists("result")


@pytest.mark.parametrize(
    ("error", "expected_calls", "expected_cleanup"),
    (
        (
            ActionUnavailableError(),
            2,
            None,
        ),
        (
            ActionProtocolError("INVALID_RESPONSE", visible_replies=1),
            1,
            "CLEANUP_FAILED",
        ),
        (
            ActionMultipleRepliesError(visible_replies=2),
            1,
            "CLEANUP_FAILED",
        ),
        (
            ActionServerError(
                error_pb2.Error(
                    code=error_pb2.ERROR_CODE_BUSY,
                    reason="RESULT_WAITERS_EXHAUSTED",
                    message="exhausted",
                ),
                visible_replies=1,
            ),
            1,
            "CLEANUP_FAILED",
        ),
    ),
)
@pytest.mark.asyncio
async def test_result_failure_verification_rules(
    error: Exception,
    expected_calls: int,
    expected_cleanup: str | None,
) -> None:
    """Only transient result failures append one verification query within the same budget."""
    context = _context()
    attempts = 0

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise error
        return Outcome.succeeded(ComputeResult(done=2))

    handle = FakeHandle(result_handler=result)
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.5,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_completion(node)
    assert _tick(node) is Status.FAILURE
    assert handle.result_calls == expected_calls
    assert handle.cancel_calls == 1
    assert context.scope.cleanup_failure_reason == expected_cleanup


@pytest.mark.asyncio
async def test_unknown_goal_result_is_definitive_and_does_not_verify_again() -> None:
    """A result query with explicit UNKNOWN_GOAL performs no appended query."""
    context = _context()
    unknown = ActionUnknownGoalError(
        error_pb2.Error(
            code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
            reason="UNKNOWN_GOAL",
            message="expired",
        )
    )

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        raise unknown

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        return action_pb2.CancelReply(
            decision=action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
            reason="UNKNOWN_GOAL",
        )

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.5,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_completion(node)
    assert _tick(node) is Status.FAILURE
    assert handle.result_calls == 1
    assert handle.cancel_calls == 1
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_submission_unknown_is_ordinary_failure_without_cancel_or_retry() -> None:
    """Q14: no valid handle means no cancel, no result query, and no automatic retry."""
    context = _context()
    client = FakeClient(send_error=SubmissionUnknown(reason="NO_RESPONSE"))
    node = _node(context, client=client)
    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(node) is Status.FAILURE
    assert node.last_failure_reason == "SUBMISSION_UNKNOWN:NO_RESPONSE"
    assert client.send_calls == 1
    assert client.active_route_count == 0
    await asyncio.sleep(0)
    assert client.send_calls == 1


@pytest.mark.asyncio
async def test_submission_rejection_and_exceptions_map_to_failure() -> None:
    """Rejected or invalid submit replies never produce cancel/result calls."""
    context = _context()
    rejected = FakeClient(handles=[FakeHandle(accepted=False, reason="DEVICE_BUSY")])
    rejected_node = _node(context, client=rejected)
    assert _tick(rejected_node) is Status.RUNNING
    await _wait_until(
        lambda: (
            rejected_node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and rejected_node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(rejected_node) is Status.FAILURE
    assert rejected_node.last_failure_reason == "DEVICE_BUSY"
    assert rejected.send_calls == 1
    assert rejected.active_route_count == 0

    context2 = _context()
    failing = FakeClient(send_error=RuntimeError("transport broke"))
    failing_node = _node(context2, client=failing)
    assert _tick(failing_node) is Status.RUNNING
    await _wait_until(
        lambda: (
            failing_node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and failing_node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(failing_node) is Status.FAILURE
    assert failing_node.last_failure_reason == "SUBMISSION_ERROR:RuntimeError"
    assert failing.send_calls == 1


@pytest.mark.asyncio
async def test_input_readiness_and_client_factory_errors_are_isolated_failures() -> None:
    """Synchronous preparation errors fail only this node and never submit."""
    context = _context()

    def broken_goal(_execution: ExecutionContext) -> ComputeGoal:
        raise ValueError("bad input")

    input_node = _node(context, client=FakeClient(), goal=broken_goal)
    assert _tick(input_node) is Status.FAILURE
    assert input_node.last_failure_reason == "INPUT_ERROR:ValueError"

    context2 = _context()
    matching_error = MatchingErrorClient()
    matching_node = _node(context2, client=matching_error)
    assert _tick(matching_node) is Status.RUNNING
    await _wait_until(lambda: matching_node._activation is not None)  # pyright: ignore[reportPrivateUsage]
    await _wait_until(
        lambda: (
            matching_node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and matching_node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(matching_node) is Status.FAILURE
    assert matching_node.last_failure_reason == "EXECUTION_ERROR:RuntimeError"
    assert matching_error.send_calls == 0

    context3 = _context()

    async def invalid_factory() -> ActionClient[ComputeGoal, ComputeFeedback, ComputeResult]:
        return cast(ActionClient[ComputeGoal, ComputeFeedback, ComputeResult], object())

    factory_node = _node(
        context3,
        client_factory=invalid_factory,
    )
    assert _tick(factory_node) is Status.RUNNING
    await _wait_until(
        lambda: (
            factory_node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and factory_node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(factory_node) is Status.FAILURE
    assert factory_node.last_failure_reason == "EXECUTION_ERROR:TypeError"


@pytest.mark.asyncio
async def test_feedback_is_activation_scoped_and_invalid_feedback_fails_node() -> None:
    """Feedback writes are copied while active and late or invalid messages cannot leak."""
    context = _context()
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=8))

    handle = FakeHandle(result_handler=result)
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        feedback_key="feedback",
        result_key="result",
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(client.send_entered.wait(), timeout=1.0)
    client.emit_feedback(ComputeFeedback(done=2))
    assert context.blackboard.get("feedback") == ComputeFeedback(done=2)
    node.stop(Status.INVALID)
    client.emit_feedback(ComputeFeedback(done=99))
    assert context.blackboard.get("feedback") == ComputeFeedback(done=2)
    result_gate.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)

    context2 = _context()
    invalid_feedback_result = asyncio.Event()

    async def held_result(_timeout: float) -> Outcome[ComputeResult]:
        await invalid_feedback_result.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    invalid_feedback_handle = FakeHandle(result_handler=held_result)
    bad_client = FakeClient(
        handles=[invalid_feedback_handle],
    )
    bad_node = _node(
        context2,
        client_factory=cast(Any, lambda: bad_client),
        feedback_key="feedback",
    )
    assert _tick(bad_node) is Status.RUNNING
    await asyncio.wait_for(bad_client.send_entered.wait(), timeout=1.0)
    bad_client.emit_feedback(ComputeResult(done=1))
    await _wait_until(lambda: invalid_feedback_handle.cancel_calls == 1)
    invalid_feedback_result.set()
    await _wait_completion(bad_node)
    assert bad_client.is_closed
    assert _tick(bad_node) is Status.FAILURE
    assert bad_node.last_failure_reason == "FEEDBACK_OUTPUT_ERROR:TypeError"
    assert not context2.blackboard.exists("feedback")


@pytest.mark.asyncio
async def test_cleanup_timeout_marks_scope_incomplete_and_is_bounded() -> None:
    """An uncooperative result wait reaches the absolute deadline and leaves no late write."""
    context = _context(cleanup_timeout_s=0.05)
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("UPSTREAM_CANCEL")

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        return _denied_reply()

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_key="result",
        result_timeout_s=10.0,
        cleanup_timeout_s=0.05,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    started = time.monotonic()
    node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            context.scope.cleanup_failure_reason is not None
            and context.scope.pending_task_count == 0
        ),
        timeout=1.0,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert handle.cancel_calls == 1
    assert context.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
    assert not context.blackboard.exists("result")
    result_gate.set()
    await asyncio.sleep(0)
    assert not context.blackboard.exists("result")


@pytest.mark.asyncio
async def test_uncooperative_owned_close_is_cancelled_at_budget_and_retained() -> None:
    """A close that ignores one cancellation remains tracked without blocking node failure."""
    context = _context(cleanup_timeout_s=0.03)
    close_gate = asyncio.Event()
    client = FakeClient(
        close_gate=close_gate,
        close_resists_cancel=True,
    )
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        cleanup_timeout_s=0.03,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(node) is Status.FAILURE
    assert node.last_failure_reason == "LOCAL_CLEANUP_FAILED"
    assert context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
    assert context.scope.pending_task_count == 1
    close_gate.set()
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert client.is_closed


@pytest.mark.asyncio
async def test_unforced_cleanup_failure_blocks_reactivation() -> None:
    """An unresolved cleanup permanently prevents a later external tick from sending again."""
    context = _context(cleanup_timeout_s=0.03)
    first_result = asyncio.Event()

    async def blocked_result(_timeout: float) -> Outcome[ComputeResult]:
        await first_result.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    first_client = FakeClient(handles=[FakeHandle(result_handler=blocked_result)])
    second_client = FakeClient()
    clients = [first_client, second_client]
    node = _node(
        context,
        client_factory=cast(Any, lambda: clients.pop(0)),
        result_timeout_s=10.0,
        cleanup_timeout_s=0.03,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(first_client.send_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            first_client.is_closed
            and context.scope.cleanup_failure_reason is not None
            and context.scope.pending_task_count == 0
        )
    )
    assert _tick(node) is Status.FAILURE
    assert _tick(node) is Status.FAILURE
    assert first_client.send_calls == 1
    assert second_client.send_calls == 0


@pytest.mark.asyncio
async def test_q14_no_recovery_tree_never_retries_and_explicit_reentry_sends_twice() -> None:
    """SDK/server frameworks do not retry hidden submissions; only explicit node re-entry does."""
    context = _context()
    client = FakeClient(send_error=SubmissionUnknown(reason="NO_RESPONSE"))
    node = _node(context, client=client)
    root = py_trees.composites.Sequence("root", memory=False, children=[node])
    engine = context.create_engine(lambda _context, _blackboard: root)
    assert engine.tick() is Status.RUNNING
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    assert engine.tick() is Status.FAILURE
    assert client.send_calls == 1
    node.stop(Status.INVALID)
    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: (
            node._activation is not None  # pyright: ignore[reportPrivateUsage]
            and node._activation.completion is not None
        )  # pyright: ignore[reportPrivateUsage]
    )
    assert _tick(node) is Status.FAILURE
    assert client.send_calls == 2


@pytest.mark.asyncio
async def test_root_server_cancel_waits_for_node_cleanup_and_reports_canceled() -> None:
    """BtActionServer returns CANCELED only after the node verifies a terminal result."""
    context_holder: list[ExecutionContext] = []
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("UPSTREAM_CANCEL")

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        return _accepted_reply()

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])

    async def complete(
        _execution: ExecutionContext, _disposition: CompletionDisposition
    ) -> ComputeResult:
        return ComputeResult(done=1)

    with pytest.MonkeyPatch.context() as monkeypatch:
        import command_platform_behavior_tree.server as server_module

        class FakeNode:
            def create_action_server(self, *_args: Any, **_kwargs: Any) -> Any:
                from command_platform_sdk import ActionServer

                return ActionServer(
                    uid=_args[0],
                    spec=_args[1],
                    on_submit=_kwargs["on_submit"],
                    on_cancel=_kwargs["on_cancel"],
                    on_execute=_kwargs["on_execute"],
                    loop=asyncio.get_running_loop(),
                    max_goals=_kwargs["max_goals"],
                    result_timeout=_kwargs["result_timeout"],
                    on_close=lambda: None,
                    clock=_kwargs["clock"],
                )

        monkeypatch.setattr(server_module, "Node", FakeNode)

        async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
            context_holder.append(execution)
            node = _node(
                execution,
                client_factory=cast(Any, lambda: client),
                result_timeout_s=10.0,
                cleanup_timeout_s=1.0,
            )
            execution.create_engine(
                lambda _context, _blackboard: py_trees.composites.Sequence(
                    "root",
                    memory=False,
                    children=[node],
                )
            )

        server = BtActionServer(
            cast(Any, FakeNode()),
            COMPUTE_SPEC,
            "test/root",
            on_goal,
            complete,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
        )
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        await asyncio.wait_for(client.send_entered.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        assert server.unfinished_goal_count == 1
        result_gate.set()
        terminal = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=2.0)
        assert terminal is not None
        assert terminal.status == action_pb2.GOAL_STATUS_CANCELED
        assert handle.cancel_calls == 1
        assert handle.result_calls == 1
        assert client.send_calls == 1
        assert context_holder[0].scope.cleanup_failure_reason is None
        await server.close()


@pytest.mark.asyncio
async def test_root_server_cancel_reports_nested_node_cleanup_failure() -> None:
    """Issue #74: a child ActionNode cleanup failure aborts the enclosing root."""
    result_gate = asyncio.Event()
    cleanup_failed = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("UPSTREAM_CANCEL")

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        return _accepted_reply()

    handle = FakeHandle(result_handler=result, cancel_handler=cancel)
    client = FakeClient(handles=[handle])

    async def complete(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=1)

    with pytest.MonkeyPatch.context() as monkeypatch:
        import command_platform_behavior_tree.server as server_module

        class FakeNode:
            def create_action_server(self, *_args: Any, **_kwargs: Any) -> Any:
                from command_platform_sdk import ActionServer

                return ActionServer(
                    uid=_args[0],
                    spec=_args[1],
                    on_submit=_kwargs["on_submit"],
                    on_cancel=_kwargs["on_cancel"],
                    on_execute=_kwargs["on_execute"],
                    loop=asyncio.get_running_loop(),
                    max_goals=_kwargs["max_goals"],
                    result_timeout=_kwargs["result_timeout"],
                    on_close=lambda: None,
                    clock=_kwargs["clock"],
                )

        monkeypatch.setattr(server_module, "Node", FakeNode)

        async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
            node = _node(
                execution,
                client_factory=cast(Any, lambda: client),
                result_timeout_s=10.0,
                cleanup_timeout_s=1.0,
            )

            async def broken_cancel(
                _handle: GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult],
                _timeout: float,
            ) -> bool:
                cleanup_failed.set()
                raise RuntimeError("nested cleanup failed")

            node._cancel_once = cast(Any, broken_cancel)  # pyright: ignore[reportAttributeAccessIssue]
            execution.create_engine(
                lambda _context, _blackboard: py_trees.composites.Sequence(
                    "root",
                    memory=False,
                    children=[node],
                )
            )

        server = BtActionServer(
            cast(Any, FakeNode()),
            COMPUTE_SPEC,
            "test/root",
            on_goal,
            complete,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
        )
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        await asyncio.wait_for(cleanup_failed.wait(), timeout=1.0)
        result_gate.set()
        terminal = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=2.0)
        assert terminal is not None
        assert terminal.status == action_pb2.GOAL_STATUS_ABORTED
        assert terminal.reason == "CLEANUP_FAILED"
        assert terminal.stop_reason == "USER_CANCEL"
        assert client.is_closed
        await server.close()


def test_scope_deadlines_are_absolute_monotonic_minimums_and_failure_sticks() -> None:
    """Nested scopes never extend an existing deadline and retain the first failure."""
    from command_platform_behavior_tree import Scope

    scope = Scope(asyncio.new_event_loop())
    try:
        child = scope.create_child()
        scope.set_cleanup_deadline(20.0)
        child.set_cleanup_deadline(30.0)
        assert scope.cleanup_deadline == 20.0
        assert child.cleanup_deadline == 20.0
        scope.set_cleanup_deadline(30.0)
        assert scope.cleanup_deadline == 20.0
        assert child.cleanup_deadline == 20.0
        child.mark_cleanup_incomplete("CLEANUP_TIMEOUT")
        child.mark_cleanup_incomplete("CLEANUP_FAILED")
        assert child.cleanup_failure_reason == "CLEANUP_TIMEOUT"
        assert scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
        with pytest.raises(TypeError, match="cleanup deadline"):
            scope.set_cleanup_deadline(cast(Any, True))
        with pytest.raises(ValueError, match="cleanup deadline"):
            scope.set_cleanup_deadline(math.inf)
        with pytest.raises(ValueError, match="cleanup failure reason"):
            scope.mark_cleanup_incomplete("")
    finally:
        scope._loop.close()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_stop_before_work_and_during_async_factory_bound_cleanup() -> None:
    """Stopping before acquire or during a factory never submits and closes late leases."""
    context = _context()
    immediate = FakeClient()
    immediate_node = _node(
        context,
        client_factory=cast(Any, lambda: immediate),
    )
    assert _tick(immediate_node) is Status.RUNNING
    immediate_node.stop(Status.INVALID)
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert not immediate.is_closed
    assert immediate.send_calls == 0

    context2 = _context()
    entered = asyncio.Event()
    gate = asyncio.Event()
    delayed = FakeClient()

    async def delayed_factory() -> FakeClient:
        entered.set()
        await gate.wait()
        return delayed

    delayed_node = _node(
        context2,
        client_factory=cast(Any, delayed_factory),
        cleanup_timeout_s=1.0,
    )
    assert _tick(delayed_node) is Status.RUNNING
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    delayed_node.stop(Status.INVALID)
    gate.set()
    await _wait_until(lambda: delayed.is_closed and context2.scope.pending_task_count == 0)
    assert delayed.send_calls == 0

    context3 = _context(cleanup_timeout_s=0.03)
    stubborn_entered = asyncio.Event()
    stubborn_gate = asyncio.Event()
    late_client = FakeClient()

    async def stubborn_factory() -> FakeClient:
        stubborn_entered.set()
        try:
            await stubborn_gate.wait()
        except asyncio.CancelledError:
            await stubborn_gate.wait()
        return late_client

    stubborn_node = _node(
        context3,
        client_factory=cast(Any, stubborn_factory),
        cleanup_timeout_s=0.03,
    )
    assert _tick(stubborn_node) is Status.RUNNING
    await asyncio.wait_for(stubborn_entered.wait(), timeout=1.0)
    stubborn_node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            context3.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
            and context3.scope.pending_task_count == 1
        )
    )
    assert late_client.send_calls == 0
    stubborn_gate.set()
    await _wait_until(lambda: late_client.is_closed and context3.scope.pending_task_count == 0)
    assert _tick(stubborn_node) is Status.FAILURE
    assert _tick(stubborn_node) is Status.FAILURE


@pytest.mark.asyncio
async def test_terminate_during_local_close_and_subsequent_reactivation() -> None:
    """A stop during local close keeps the node RUNNING and then permits explicit reentry."""
    context = _context()
    first_close_gate = asyncio.Event()
    first = FakeClient(close_gate=first_close_gate)
    second = FakeClient()
    clients = [first, second]
    node = _node(
        context,
        client_factory=cast(Any, lambda: clients.pop(0)),
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(first.close_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    node.stop(Status.INVALID)
    assert _tick(node) is Status.RUNNING
    first_close_gate.set()
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(second.send_entered.wait(), timeout=1.0)
    await _wait_until(lambda: second.is_closed)
    node.stop(Status.INVALID)
    await _wait_until(lambda: context.scope.pending_task_count == 0)


@pytest.mark.asyncio
async def test_stop_with_success_status_and_shutdown_schedule_cleanup() -> None:
    """Non-INVALID stop and shutdown entry points both close an active operation."""
    context = _context()
    first = FakeClient()
    stop_success = _node(
        context,
        client_factory=cast(Any, lambda: first),
    )
    assert _tick(stop_success) is Status.RUNNING
    stop_success.stop(Status.SUCCESS)
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert not first.is_closed

    context2 = _context()
    second = FakeClient()
    shutdown = _node(
        context2,
        client_factory=cast(Any, lambda: second),
    )
    assert _tick(shutdown) is Status.RUNNING
    shutdown.shutdown()
    await _wait_until(lambda: context2.scope.pending_task_count == 0)
    assert not second.is_closed
    shutdown.shutdown()


@pytest.mark.asyncio
async def test_start_rejects_closed_scope_and_bad_goal_factory_outputs() -> None:
    """Closed scopes and non-protobuf factory results fail locally before any operation."""
    context = _context()
    context.request_stop()
    closed_node = _node(context, client=FakeClient())
    assert _tick(closed_node) is Status.FAILURE
    assert closed_node.last_failure_reason == "SCOPE_CLOSED"

    context2 = _context()

    async def coroutine_factory(_execution: ExecutionContext) -> ComputeGoal:
        return ComputeGoal(steps=1)

    def returns_coroutine(_execution: ExecutionContext) -> object:
        return coroutine_factory(_execution)

    async_goal_node = _node(
        context2,
        client=FakeClient(),
        goal=cast(Any, returns_coroutine),
    )
    assert _tick(async_goal_node) is Status.FAILURE
    assert async_goal_node.last_failure_reason == "INPUT_ERROR:TypeError"

    class NonCoroutineAwaitable:
        def __await__(self) -> Any:
            async def noop() -> ComputeGoal:
                return ComputeGoal(steps=1)

            return noop().__await__()

    def awaitable_goal(_execution: ExecutionContext) -> object:
        return NonCoroutineAwaitable()

    def wrong_goal(_execution: ExecutionContext) -> object:
        return object()

    context3 = _context()
    awaitable_node = _node(
        context3,
        client=FakeClient(),
        goal=cast(Any, awaitable_goal),
    )
    assert _tick(awaitable_node) is Status.FAILURE
    assert awaitable_node.last_failure_reason == "INPUT_ERROR:TypeError"

    context4 = _context()
    bad_type_node = _node(
        context4,
        client=FakeClient(),
        goal=cast(Any, wrong_goal),
    )
    assert _tick(bad_type_node) is Status.FAILURE
    assert bad_type_node.last_failure_reason == "INPUT_ERROR:TypeError"


@pytest.mark.asyncio
async def test_final_dispatch_rechecks_external_stop_and_expired_budget() -> None:
    """Both stop and zero budget are re-evaluated after readiness and before send."""
    context = _context()
    external_stop = False

    class StopOnMatchClient(FakeClient):
        @property
        def is_matching(self) -> bool:
            nonlocal external_stop
            external_stop = True
            return True

    stop_client = StopOnMatchClient()
    context._external_stop_requested = lambda: external_stop  # pyright: ignore[reportPrivateUsage]
    stop_node = _node(
        context,
        client=stop_client,
        submit_timeout_s=1.0,
    )
    assert _tick(stop_node) is Status.RUNNING
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert stop_client.send_calls == 0
    stop_node.stop(Status.INVALID)
    await _wait_until(lambda: context.scope.pending_task_count == 0)

    clock = ManualClock(0.0)

    class ExpireOnMatchClient(FakeClient):
        @property
        def is_matching(self) -> bool:
            clock.advance(2.0)
            return True

    expired = ExpireOnMatchClient()
    expired_context = _context(clock=clock.now)
    expired_node = _node(
        expired_context,
        client=expired,
        submit_timeout_s=1.0,
    )
    assert _tick(expired_node) is Status.RUNNING
    await _wait_completion(expired_node)
    assert _tick(expired_node) is Status.FAILURE
    assert expired_node.last_failure_reason == "SUBMISSION_TIMEOUT"
    assert expired.send_calls == 0


@pytest.mark.asyncio
async def test_send_point_failures_and_stop_during_submit_do_not_escape() -> None:
    """Invalid handles, task cancellation, and stop-time submit errors converge locally."""
    context = _context()

    class InvalidHandleClient(FakeClient):
        async def send_goal(
            self,
            goal: ComputeGoal,
            *,
            feedback: Callable[[ComputeFeedback], None] | None = None,
            timeout: float,
        ) -> GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult]:
            _ = goal, feedback, timeout
            self.send_calls += 1
            self.send_entered.set()
            return cast(GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult], object())

    invalid_handle = InvalidHandleClient()
    invalid_node = _node(context, client=invalid_handle)
    assert _tick(invalid_node) is Status.RUNNING
    await _wait_completion(invalid_node)
    assert _tick(invalid_node) is Status.FAILURE
    assert invalid_node.last_failure_reason == "SUBMISSION_ERROR:TypeError"

    context2 = _context()
    cancelled_client = FakeClient(send_error=asyncio.CancelledError())
    cancelled_node = _node(context2, client=cancelled_client)
    assert _tick(cancelled_node) is Status.RUNNING
    await asyncio.sleep(0)
    activation = cancelled_node._activation
    assert activation is not None
    task = activation.work_task
    assert task is not None
    with pytest.raises(asyncio.CancelledError):
        await task

    for send_error in (
        SubmissionUnknown(reason="LATE_UNKNOWN"),
        RuntimeError("late failure"),
    ):
        cancel_context = _context()
        gate = asyncio.Event()
        timed_client = FakeClient(send_gate=gate, send_error=send_error)

        def timed_factory(current: FakeClient = timed_client) -> FakeClient:
            return current

        timed_node = _node(
            cancel_context,
            client_factory=cast(Any, timed_factory),
        )
        assert _tick(timed_node) is Status.RUNNING
        await asyncio.wait_for(timed_client.send_entered.wait(), timeout=1.0)
        timed_node.stop(Status.INVALID)
        gate.set()
        await _wait_until(
            lambda client=timed_client, current_context=cancel_context: (
                client.is_closed and current_context.scope.pending_task_count == 0
            )
        )
        assert timed_client.send_calls == 1
        assert timed_client.active_route_count == 0

    context3 = _context()
    post_accept = FakeClient()
    post_accept_node = _node(
        context3,
        client_factory=cast(Any, lambda: post_accept),
    )

    async def injected_failure(
        _activation: _Activation[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> None:
        raise RuntimeError("after acceptance")

    post_accept_node._wait_for_result = cast(Any, injected_failure)  # pyright: ignore[reportAttributeAccessIssue]
    assert _tick(post_accept_node) is Status.RUNNING
    await _wait_completion(post_accept_node)
    assert _tick(post_accept_node) is Status.FAILURE
    assert post_accept_node.last_failure_reason == "EXECUTION_ERROR:RuntimeError"
    assert post_accept.close_calls == 1

    context4 = _context()
    stopping_client = FakeClient()
    stopping_node = _node(
        context4,
        client_factory=cast(Any, lambda: stopping_client),
    )

    async def injected_stopped_failure(
        _activation: _Activation[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> None:
        stopping_node.stop(Status.INVALID)
        raise RuntimeError("stopped while failing")

    stopping_node._wait_for_result = cast(Any, injected_stopped_failure)  # pyright: ignore[reportAttributeAccessIssue]
    assert _tick(stopping_node) is Status.RUNNING
    await _wait_until(lambda: stopping_client.is_closed and context4.scope.pending_task_count == 0)
    activation4 = stopping_node._activation
    assert activation4 is None or activation4.completion is None


@pytest.mark.asyncio
async def test_acquire_client_validation_and_node_ownership_failures() -> None:
    """UID/spec mismatches and Node/factory failures close any resource already acquired."""
    session = FakeNativeSession()
    native_node = Node("native-direct", cast(Any, session))
    direct_client = native_node.create_action_client("test/action", COMPUTE_SPEC)
    valid_direct = ActionNode(
        "Action",
        context=_context(),
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
        client=direct_client,
    )
    assert valid_direct.name == "Action"
    object.__setattr__(direct_client, "_spec", cast(Any, object()))
    with pytest.raises(ValueError, match="ActionSpec"):
        ActionNode(
            "Action",
            context=_context(),
            spec=COMPUTE_SPEC,
            goal=ComputeGoal(steps=1),
            action_uid="test/action",
            client=direct_client,
        )
    object.__setattr__(direct_client, "_spec", COMPUTE_SPEC)
    object.__setattr__(direct_client, "_uid", "wrong/uid")
    with pytest.raises(ValueError, match="UID"):
        ActionNode(
            "Action",
            context=_context(),
            spec=COMPUTE_SPEC,
            goal=ComputeGoal(steps=1),
            action_uid="test/action",
            client=direct_client,
        )
    await native_node.close()

    async def actual_spec_factory() -> ActionClient[ComputeGoal, ComputeFeedback, ComputeResult]:
        factory_node = Node("native-spec", cast(Any, FakeNativeSession()))
        factory_nodes.append(factory_node)
        client = factory_node.create_action_client("test/action", COMPUTE_SPEC)
        object.__setattr__(client, "_spec", cast(Any, object()))
        return client

    factory_nodes: list[Node] = []
    context = _context()
    spec_failure = _node(
        context,
        client_factory=actual_spec_factory,
        cleanup_timeout_s=1.0,
    )
    assert _tick(spec_failure) is Status.RUNNING
    await _wait_completion(spec_failure)
    assert _tick(spec_failure) is Status.FAILURE
    assert spec_failure.last_failure_reason == "EXECUTION_ERROR:ValueError"

    async def actual_uid_factory() -> ActionClient[ComputeGoal, ComputeFeedback, ComputeResult]:
        factory_node = Node("native-uid", cast(Any, FakeNativeSession()))
        factory_nodes.append(factory_node)
        client = factory_node.create_action_client("test/action", COMPUTE_SPEC)
        object.__setattr__(client, "_uid", "wrong/uid")
        return client

    uid_context = _context()
    uid_failure = _node(
        uid_context,
        client_factory=actual_uid_factory,
        cleanup_timeout_s=1.0,
    )
    assert _tick(uid_failure) is Status.RUNNING
    await _wait_completion(uid_failure)
    assert _tick(uid_failure) is Status.FAILURE
    assert uid_failure.last_failure_reason == "EXECUTION_ERROR:ValueError"
    for factory_node in factory_nodes:
        await factory_node.close()

    other_spec = ActionSpec(
        COMPUTE_METHOD,
        ComputeGoal,
        ComputeFeedback,
        ComputeResult,
    )
    object.__setattr__(other_spec, "goal_type", cast(Any, object))
    fake_spec = FakeClient()
    cast(Any, fake_spec).spec = other_spec
    cast(Any, fake_spec).uid = "test/action"
    fake_spec_context = _context()
    fake_spec_node = _node(
        fake_spec_context,
        client_factory=cast(Any, lambda: fake_spec),
    )
    assert _tick(fake_spec_node) is Status.RUNNING
    await _wait_completion(fake_spec_node)
    assert fake_spec.close_calls == 1

    fake_uid = FakeClient()
    cast(Any, fake_uid).spec = COMPUTE_SPEC
    cast(Any, fake_uid).uid = "wrong/uid"
    fake_uid_context = _context()
    fake_uid_node = _node(
        fake_uid_context,
        client_factory=cast(Any, lambda: fake_uid),
    )
    assert _tick(fake_uid_node) is Status.RUNNING
    await _wait_completion(fake_uid_node)
    assert fake_uid.close_calls == 1

    invalid_node_context = _context()

    def invalid_node_factory(
        _name: str,
        _spec: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> object:
        return object()

    invalid_node = ActionNode(
        "InvalidNodeFactory",
        context=invalid_node_context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
        node_factory=cast(Any, invalid_node_factory),
    )
    assert _tick(invalid_node) is Status.RUNNING
    await _wait_completion(invalid_node)
    assert _tick(invalid_node) is Status.FAILURE
    assert invalid_node.last_failure_reason == "EXECUTION_ERROR:TypeError"

    missing_context = _context()
    missing_dependency = ActionNode(
        "MissingNodeDependency",
        context=missing_context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
    )
    assert _tick(missing_dependency) is Status.RUNNING
    await _wait_completion(missing_dependency)
    assert _tick(missing_dependency) is Status.FAILURE
    assert missing_dependency.last_failure_reason == "EXECUTION_ERROR:RuntimeError"

    failed_node_holder: list[Node] = []

    def failing_node_factory(
        name: str,
        _spec: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> Node:
        node = Node(name, cast(Any, FakeNativeSession(fail_querier=True)))
        failed_node_holder.append(node)
        return node

    failed_node_context = _context()
    failed_node_action = ActionNode(
        "FailingNodeFactory",
        context=failed_node_context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
        node_factory=failing_node_factory,
    )
    assert _tick(failed_node_action) is Status.RUNNING
    await _wait_completion(failed_node_action)
    assert failed_node_holder[0].is_closed
    assert failed_node_action.last_failure_reason == "EXECUTION_ERROR:RuntimeError"

    mismatched_node = Node("mismatched-factory", cast(Any, FakeNativeSession()))
    mismatched_client = mismatched_node.create_action_client("test/action", COMPUTE_SPEC)
    object.__setattr__(mismatched_client, "_uid", "wrong/uid")

    def mismatched_create(
        _uid: str,
        _spec: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> ActionClient[ComputeGoal, ComputeFeedback, ComputeResult]:
        return mismatched_client

    cast(Any, mismatched_node).create_action_client = mismatched_create
    mismatch_holder: list[Node] = []

    def mismatched_node_factory(
        name: str,
        spec: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult],
    ) -> Node:
        _ = name, spec
        mismatch_holder.append(mismatched_node)
        return mismatched_node

    mismatched_context = _context()
    mismatched_action = ActionNode(
        "MismatchedNodeFactory",
        context=mismatched_context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
        node_factory=mismatched_node_factory,
    )
    assert _tick(mismatched_action) is Status.RUNNING
    await _wait_completion(mismatched_action)
    assert mismatched_node.is_closed
    assert mismatched_client.is_closed
    assert mismatch_holder == [mismatched_node]

    default_root = Node("default-root", cast(Any, FakeNativeSession()))
    default_context = _context(dependencies={"node": default_root})
    default_action = ActionNode(
        "DefaultNode",
        context=default_context,
        spec=COMPUTE_SPEC,
        goal=ComputeGoal(steps=1),
        action_uid="test/action",
    )
    assert _tick(default_action) is Status.RUNNING
    await _wait_completion(default_action)
    assert _tick(default_action) is Status.FAILURE
    assert default_action.last_failure_reason == "SUBMISSION_ERROR:AttributeError"
    assert not default_root.is_closed
    await default_root.close()

    activation_scope = context.scope.create_child()
    activation_operation = activation_scope.open_operation(label="direct")
    activation = _Activation[ComputeGoal, ComputeFeedback, ComputeResult](
        generation=1,
        scope=activation_scope,
        operation=activation_operation,
        deadline=context.clock() + 1.0,
        goal=ComputeGoal(steps=1),
    )
    with pytest.raises(RuntimeError, match="not acquired"):
        spec_failure._acquired_client(activation)


@pytest.mark.asyncio
async def test_cleanup_verification_races_with_cancel_reply_and_deadline() -> None:
    """Reused waits, appended probes, and cancel replies converge within one absolute budget."""
    context = _context()
    cancel_gate = asyncio.Event()
    attempts = 0

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        return Outcome.succeeded(ComputeResult(done=11))

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        await cancel_gate.wait()
        return _accepted_reply()

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    racing_client = FakeClient(handles=[handle])
    racing_node = _node(
        context,
        client_factory=cast(Any, lambda: racing_client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.5,
    )
    assert _tick(racing_node) is Status.RUNNING
    await _wait_completion(racing_node)
    assert _tick(racing_node) is Status.FAILURE
    assert handle.result_calls == 2
    assert handle.cancel_calls == 1
    assert racing_client.is_closed
    assert context.scope.cleanup_failure_reason is None

    context2 = _context(cleanup_timeout_s=0.04)
    probe_gate = asyncio.Event()
    probe_attempts = 0

    async def probe_result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal probe_attempts
        probe_attempts += 1
        if probe_attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        await probe_gate.wait()
        return Outcome.succeeded(ComputeResult(done=12))

    async def cancel_unknown(_timeout: float) -> action_pb2.CancelReply:
        return action_pb2.CancelReply(
            decision=action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
            reason="UNKNOWN_GOAL",
        )

    probe_handle = FakeHandle(
        result_handler=probe_result,
        cancel_handler=cancel_unknown,
    )
    probe_client = FakeClient(handles=[probe_handle])
    probe_node = _node(
        context2,
        client_factory=cast(Any, lambda: probe_client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.04,
    )
    assert _tick(probe_node) is Status.RUNNING
    await _wait_completion(probe_node)
    assert _tick(probe_node) is Status.FAILURE
    assert probe_handle.result_calls == 2
    assert probe_handle.cancel_calls == 1
    assert probe_client.is_closed
    assert context2.scope.cleanup_failure_reason is None

    context3 = _context()
    unknown_attempts = 0
    unknown_error = ActionUnknownGoalError(
        error_pb2.Error(
            code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
            reason="UNKNOWN_GOAL",
            message="gone",
        )
    )

    async def unknown_probe(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal unknown_attempts
        unknown_attempts += 1
        if unknown_attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        raise unknown_error

    async def cancel_accepted(_timeout: float) -> action_pb2.CancelReply:
        return _accepted_reply()

    unknown_handle = FakeHandle(
        result_handler=unknown_probe,
        cancel_handler=cancel_accepted,
    )
    unknown_client = FakeClient(handles=[unknown_handle])
    unknown_node = _node(
        context3,
        client_factory=cast(Any, lambda: unknown_client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.5,
    )
    assert _tick(unknown_node) is Status.RUNNING
    await _wait_completion(unknown_node)
    assert _tick(unknown_node) is Status.FAILURE
    assert unknown_handle.result_calls == 2
    assert unknown_handle.cancel_calls == 1
    assert context3.scope.cleanup_failure_reason is None

    context4 = _context(cleanup_timeout_s=0.04)
    slow_attempts = 0
    slow_probe_gate = asyncio.Event()

    async def slow_result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal slow_attempts
        slow_attempts += 1
        if slow_attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        await slow_probe_gate.wait()
        return Outcome.succeeded(ComputeResult(done=13))

    slow_handle = FakeHandle(result_handler=slow_result)
    slow_client = FakeClient(handles=[slow_handle])
    slow_node = _node(
        context4,
        client_factory=cast(Any, lambda: slow_client),
        result_timeout_s=0.1,
        cleanup_timeout_s=0.04,
    )
    assert _tick(slow_node) is Status.RUNNING
    await _wait_completion(slow_node)
    assert _tick(slow_node) is Status.FAILURE
    assert slow_handle.result_calls == 2
    assert slow_client.is_closed
    assert context4.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"

    context5 = _context(cleanup_timeout_s=0.04)
    stop_result_gate = asyncio.Event()
    stop_cancel_gate = asyncio.Event()

    async def stop_result(_timeout: float) -> Outcome[ComputeResult]:
        await stop_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=14))

    async def stop_cancel(_timeout: float) -> action_pb2.CancelReply:
        await stop_cancel_gate.wait()
        return _accepted_reply()

    stop_handle = FakeHandle(
        result_handler=stop_result,
        cancel_handler=stop_cancel,
    )
    stop_client = FakeClient(handles=[stop_handle])
    stop_node = _node(
        context5,
        client_factory=cast(Any, lambda: stop_client),
        result_timeout_s=10.0,
        cleanup_timeout_s=0.04,
    )
    assert _tick(stop_node) is Status.RUNNING
    await asyncio.wait_for(stop_handle.result_entered.wait(), timeout=1.0)
    stop_node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            context5.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
            and context5.scope.pending_task_count == 0
        )
    )
    assert stop_handle.cancel_calls == 1


@pytest.mark.asyncio
async def test_cleanup_cancel_exceptions_and_cancelled_cancel_task() -> None:
    """Cancel RPC failures are recorded without turning a later terminal result into success."""
    context = _context()
    result_gate = asyncio.Event()

    async def held_result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        return Outcome.canceled("UPSTREAM_CANCEL")

    async def unknown_cancel(_timeout: float) -> action_pb2.CancelReply:
        raise ActionUnknownGoalError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
                reason="UNKNOWN_GOAL",
                message="gone",
            )
        )

    unknown_handle = FakeHandle(
        result_handler=held_result,
        cancel_handler=unknown_cancel,
    )
    unknown_client = FakeClient(handles=[unknown_handle])
    unknown_node = _node(
        context,
        client_factory=cast(Any, lambda: unknown_client),
        result_timeout_s=10.0,
        cleanup_timeout_s=0.5,
    )
    assert _tick(unknown_node) is Status.RUNNING
    await asyncio.wait_for(unknown_handle.result_entered.wait(), timeout=1.0)
    unknown_node.stop(Status.INVALID)
    await _wait_until(lambda: unknown_client.is_closed and context.scope.pending_task_count == 0)
    assert unknown_handle.cancel_calls == 1
    assert context.scope.cleanup_failure_reason is None

    context2 = _context()
    runtime_result_gate = asyncio.Event()

    async def runtime_result(_timeout: float) -> Outcome[ComputeResult]:
        await runtime_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=2))

    async def runtime_cancel(_timeout: float) -> action_pb2.CancelReply:
        raise RuntimeError("cancel transport failed")

    runtime_handle = FakeHandle(
        result_handler=runtime_result,
        cancel_handler=runtime_cancel,
    )
    runtime_client = FakeClient(handles=[runtime_handle])
    runtime_node = _node(
        context2,
        client_factory=cast(Any, lambda: runtime_client),
        result_timeout_s=10.0,
        cleanup_timeout_s=0.5,
    )
    assert _tick(runtime_node) is Status.RUNNING
    await asyncio.wait_for(runtime_handle.result_entered.wait(), timeout=1.0)
    runtime_node.stop(Status.INVALID)
    await asyncio.wait_for(runtime_handle.cancel_entered.wait(), timeout=1.0)
    runtime_result_gate.set()
    await _wait_until(lambda: runtime_client.is_closed and context2.scope.pending_task_count == 0)
    assert runtime_handle.cancel_calls == 1
    assert context2.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_cleanup_failure_paths_mark_scope_and_keep_bounded() -> None:
    """Local close errors and unexpected cleanup errors become explicit incomplete cleanup."""
    context = _context(cleanup_timeout_s=0.3)
    close_client = FakeClient(
        matching=False,
        close_error=RuntimeError("close failed"),
    )
    close_node = _node(
        context,
        client_factory=cast(Any, lambda: close_client),
        readiness_poll_s=0.01,
    )
    assert _tick(close_node) is Status.RUNNING
    await _wait_until(
        lambda: close_node._activation is not None and close_node._activation.client is not None
    )
    close_node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
            and context.scope.pending_task_count == 0
        )
    )

    context2 = _context(cleanup_timeout_s=0.3)
    accepted_close_client = FakeClient(
        close_error=RuntimeError("accepted close failed"),
    )

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        return Outcome.succeeded(ComputeResult(done=3))

    accepted_close_handle = FakeHandle(result_handler=result)
    accepted_close_client.handles.append(accepted_close_handle)
    accepted_node = _node(
        context2,
        client_factory=cast(Any, lambda: accepted_close_client),
        result_timeout_s=10.0,
    )
    assert _tick(accepted_node) is Status.RUNNING
    await asyncio.wait_for(accepted_close_handle.result_entered.wait(), timeout=1.0)
    accepted_node.stop(Status.INVALID)
    await _wait_until(
        lambda: (
            context2.scope.cleanup_failure_reason == "CLEANUP_FAILED"
            and context2.scope.pending_task_count == 0
        )
    )

    context3 = _context(cleanup_timeout_s=0.3)
    unexpected_client = FakeClient()
    unexpected_result_gate = asyncio.Event()

    async def unexpected_result(_timeout: float) -> Outcome[ComputeResult]:
        await unexpected_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=4))

    unexpected_handle = FakeHandle(result_handler=unexpected_result)
    unexpected_client.handles.append(unexpected_handle)
    unexpected_node = _node(
        context3,
        client_factory=cast(Any, lambda: unexpected_client),
        result_timeout_s=10.0,
    )
    assert _tick(unexpected_node) is Status.RUNNING
    await asyncio.wait_for(unexpected_handle.result_entered.wait(), timeout=1.0)

    async def broken_cancel(
        _handle: GoalHandle[ComputeGoal, ComputeFeedback, ComputeResult],
        _timeout: float,
    ) -> bool:
        raise RuntimeError("unexpected cleanup failure")

    unexpected_node._cancel_once = cast(Any, broken_cancel)  # pyright: ignore[reportAttributeAccessIssue]
    unexpected_node.stop(Status.INVALID)
    await _wait_until(lambda: context3.scope.cleanup_failure_reason == "CLEANUP_FAILED")
    await _wait_until(lambda: unexpected_client.is_closed)
    assert unexpected_client.is_closed
    unexpected_result_gate.set()
    await _wait_until(lambda: context3.scope.pending_task_count == 0)


@pytest.mark.asyncio
async def test_natural_cleanup_interrupted_by_root_stop_caps_without_duplicate_cleanup() -> None:
    """An existing failure cleanup is reused when a stop arrives during that cleanup."""
    context = _context()
    cancel_gate = asyncio.Event()
    probe_gate = asyncio.Event()
    attempts = 0

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ActionResultTimeoutError(reason="TIMEOUT")
        await probe_gate.wait()
        return Outcome.succeeded(ComputeResult(done=5))

    async def cancel(_timeout: float) -> action_pb2.CancelReply:
        await cancel_gate.wait()
        return _accepted_reply()

    handle = FakeHandle(
        result_handler=result,
        cancel_handler=cancel,
    )
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=0.1,
        cleanup_timeout_s=1.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.cancel_entered.wait(), timeout=1.0)
    activation = node._activation
    assert activation is not None
    assert activation.cleanup_task is not None
    node.stop(Status.INVALID)
    cancel_gate.set()
    probe_gate.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert activation.completion is None


@pytest.mark.asyncio
async def test_close_task_reuse_sync_close_and_wait_helper_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owned close idempotence and zero-budget helper branches are explicitly exercised."""
    context = _context(cleanup_timeout_s=0.05)
    now = context.clock()
    node = _node(context, client=FakeClient())

    done_task = asyncio.create_task(asyncio.sleep(0))
    await done_task
    assert await node._wait_task_until(done_task, now)
    pending_task = asyncio.create_task(asyncio.sleep(10))
    try:
        assert not await node._wait_task_until(pending_task, now)
        set_event = asyncio.Event()
        set_event.set()
        assert await node._wait_event_until(set_event, now)
        assert not await node._wait_event_until(asyncio.Event(), now)
        assert not await node._wait_event_until(
            asyncio.Event(),
            context.clock() + 0.01,
        )
        assert await node._wait_tasks_until(set(), now) == set()
        assert await node._wait_tasks_until({pending_task}, now) == set()
        node._cancel_local_task(None)
        node._cancel_local_task(done_task)
        node._cancel_local_task(pending_task)
        with pytest.raises(asyncio.CancelledError):
            await pending_task
    finally:
        if not pending_task.done():
            pending_task.cancel()
            await asyncio.gather(pending_task, return_exceptions=True)

    assert node._remote_deadline(now) == now
    assert node._cleanup_call_timeout(now) == 0.0

    activation = _new_activation(node)
    sync_closed = False

    def sync_close() -> None:
        nonlocal sync_closed
        sync_closed = True

    activation.close_client = sync_close
    first_close = node._ensure_close_task(activation)
    second_close = node._ensure_close_task(activation)
    assert first_close is second_close
    assert first_close is not None
    await first_close
    assert sync_closed

    canceled_activation = _new_activation(node)

    async def cancel_immediately() -> None:
        raise asyncio.CancelledError

    canceled_activation.close_client = cancel_immediately
    assert not await node._close_owned_until(
        canceled_activation,
        context.clock() + 1.0,
    )

    activation.terminal_outcome = Outcome.succeeded(ComputeResult(done=1))
    assert node._terminal_known(activation)

    stopping_activation = _new_activation(node)
    stopping_activation.stopping = True
    await node._finish_local(
        stopping_activation,
        Status.FAILURE,
        "DISARMED",
    )
    assert stopping_activation.completion is None

    output_context = _context()
    output_node = _node(
        output_context,
        client=FakeClient(),
        result_key="result",
    )
    output_activation = _new_activation(output_node)
    output_activation.scope.stop()
    await output_node._finish_from_outcome(
        output_activation,
        Outcome.succeeded(ComputeResult(done=9)),
    )
    assert output_activation.completion is None

    write_error_context = _context()
    write_error_node = _node(
        write_error_context,
        client=FakeClient(),
        result_key="result",
    )
    write_activation = _new_activation(write_error_node)

    def fail_set(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("board failed")

    monkeypatch.setattr(write_error_context.blackboard, "set", fail_set)
    await write_error_node._finish_from_outcome(
        write_activation,
        Outcome.aborted("DEVICE", ComputeResult(done=1)),
    )
    assert write_activation.completion is Status.FAILURE
    assert write_activation.failure_reason == "RESULT_OUTPUT_ERROR"


@pytest.mark.asyncio
async def test_update_handles_externally_term_cancelled_work_and_defensive_paths() -> None:
    """Externally cancelled work and cleanup states converge without dispatching new work."""
    context = _context()
    client = FakeClient()
    node = _node(context, client=client)
    assert _tick(node) is Status.RUNNING
    activation = node._activation
    assert activation is not None
    work_task = activation.work_task
    assert work_task is not None
    work_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work_task
    assert node.update() is Status.FAILURE
    assert node.last_failure_reason == "EXECUTION_ERROR"

    context2 = _context()
    node2 = _node(context2, client=FakeClient())
    assert _tick(node2) is Status.RUNNING
    activation2 = node2._activation
    assert activation2 is not None
    work2 = activation2.work_task
    assert work2 is not None
    work2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work2
    activation2.stopping = True
    assert _tick(node2) is Status.RUNNING
    cleanup_gate = asyncio.Event()

    async def wait_for_cleanup_gate() -> None:
        await cleanup_gate.wait()

    pending_cleanup = asyncio.create_task(wait_for_cleanup_gate())
    activation2.cleanup_task = pending_cleanup
    assert _tick(node2) is Status.RUNNING
    pending_cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending_cleanup
    activation2.cleanup_incomplete = True
    activation2.failure_reason = "CLEANUP_BLOCKED"
    assert _tick(node2) is Status.FAILURE
    assert node2.last_failure_reason == "CLEANUP_BLOCKED"

    context3 = _context()
    node3 = _node(context3, client=FakeClient())
    assert _tick(node3) is Status.RUNNING
    activation3 = node3._activation
    assert activation3 is not None
    activation3.interrupted = True
    activation3.local_finalizing = False
    activation3.cleanup_task = None
    node3.terminate(Status.INVALID)
    await _wait_until(lambda: context3.scope.pending_task_count == 0)


@pytest.mark.asyncio
async def test_close_hook_absence_and_result_base_exception_branches() -> None:
    """Clients without close and non-Exception result failures remain explicit and isolated."""

    class NoCloseClient:
        is_matching = True

        async def send_goal(
            self,
            _goal: ComputeGoal,
            *,
            feedback: Callable[[ComputeFeedback], None] | None = None,
            timeout: float,
        ) -> FakeHandle:
            _ = feedback, timeout
            return FakeHandle(accepted=False, reason="NO_CLOSE_REJECTED")

    context = _context()
    no_close_node = _node(
        context,
        client_factory=cast(Any, lambda: NoCloseClient()),
    )
    assert _tick(no_close_node) is Status.RUNNING
    await _wait_completion(no_close_node)
    assert _tick(no_close_node) is Status.FAILURE
    assert no_close_node.last_failure_reason == "NO_CLOSE_REJECTED"

    context_close = _context()
    failed_close = FakeClient(
        send_error=SubmissionUnknown(reason="NO_RESPONSE"),
        close_error=RuntimeError("close failed after failure"),
    )
    failed_close_node = _node(
        context_close,
        client_factory=cast(Any, lambda: failed_close),
    )
    assert _tick(failed_close_node) is Status.RUNNING
    await _wait_completion(failed_close_node)
    assert _tick(failed_close_node) is Status.FAILURE
    assert context_close.scope.cleanup_failure_reason == "CLEANUP_FAILED"

    class WeirdBaseException(BaseException):
        pass

    context2 = _context()

    async def base_failure(_timeout: float) -> Outcome[ComputeResult]:
        raise WeirdBaseException("base")

    base_client = FakeClient(handles=[FakeHandle(result_handler=base_failure)])
    base_node = _node(context2, client=base_client)
    assert _tick(base_node) is Status.RUNNING
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    activation = base_node._activation
    assert activation is not None
    work_task = activation.work_task
    assert work_task is not None
    with pytest.raises(WeirdBaseException):
        await work_task

    context3 = _context()
    sleep_failure = RuntimeError("sleep failed")

    async def broken_sleep(_delay: float) -> None:
        raise sleep_failure

    matching_wait_client = FakeClient(matching=False)
    matching_wait_node = _node(
        context3,
        client_factory=cast(Any, lambda: matching_wait_client),
        sleep=broken_sleep,
    )
    assert _tick(matching_wait_node) is Status.RUNNING
    await _wait_completion(matching_wait_node)
    assert _tick(matching_wait_node) is Status.FAILURE
    assert matching_wait_node.last_failure_reason == "EXECUTION_ERROR:RuntimeError"


@pytest.mark.asyncio
async def test_wait_for_ready_dispatch_closed_after_recheck_and_early_stop_helper() -> None:
    """A final readiness check sees a stop that arrives after client acquisition."""
    context = _context()
    calls = 0

    def stop_after_two_checks() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 3

    context._external_stop_requested = stop_after_two_checks  # pyright: ignore[reportPrivateUsage]
    client = FakeClient()
    node = _node(
        context,
        client=client,
        submit_timeout_s=1.0,
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: context.scope.pending_task_count == 0)
    assert client.send_calls == 0
    node.stop(Status.INVALID)
    await _wait_until(lambda: context.scope.pending_task_count == 0)

    context2 = _context()
    helper_client = FakeClient()
    helper_node = _node(context2, client=helper_client)
    assert _tick(helper_node) is Status.RUNNING
    activation = helper_node._activation
    assert activation is not None
    activation.stop_event.set()
    assert await helper_node._wait_for_stop_or_sleep(activation, 1.0) is True
    helper_node.stop(Status.INVALID)
    await _wait_until(lambda: context2.scope.pending_task_count == 0)


@pytest.mark.asyncio
async def test_result_exception_after_stop_and_feedback_stop_race() -> None:
    """Completed waits after a stop never start recovery or publish output."""
    context = _context()
    result_gate = asyncio.Event()

    async def failing_result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        raise ActionResultTimeoutError(reason="LATE_TIMEOUT")

    handle = FakeHandle(result_handler=failing_result)
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
        cleanup_timeout_s=1.0,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    node.stop(Status.INVALID)
    result_gate.set()
    await _wait_until(lambda: client.is_closed and context.scope.pending_task_count == 0)
    assert handle.result_calls == 2
    assert handle.cancel_calls == 1

    context2 = _context()
    feedback_result_gate = asyncio.Event()

    async def feedback_result(_timeout: float) -> Outcome[ComputeResult]:
        await feedback_result_gate.wait()
        return Outcome.succeeded(ComputeResult(done=1))

    feedback_handle = FakeHandle(result_handler=feedback_result)
    feedback_client = FakeClient(handles=[feedback_handle])
    feedback_node = _node(
        context2,
        client_factory=cast(Any, lambda: feedback_client),
        feedback_key="feedback",
        result_timeout_s=10.0,
        cleanup_timeout_s=1.0,
    )
    assert _tick(feedback_node) is Status.RUNNING
    await asyncio.wait_for(feedback_handle.result_entered.wait(), timeout=1.0)
    feedback_client.emit_feedback(ComputeResult(done=1))
    feedback_node.stop(Status.INVALID)
    await asyncio.wait_for(feedback_handle.cancel_entered.wait(), timeout=1.0)
    feedback_result_gate.set()
    await _wait_until(lambda: feedback_client.is_closed and context2.scope.pending_task_count == 0)
    assert not context2.blackboard.exists("feedback")


@pytest.mark.asyncio
async def test_past_cleanup_deadline_skips_cancel_and_verification() -> None:
    """An already-expired absolute deadline starts no further cancel or verification RPCs."""
    context = _context(cleanup_timeout_s=0.5)
    result_gate = asyncio.Event()

    async def result(_timeout: float) -> Outcome[ComputeResult]:
        await result_gate.wait()
        raise ActionResultTimeoutError(reason="TIMEOUT")

    handle = FakeHandle(result_handler=result)
    client = FakeClient(handles=[handle])
    node = _node(
        context,
        client_factory=cast(Any, lambda: client),
        result_timeout_s=10.0,
        cleanup_timeout_s=0.5,
    )
    assert _tick(node) is Status.RUNNING
    await asyncio.wait_for(handle.result_entered.wait(), timeout=1.0)
    activation = node._activation
    assert activation is not None
    activation.scope.set_cleanup_deadline(context.clock() - 1.0)
    result_gate.set()
    await _wait_completion(node)
    assert _tick(node) is Status.FAILURE
    assert handle.result_calls == 1
    assert handle.cancel_calls == 0
    assert context.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"


@pytest.mark.asyncio
async def test_private_cancel_and_result_task_consumers() -> None:
    """Cancellation and malformed result tasks remain isolated at their public boundary helpers."""
    context = _context()
    node = _node(context, client=FakeClient())
    activation = _new_activation(node)

    async def pending_bool() -> bool:
        await asyncio.Event().wait()
        return False

    pending = asyncio.create_task(pending_bool())
    assert node._cancel_unknown(pending) is False
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    async def canceled() -> Outcome[ComputeResult]:
        await asyncio.Event().wait()
        return Outcome.succeeded(ComputeResult(done=1))

    canceled_task = asyncio.create_task(canceled())
    canceled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await canceled_task
    assert node._consume_result_task(activation, canceled_task) is False

    class ResultBaseError(BaseException):
        pass

    async def base_error() -> Outcome[ComputeResult]:
        raise ResultBaseError

    base_task = asyncio.create_task(base_error())
    with pytest.raises(ResultBaseError):
        await base_task
    with pytest.raises(ResultBaseError):
        node._consume_result_task(activation, base_task)

    async def invalid_outcome() -> Outcome[ComputeResult]:
        return cast(Outcome[ComputeResult], cast(Any, object()))

    invalid_task = asyncio.create_task(invalid_outcome())
    await invalid_task
    assert node._consume_result_task(activation, invalid_task) is False
    assert isinstance(activation.result_error, TypeError)

    async def nonterminal_outcome() -> Outcome[ComputeResult]:
        return Outcome(
            status=action_pb2.GOAL_STATUS_EXECUTING,
            result=ComputeResult(done=1),
        )

    nonterminal_task = asyncio.create_task(nonterminal_outcome())
    await nonterminal_task
    assert node._consume_result_task(activation, nonterminal_task) is False
    assert isinstance(activation.result_error, ActionProtocolError)

    with pytest.raises(RuntimeError, match="without a GoalHandle"):
        await node._query_result_once(activation, 1.0)


def _new_activation(
    node: ActionNode[ComputeGoal, ComputeFeedback, ComputeResult],
) -> _Activation[ComputeGoal, ComputeFeedback, ComputeResult]:
    scope = node._context.scope.create_child()
    op = scope.open_operation(label="direct")
    return _Activation(
        generation=node._next_generation + 1,
        scope=scope,
        operation=op,
        deadline=node._context.clock() + 1.0,
        goal=ComputeGoal(steps=1),
    )
