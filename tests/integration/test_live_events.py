"""Integration coverage for LIVE history, overload, and Goal ID dispatch."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

import pytest
import zenoh

from command_platform.contracts.v1 import telemetry_pb2
from command_platform_sdk import (
    LiveRouter,
    Node,
    action_endpoints,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def _client_config(endpoint: str) -> zenoh.Config:
    """Build a client-only configuration for one isolated Router endpoint."""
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
    """Open independent publisher and subscriber Sessions on the same Router."""
    publisher_session = await open_session(_client_config(endpoint))
    subscriber_session = await open_session(_client_config(endpoint))
    try:
        yield publisher_session, subscriber_session
    finally:
        subscriber_session.close()  # pyright: ignore[reportUnknownMemberType]
        publisher_session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Wait for an observable condition without assuming a fixed ordering delay."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _publish_until_event(
    publish: Callable[[], None],
    received: asyncio.Event,
    *,
    timeout: float = 2.0,
) -> None:
    """Repeat a probe until the subscriber reports that it is active."""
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
    assert received.is_set(), "LIVE subscription did not become active"


def _native_matching(querier: zenoh.Querier) -> bool:
    """Read the runtime MatchingStatus object despite the outdated stub type."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


async def _native_query(
    querier: zenoh.Querier,
    payload: bytes,
) -> list[tuple[bool, bytes]]:
    """Issue one native query and return all visible replies."""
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


@pytest.mark.asyncio
async def test_l01_publish_before_subscribe_has_no_history_replay(
    isolated_router: RouterEndpoint,
) -> None:
    """L01: messages published before the subscription are never replayed."""
    async with (
        _sessions(isolated_router.endpoint) as (publisher_session, subscriber_session),
        Node("publisher", publisher_session) as publisher_node,
        Node("subscriber", subscriber_session) as subscriber_node,
    ):
        publisher = publisher_node.create_publisher(
            "test/l01/telemetry",
            telemetry_pb2.Telemetry,
        )
        old_sequences_seen: set[int] = set()
        first_old_event = asyncio.Event()
        all_old_event = asyncio.Event()

        def on_old(message: telemetry_pb2.Telemetry) -> None:
            old_sequences_seen.add(message.sequence)
            if message.sequence == 0:
                first_old_event.set()
            if {0, 1, 2, 3, 4}.issubset(old_sequences_seen):
                all_old_event.set()

        with subscriber_node.create_subscription(
            "test/l01/telemetry",
            telemetry_pb2.Telemetry,
            on_old,
        ):
            await _publish_until_event(
                lambda: publisher.publish(
                    telemetry_pb2.Telemetry(
                        source_id="old",
                        value=1.0,
                        sequence=0,
                    )
                ),
                first_old_event,
            )
            for sequence in range(1, 5):
                publisher.publish(
                    telemetry_pb2.Telemetry(
                        source_id="old",
                        value=1.0,
                        sequence=sequence,
                    )
                )
            await asyncio.wait_for(all_old_event.wait(), timeout=2.0)

        old_received: list[int] = []
        new_received: list[int] = []
        new_event = asyncio.Event()
        router = LiveRouter(
            subscriber_node,
            "test/l01/telemetry",
            telemetry_pb2.Telemetry,
            lambda message: message.source_id,
        )
        router.register("old", lambda message: old_received.append(message.sequence))

        def on_new(message: telemetry_pb2.Telemetry) -> None:
            new_received.append(message.sequence)
            new_event.set()

        router.register("new", on_new)
        await _publish_until_event(
            lambda: publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="new",
                    value=2.0,
                    sequence=6,
                )
            ),
            new_event,
        )
        assert old_received == []
        assert new_received and 6 in new_received
        assert router.dropped_unknown_count == 0


