"""Integration coverage for ActionServer endpoints, ActionClient, and result waits."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from typing import cast
from uuid import UUID, uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_sdk import (
    ActionCancelTimeoutError,
    ActionClient,
    ActionMultipleRepliesError,
    ActionNotAcceptedError,
    ActionProtocolError,
    ActionResultTimeoutError,
    ActionServer,
    ActionServerError,
    ActionSpec,
    ActionUnknownGoalError,
    GoalContext,
    Node,
    NodeClosedError,
    Outcome,
    SubmissionUnknown,
    action_endpoints,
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
    """Wait for an explicit observable condition without assuming a fixed delay."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


def _matching(querier: zenoh.Querier) -> bool:
    """Read the runtime MatchingStatus object despite the outdated stub type."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


async def _raw_query(
    session: zenoh.Session,
    uid: str,
    payload: bytes,
    *,
    timeout: float = 3.0,
) -> list[tuple[bool, bytes]]:
    """Issue one raw Action Query and return all visible replies."""
    querier = session.declare_querier(
        uid,
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=timeout,
    )
    try:
        await _wait_until(lambda: _matching(querier))
        token = zenoh.CancellationToken()
        handler = querier.get(
            handler=zenoh.handlers.FifoChannel(8),
            payload=payload,
            cancellation_token=token,  # pyright: ignore[reportArgumentType]
        )

        def read() -> list[tuple[bool, bytes]]:
            replies: list[tuple[bool, bytes]] = []
            while True:
                try:
                    reply = handler.recv()
                except zenoh.ZError:
                    return replies
                sample = reply.ok
                if sample is not None:
                    replies.append((True, bytes(sample.payload)))
                    continue
                error = reply.err
                if error is not None:
                    replies.append((False, bytes(error.payload)))

        return await asyncio.to_thread(read)
    finally:
        with suppress(zenoh.ZError):
            querier.undeclare()  # pyright: ignore[reportUnknownMemberType]


def _submit_payload(
    goal_id: object,
    goal: compute_pb2.ComputeGoal,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> bytes:
    return action_pb2.SubmitRequest(
        goal_id=str(goal_id),
        contract=contract,
        payload=goal.SerializeToString(),
    ).SerializeToString()


async def _raw_submit(
    session: zenoh.Session,
    uid: str,
    goal_id: object,
    goal: compute_pb2.ComputeGoal,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> action_pb2.SubmitReply:
    endpoints = action_endpoints(uid)
    replies = await _raw_query(
        session,
        endpoints.submit,
        _submit_payload(
            goal_id,
            goal,
            contract=contract,
        ),
    )
    assert len(replies) == 1
    assert replies[0][0]
    return action_pb2.SubmitReply.FromString(replies[0][1])


async def _raw_cancel(
    session: zenoh.Session,
    uid: str,
    goal_id: object,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> action_pb2.CancelReply:
    endpoints = action_endpoints(uid)
    replies = await _raw_query(
        session,
        endpoints.cancel,
        action_pb2.CancelRequest(
            goal_id=str(goal_id),
            contract=contract,
        ).SerializeToString(),
    )
    assert len(replies) == 1
    assert replies[0][0]
    return action_pb2.CancelReply.FromString(replies[0][1])


async def _raw_get_result(
    session: zenoh.Session,
    uid: str,
    goal_id: object,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> action_pb2.GetResultReply:
    endpoints = action_endpoints(uid)
    replies = await _raw_query(
        session,
        endpoints.get_result,
        action_pb2.GetResultRequest(
            goal_id=str(goal_id),
            contract=contract,
        ).SerializeToString(),
    )
    assert len(replies) == 1
    assert replies[0][0]
    return action_pb2.GetResultReply.FromString(replies[0][1])


async def _publish_until_event(
    publish: Callable[[], None],
    received: asyncio.Event,
    *,
    timeout: float = 2.0,
) -> None:
    """Publish a probe repeatedly until one matching subscriber reports it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not received.is_set():
        publish()
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(received.wait(), timeout=min(0.02, remaining))
        except TimeoutError:
            continue
    assert received.is_set(), "LIVE subscriber did not become active"


