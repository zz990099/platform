"""I04 integration coverage for ordinary and simple ActionServer behavior."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    ActionClient,
    ActionServer,
    ActionSpec,
    GoalContext,
    GoalHandle,
    Node,
    Outcome,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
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

type ComputeContext = GoalContext[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
]
type ComputeOutcome = Outcome[compute_pb2.ComputeResult]


def _client_config(endpoint: str) -> zenoh.Config:
    """Build a client-only Zenoh configuration connected to the test Router."""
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
) -> AsyncGenerator[tuple[zenoh.Session, zenoh.Session]]:
    """Open independent server and client Sessions on the isolated Router."""
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        yield server_session, client_session
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    """Wait for a client matching state without assuming a fixed delay."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_i04_plain_action_server_runs_goals_concurrently_and_deduplicates(
    isolated_router: RouterEndpoint,
) -> None:
    """I04: ordinary Server overlaps distinct Goals and executes same-ID duplicates once."""
    entered: dict[int, asyncio.Event] = {
        1: asyncio.Event(),
        2: asyncio.Event(),
    }
    release = asyncio.Event()
    execution_counts: dict[int, int] = {}
    active = 0
    peak = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal active, peak
        steps = context.goal.steps
        active += 1
        peak = max(peak, active)
        execution_counts[steps] = execution_counts.get(steps, 0) + 1
        try:
            gate = entered.get(steps)
            if gate is not None:
                gate.set()
                await release.wait()
            return Outcome.succeeded(compute_pb2.ComputeResult(done=steps))
        finally:
            active -= 1

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("i04-plain-server", server_session) as server_node,
        Node("i04-plain-client", client_session) as client_node,
    ):
        server: ActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = server_node.create_action_server(
            "test/i04/plain",
            COMPUTE_SPEC,
            on_submit=lambda goal: goal.steps > 0,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=16,
            result_timeout=60.0,
        )

        duplicate_id = uuid4()
        first_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=3),
        )
        second_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=3),
        )
        conflicting_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=4),
        )
        assert first_duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert second_duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert second_duplicate.reason == "DUPLICATE"
        assert conflicting_duplicate.decision == action_pb2.SUBMIT_DECISION_GOAL_CONFLICT
        assert conflicting_duplicate.reason == "PAYLOAD_MISMATCH"
        duplicate_result = await server.wait_for_result(duplicate_id)
        assert duplicate_result is not None
        assert duplicate_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert execution_counts.get(3) == 1
        assert execution_counts.get(4, 0) == 0

        client: ActionClient[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = client_node.create_action_client("test/i04/plain", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        first = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=3.0,
        )
        second = await client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=3.0,
        )
        assert first.accepted
        assert second.accepted
        await asyncio.wait_for(
            asyncio.gather(entered[1].wait(), entered[2].wait()),
            timeout=3.0,
        )
        assert peak == 2
        assert server.unfinished_goal_count == 2

        release.set()
        first_outcome, second_outcome = await asyncio.gather(
            first.result(timeout=3.0),
            second.result(timeout=3.0),
        )
        assert first_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert first_outcome.result == compute_pb2.ComputeResult(done=1)
        assert second_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert second_outcome.result == compute_pb2.ComputeResult(done=2)
        assert execution_counts == {1: 1, 2: 1, 3: 1}
        assert peak == 2


@pytest.mark.asyncio
async def test_i04_simple_action_server_serializes_bounded_queue_and_deduplicates(
    isolated_router: RouterEndpoint,
) -> None:
    """I04: SimpleActionServer keeps one execution, one pending, and bounded records."""
    entered_first = asyncio.Event()
    stop_observed = asyncio.Event()
    release_first = asyncio.Event()
    execution_order: list[int] = []
    active = 0
    peak = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal active, peak
        steps = context.goal.steps
        active += 1
        peak = max(peak, active)
        execution_order.append(steps)
        try:
            if steps == 1:
                entered_first.set()
                for _attempt in range(500):
                    if context.stop_requested:
                        stop_observed.set()
                        break
                    await asyncio.sleep(0.01)
                else:
                    return Outcome.aborted("STOP_TIMEOUT")
                await release_first.wait()
                return Outcome.aborted(
                    "PREEMPTED",
                    stop_reason=context.stop_reason,
                )
            return Outcome.succeeded(compute_pb2.ComputeResult(done=steps))
        finally:
            active -= 1

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("i04-simple-server", server_session) as server_node,
        Node("i04-simple-client", client_session) as client_node,
    ):
        server: SimpleActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = SimpleActionServer(
            server_node,
            uid="test/i04/simple",
            spec=COMPUTE_SPEC,
            execute=execute,
            allow_preempt=lambda _current, _incoming: True,
            handoff_timeout_s=2.0,
            max_goals=8,
            result_timeout=60.0,
        )

        duplicate_id = uuid4()
        first_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=4),
        )
        second_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=4),
        )
        conflicting_duplicate = server.submit_goal(
            duplicate_id,
            compute_pb2.ComputeGoal(steps=5),
        )
        assert first_duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert second_duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert second_duplicate.reason == "DUPLICATE"
        assert conflicting_duplicate.decision == action_pb2.SUBMIT_DECISION_GOAL_CONFLICT
        duplicate_result = await server.wait_for_result(duplicate_id)
        assert duplicate_result is not None
        assert duplicate_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert execution_order == [4]

        client: ActionClient[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = client_node.create_action_client("test/i04/simple", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        first = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=3.0,
        )
        assert first.accepted
        await asyncio.wait_for(entered_first.wait(), timeout=3.0)

        accepted_handles: list[
            GoalHandle[
                compute_pb2.ComputeGoal,
                compute_pb2.ComputeFeedback,
                compute_pb2.ComputeResult,
            ]
        ] = []
        busy_count = 0
        for _index in range(20):
            handle = await client.send_goal(
                compute_pb2.ComputeGoal(steps=2),
                timeout=3.0,
            )
            if handle.accepted:
                accepted_handles.append(handle)
            else:
                assert handle.decision == action_pb2.SUBMIT_DECISION_BUSY
                busy_count += 1

        assert busy_count > 0
        assert accepted_handles
        assert server.goal_count <= server.max_goals
        assert server.goal_count == server.max_goals
        assert server.unfinished_goal_count == 2
        await asyncio.wait_for(stop_observed.wait(), timeout=3.0)
        assert peak == 1

        latest = accepted_handles[-1]
        assert server.goal_status(latest.goal_id) == action_pb2.GOAL_STATUS_ACCEPTED

        for handle in accepted_handles[:-1]:
            superseded = await handle.result(timeout=3.0)
            assert superseded.status == action_pb2.GOAL_STATUS_ABORTED
            assert superseded.reason == "SUPERSEDED"

        release_first.set()
        first_outcome, latest_outcome = await asyncio.gather(
            first.result(timeout=3.0),
            latest.result(timeout=3.0),
        )
        assert first_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert first_outcome.reason == "PREEMPTED"
        assert first_outcome.stop_reason == "PREEMPT"
        assert latest_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert latest_outcome.result == compute_pb2.ComputeResult(done=2)
        assert execution_order == [4, 1, 2]
        assert peak == 1