@pytest.mark.asyncio
async def test_l02_bounded_queue_drops_and_native_control_stays_responsive(
    isolated_router: RouterEndpoint,
) -> None:
    """L02: a full bounded LIVE queue drops oldest entries without blocking control."""
    async with (
        _sessions(isolated_router.endpoint) as (publisher_session, subscriber_session),
        Node("publisher", publisher_session) as publisher_node,
        Node("subscriber", subscriber_session, callback_capacity=8) as subscriber_node,
    ):
        publisher = publisher_node.create_publisher(
            "test/l02/telemetry",
            telemetry_pb2.Telemetry,
        )
        received: list[int] = []
        probe_received = asyncio.Event()

        def on_message(message: telemetry_pb2.Telemetry) -> None:
            if message.source_id == "probe":
                probe_received.set()
                return
            received.append(message.sequence)

        subscription = subscriber_node.create_subscription(
            "test/l02/telemetry",
            telemetry_pb2.Telemetry,
            on_message,
        )
        await _publish_until_event(
            lambda: publisher.publish(
                telemetry_pb2.Telemetry(source_id="probe", value=0.0, sequence=0)
            ),
            probe_received,
        )
        await _wait_until(lambda: subscription.pending_count == 0)

        def control_handler(query: zenoh.Query) -> None:
            query.reply(query.key_expr, b"pong")  # pyright: ignore[reportUnknownMemberType]
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with subscriber_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            "test/l02/control",
            zenoh.handlers.Callback(control_handler, indirect=False),
        ):
            control_querier = publisher_session.declare_querier(
                "test/l02/control",
                target=zenoh.QueryTarget.ALL,
                consolidation=zenoh.ConsolidationMode.NONE,
                timeout=10.0,
            )
            try:
                await _wait_until(lambda: _native_matching(control_querier))
                warmup = await _native_query(control_querier, b"")
                assert warmup == [(True, b"pong")]

                go = threading.Event()
                done = threading.Event()
                outcome: dict[str, object] = {}

                def worker() -> None:
                    try:
                        assert go.wait(1.0)
                        for sequence in range(1, 101):
                            publisher.publish(
                                telemetry_pb2.Telemetry(
                                    source_id="live",
                                    value=float(sequence),
                                    sequence=sequence,
                                )
                            )
                        deadline = time.monotonic() + 2.0
                        while (
                            subscription.pending_count + subscription.dropped_count < 100
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.001)
                        outcome["pending"] = subscription.pending_count
                        outcome["dropped"] = subscription.dropped_count
                        replies = _native_replies_sync(control_querier)
                        outcome["control"] = replies
                    except BaseException as exc:
                        outcome["error"] = f"{type(exc).__name__}: {exc}"
                    finally:
                        done.set()

                worker_thread = threading.Thread(target=worker)
                worker_thread.start()
                go.set()
                # Block the event loop so the bounded LIVE queue cannot drain yet.
                assert done.wait(5.0), f"worker did not complete: {outcome}"
                worker_thread.join(timeout=1.0)
                assert "error" not in outcome, outcome
                assert outcome["control"] == [(True, b"pong")], outcome
                assert outcome["pending"] == 8, outcome
                assert outcome["dropped"] == 92, outcome
                assert subscription.pending_count == 8
                assert subscription.dropped_count == 92
                assert received == []

                await _wait_until(lambda: subscription.pending_count == 0 and len(received) == 8)
                assert received == list(range(93, 101))
                assert subscription.dropped_count == 92
            finally:
                control_querier.undeclare()  # pyright: ignore[reportUnknownMemberType]


def _native_replies_sync(querier: zenoh.Querier) -> list[tuple[bool, bytes]]:
    """Read one native query synchronously from a worker thread."""
    handler = querier.get(handler=zenoh.handlers.FifoChannel(4))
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