@pytest.mark.asyncio
async def test_action_server_and_client_basic_round_trip(
    isolated_router: RouterEndpoint,
) -> None:
    """Smoke test the three services, two LIVE channels, and typed result decode."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("action-server", server_session) as server_node,
        Node("action-client", client_session) as client_node,
    ):
        server: ActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = server_node.create_action_server(
            "test/action/basic",
            COMPUTE_SPEC,
            on_submit=lambda goal: goal.steps > 0,
            on_cancel=lambda _context: True,
            on_execute=_basic_execute,
        )
        client: ActionClient[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = client_node.create_action_client(
            "test/action/basic",
            COMPUTE_SPEC,
        )
        await _wait_until(lambda: client.is_matching)
        handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=3),
            timeout=3.0,
        )
        assert handle.accepted
        outcome = await handle.result(timeout=3.0)
        assert outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert outcome.result == compute_pb2.ComputeResult(done=3)
        assert server.goal_status(handle.goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED


@pytest.mark.asyncio
async def test_a06_success_cancel_abort_and_invalid_result_mapping(
    isolated_router: RouterEndpoint,
) -> None:
    """A06: typed Result is required for success and optional/validated otherwise."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(context: ComputeContext) -> ComputeOutcome:
        steps = context.goal.steps
        if steps == 1:
            return Outcome.succeeded(compute_pb2.ComputeResult(done=1))
        if steps == 2:
            entered.set()
            await release.wait()
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")
            return Outcome.aborted("NOT_CANCELED")
        if steps == 3:
            return Outcome.aborted(
                "DEVICE_BUSY",
                compute_pb2.ComputeResult(done=3),
            )
        if steps == 4:
            return cast(
                ComputeOutcome,
                Outcome(status=action_pb2.GOAL_STATUS_SUCCEEDED, result=None),
            )
        return Outcome(
            status=action_pb2.GOAL_STATUS_SUCCEEDED,
            result=cast(compute_pb2.ComputeResult, compute_pb2.ComputeFeedback()),
        )

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a06-server", server_session) as server_node,
        Node("a06-client", client_session) as client_node,
    ):
        server_node.create_action_server(
            "test/a06/action",
            COMPUTE_SPEC,
            on_submit=lambda goal: goal.steps > 0,
            on_cancel=lambda _context: True,
            on_execute=execute,
        )
        client = client_node.create_action_client("test/a06/action", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        succeeded = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        success_outcome = await succeeded.result(timeout=2.0)
        assert success_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert success_outcome.result == compute_pb2.ComputeResult(done=1)

        canceled = await client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        cancel_reply = await canceled.cancel(timeout=2.0)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        release.set()
        canceled_outcome = await canceled.result(timeout=2.0)
        assert canceled_outcome.status == action_pb2.GOAL_STATUS_CANCELED
        assert canceled_outcome.result is None
        assert canceled_outcome.stop_reason == "USER_CANCEL"

        aborted = await client.send_goal(
            compute_pb2.ComputeGoal(steps=3),
            timeout=2.0,
        )
        aborted_outcome = await aborted.result(timeout=2.0)
        assert aborted_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert aborted_outcome.reason == "DEVICE_BUSY"
        assert aborted_outcome.result == compute_pb2.ComputeResult(done=3)

        missing = await client.send_goal(
            compute_pb2.ComputeGoal(steps=4),
            timeout=2.0,
        )
        missing_outcome = await missing.result(timeout=2.0)
        assert missing_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert missing_outcome.reason == "EXECUTION_ERROR"
        assert missing_outcome.result is None

        wrong_type = await client.send_goal(
            compute_pb2.ComputeGoal(steps=5),
            timeout=2.0,
        )
        wrong_outcome = await wrong_type.result(timeout=2.0)
        assert wrong_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert wrong_outcome.reason == "EXECUTION_ERROR"
        assert wrong_outcome.result is None


@pytest.mark.asyncio
async def test_a07_dropped_submit_reply_executes_once_and_reports_unknown(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A07: a lost submit reply leaves one execution and no handle or follow-up query."""
    executed_ids: list[UUID] = []
    submit_calls = 0
    get_result_calls = 0
    cancel_calls = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        executed_ids.append(context.goal_id)
        return Outcome.succeeded(compute_pb2.ComputeResult(done=1))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a07-server", server_session) as server_node,
        Node("a07-client", client_session) as client_node,
    ):
        server: ActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ] = server_node.create_action_server(
            "test/a07/action",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
        )
        original_reply = server._reply_normal  # pyright: ignore[reportPrivateUsage]
        original_submit = server._handle_submit_query  # pyright: ignore[reportPrivateUsage]
        original_get_result = server._handle_get_result_query  # pyright: ignore[reportPrivateUsage]
        original_cancel = server._handle_cancel_query  # pyright: ignore[reportPrivateUsage]
        dropped = False

        def drop_first_submit_reply(query: zenoh.Query, payload: bytes) -> None:
            nonlocal dropped
            if str(query.key_expr).endswith("/submit") and not dropped:
                dropped = True
                return
            original_reply(query, payload)

        def count_submit(query: zenoh.Query) -> None:
            nonlocal submit_calls
            submit_calls += 1
            original_submit(query)

        def count_get_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            original_get_result(query)

        def count_cancel(query: zenoh.Query) -> None:
            nonlocal cancel_calls
            cancel_calls += 1
            original_cancel(query)

        monkeypatch.setattr(server, "_reply_normal", drop_first_submit_reply)
        monkeypatch.setattr(server, "_handle_submit_query", count_submit)
        monkeypatch.setattr(server, "_handle_get_result_query", count_get_result)
        monkeypatch.setattr(server, "_handle_cancel_query", count_cancel)

        client = client_node.create_action_client("test/a07/action", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)
        with pytest.raises(SubmissionUnknown) as unknown:
            await client.send_goal(
                compute_pb2.ComputeGoal(steps=1),
                timeout=1.0,
            )
        assert unknown.value.reason == "NO_RESPONSE"
        await _wait_until(lambda: len(executed_ids) == 1)
        await _wait_until(lambda: server.goal_result(executed_ids[0]) is not None)
        result = server.goal_result(executed_ids[0])
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert submit_calls == 1
        assert get_result_calls == 0
        assert cancel_calls == 0
        assert client.active_route_count == 0
        assert client.active_call_count == 0


@pytest.mark.asyncio
async def test_a08_two_waiters_timeout_rewait_and_cancel(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A08: one waiter timeout leaves another intact; re-wait and cancel use the handle."""
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    get_result_calls = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        index = context.goal.steps - 1
        entered[index].set()
        await release[index].wait()
        if context.cancel_requested:
            return Outcome.canceled("USER_CANCEL")
        return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a08-server", server_session) as server_node,
        Node("a08-client", client_session) as client_node,
    ):
        server = server_node.create_action_server(
            "test/a08/action",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            result_timeout=30.0,
        )
        original_get_result = server._handle_get_result_query  # pyright: ignore[reportPrivateUsage]

        def count_get_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            original_get_result(query)

        monkeypatch.setattr(server, "_handle_get_result_query", count_get_result)
        client = client_node.create_action_client("test/a08/action", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        first = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        await asyncio.wait_for(entered[0].wait(), timeout=1.0)
        short_waiter = asyncio.create_task(first.result(timeout=0.1))
        surviving_waiter = asyncio.create_task(first.result(timeout=3.0))
        await _wait_until(lambda: get_result_calls == 2)
        with pytest.raises(ActionResultTimeoutError):
            await short_waiter
        assert not surviving_waiter.done()
        release[0].set()
        surviving = await surviving_waiter
        assert surviving.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert get_result_calls == 2

        explicit_rewait = await first.result(timeout=2.0)
        assert explicit_rewait == surviving
        assert get_result_calls == 3

        second = await client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        await asyncio.wait_for(entered[1].wait(), timeout=1.0)
        with pytest.raises(ActionResultTimeoutError):
            await second.result(timeout=0.1)
        assert get_result_calls == 4
        cancel_reply = await second.cancel(timeout=2.0)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert get_result_calls == 4
        release[1].set()
        canceled = await second.result(timeout=2.0)
        assert canceled.status == action_pb2.GOAL_STATUS_CANCELED
        assert get_result_calls == 5


@pytest.mark.asyncio
async def test_client_close_releases_local_wait_without_remote_cancel(
    isolated_router: RouterEndpoint,
) -> None:
    """Closing an ActionClient ends local waits but never sends a remote cancel."""
    entered = asyncio.Event()
    release = asyncio.Event()
    observed_cancel: list[bool] = []

    async def execute(context: ComputeContext) -> ComputeOutcome:
        entered.set()
        await release.wait()
        observed_cancel.append(context.cancel_requested)
        return Outcome.succeeded(compute_pb2.ComputeResult(done=1))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("client-close-server", server_session) as server_node,
        Node("client-close-client", client_session) as client_node,
    ):
        uid = "test/a08/client-close"
        server = server_node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
        )
        client = client_node.create_action_client(uid, COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)
        handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        waiting = asyncio.create_task(handle.result(timeout=5.0))
        await _wait_until(lambda: client.active_call_count == 1)
        await client.close()
        with pytest.raises(NodeClosedError):
            await waiting
        assert server.goal_status(handle.goal_id) == action_pb2.GOAL_STATUS_EXECUTING

        release.set()
        result = await server.wait_for_result(handle.goal_id)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert observed_cancel == [False]


