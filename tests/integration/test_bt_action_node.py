"""Real SDK and Router coverage for ActionNode ownership and result-wait capacity."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import py_trees
import pytest
import zenoh
from google.protobuf import message

from command_platform.examples.v1 import compute_pb2
from command_platform_behavior_tree import (
    ActionNode,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
)
from command_platform_sdk import (
    ActionClient,
    ActionResultTimeoutError,
    ActionServer,
    ActionServerError,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    SubmissionUnknown,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    COMPUTE_METHOD,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)

type ComputeContext = GoalContext[compute_pb2.ComputeGoal, compute_pb2.ComputeFeedback]
type ComputeOutcome = Outcome[compute_pb2.ComputeResult]


class RecordingNode(Node):
    """Node retaining its real ActionClient instances for route-reclamation assertions."""

    def __init__(self, name: str, session: zenoh.Session) -> None:
        super().__init__(name, session)
        self.action_clients: list[ActionClient[Any, Any, Any]] = []

    def create_action_client[
        GoalT: message.Message,
        FeedbackT: message.Message,
        ResultT: message.Message,
    ](
        self,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
    ) -> ActionClient[GoalT, FeedbackT, ResultT]:
        client = super().create_action_client(uid, spec)
        self.action_clients.append(cast(ActionClient[Any, Any, Any], client))
        return client


class UnknownSubmissionClient:
    """Borrowed side-effect-free client whose sole submission answer is hidden."""

    def __init__(self) -> None:
        self.send_calls = 0

    @property
    def is_matching(self) -> bool:
        return True

    async def send_goal(
        self,
        goal: compute_pb2.ComputeGoal,
        *,
        feedback: Callable[[compute_pb2.ComputeFeedback], None] | None = None,
        timeout: float,
    ) -> Any:
        _ = goal, feedback, timeout
        self.send_calls += 1
        raise SubmissionUnknown(reason="NO_RESPONSE")


class WaitingClient:
    """Side-effect-free client that records when readiness was first observed."""

    def __init__(self) -> None:
        self.readiness_checked = asyncio.Event()
        self.send_calls = 0

    @property
    def is_matching(self) -> bool:
        self.readiness_checked.set()
        return False

    async def send_goal(
        self,
        goal: compute_pb2.ComputeGoal,
        *,
        feedback: Callable[[compute_pb2.ComputeFeedback], None] | None = None,
        timeout: float,
    ) -> Any:
        _ = goal, feedback, timeout
        self.send_calls += 1
        raise AssertionError("stopped waiting client must never submit")


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


@asynccontextmanager
async def _sessions(
    endpoint: str,
    count: int,
) -> AsyncGenerator[tuple[zenoh.Session, ...], None]:
    sessions: list[zenoh.Session] = []
    try:
        for _index in range(count):
            sessions.append(await open_session(_client_config(endpoint)))
        yield tuple(sessions)
    finally:
        for session in reversed(sessions):
            session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_action_node_closes_short_lived_node_and_root_aborts_unresolved_cleanup(
    isolated_router: RouterEndpoint,
) -> None:
    """A denied cancel cannot produce CANCELED; local Route ownership still returns to zero."""
    hold_entered = asyncio.Event()
    hold_release = asyncio.Event()
    upstream_entries: list[int] = []

    async def upstream_execute(context: ComputeContext) -> ComputeOutcome:
        steps = context.goal.steps
        upstream_entries.append(steps)
        if steps == 1:
            hold_entered.set()
            await hold_release.wait()
        return Outcome.succeeded(compute_pb2.ComputeResult(done=steps))

    created_nodes: list[RecordingNode] = []
    root_node: list[Node] = []

    async def on_goal(
        execution: ExecutionContext,
        goal: compute_pb2.ComputeGoal,
    ) -> None:
        def make_node(
            name: str,
            spec: ActionSpec[
                compute_pb2.ComputeGoal,
                compute_pb2.ComputeFeedback,
                compute_pb2.ComputeResult,
            ],
        ) -> Node:
            _ = spec
            node = RecordingNode(name, root_node[0].session)
            created_nodes.append(node)
            return node

        action = ActionNode(
            "Navigate",
            context=execution,
            spec=COMPUTE_SPEC,
            action_uid="bt/action/child",
            goal=lambda _context: compute_pb2.ComputeGoal(steps=goal.steps),
            node_factory=make_node,
            submit_timeout_s=1.0,
            result_timeout_s=0.15,
            cleanup_timeout_s=0.25,
            readiness_poll_s=0.01,
        )
        execution.create_engine(
            lambda _context, _blackboard: py_trees.composites.Sequence(
                "root",
                memory=False,
                children=[action],
            )
        )

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> compute_pb2.ComputeResult:
        return compute_pb2.ComputeResult(done=1)

    async with (
        _sessions(isolated_router.endpoint, 3) as (
            upstream_session,
            root_session,
            caller_session,
        ),
        Node("bt-action-upstream", upstream_session) as upstream_node,
        Node("bt-action-root", root_session) as server_node,
        Node("bt-action-caller", caller_session) as caller_node,
    ):
        root_node.append(server_node)
        upstream: ActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = upstream_node.create_action_server(
            "bt/action/child",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: False,
            on_execute=upstream_execute,
            max_goals=8,
            result_timeout=30.0,
        )
        root_server: BtActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = BtActionServer(
            server_node,
            COMPUTE_SPEC,
            "bt/action/root",
            on_goal,
            on_completion,
            tick_period_ms=10,
            cleanup_timeout_s=1.0,
            result_timeout=30.0,
        )
        caller = caller_node.create_action_client("bt/action/root", COMPUTE_SPEC)
        await _wait_until(lambda: caller.is_matching)

        first_goal_id = uuid4()
        accepted = root_server.submit_goal(
            first_goal_id,
            compute_pb2.ComputeGoal(steps=1),
        )
        assert accepted.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        await asyncio.wait_for(hold_entered.wait(), timeout=2.0)
        first = await asyncio.wait_for(
            root_server.wait_for_result(first_goal_id),
            timeout=3.0,
        )
        assert first is not None
        assert first.status == action_pb2.GOAL_STATUS_ABORTED
        assert first.reason == "CLEANUP_TIMEOUT"
        assert len(created_nodes) == 1
        assert created_nodes[0].is_closed
        assert created_nodes[0].action_clients[0].active_route_count == 0
        assert created_nodes[0].action_clients[0].active_call_count == 0
        assert upstream.unfinished_goal_count == 1

        hold_release.set()
        await _wait_until(lambda: upstream.unfinished_goal_count == 0)
        second_goal_id = uuid4()
        accepted_second = root_server.submit_goal(
            second_goal_id,
            compute_pb2.ComputeGoal(steps=2),
        )
        assert accepted_second.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        second = await asyncio.wait_for(
            root_server.wait_for_result(second_goal_id),
            timeout=3.0,
        )
        assert second is not None
        assert second.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert len(created_nodes) == 2
        assert all(node.is_closed for node in created_nodes)
        assert all(
            client.active_route_count == 0
            for node in created_nodes
            for client in node.action_clients
        )
        assert upstream_entries == [1, 2]


@pytest.mark.asyncio
async def test_real_sdk_result_waiters_63_64_65_and_caller_route_recovery(
    isolated_router: RouterEndpoint,
) -> None:
    """The fixed SDK waiter capacity is enforced while closing one caller reclaims local routes."""
    entered = {1: asyncio.Event(), 2: asyncio.Event()}
    release = {1: asyncio.Event(), 2: asyncio.Event()}

    async def execute(context: ComputeContext) -> ComputeOutcome:
        steps = context.goal.steps
        if steps in entered:
            entered[steps].set()
            await release[steps].wait()
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")
        return Outcome.succeeded(compute_pb2.ComputeResult(done=steps))

    async with (
        _sessions(isolated_router.endpoint, 3) as (
            server_session,
            caller_session,
            observer_session,
        ),
        Node("bt-r3-server", server_session) as server_node,
        Node("bt-r3-caller", caller_session) as caller_node,
        Node("bt-r3-observer", observer_session) as observer_node,
    ):
        server: ActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = server_node.create_action_server(
            "bt/r3/action",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=8,
            result_timeout=30.0,
        )
        caller = caller_node.create_action_client("bt/r3/action", COMPUTE_SPEC)
        observer = observer_node.create_action_client("bt/r3/action", COMPUTE_SPEC)
        await _wait_until(lambda: caller.is_matching and observer.is_matching)

        terminal_handle = await caller.send_goal(
            compute_pb2.ComputeGoal(steps=99),
            timeout=2.0,
        )
        assert terminal_handle.accepted
        await _wait_until(
            lambda: server.goal_status(terminal_handle.goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED
        )

        handle = await caller.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        assert handle.accepted
        await asyncio.wait_for(entered[1].wait(), timeout=1.0)
        assert server.result_waiter_capacity == 64

        waiters = [asyncio.create_task(handle.result(timeout=8.0)) for _index in range(63)]
        await _wait_until(lambda: server.result_waiter_count == 63)
        waiters.append(asyncio.create_task(handle.result(timeout=8.0)))
        await _wait_until(lambda: server.result_waiter_count == 64)
        with pytest.raises(ActionServerError) as exhausted:
            await handle.result(timeout=1.0)
        assert exhausted.value.code == error_pb2.ERROR_CODE_BUSY
        assert exhausted.value.reason == "RESULT_WAITERS_EXHAUSTED"
        terminal_outcome = await terminal_handle.result(timeout=1.0)
        assert terminal_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert terminal_outcome.result == compute_pb2.ComputeResult(done=99)

        cancel_reply = await handle.cancel(timeout=1.0)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert server.goal_status(handle.goal_id) == action_pb2.GOAL_STATUS_CANCELING
        release[1].set()
        canceled = await asyncio.wait_for(asyncio.gather(*waiters), timeout=8.0)
        assert len(canceled) == 64
        assert all(outcome.status == action_pb2.GOAL_STATUS_CANCELED for outcome in canceled)
        await _wait_until(lambda: server.result_waiter_count == 0 and caller.active_call_count == 0)

        second = await caller.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        assert second.accepted
        await asyncio.wait_for(entered[2].wait(), timeout=1.0)
        assert caller.active_route_count == 1
        with pytest.raises(ActionResultTimeoutError):
            await second.result(timeout=0.05)
        assert caller.active_route_count == 1
        assert server.result_waiter_count == 1

        await caller_node.close()
        assert caller.active_route_count == 0
        assert caller.active_call_count == 0
        assert not caller_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        assert server.result_waiter_count == 1
        release[2].set()
        await _wait_until(lambda: server.result_waiter_count == 0)
        assert server.unfinished_goal_count == 0

        third = await observer.send_goal(
            compute_pb2.ComputeGoal(steps=3),
            timeout=2.0,
        )
        third_outcome = await third.result(timeout=2.0)
        assert third_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert third_outcome.result == compute_pb2.ComputeResult(done=3)
        assert server.result_waiter_count == 0


@pytest.mark.asyncio
async def test_bt_action_server_does_not_retry_submission_unknown(
    isolated_router: RouterEndpoint,
) -> None:
    """Q14 remains an ordinary node failure with one hidden submission and no server retry."""
    hidden_client = UnknownSubmissionClient()

    async def on_goal(
        execution: ExecutionContext,
        _goal: compute_pb2.ComputeGoal,
    ) -> None:
        action = ActionNode(
            "HiddenSubmit",
            context=execution,
            spec=COMPUTE_SPEC,
            action_uid="bt/no-retry/child",
            goal=compute_pb2.ComputeGoal(steps=1),
            client=cast(
                ActionClient[
                    compute_pb2.ComputeGoal,
                    compute_pb2.ComputeFeedback,
                    compute_pb2.ComputeResult,
                ],
                hidden_client,
            ),
        )
        execution.create_engine(
            lambda _context, _blackboard: py_trees.composites.Sequence(
                "root",
                memory=False,
                children=[action],
            )
        )

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> compute_pb2.ComputeResult:
        assert disposition is CompletionDisposition.FAILED
        return compute_pb2.ComputeResult(done=1)

    async with (
        _sessions(isolated_router.endpoint, 2) as (server_session, caller_session),
        Node("bt-no-retry-server", server_session) as server_node,
        Node("bt-no-retry-caller", caller_session) as caller_node,
    ):
        server = BtActionServer(
            server_node,
            COMPUTE_SPEC,
            "bt/no-retry/root",
            on_goal,
            on_completion,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
            result_timeout=30.0,
        )
        caller = caller_node.create_action_client("bt/no-retry/root", COMPUTE_SPEC)
        await _wait_until(lambda: caller.is_matching)
        handle = await caller.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        terminal = await handle.result(timeout=2.0)
        assert terminal.status == action_pb2.GOAL_STATUS_ABORTED
        assert terminal.reason == "EXECUTION_ERROR"
        assert terminal.result == compute_pb2.ComputeResult(done=1)
        assert hidden_client.send_calls == 1
        await asyncio.sleep(0.05)
        assert hidden_client.send_calls == 1
        assert server.unfinished_goal_count == 0
        assert server.result_waiter_count == 0


@pytest.mark.asyncio
async def test_root_cancel_before_ready_send_point_has_zero_downstream_calls(
    isolated_router: RouterEndpoint,
) -> None:
    """R1: an accepted root cancel closes dispatch before a waiting child can send."""
    waiting_client = WaitingClient()

    async def on_goal(
        execution: ExecutionContext,
        _goal: compute_pb2.ComputeGoal,
    ) -> None:
        action = ActionNode(
            "WaitingAction",
            context=execution,
            spec=COMPUTE_SPEC,
            action_uid="bt/r1/child",
            goal=compute_pb2.ComputeGoal(steps=1),
            client=cast(
                ActionClient[
                    compute_pb2.ComputeGoal,
                    compute_pb2.ComputeFeedback,
                    compute_pb2.ComputeResult,
                ],
                waiting_client,
            ),
            submit_timeout_s=5.0,
            readiness_poll_s=0.005,
        )
        execution.create_engine(
            lambda _context, _blackboard: py_trees.composites.Sequence(
                "root",
                memory=False,
                children=[action],
            )
        )

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> compute_pb2.ComputeResult:
        return compute_pb2.ComputeResult(done=1)

    async with (
        _sessions(isolated_router.endpoint, 2) as (server_session, caller_session),
        Node("bt-r1-server", server_session) as server_node,
        Node("bt-r1-caller", caller_session) as caller_node,
    ):
        server = BtActionServer(
            server_node,
            COMPUTE_SPEC,
            "bt/r1/root",
            on_goal,
            on_completion,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
            result_timeout=30.0,
        )
        caller = caller_node.create_action_client("bt/r1/root", COMPUTE_SPEC)
        await _wait_until(lambda: caller.is_matching)
        handle = await caller.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        assert handle.accepted
        await asyncio.wait_for(waiting_client.readiness_checked.wait(), timeout=2.0)
        cancel_reply = await handle.cancel(timeout=2.0)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        outcome = await handle.result(timeout=2.0)
        assert outcome.status == action_pb2.GOAL_STATUS_CANCELED
        assert waiting_client.send_calls == 0
        assert server.unfinished_goal_count == 0
