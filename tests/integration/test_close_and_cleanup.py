"""R02 close guards, rollback, repeated close, and shared Session cleanup."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import cast

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2
from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    ActionSpec,
    ActiveGoalsError,
    GoalContext,
    Node,
    Outcome,
    ServiceSpec,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from tests.support.router import RouterEndpoint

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


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_r02_close_guard_executing_canceling_pending_and_retry(
    isolated_router: RouterEndpoint,
) -> None:
    """R02: each active Goal state blocks whole-Node close without mutating entities."""
    service_entered = asyncio.Event()
    service_release = asyncio.Event()
    action_entered = asyncio.Event()
    action_release = asyncio.Event()
    contexts: dict[int, ComputeContext] = {}
    execution_order: list[str] = []

    async def probe_handler(
        request: ping_pb2.PingRequest,
    ) -> ping_pb2.PingReply:
        if request.message == "hold":
            service_entered.set()
            await service_release.wait()
        return ping_pb2.PingReply(message=f"ok:{request.message}")

    async def execute(context: ComputeContext) -> ComputeOutcome:
        contexts[context.goal.steps] = context
        label = chr(ord("A") + context.goal.steps - 1)
        execution_order.append(f"enter:{label}")
        try:
            if context.goal.steps == 1:
                action_entered.set()
                await action_release.wait()
                if context.cancel_requested:
                    return Outcome.canceled("USER_CANCEL")
                return Outcome.succeeded(compute_pb2.ComputeResult(done=1))
            return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
        finally:
            execution_order.append(f"exit:{label}")

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("r02-server", server_session) as server_node,
        Node("r02-client", client_session) as client_node,
    ):
        service = server_node.create_service(
            "test/r02/probe",
            PING_SPEC,
            probe_handler,
            capacity=1,
        )
        server = SimpleActionServer(
            server_node,
            uid="test/r02/action",
            spec=COMPUTE_SPEC,
            execute=execute,
            allow_preempt=lambda _current, _incoming: True,
            handoff_timeout_s=5.0,
            max_goals=4,
            result_timeout=30.0,
        )
        probe_client = client_node.create_client("test/r02/probe", PING_SPEC)
        action_client = client_node.create_action_client("test/r02/action", COMPUTE_SPEC)
        await _wait_until(lambda: probe_client.is_matching and action_client.is_matching)

        first = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        assert first.accepted
        await asyncio.wait_for(action_entered.wait(), timeout=1.0)
        assert server.goal_status(first.goal_id) == action_pb2.GOAL_STATUS_EXECUTING
        with pytest.raises(ActiveGoalsError) as executing_close:
            await server_node.close()
        assert executing_close.value.active_goals == {"test/r02/action": 1}
        assert not server_node.is_closed
        probe_reply = await probe_client.call(
            ping_pb2.PingRequest(message="executing"),
            timeout=1.0,
        )
        assert probe_reply.message == "ok:executing"
        assert execution_order == ["enter:A"]

        cancel_started = time.perf_counter()
        cancel_reply = await first.cancel(timeout=1.0)
        cancel_elapsed = time.perf_counter() - cancel_started
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert cancel_elapsed < 1.0
        assert server.goal_status(first.goal_id) == action_pb2.GOAL_STATUS_CANCELING
        with pytest.raises(ActiveGoalsError) as canceling_close:
            await server_node.close()
        assert canceling_close.value.active_goals == {"test/r02/action": 1}
        assert not server_node.is_closed
        assert execution_order == ["enter:A"]

        second = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        assert second.accepted
        assert server.goal_status(second.goal_id) == action_pb2.GOAL_STATUS_ACCEPTED
        assert contexts[1].stop_reason == "USER_CANCEL"
        with pytest.raises(ActiveGoalsError) as pending_close:
            await server_node.close()
        assert pending_close.value.active_goals == {"test/r02/action": 2}
        assert not server_node.is_closed
        assert execution_order == ["enter:A"]
        probe_reply = await probe_client.call(
            ping_pb2.PingRequest(message="pending"),
            timeout=1.0,
        )
        assert probe_reply.message == "ok:pending"

        action_release.set()
        first_outcome = await first.result(timeout=2.0)
        second_outcome = await second.result(timeout=2.0)
        assert first_outcome.status == action_pb2.GOAL_STATUS_CANCELED
        assert first_outcome.reason == "USER_CANCEL"
        assert second_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert execution_order == ["enter:A", "exit:A", "enter:B", "exit:B"]

        await server_node.close()
        assert server_node.is_closed
        await server_node.close()
        assert server.result_waiter_count == 0
        assert server.result_waiter_capacity == 64
        assert service.inflight == 0


@pytest.mark.asyncio
async def test_r02_partial_start_failure_repeated_close_and_shared_session(
    isolated_router: RouterEndpoint,
) -> None:
    """R02: failed construction rolls back claims; one shared-Session Node can close alone."""
    calls = 0

    async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
        nonlocal calls
        calls += 1
        return ping_pb2.PingReply(message=request.message)

    server_session = await open_session(_client_config(isolated_router.endpoint))
    client_session = await open_session(_client_config(isolated_router.endpoint))
    try:
        owner = Node("r02-owner", server_session)
        peer = Node("r02-peer", server_session)
        client_node = Node("r02-client", client_session)
        try:
            owner.create_service("test/r02/owner", PING_SPEC, handler)
            with pytest.raises(TypeError, match="spec must be an ActionSpec"):
                owner.create_action_server(
                    "test/r02/retry",
                    cast(
                        ActionSpec[
                            compute_pb2.ComputeGoal,
                            compute_pb2.ComputeFeedback,
                            compute_pb2.ComputeResult,
                        ],
                        object(),
                    ),
                    on_submit=lambda _goal: True,
                    on_cancel=lambda _context: True,
                    on_execute=_succeed,
                )
            action_server = owner.create_action_server(
                "test/r02/retry",
                COMPUTE_SPEC,
                on_submit=lambda _goal: True,
                on_cancel=lambda _context: True,
                on_execute=_succeed,
            )
            assert not action_server.is_closed

            await owner.close()
            assert owner.is_closed
            await owner.close()
            assert not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]

            peer.create_service("test/r02/peer", PING_SPEC, handler)
            client = client_node.create_client("test/r02/peer", PING_SPEC)
            await _wait_until(lambda: client.is_matching)
            reply = await client.call(
                ping_pb2.PingRequest(message="shared-session"),
                timeout=1.0,
            )
            assert reply.message == "shared-session"
            assert calls == 1
        finally:
            if not owner.is_closed:
                await owner.close()
            if not peer.is_closed:
                await peer.close()
            if not client_node.is_closed:
                await client_node.close()
            if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                server_session.close()  # pyright: ignore[reportUnknownMemberType]
            if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                client_session.close()  # pyright: ignore[reportUnknownMemberType]
        assert server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        assert client_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
    finally:
        if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            server_session.close()  # pyright: ignore[reportUnknownMemberType]
        if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            client_session.close()  # pyright: ignore[reportUnknownMemberType]


async def _succeed(context: ComputeContext) -> ComputeOutcome:
    return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