@pytest.mark.asyncio
async def test_a09_delayed_result_and_timeout_send_one_request_each(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A09: each explicit wait sends one get_result and never cancels or retries."""
    delayed = asyncio.Event()
    blocked = asyncio.Event()
    get_result_calls = 0

    async def execute(context: ComputeContext) -> ComputeOutcome:
        if context.goal.steps == 1:
            loop = asyncio.get_running_loop()
            loop.call_later(0.15, delayed.set)
            await delayed.wait()
        else:
            await blocked.wait()
        return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a09-server", server_session) as server_node,
        Node("a09-client", client_session) as client_node,
    ):
        server = server_node.create_action_server(
            "test/a09/action",
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
        )
        original_get_result = server._handle_get_result_query  # pyright: ignore[reportPrivateUsage]

        def count_get_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            original_get_result(query)

        monkeypatch.setattr(server, "_handle_get_result_query", count_get_result)
        client = client_node.create_action_client("test/a09/action", COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        delayed_handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        delayed_outcome = await delayed_handle.result(timeout=1.0)
        assert delayed_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert get_result_calls == 1

        timed_handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=2),
            timeout=2.0,
        )
        with pytest.raises(ActionResultTimeoutError) as timed_out:
            await timed_handle.result(timeout=0.1)
        assert timed_out.value.result_unknown
        assert get_result_calls == 2
        assert server.goal_status(timed_handle.goal_id) == action_pb2.GOAL_STATUS_EXECUTING
        blocked.set()
        recovered = await timed_handle.result(timeout=2.0)
        assert recovered.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert get_result_calls == 3


@pytest.mark.asyncio
async def test_a09_empty_get_result_iteration_is_not_success(
    isolated_router: RouterEndpoint,
) -> None:
    """A09: a get_result query that ends with no reply never looks like success."""
    get_result_calls = 0

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a09-empty-client", client_session) as client_node,
    ):
        uid = "test/a09/empty"
        endpoints = action_endpoints(uid)

        def on_submit(query: zenoh.Query) -> None:
            with query:
                accepted = action_pb2.SubmitReply(
                    decision=action_pb2.SUBMIT_DECISION_ACCEPTED
                ).SerializeToString()
                query.reply(query.key_expr, accepted)  # pyright: ignore[reportUnknownMemberType]

        def on_get_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with (
            server_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
                endpoints.submit,
                zenoh.handlers.Callback(on_submit, indirect=False),
                complete=True,
            ),
            server_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
                endpoints.get_result,
                zenoh.handlers.Callback(on_get_result, indirect=False),
                complete=True,
            ),
        ):
            client = client_node.create_action_client(uid, COMPUTE_SPEC)
            await _wait_until(lambda: client.is_matching)
            handle = await client.send_goal(
                compute_pb2.ComputeGoal(steps=1),
                timeout=2.0,
            )
            with pytest.raises(ActionResultTimeoutError) as empty:
                await handle.result(timeout=2.0)
            assert empty.value.reason == "NO_RESPONSE"
            assert get_result_calls == 1
            assert client.active_call_count == 0


@pytest.mark.asyncio
async def test_a10_expired_result_and_raw_unknown_cancel(
    isolated_router: RouterEndpoint,
) -> None:
    """A10: expired result returns UNKNOWN_GOAL and unknown cancel creates no record."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a10-server", server_session) as server_node,
        Node("a10-client", client_session) as client_node,
    ):
        uid = "test/a10/action"
        server = server_node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=_basic_execute,
            result_timeout=0.15,
        )
        client = client_node.create_action_client(uid, COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)
        handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=1),
            timeout=2.0,
        )
        initial = await handle.result(timeout=2.0)
        assert initial.status == action_pb2.GOAL_STATUS_SUCCEEDED
        await _wait_until(lambda: server.goal_count == 0, timeout=3.0)

        with pytest.raises(ActionUnknownGoalError):
            await handle.result(timeout=2.0)
        expired_cancel = await handle.cancel(timeout=2.0)
        assert expired_cancel.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL

        stranger = uuid4()
        unknown_cancel = await _raw_cancel(client_session, uid, stranger)
        assert unknown_cancel.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL
        assert unknown_cancel.reason == "UNKNOWN_GOAL"
        assert server.goal_count == 0
        assert server.goal_status(stranger) is None


