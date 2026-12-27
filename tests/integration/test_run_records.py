"""R04 controlled mixed run producing sanitized correlated records."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceRejectedError,
    ServiceSpec,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from tests.support.observability import RunRecorder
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

SERVICE_UID = "test/r04/service"
ACTION_UID = "test/r04/action"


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
@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
async def test_r04_controlled_mixed_run_emits_sanitized_correlated_records(
    isolated_router: RouterEndpoint,
    record_property: Callable[[str, object], None],
) -> None:
    """R04: UID, call ID, elapsed time, peak, and errors survive in a sanitized record."""
    recorder = RunRecorder()
    service_entered = asyncio.Event()
    service_release = asyncio.Event()
    action_entered = asyncio.Event()
    action_release = asyncio.Event()
    active_action = 0
    action_peak = 0

    async def service_handler(
        request: ping_pb2.PingRequest,
    ) -> ping_pb2.PingReply:
        if request.message == "hold":
            service_entered.set()
            await service_release.wait()
        return ping_pb2.PingReply(message=f"ok:{request.message}")

    async def execute(context: ComputeContext) -> ComputeOutcome:
        nonlocal active_action, action_peak
        active_action += 1
        action_peak = max(action_peak, active_action)
        try:
            if context.goal.steps == 1:
                action_entered.set()
                await action_release.wait()
                if context.cancel_requested:
                    return Outcome.canceled("USER_CANCEL")
                return Outcome.succeeded(compute_pb2.ComputeResult(done=1))
            return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
        finally:
            active_action -= 1

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("r04-server", server_session) as server_node,
        Node("r04-client", client_session) as client_node,
    ):
        service = server_node.create_service(
            SERVICE_UID,
            PING_SPEC,
            service_handler,
            capacity=1,
        )
        action_server = server_node.create_action_server(
            ACTION_UID,
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=2,
            result_timeout=5.0,
        )
        service_client = client_node.create_client(SERVICE_UID, PING_SPEC)
        action_client = client_node.create_action_client(ACTION_UID, COMPUTE_SPEC)
        await _wait_until(lambda: service_client.is_matching and action_client.is_matching)

        call_id = str(uuid4())
        started = time.perf_counter()
        reply = await service_client.call(
            ping_pb2.PingRequest(message="normal"),
            timeout=1.0,
        )
        recorder.record(
            uid=SERVICE_UID,
            call_id=call_id,
            operation="service_call",
            elapsed_s=time.perf_counter() - started,
            peak=max(1, service.inflight),
        )
        assert reply.message == "ok:normal"

        hold_id = str(uuid4())
        started = time.perf_counter()
        hold_task = asyncio.create_task(
            service_client.call(ping_pb2.PingRequest(message="hold"), timeout=3.0)
        )
        await asyncio.wait_for(service_entered.wait(), timeout=1.0)
        busy_id = str(uuid4())
        busy_started = time.perf_counter()
        with pytest.raises(ServiceRejectedError) as service_busy:
            await service_client.call(ping_pb2.PingRequest(message="busy"), timeout=1.0)
        assert service_busy.value.code == error_pb2.ERROR_CODE_BUSY
        recorder.record(
            uid=SERVICE_UID,
            call_id=busy_id,
            operation="service_call",
            elapsed_s=time.perf_counter() - busy_started,
            peak=max(1, service.inflight),
            error=f"ServiceRejectedError:{service_busy.value.reason}",
        )
        service_release.set()
        held_reply = await asyncio.wait_for(hold_task, timeout=3.0)
        recorder.record(
            uid=SERVICE_UID,
            call_id=hold_id,
            operation="service_call",
            elapsed_s=time.perf_counter() - started,
            peak=max(1, service.inflight),
        )
        assert held_reply.message == "ok:hold"

        first_started = time.perf_counter()
        first = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        assert first.accepted
        recorder.record(
            uid=ACTION_UID,
            call_id=str(first.goal_id),
            operation="action_submit",
            elapsed_s=time.perf_counter() - first_started,
            peak=max(1, action_server.goal_count),
        )
        await asyncio.wait_for(action_entered.wait(), timeout=1.0)
        second_started = time.perf_counter()
        second = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        assert second.accepted
        recorder.record(
            uid=ACTION_UID,
            call_id=str(second.goal_id),
            operation="action_submit",
            elapsed_s=time.perf_counter() - second_started,
            peak=max(1, action_server.goal_count),
        )
        second_result_started = time.perf_counter()
        second_outcome = await second.result(timeout=2.0)
        assert second_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        recorder.record(
            uid=ACTION_UID,
            call_id=str(second.goal_id),
            operation="action_result",
            elapsed_s=time.perf_counter() - second_result_started,
            peak=max(1, action_peak),
        )

        busy_started = time.perf_counter()
        busy_handle = await action_client.send_goal(
            compute_pb2.ComputeGoal(steps=3),
            timeout=2.0,
        )
        assert not busy_handle.accepted
        assert busy_handle.decision == action_pb2.SUBMIT_DECISION_BUSY
        recorder.record(
            uid=ACTION_UID,
            call_id=str(busy_handle.goal_id),
            operation="action_submit",
            elapsed_s=time.perf_counter() - busy_started,
            peak=action_server.goal_count,
            error="ActionBusy:SUBMIT_DECISION_BUSY",
        )

        cancel_started = time.perf_counter()
        cancel_reply = await first.cancel(timeout=1.0)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        recorder.record(
            uid=ACTION_UID,
            call_id=str(first.goal_id),
            operation="action_cancel",
            elapsed_s=time.perf_counter() - cancel_started,
            peak=1,
        )
        action_release.set()
        result_started = time.perf_counter()
        outcome = await first.result(timeout=2.0)
        assert outcome.status == action_pb2.GOAL_STATUS_CANCELED
        recorder.record(
            uid=ACTION_UID,
            call_id=str(first.goal_id),
            operation="action_result",
            elapsed_s=time.perf_counter() - result_started,
            peak=1,
        )
        assert service.inflight == 0
        assert action_server.unfinished_goal_count == 0
        assert service_client.is_matching
        assert action_client.active_call_count == 0
        assert action_client.active_route_count == 0

        rendered = recorder.to_json()
        assert all(record.uid in {SERVICE_UID, ACTION_UID} for record in recorder.records)
        assert all(record.call_id for record in recorder.records)
        assert all(record.elapsed_ms >= 0 for record in recorder.records)
        assert all(record.peak >= 1 for record in recorder.records)
        assert any(record.error == "ServiceRejectedError:BUSY" for record in recorder.records)
        assert any(record.error == "ActionBusy:SUBMIT_DECISION_BUSY" for record in recorder.records)
        assert "PRIVATE KEY" not in rendered
        record_property("run_record_json", rendered)
        print(f"RUN_RECORD_JSON={rendered}")