@pytest.mark.asyncio
async def test_l02_unregister_with_backlog_discards_queued_callbacks(
    isolated_router: RouterEndpoint,
) -> None:
    """L02: closing a subscription with queued samples delivers no late callbacks."""
    async with (
        _sessions(isolated_router.endpoint) as (publisher_session, subscriber_session),
        Node("publisher", publisher_session) as publisher_node,
        Node("subscriber", subscriber_session, callback_capacity=8) as subscriber_node,
    ):
        publisher = publisher_node.create_publisher(
            "test/l02/unregister",
            telemetry_pb2.Telemetry,
        )
        received: list[int] = []
        probe_received = asyncio.Event()

        def on_message(message: telemetry_pb2.Telemetry) -> None:
            if message.source_id == "probe":
                probe_received.set()
                return
            received.append(message.sequence)

        subscription = subscriber_node.create_subscription(
            "test/l02/unregister",
            telemetry_pb2.Telemetry,
            on_message,
        )
        await _publish_until_event(
            lambda: publisher.publish(
                telemetry_pb2.Telemetry(source_id="probe", value=0.0, sequence=0)
            ),
            probe_received,
        )
        await _wait_until(lambda: subscription.pending_count == 0)

        go = threading.Event()
        done = threading.Event()
        outcome: dict[str, object] = {}

        def worker() -> None:
            try:
                assert go.wait(1.0)
                for sequence in range(1, 101):
                    publisher.publish(
                        telemetry_pb2.Telemetry(
                            source_id="backlog",
                            value=float(sequence),
                            sequence=sequence,
                        )
                    )
                deadline = time.monotonic() + 2.0
                while (
                    subscription.pending_count + subscription.dropped_count < 100
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.001)
                outcome["pending"] = subscription.pending_count
                outcome["dropped"] = subscription.dropped_count
            except BaseException as exc:
                outcome["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                done.set()

        worker_thread = threading.Thread(target=worker)
        worker_thread.start()
        go.set()
        assert done.wait(5.0), f"worker did not complete: {outcome}"
        worker_thread.join(timeout=1.0)
        assert "error" not in outcome, outcome
        assert outcome["pending"] == 8, outcome
        assert outcome["dropped"] == 92, outcome
        assert received == []

        # Close synchronously before yielding to the event loop.
        subscription.close()
        assert subscription.is_closed
        assert subscription.pending_count == 0
        await asyncio.sleep(0)
        assert received == []
        assert subscription.pending_count == 0


@pytest.mark.asyncio
async def test_l03_goal_id_isolation_and_result_independent_of_last_status(
    isolated_router: RouterEndpoint,
) -> None:
    """L03: feedback/status route by Goal ID and result retrieval survives a lost status."""
    endpoints = action_endpoints("test/action/navigation")
    async with (
        _sessions(isolated_router.endpoint) as (publisher_session, subscriber_session),
        Node("publisher", publisher_session) as publisher_node,
        Node("subscriber", subscriber_session) as subscriber_node,
    ):
        feedback_publisher = publisher_node.create_publisher(
            endpoints.feedback,
            action_pb2.FeedbackEvent,
        )
        status_publisher = publisher_node.create_publisher(
            endpoints.status,
            action_pb2.StatusEvent,
        )
        feedback_router = LiveRouter(
            subscriber_node,
            endpoints.feedback,
            action_pb2.FeedbackEvent,
            lambda event: event.goal_id,
        )
        status_router = LiveRouter(
            subscriber_node,
            endpoints.status,
            action_pb2.StatusEvent,
            lambda event: event.goal_id,
        )

        feedback_received: dict[str, list[int]] = {"goal-a": [], "goal-b": []}
        status_received: dict[str, list[int]] = {"goal-a": [], "goal-b": []}
        all_feedback = asyncio.Event()
        all_status = asyncio.Event()

        def on_feedback(event: action_pb2.FeedbackEvent) -> None:
            feedback_received[event.goal_id].append(event.sequence)
            if len(feedback_received["goal-a"]) == 2 and len(feedback_received["goal-b"]) == 2:
                all_feedback.set()

        def on_status(event: action_pb2.StatusEvent) -> None:
            status_received[event.goal_id].append(int(event.status))
            expected_statuses = (
                int(action_pb2.GOAL_STATUS_ACCEPTED),
                int(action_pb2.GOAL_STATUS_EXECUTING),
            )
            if all(
                tuple(status_received[goal]) == expected_statuses for goal in ("goal-a", "goal-b")
            ):
                all_status.set()

        feedback_router.register("goal-a", on_feedback)
        feedback_router.register("goal-b", on_feedback)
        status_router.register("goal-a", on_status)
        status_router.register("goal-b", on_status)

        feedback_probe = asyncio.Event()
        status_probe = asyncio.Event()
        feedback_router.register(
            "probe",
            lambda _event: feedback_probe.set(),
        )
        status_router.register(
            "probe",
            lambda _event: status_probe.set(),
        )
        await _publish_until_event(
            lambda: feedback_publisher.publish(
                action_pb2.FeedbackEvent(goal_id="probe", sequence=0, payload=b"")
            ),
            feedback_probe,
        )
        await _publish_until_event(
            lambda: status_publisher.publish(action_pb2.StatusEvent(goal_id="probe", revision=0)),
            status_probe,
        )

        for goal in ("goal-a", "goal-b"):
            for sequence in (1, 2):
                feedback_publisher.publish(
                    action_pb2.FeedbackEvent(
                        goal_id=goal,
                        sequence=sequence,
                        payload=f"{goal}:{sequence}".encode(),
                    )
                )
            status_publisher.publish(
                action_pb2.StatusEvent(
                    goal_id=goal,
                    status=action_pb2.GOAL_STATUS_ACCEPTED,
                    revision=1,
                )
            )
            status_publisher.publish(
                action_pb2.StatusEvent(
                    goal_id=goal,
                    status=action_pb2.GOAL_STATUS_EXECUTING,
                    revision=2,
                )
            )

        await asyncio.wait_for(all_feedback.wait(), timeout=2.0)
        await asyncio.wait_for(all_status.wait(), timeout=2.0)
        assert feedback_received == {"goal-a": [1, 2], "goal-b": [1, 2]}
        assert status_received == {
            "goal-a": [int(action_pb2.GOAL_STATUS_ACCEPTED), int(action_pb2.GOAL_STATUS_EXECUTING)],
            "goal-b": [int(action_pb2.GOAL_STATUS_ACCEPTED), int(action_pb2.GOAL_STATUS_EXECUTING)],
        }

        # Lose the final status for goal-b by removing its route before publishing.
        assert status_router.unregister("goal-b")
        status_publisher.publish(
            action_pb2.StatusEvent(
                goal_id="goal-b",
                status=action_pb2.GOAL_STATUS_SUCCEEDED,
                revision=3,
            )
        )
        await _wait_until(lambda: status_router.dropped_unknown_count >= 1)
        assert status_received["goal-b"] == [
            int(action_pb2.GOAL_STATUS_ACCEPTED),
            int(action_pb2.GOAL_STATUS_EXECUTING),
        ]

        late_status: list[int] = []
        status_router.register("goal-b", lambda event: late_status.append(int(event.status)))
        await asyncio.sleep(0)
        assert late_status == []

        def result_handler(query: zenoh.Query) -> None:
            reply = action_pb2.GetResultReply(
                result=action_pb2.GoalResult(
                    status=action_pb2.GOAL_STATUS_SUCCEEDED,
                    result=b"goal-b-result",
                )
            )
            query.reply(query.key_expr, reply.SerializeToString())  # pyright: ignore[reportUnknownMemberType]
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with publisher_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            endpoints.get_result,
            zenoh.handlers.Callback(result_handler, indirect=False),
            complete=True,
        ):
            result_querier = subscriber_session.declare_querier(
                endpoints.get_result,
                target=zenoh.QueryTarget.ALL,
                consolidation=zenoh.ConsolidationMode.NONE,
                timeout=10.0,
            )
            try:
                await _wait_until(lambda: _native_matching(result_querier))
                replies = await _native_query(
                    result_querier,
                    action_pb2.GetResultRequest(goal_id="goal-b").SerializeToString(),
                )
            finally:
                result_querier.undeclare()  # pyright: ignore[reportUnknownMemberType]

        assert len(replies) == 1
        assert replies[0][0]
        result_reply = action_pb2.GetResultReply.FromString(replies[0][1])
        assert result_reply.WhichOneof("outcome") == "result"
        assert result_reply.result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert result_reply.result.result == b"goal-b-result"
        assert feedback_received == {"goal-a": [1, 2], "goal-b": [1, 2]}