@pytest.mark.asyncio
async def test_a11_full_table_dedupe_cancel_and_terminal_expiry(
    isolated_router: RouterEndpoint,
) -> None:
    """A11: full table returns BUSY, same-ID dedupe works, and only terminal records expire."""
    entered_a = asyncio.Event()
    release_a = asyncio.Event()
    executions: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}

    async def execute(context: ComputeContext) -> ComputeOutcome:
        steps = context.goal.steps
        executions[steps] += 1
        if steps == 1:
            entered_a.set()
            await release_a.wait()
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")
        return Outcome.succeeded(compute_pb2.ComputeResult(done=steps))

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a11-server", server_session) as server_node,
        Node("a11-client", client_session) as client_node,
    ):
        uid = "test/a11/action"
        server = server_node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=2,
            result_timeout=2.0,
        )
        client = client_node.create_action_client(uid, COMPUTE_SPEC)
        await _wait_until(lambda: client.is_matching)

        goal_a = uuid4()
        goal_b = uuid4()
        submitted_a = await _raw_submit(
            client_session,
            uid,
            goal_a,
            compute_pb2.ComputeGoal(steps=1),
        )
        assert submitted_a.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        await asyncio.wait_for(entered_a.wait(), timeout=1.0)

        submitted_b = await _raw_submit(
            client_session,
            uid,
            goal_b,
            compute_pb2.ComputeGoal(steps=2),
        )
        assert submitted_b.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        await _wait_until(lambda: server.goal_result(goal_b) is not None)
        assert server.goal_count == 2

        busy_handle = await client.send_goal(
            compute_pb2.ComputeGoal(steps=3),
            timeout=2.0,
        )
        assert not busy_handle.accepted
        assert busy_handle.decision == action_pb2.SUBMIT_DECISION_BUSY
        assert client.active_route_count == 0
        assert executions[3] == 0

        duplicate = await _raw_submit(
            client_session,
            uid,
            goal_b,
            compute_pb2.ComputeGoal(steps=2),
        )
        assert duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert duplicate.reason == "DUPLICATE"
        assert executions[2] == 1

        conflict = await _raw_submit(
            client_session,
            uid,
            goal_b,
            compute_pb2.ComputeGoal(steps=3),
        )
        assert conflict.decision == action_pb2.SUBMIT_DECISION_GOAL_CONFLICT
        result_b = await _raw_get_result(client_session, uid, goal_b)
        assert result_b.WhichOneof("outcome") == "result"
        assert result_b.result.status == action_pb2.GOAL_STATUS_SUCCEEDED

        canceled_a = await _raw_cancel(client_session, uid, goal_a)
        assert canceled_a.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert server.goal_status(goal_a) == action_pb2.GOAL_STATUS_CANCELING

        await _wait_until(lambda: server.goal_count == 1, timeout=5.0)
        assert server.goal_status(goal_a) == action_pb2.GOAL_STATUS_CANCELING

        accepted_c = await client.send_goal(
            compute_pb2.ComputeGoal(steps=4),
            timeout=2.0,
        )
        assert accepted_c.accepted
        outcome_c = await accepted_c.result(timeout=2.0)
        assert outcome_c.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert executions[4] == 1

        release_a.set()
        final_a = await server.wait_for_result(goal_a)
        assert final_a is not None
        assert final_a.status == action_pb2.GOAL_STATUS_CANCELED
        assert executions == {1: 1, 2: 1, 3: 0, 4: 1}


