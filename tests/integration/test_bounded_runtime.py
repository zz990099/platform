"""R01 bounded-runtime coverage for Service, Action records, and result waiters."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2
from command_platform_sdk import (
    ActionClient,
    ActionServerError,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceRejectedError,
    ServiceSpec,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from tests.support.router import RouterEndpoint
from tests.support.synchronization import ManualClock

pytestmark = pytest.mark.integration

PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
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
) -> AsyncGenerator[tuple[zenoh.Session, zenoh.Session]]:
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        yield server_session, client_session
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_r01_saturated_service_action_and_result_waiters_keep_control_responsive(
    isolated_router: RouterEndpoint,
) -> None:
    """R01: bounded entries reject excess while existing cancel/result paths stay usable."""
    clock = ManualClock(20.0)
    service_entered = asyncio.Event()
    service_release = asyncio.Event()
    action_entered = asyncio.Event()
    action_release = asyncio.Event()
    service_calls = 0
    action_entries: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0}

    async def service_handler(
        request: ping_pb2.PingRequest,
    ) -> ping_pb2.PingReply:
        nonlocal service_calls
        service_calls += 1
        if request.message == "hold":
            service_entered.set()
            await service_release.wait()
        return ping_pb2.PingReply(message=f"ok:{request.message}")

    async def execute(context: ComputeContext) -> ComputeOutcome:
        action_entries[context.goal.steps] += 1
        if context.goal.steps == 1:
            action_entered.set()
            await action_release.wait()
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(compute_pb2.ComputeResult(done=1))
        return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("r01-server", server_session) as server_node,
        Node("r01-client", client_session) as client_node,
    ):
        service = server_node.create_service(
            "test/r01/service",
            PING_SPEC,
            service_handler,
            capacity=1,
        )
        server = server_node.create_action_server(
            "test/r01/action",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=4,
            result_timeout=2.0,
            clock=clock.now,
        )
        service_client = client_node.create_client("test/r01/service", PING_SPEC)
        action_client: ActionClient[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = client_node.create_action_client("test/r01/action", COMPUTE_SPEC)
        await _wait_until(
            lambda: service_client.is_matching and action_client.is_matching,
        )

        hold_call = asyncio.create_task(
            service_client.call(ping_pb2.PingRequest(message="hold"), timeout=3.0)
        )
        await asyncio.wait_for(service_entered.wait(), timeout=1.0)
        assert service.inflight == 1
        assert service.capacity == 1
        started = time.perf_counter()
        with pytest.raises(ServiceRejectedError) as busy_service:
            await service_client.call(ping_pb2.PingRequest(message="busy"), timeout=1.0)
        service_busy_elapsed = time.perf_counter() - started
        assert busy_service.value.code == error_pb2.ERROR_CODE_BUSY
        assert busy_service.value.reason == "BUSY"
        assert service_busy_elapsed < 1.0
        service_release.set()
        held_reply = await asyncio.wait_for(hold_call, timeout=2.0)
        assert held_reply.message == "ok:hold"
        await _wait_until(lambda: service.inflight == 0)
        assert service_calls == 1

        first = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        assert first.accepted
        await asyncio.wait_for(action_entered.wait(), timeout=1.0)
        for steps in (2, 3, 4):
            handle = await action_client.send_goal(
                compute_pb2.ComputeGoal(steps=steps),
                timeout=2.0,
            )
            assert handle.accepted
            outcome = await handle.result(timeout=2.0)
            assert outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
            assert outcome.result == compute_pb2.ComputeResult(done=steps)

        assert server.goal_count == 4
        busy_goal = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=5),
            timeout=2.0,
        )
        assert not busy_goal.accepted
        assert busy_goal.decision == action_pb2.SUBMIT_DECISION_BUSY
        assert action_entries[5] == 0

        waiter_capacity = server.result_waiter_capacity
        assert waiter_capacity == 64
        waiters = [asyncio.create_task(first.result(timeout=8.0)) for _ in range(waiter_capacity)]
        await _wait_until(lambda: server.result_waiter_count == waiter_capacity)

        started = time.perf_counter()
        with pytest.raises(ActionServerError) as busy_waiter:
            await first.result(timeout=1.0)
        waiter_elapsed = time.perf_counter() - started
        assert busy_waiter.value.code == error_pb2.ERROR_CODE_BUSY
        assert busy_waiter.value.reason == "RESULT_WAITERS_EXHAUSTED"
        assert waiter_elapsed < 1.0

        started = time.perf_counter()
        cancel_reply = await first.cancel(timeout=1.0)
        cancel_elapsed = time.perf_counter() - started
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert cancel_elapsed < 1.0
        assert server.goal_status(first.goal_id) == action_pb2.GOAL_STATUS_CANCELING

        action_release.set()
        outcomes = await asyncio.wait_for(
            asyncio.gather(*waiters),
            timeout=8.0,
        )
        assert len(outcomes) == waiter_capacity
        assert all(outcome.status == action_pb2.GOAL_STATUS_CANCELED for outcome in outcomes)
        await _wait_until(
            lambda: server.result_waiter_count == 0 and action_client.active_call_count == 0,
        )

        clock.advance(2.0)
        assert server.goal_count == 0
        recovered = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=6),
            timeout=2.0,
        )
        assert recovered.accepted
        recovered_outcome = await recovered.result(timeout=2.0)
        assert recovered_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert recovered_outcome.result == compute_pb2.ComputeResult(done=6)
        assert action_entries[6] == 1
