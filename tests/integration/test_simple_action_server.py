"""Integration coverage for ActionClient with the platform SimpleActionServer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    GoalContext,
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
    """Build a client-only Zenoh configuration connected to the isolated Router."""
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
async def test_simple_action_server_preemption_round_trip(
    isolated_router: RouterEndpoint,
) -> None:
    """ActionClient sees the same protocol while SimpleActionServer serializes execute."""
    entered = asyncio.Event()
    release = asyncio.Event()
    peak = 0
    active = 0
    events: list[str] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal active, peak
        label = chr(ord("A") + context.goal.steps - 1)
        active += 1
        peak = max(peak, active)
        events.append(f"enter:{label}")
        try:
            if context.goal.steps == 1:
                entered.set()
                await release.wait()
                assert context.stop_reason == "PREEMPT"
                return Outcome.aborted("PREEMPTED")
            return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
        finally:
            active -= 1
            events.append(f"exit:{label}")

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("simple-server", server_session) as server_node,
        Node("simple-client", client_session) as client_node,
    ):
        server: SimpleActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = SimpleActionServer(
            server_node,
            uid="test/simple/integration",
            spec=COMPUTE_SPEC,
            execute=execute,
            allow_preempt=lambda _current, _incoming: True,
            handoff_timeout_s=2.0,
        )
        client: ActionClient[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = client_node.create_action_client(
            "test/simple/integration",
            COMPUTE_SPEC,
        )
        await _wait_until(lambda: client.is_matching)

        first = await client.send_goal(compute_pb2.ComputeGoal(steps=1), timeout=3.0)
        assert first.accepted
        await asyncio.wait_for(entered.wait(), timeout=1.0)

        second = await client.send_goal(compute_pb2.ComputeGoal(steps=2), timeout=3.0)
        assert second.accepted
        assert server.goal_status(second.goal_id) == action_pb2.GOAL_STATUS_ACCEPTED

        release.set()
        first_outcome = await first.result(timeout=3.0)
        second_outcome = await second.result(timeout=3.0)
        assert first_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert first_outcome.reason == "PREEMPTED"
        assert first_outcome.stop_reason == "PREEMPT"
        assert second_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert second_outcome.result == compute_pb2.ComputeResult(done=2)
        assert events == ["enter:A", "exit:A", "enter:B", "exit:B"]
        assert peak == 1
        await server.close()