@pytest.mark.asyncio
async def test_a12_pre_accept_live_is_dropped_and_post_accept_delivered(
    isolated_router: RouterEndpoint,
) -> None:
    """A12: LIVE before acceptance is dropped, not cached, and post-accept messages route."""
    uid = "test/a12/live"
    endpoints = action_endpoints(uid)
    loop = asyncio.get_running_loop()
    allow_reply = threading.Event()
    probe_ready = {
        "feedback": asyncio.Event(),
        "status": asyncio.Event(),
    }
    pre_seen = {
        "feedback": asyncio.Event(),
        "status": asyncio.Event(),
    }
    post_seen = {
        "feedback": asyncio.Event(),
        "status": asyncio.Event(),
    }
    user_feedback: list[int] = []

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a12-live-client", client_session) as client_node,
    ):

        def on_submit(query: zenoh.Query) -> None:
            try:
                payload = query.payload
                if payload is None:
                    return
                request = action_pb2.SubmitRequest.FromString(bytes(payload))
                feedback = action_pb2.FeedbackEvent(
                    goal_id=request.goal_id,
                    sequence=1,
                    payload=compute_pb2.ComputeFeedback(done=1).SerializeToString(),
                )
                status = action_pb2.StatusEvent(
                    goal_id=request.goal_id,
                    status=action_pb2.GOAL_STATUS_EXECUTING,
                    revision=2,
                )
                server_session.put(  # pyright: ignore[reportUnknownMemberType]
                    endpoints.feedback,
                    feedback.SerializeToString(),
                )
                server_session.put(  # pyright: ignore[reportUnknownMemberType]
                    endpoints.status,
                    status.SerializeToString(),
                )
                allow_reply.wait(2.0)
                with suppress(zenoh.ZError):
                    query.reply(  # pyright: ignore[reportUnknownMemberType]
                        query.key_expr,
                        action_pb2.SubmitReply(
                            decision=action_pb2.SUBMIT_DECISION_ACCEPTED
                        ).SerializeToString(),
                    )
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_feedback_probe(sample: zenoh.Sample) -> None:
            event = action_pb2.FeedbackEvent.FromString(bytes(sample.payload))
            if event.goal_id == "probe":
                loop.call_soon_threadsafe(probe_ready["feedback"].set)
            elif event.sequence == 1:
                loop.call_soon_threadsafe(pre_seen["feedback"].set)
            elif event.sequence == 2:
                loop.call_soon_threadsafe(post_seen["feedback"].set)

        def on_status_probe(sample: zenoh.Sample) -> None:
            event = action_pb2.StatusEvent.FromString(bytes(sample.payload))
            if event.goal_id == "probe":
                loop.call_soon_threadsafe(probe_ready["status"].set)
            elif event.revision == 2:
                loop.call_soon_threadsafe(pre_seen["status"].set)
            elif event.revision == 3:
                loop.call_soon_threadsafe(post_seen["status"].set)

        submit_queryable = server_session.declare_queryable(
            endpoints.submit,
            zenoh.handlers.Callback(on_submit, indirect=False),
            complete=True,
        )
        feedback_probe = client_session.declare_subscriber(
            endpoints.feedback,
            zenoh.handlers.Callback(on_feedback_probe, indirect=False),
        )
        status_probe = client_session.declare_subscriber(
            endpoints.status,
            zenoh.handlers.Callback(on_status_probe, indirect=False),
        )
        try:
            client = client_node.create_action_client(uid, COMPUTE_SPEC)
            await _wait_until(lambda: client.is_matching)

            def publish_feedback_probe() -> None:
                server_session.put(  # pyright: ignore[reportUnknownMemberType]
                    endpoints.feedback,
                    action_pb2.FeedbackEvent(
                        goal_id="probe",
                        sequence=0,
                    ).SerializeToString(),
                )

            def publish_status_probe() -> None:
                server_session.put(  # pyright: ignore[reportUnknownMemberType]
                    endpoints.status,
                    action_pb2.StatusEvent(
                        goal_id="probe",
                        revision=0,
                    ).SerializeToString(),
                )

            await _publish_until_event(
                publish_feedback_probe,
                probe_ready["feedback"],
            )
            await _publish_until_event(
                publish_status_probe,
                probe_ready["status"],
            )

            send_task = asyncio.create_task(
                client.send_goal(
                    compute_pb2.ComputeGoal(steps=2),
                    feedback=lambda event: user_feedback.append(event.done),
                    timeout=3.0,
                )
            )
            await asyncio.wait_for(pre_seen["feedback"].wait(), timeout=2.0)
            await asyncio.wait_for(pre_seen["status"].wait(), timeout=2.0)
            assert not send_task.done()
            assert user_feedback == []
            allow_reply.set()
            handle = await send_task
            assert handle.accepted
            assert handle.status == action_pb2.GOAL_STATUS_ACCEPTED

            server_session.put(  # pyright: ignore[reportUnknownMemberType]
                endpoints.feedback,
                action_pb2.FeedbackEvent(
                    goal_id=str(handle.goal_id),
                    sequence=2,
                    payload=compute_pb2.ComputeFeedback(done=2).SerializeToString(),
                ).SerializeToString(),
            )
            server_session.put(  # pyright: ignore[reportUnknownMemberType]
                endpoints.status,
                action_pb2.StatusEvent(
                    goal_id=str(handle.goal_id),
                    status=action_pb2.GOAL_STATUS_EXECUTING,
                    revision=3,
                ).SerializeToString(),
            )
            await asyncio.wait_for(post_seen["feedback"].wait(), timeout=2.0)
            await asyncio.wait_for(post_seen["status"].wait(), timeout=2.0)
            await _wait_until(lambda: user_feedback == [2])
            await _wait_until(
                lambda: handle.status == action_pb2.GOAL_STATUS_EXECUTING and handle.revision == 3
            )
        finally:
            allow_reply.set()
            for queryable in (submit_queryable,):
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
            for subscriber in (feedback_probe, status_probe):
                with suppress(zenoh.ZError):
                    subscriber.undeclare()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_a12_lost_request_reply_and_late_events_do_not_retry(
    isolated_router: RouterEndpoint,
) -> None:
    """A12: lost request/reply yields no handle, no follow-up query, and cleaned routes."""
    uid = "test/a12/lost"
    endpoints = action_endpoints(uid)
    loop = asyncio.get_running_loop()
    allow_late_reply = threading.Event()
    submit_seen = threading.Event()
    probe_warm = asyncio.Event()
    late_feedback_seen = asyncio.Event()
    submit_calls = 0
    cancel_calls = 0
    get_result_calls = 0
    user_feedback: list[int] = []

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("a12-lost-client", client_session) as client_node,
    ):

        def on_submit(query: zenoh.Query) -> None:
            nonlocal submit_calls
            submit_calls += 1
            try:
                payload = query.payload
                if payload is None:
                    return
                request = action_pb2.SubmitRequest.FromString(bytes(payload))
                submit_seen.set()
                allow_late_reply.wait(2.0)
                with suppress(zenoh.ZError):
                    query.reply(  # pyright: ignore[reportUnknownMemberType]
                        query.key_expr,
                        action_pb2.SubmitReply(
                            decision=action_pb2.SUBMIT_DECISION_ACCEPTED
                        ).SerializeToString(),
                    )
                with suppress(zenoh.ZError):
                    server_session.put(  # pyright: ignore[reportUnknownMemberType]
                        endpoints.feedback,
                        action_pb2.FeedbackEvent(
                            goal_id=request.goal_id,
                            sequence=1,
                            payload=compute_pb2.ComputeFeedback(done=1).SerializeToString(),
                        ).SerializeToString(),
                    )
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_unexpected_cancel(query: zenoh.Query) -> None:
            nonlocal cancel_calls
            cancel_calls += 1
            with suppress(zenoh.ZError):
                query.reply_err(  # pyright: ignore[reportUnknownMemberType]
                    error_pb2.Error(
                        code=error_pb2.ERROR_CODE_INTERNAL,
                        reason="UNEXPECTED_CANCEL",
                    ).SerializeToString()
                )
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_unexpected_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            with suppress(zenoh.ZError):
                query.reply_err(  # pyright: ignore[reportUnknownMemberType]
                    error_pb2.Error(
                        code=error_pb2.ERROR_CODE_INTERNAL,
                        reason="UNEXPECTED_RESULT",
                    ).SerializeToString()
                )
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_feedback_probe(sample: zenoh.Sample) -> None:
            event = action_pb2.FeedbackEvent.FromString(bytes(sample.payload))
            if event.goal_id == "probe":
                loop.call_soon_threadsafe(probe_warm.set)
            elif event.sequence == 1:
                loop.call_soon_threadsafe(late_feedback_seen.set)

        submit_queryable = server_session.declare_queryable(
            endpoints.submit,
            zenoh.handlers.Callback(on_submit, indirect=False),
            complete=True,
        )
        cancel_queryable = server_session.declare_queryable(
            endpoints.cancel,
            zenoh.handlers.Callback(on_unexpected_cancel, indirect=False),
            complete=True,
        )
        result_queryable = server_session.declare_queryable(
            endpoints.get_result,
            zenoh.handlers.Callback(on_unexpected_result, indirect=False),
            complete=True,
        )
        feedback_probe = client_session.declare_subscriber(
            endpoints.feedback,
            zenoh.handlers.Callback(on_feedback_probe, indirect=False),
        )
        try:
            client = client_node.create_action_client(uid, COMPUTE_SPEC)
            await _wait_until(lambda: client.is_matching)

            def publish_feedback_probe() -> None:
                server_session.put(  # pyright: ignore[reportUnknownMemberType]
                    endpoints.feedback,
                    action_pb2.FeedbackEvent(
                        goal_id="probe",
                        sequence=0,
                    ).SerializeToString(),
                )

            await _publish_until_event(
                publish_feedback_probe,
                probe_warm,
            )

            with pytest.raises(SubmissionUnknown) as lost_reply:
                await client.send_goal(
                    compute_pb2.ComputeGoal(steps=1),
                    feedback=lambda event: user_feedback.append(event.done),
                    timeout=0.15,
                )
            assert lost_reply.value.reason == "TIMEOUT"
            assert submit_seen.is_set()
            assert submit_calls == 1
            assert cancel_calls == 0
            assert get_result_calls == 0
            assert client.active_route_count == 0
            assert client.active_call_count == 0

            allow_late_reply.set()
            await asyncio.wait_for(late_feedback_seen.wait(), timeout=2.0)
            assert user_feedback == []
            assert submit_calls == 1
            assert cancel_calls == 0
            assert get_result_calls == 0
            assert client.active_route_count == 0

            missing_uid = "test/a12/missing"
            missing_client = client_node.create_action_client(missing_uid, COMPUTE_SPEC)
            with pytest.raises(SubmissionUnknown) as lost_request:
                await missing_client.send_goal(
                    compute_pb2.ComputeGoal(steps=1),
                    timeout=0.2,
                )
            assert lost_request.value.reason == "NO_MATCHING_ACTION"
            assert missing_client.active_route_count == 0
            assert missing_client.active_call_count == 0

            assert not hasattr(client, "send_goal_by_id")
            assert not hasattr(client, "cancel_goal")
            assert not hasattr(client, "get_result")
        finally:
            allow_late_reply.set()
            for resource in (
                submit_queryable,
                cancel_queryable,
                result_queryable,
                feedback_probe,
            ):
                with suppress(zenoh.ZError):
                    resource.undeclare()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_unaccepted_handle_rejects_result_and_cancel_without_queries(
    isolated_router: RouterEndpoint,
) -> None:
    """Only explicitly accepted handles can query result or cancel."""
    uid = "test/action/unaccepted"
    endpoints = action_endpoints(uid)
    get_result_calls = 0
    cancel_calls = 0

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("unaccepted-client", client_session) as client_node,
    ):

        def on_submit(query: zenoh.Query) -> None:
            try:
                with suppress(zenoh.ZError):
                    query.reply(  # pyright: ignore[reportUnknownMemberType]
                        query.key_expr,
                        action_pb2.SubmitReply(
                            decision=action_pb2.SUBMIT_DECISION_REJECTED,
                            reason="BAD_GOAL",
                        ).SerializeToString(),
                    )
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_get_result(query: zenoh.Query) -> None:
            nonlocal get_result_calls
            get_result_calls += 1
            with suppress(zenoh.ZError):
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_cancel(query: zenoh.Query) -> None:
            nonlocal cancel_calls
            cancel_calls += 1
            with suppress(zenoh.ZError):
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        submit_queryable = server_session.declare_queryable(
            endpoints.submit,
            zenoh.handlers.Callback(on_submit, indirect=False),
            complete=True,
        )
        cancel_queryable = server_session.declare_queryable(
            endpoints.cancel,
            zenoh.handlers.Callback(on_cancel, indirect=False),
            complete=True,
        )
        result_queryable = server_session.declare_queryable(
            endpoints.get_result,
            zenoh.handlers.Callback(on_get_result, indirect=False),
            complete=True,
        )
        try:
            client = client_node.create_action_client(uid, COMPUTE_SPEC)
            await _wait_until(lambda: client.is_matching)
            handle = await client.send_goal(
                compute_pb2.ComputeGoal(steps=1),
                timeout=2.0,
            )
            assert not handle.accepted
            assert handle.decision == action_pb2.SUBMIT_DECISION_REJECTED
            assert handle.reason == "BAD_GOAL"
            with pytest.raises(ActionNotAcceptedError):
                await handle.result(timeout=1.0)
            with pytest.raises(ActionNotAcceptedError):
                await handle.cancel(timeout=1.0)
            assert get_result_calls == 0
            assert cancel_calls == 0
            assert client.active_route_count == 0
            assert client.active_call_count == 0
        finally:
            for queryable in (
                submit_queryable,
                cancel_queryable,
                result_queryable,
            ):
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_action_client_rejects_malformed_and_multiple_replies(
    isolated_router: RouterEndpoint,
) -> None:
    """Malformed, multiple, native-timeout, and structured errors map deterministically."""
    uid = "test/action/negative"
    endpoints = action_endpoints(uid)
    mode = ["ok"]

    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("negative-client", client_session) as client_node,
    ):

        def reply(query: zenoh.Query, payload: bytes) -> None:
            with suppress(zenoh.ZError):
                query.reply(query.key_expr, payload)  # pyright: ignore[reportUnknownMemberType]

        def reply_error(query: zenoh.Query, payload: bytes) -> None:
            with suppress(zenoh.ZError):
                query.reply_err(payload)  # pyright: ignore[reportUnknownMemberType]

        def on_submit(query: zenoh.Query) -> None:
            try:
                if mode[0] == "multiple_submit":
                    accepted = action_pb2.SubmitReply(
                        decision=action_pb2.SUBMIT_DECISION_ACCEPTED
                    ).SerializeToString()
                    reply(query, accepted)
                    reply(query, accepted)
                elif mode[0] == "invalid_submit_bytes":
                    reply(query, b"\xff")
                elif mode[0] == "invalid_submit_decision":
                    reply(
                        query,
                        action_pb2.SubmitReply(
                            decision=action_pb2.SUBMIT_DECISION_UNSPECIFIED
                        ).SerializeToString(),
                    )
                elif mode[0] == "server_error":
                    reply_error(
                        query,
                        error_pb2.Error(
                            code=error_pb2.ERROR_CODE_INTERNAL,
                            reason="REMOTE_FAILURE",
                            message="remote failure",
                        ).SerializeToString(),
                    )
                elif mode[0] == "native_timeout":
                    reply_error(query, b"Timeout")
                elif mode[0] == "invalid_error_payload":
                    reply_error(query, b"\xff")
                else:
                    reply(
                        query,
                        action_pb2.SubmitReply(
                            decision=action_pb2.SUBMIT_DECISION_ACCEPTED
                        ).SerializeToString(),
                    )
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_get_result(query: zenoh.Query) -> None:
            try:
                success = action_pb2.GetResultReply(
                    result=action_pb2.GoalResult(
                        status=action_pb2.GOAL_STATUS_SUCCEEDED,
                        result=compute_pb2.ComputeResult(done=1).SerializeToString(),
                    )
                ).SerializeToString()
                if mode[0] == "multiple_results":
                    reply(query, success)
                    reply(query, success)
                elif mode[0] == "invalid_result_bytes":
                    reply(query, b"\xff")
                elif mode[0] == "empty_get_result":
                    reply(query, action_pb2.GetResultReply().SerializeToString())
                elif mode[0] == "nonterminal_result":
                    reply(
                        query,
                        action_pb2.GetResultReply(
                            result=action_pb2.GoalResult(status=action_pb2.GOAL_STATUS_ACCEPTED)
                        ).SerializeToString(),
                    )
                elif mode[0] == "missing_success_result":
                    reply(
                        query,
                        action_pb2.GetResultReply(
                            result=action_pb2.GoalResult(status=action_pb2.GOAL_STATUS_SUCCEEDED)
                        ).SerializeToString(),
                    )
                elif mode[0] == "invalid_result_payload":
                    reply(
                        query,
                        action_pb2.GetResultReply(
                            result=action_pb2.GoalResult(
                                status=action_pb2.GOAL_STATUS_SUCCEEDED,
                                result=b"\xff",
                            )
                        ).SerializeToString(),
                    )
                elif mode[0] == "unknown_goal":
                    reply(
                        query,
                        action_pb2.GetResultReply(
                            error=error_pb2.Error(
                                code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
                                reason="UNKNOWN_GOAL",
                            )
                        ).SerializeToString(),
                    )
                elif mode[0] == "server_error":
                    reply(
                        query,
                        action_pb2.GetResultReply(
                            error=error_pb2.Error(
                                code=error_pb2.ERROR_CODE_INTERNAL,
                                reason="REMOTE_FAILURE",
                            )
                        ).SerializeToString(),
                    )
                elif mode[0] == "native_timeout":
                    reply_error(query, b"Timeout")
                elif mode[0] == "empty_result_iteration":
                    return
                else:
                    reply(query, success)
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        def on_cancel(query: zenoh.Query) -> None:
            try:
                accepted = action_pb2.CancelReply(
                    decision=action_pb2.CANCEL_DECISION_ACCEPTED
                ).SerializeToString()
                if mode[0] == "multiple_cancel":
                    reply(query, accepted)
                    reply(query, accepted)
                elif mode[0] == "invalid_cancel_bytes":
                    reply(query, b"\xff")
                elif mode[0] == "invalid_cancel_decision":
                    reply(
                        query,
                        action_pb2.CancelReply(
                            decision=action_pb2.CANCEL_DECISION_UNSPECIFIED
                        ).SerializeToString(),
                    )
                elif mode[0] == "cancel_native_timeout":
                    reply_error(query, b"Timeout")
                elif mode[0] == "cancel_empty_iteration":
                    return
                elif mode[0] == "cancel_unknown":
                    reply(
                        query,
                        action_pb2.CancelReply(
                            decision=action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
                            reason="UNKNOWN_GOAL",
                        ).SerializeToString(),
                    )
                elif mode[0] == "cancel_native_unknown":
                    reply_error(
                        query,
                        error_pb2.Error(
                            code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
                            reason="UNKNOWN_GOAL",
                        ).SerializeToString(),
                    )
                else:
                    reply(query, accepted)
            finally:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

        submit_queryable = server_session.declare_queryable(
            endpoints.submit,
            zenoh.handlers.Callback(on_submit, indirect=False),
            complete=True,
        )
        cancel_queryable = server_session.declare_queryable(
            endpoints.cancel,
            zenoh.handlers.Callback(on_cancel, indirect=False),
            complete=True,
        )
        result_queryable = server_session.declare_queryable(
            endpoints.get_result,
            zenoh.handlers.Callback(on_get_result, indirect=False),
            complete=True,
        )
        try:
            client = client_node.create_action_client(uid, COMPUTE_SPEC)
            await _wait_until(lambda: client.is_matching)

            for submit_mode, expected in (
                ("multiple_submit", ActionMultipleRepliesError),
                ("invalid_submit_bytes", ActionProtocolError),
                ("invalid_submit_decision", ActionProtocolError),
                ("server_error", ActionServerError),
                ("invalid_error_payload", ActionProtocolError),
            ):
                mode[0] = submit_mode
                with pytest.raises(expected):
                    await client.send_goal(
                        compute_pb2.ComputeGoal(steps=1),
                        timeout=2.0,
                    )
                assert client.active_route_count == 0

            mode[0] = "native_timeout"
            with pytest.raises(SubmissionUnknown) as native_submit_timeout:
                await client.send_goal(compute_pb2.ComputeGoal(steps=1), timeout=2.0)
            assert native_submit_timeout.value.reason == "NATIVE_TIMEOUT"

            mode[0] = "ok"
            handle = await client.send_goal(
                compute_pb2.ComputeGoal(steps=1),
                timeout=2.0,
            )
            assert handle.accepted

            for result_mode, expected in (
                ("multiple_results", ActionMultipleRepliesError),
                ("invalid_result_bytes", ActionProtocolError),
                ("empty_get_result", ActionProtocolError),
                ("nonterminal_result", ActionProtocolError),
                ("missing_success_result", ActionProtocolError),
                ("invalid_result_payload", ActionProtocolError),
                ("unknown_goal", ActionUnknownGoalError),
                ("server_error", ActionServerError),
            ):
                mode[0] = result_mode
                with pytest.raises(expected):
                    await handle.result(timeout=2.0)

            mode[0] = "native_timeout"
            with pytest.raises(ActionResultTimeoutError) as native_result_timeout:
                await handle.result(timeout=2.0)
            assert native_result_timeout.value.reason == "NATIVE_TIMEOUT"
            mode[0] = "empty_result_iteration"
            with pytest.raises(ActionResultTimeoutError) as empty_result:
                await handle.result(timeout=2.0)
            assert empty_result.value.reason == "NO_RESPONSE"
            mode[0] = "ok"
            success = await handle.result(timeout=2.0)
            assert success.status == action_pb2.GOAL_STATUS_SUCCEEDED

            for cancel_mode, expected in (
                ("multiple_cancel", ActionMultipleRepliesError),
                ("invalid_cancel_bytes", ActionProtocolError),
                ("invalid_cancel_decision", ActionProtocolError),
            ):
                mode[0] = cancel_mode
                with pytest.raises(expected):
                    await handle.cancel(timeout=2.0)
            mode[0] = "cancel_native_timeout"
            with pytest.raises(ActionCancelTimeoutError) as native_cancel_timeout:
                await handle.cancel(timeout=2.0)
            assert native_cancel_timeout.value.reason == "NATIVE_TIMEOUT"
            mode[0] = "cancel_empty_iteration"
            with pytest.raises(ActionCancelTimeoutError) as empty_cancel:
                await handle.cancel(timeout=2.0)
            assert empty_cancel.value.reason == "NO_RESPONSE"
            mode[0] = "cancel_unknown"
            unknown_cancel = await handle.cancel(timeout=2.0)
            assert unknown_cancel.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL
            mode[0] = "cancel_native_unknown"
            with pytest.raises(ActionUnknownGoalError):
                await handle.cancel(timeout=2.0)
            mode[0] = "ok"
            accepted_cancel = await handle.cancel(timeout=2.0)
            assert accepted_cancel.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        finally:
            for queryable in (
                submit_queryable,
                cancel_queryable,
                result_queryable,
            ):
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_action_server_rejects_bad_contract_requests_and_reports_unknown_result(
    isolated_router: RouterEndpoint,
) -> None:
    """Server validates request contract, UUID, protobuf payload, and unknown results."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("protocol-server", server_session) as server_node,
    ):
        uid = "test/action/protocol-errors"
        endpoints = action_endpoints(uid)
        server_node.create_action_server(
            uid,
            COMPUTE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=_basic_execute,
        )

        def decode_error(reply: tuple[bool, bytes]) -> error_pb2.Error:
            assert not reply[0]
            return error_pb2.Error.FromString(reply[1])

        wrong_contract = await _raw_query(
            client_session,
            endpoints.submit,
            _submit_payload(uuid4(), compute_pb2.ComputeGoal(steps=1), contract="wrong"),
        )
        assert len(wrong_contract) == 1
        assert decode_error(wrong_contract[0]).reason == "CONTRACT_MISMATCH"

        invalid_bytes = await _raw_query(client_session, endpoints.submit, b"\xff")
        assert decode_error(invalid_bytes[0]).reason == "INVALID_REQUEST"

        bad_uuid = await _raw_query(
            client_session,
            endpoints.submit,
            _submit_payload("not-a-uuid", compute_pb2.ComputeGoal(steps=1)),
        )
        assert decode_error(bad_uuid[0]).reason == "INVALID_REQUEST"

        bad_goal = await _raw_query(
            client_session,
            endpoints.submit,
            action_pb2.SubmitRequest(
                goal_id=str(uuid4()),
                contract=COMPUTE_SPEC.contract,
                payload=b"\xff",
            ).SerializeToString(),
        )
        assert decode_error(bad_goal[0]).reason == "INVALID_REQUEST"

        bad_cancel_contract = await _raw_query(
            client_session,
            endpoints.cancel,
            action_pb2.CancelRequest(
                goal_id=str(uuid4()),
                contract="wrong",
            ).SerializeToString(),
        )
        assert decode_error(bad_cancel_contract[0]).reason == "CONTRACT_MISMATCH"
        invalid_cancel = await _raw_query(client_session, endpoints.cancel, b"\xff")
        assert decode_error(invalid_cancel[0]).reason == "INVALID_REQUEST"

        bad_result_contract = await _raw_query(
            client_session,
            endpoints.get_result,
            action_pb2.GetResultRequest(
                goal_id=str(uuid4()),
                contract="wrong",
            ).SerializeToString(),
        )
        assert decode_error(bad_result_contract[0]).reason == "CONTRACT_MISMATCH"
        unknown_result = await _raw_get_result(client_session, uid, uuid4())
        assert unknown_result.WhichOneof("outcome") == "error"
        assert unknown_result.error.code == error_pb2.ERROR_CODE_UNKNOWN_GOAL


async def _basic_execute(context: ComputeContext) -> ComputeOutcome:
    for step in range(1, context.goal.steps + 1):
        await context.publish_feedback(compute_pb2.ComputeFeedback(done=step))
    return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
