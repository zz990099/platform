"""Real SDK/Router coverage for Descriptor-bound LIVE Event nodes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import pytest
import zenoh
from google.protobuf import message
from py_trees.behaviour import Behaviour
from py_trees.common import Status

import command_platform_behavior_tree.binding as binding_module
from command_platform.examples.v1 import telemetry_pb2
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    ConstantBinding,
    ExecutionContext,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    OutputBinding,
    PortSpec,
    ReferenceBinding,
    bind_publish_event,
    bind_wait_event,
)
from command_platform_sdk import (
    Node,
    Subscription,
    SubscriptionCallback,
    client_session_config,
    open_session,
)
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


class _CountingEventNode(Node):
    """Integration fixture that counts short-lived WaitEvent Node/subscription cleanup."""

    created = 0
    subscription_calls = 0
    closed = 0

    @classmethod
    def reset(cls) -> None:
        cls.created = 0
        cls.subscription_calls = 0
        cls.closed = 0

    def __init__(self, name: str, session: zenoh.Session) -> None:
        type(self).created += 1
        super().__init__(name, session)

    def create_subscription[MessageT: message.Message](
        self,
        uid: str,
        message_type: type[MessageT],
        callback: SubscriptionCallback[MessageT],
    ) -> Subscription[MessageT]:
        type(self).subscription_calls += 1
        return super().create_subscription(uid, message_type, callback)

    async def close(self) -> None:
        await super().close()
        type(self).closed += 1


def _context(
    node: Node | None = None,
    runtime: NodeRuntime | None = None,
    *,
    cleanup_timeout_s: float = 1.0,
) -> ExecutionContext:
    dependencies: dict[str, object] = {}
    if node is not None:
        dependencies["node"] = node
    if runtime is not None:
        dependencies[NODE_RUNTIME_DEPENDENCY] = runtime
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies=dependencies,
        cleanup_timeout_s=cleanup_timeout_s,
        node_registry=None,
    )


def _root(
    registry: NodeRegistry,
    plan: NodePlan,
    context: ExecutionContext,
) -> Behaviour:
    return registry.make_tree_factory(plan)(context, context.blackboard)


def _tick(node: Behaviour) -> Status:
    for _ in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 3.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.002)


async def _drive_node(node: Behaviour, *, timeout_s: float = 3.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("bound Event node did not reach a terminal status")
        await asyncio.sleep(0.002)


@asynccontextmanager
async def _sessions(
    endpoint: str,
    count: int,
) -> AsyncGenerator[tuple[zenoh.Session, ...], None]:
    sessions: list[zenoh.Session] = []
    try:
        for _index in range(count):
            sessions.append(await open_session(client_session_config(endpoint)))
        yield tuple(sessions)
    finally:
        for session in reversed(sessions):
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _wait_registry(
    *,
    name: str,
    uid: str,
    filter_ports: tuple[PortSpec, ...] = (),
    event_filter: Callable[[telemetry_pb2.Telemetry, Mapping[str, object]], bool] | None = None,
) -> NodeRegistry:
    registry = NodeRegistry()
    registry.register(
        bind_wait_event(
            name=name,
            uid=uid,
            message_type=telemetry_pb2.Telemetry,
            inputs=filter_ports or None,
            filter=event_filter,
        )
    )
    registry.freeze()
    return registry


def _wait_plan(
    name: str,
    *,
    timeout_ms: int,
    filter_input_names: tuple[str, ...] = (),
    bind_output: bool = True,
) -> NodePlan:
    inputs: dict[str, object] = {
        "wait_timeout_ms": ConstantBinding(timeout_ms),
    }
    for port_name in filter_input_names:
        inputs[port_name] = ReferenceBinding(port_name, shared=True)
    outputs: dict[str, object] = {}
    if bind_output:
        outputs["message"] = OutputBinding("message", shared=True)
    return NodePlan(name, inputs=inputs, outputs=outputs)


@pytest.mark.asyncio
async def test_wait_event_filters_snapshots_no_replay_and_reenters_real_router(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-07: explicit filter inputs snapshot, LIVE drops old messages, reentry resubscribes."""
    _CountingEventNode.reset()
    monkeypatch.setattr(binding_module, "Node", _CountingEventNode)
    uid = "stage2/phase3/event/filtered"

    def matches(
        message_value: telemetry_pb2.Telemetry,
        inputs: Mapping[str, object],
    ) -> bool:
        return message_value.source_id == inputs["source_id"] and message_value.value >= cast(
            float, inputs["minimum"]
        )

    async with (
        _sessions(isolated_router.endpoint, 2) as (publisher_session, waiter_session),
        Node("phase3-event-publisher", publisher_session) as publisher_node,
        Node("phase3-event-filtered-waiter", waiter_session) as waiter_node,
    ):
        publisher = publisher_node.create_publisher(uid, telemetry_pb2.Telemetry)
        publisher.publish(telemetry_pb2.Telemetry(source_id="match", value=3.0, sequence=1))

        registry = _wait_registry(
            name="WaitTelemetry",
            uid=uid,
            filter_ports=(
                PortSpec("source_id", str),
                PortSpec("minimum", float),
            ),
            event_filter=matches,
        )
        context = _context(waiter_node)
        context.blackboard.set_shared("source_id", "match")
        context.blackboard.set_shared("minimum", 2.0)
        node = _root(
            registry,
            _wait_plan(
                "WaitTelemetry",
                timeout_ms=2000,
                filter_input_names=("source_id", "minimum"),
            ),
            context,
        )
        assert _tick(node) is Status.RUNNING

        context.blackboard.set_shared("source_id", "mutated")
        context.blackboard.set_shared("minimum", 10.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        published_match_sequences: set[int] = set()
        sequence = 10
        status = Status.RUNNING
        while loop.time() < deadline:
            publisher.publish(
                telemetry_pb2.Telemetry(source_id="mutated", value=20.0, sequence=sequence)
            )
            sequence += 1
            publisher.publish(
                telemetry_pb2.Telemetry(source_id="match", value=1.0, sequence=sequence)
            )
            sequence += 1
            published_match_sequences.add(sequence)
            publisher.publish(
                telemetry_pb2.Telemetry(source_id="match", value=3.0, sequence=sequence)
            )
            sequence += 1
            status = _tick(node)
            if status is not Status.RUNNING:
                break
            await asyncio.sleep(0.002)
        assert status is Status.SUCCESS
        first_output = cast(telemetry_pb2.Telemetry, context.blackboard.get_shared("message"))
        assert first_output.source_id == "match"
        assert first_output.sequence in published_match_sequences
        assert first_output.sequence != 1
        assert context.scope.pending_task_count == 0
        assert _CountingEventNode.created == 1
        assert _CountingEventNode.subscription_calls == 1
        assert _CountingEventNode.closed == 1

        context.blackboard.set_shared("source_id", "reentry-target")
        context.blackboard.set_shared("minimum", 0.0)
        assert _tick(node) is Status.RUNNING
        deadline = loop.time() + 3.0
        reentry_sequences: set[int] = set()
        status = Status.RUNNING
        while loop.time() < deadline:
            publisher.publish(
                telemetry_pb2.Telemetry(source_id="reentry-decoy", value=3.0, sequence=sequence)
            )
            sequence += 1
            match_sequence = sequence
            publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="reentry-target",
                    value=5.0,
                    sequence=match_sequence,
                )
            )
            reentry_sequences.add(match_sequence)
            sequence += 1
            status = _tick(node)
            if status is not Status.RUNNING:
                break
            await asyncio.sleep(0.002)
        assert status is Status.SUCCESS
        second_output = cast(telemetry_pb2.Telemetry, context.blackboard.get_shared("message"))
        assert second_output.source_id == "reentry-target"
        assert second_output.sequence in reentry_sequences
        assert _CountingEventNode.created == 2
        assert _CountingEventNode.subscription_calls == 2
        assert _CountingEventNode.closed == 2
        assert context.scope.pending_task_count == 0
        assert not waiter_node.is_closed
        assert not publisher_node.is_closed
        assert not waiter_session.is_closed()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_wait_event_without_filter_ignores_pre_subscription_message_real_router(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-07: no-filter accepts a live message and never replays an older publication."""
    _CountingEventNode.reset()
    monkeypatch.setattr(binding_module, "Node", _CountingEventNode)
    uid = "stage2/phase3/event/unfiltered"

    async with (
        _sessions(isolated_router.endpoint, 2) as (publisher_session, waiter_session),
        Node("phase3-unfiltered-publisher", publisher_session) as publisher_node,
        Node("phase3-unfiltered-waiter", waiter_session) as waiter_node,
    ):
        publisher = publisher_node.create_publisher(uid, telemetry_pb2.Telemetry)
        publisher.publish(telemetry_pb2.Telemetry(source_id="pre", value=0.0, sequence=1))
        registry = _wait_registry(name="WaitTelemetry", uid=uid)
        context = _context(waiter_node)
        node = _root(
            registry,
            _wait_plan("WaitTelemetry", timeout_ms=2000),
            context,
        )
        assert _tick(node) is Status.RUNNING

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        status = Status.RUNNING
        sequence = 100
        while loop.time() < deadline:
            publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="live",
                    value=4.0,
                    sequence=sequence,
                )
            )
            status = _tick(node)
            if status is not Status.RUNNING:
                break
            await asyncio.sleep(0.002)
        assert status is Status.SUCCESS
        output = cast(telemetry_pb2.Telemetry, context.blackboard.get_shared("message"))
        assert output.source_id == "live"
        assert output.sequence >= 100
        assert output.sequence != 1
        assert _CountingEventNode.created == 1
        assert _CountingEventNode.closed == 1
        assert context.scope.pending_task_count == 0
        assert not waiter_session.is_closed()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_wait_event_stop_before_subscription_and_timeout_real_router(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-08/R1: pre-subscription stop creates no entity; timeout closes the local Node."""
    _CountingEventNode.reset()
    monkeypatch.setattr(binding_module, "Node", _CountingEventNode)
    uid = "stage2/phase3/event/timeout"

    async with (
        _sessions(isolated_router.endpoint, 2) as (_publisher_session, waiter_session),
        Node("phase3-timeout-waiter", waiter_session) as waiter_node,
    ):
        registry = _wait_registry(name="WaitTelemetry", uid=uid)
        stop_context = _context(waiter_node)
        stop_node = _root(
            registry,
            _wait_plan("WaitTelemetry", timeout_ms=500),
            stop_context,
        )
        assert _tick(stop_node) is Status.RUNNING
        stop_node.stop(Status.INVALID)
        assert await stop_context.scope.wait_cleanup(deadline=stop_context.clock() + 1.0)
        assert _CountingEventNode.created == 0
        assert _CountingEventNode.subscription_calls == 0
        assert stop_context.scope.pending_task_count == 0

        sentinel = telemetry_pb2.Telemetry(source_id="sentinel", value=9.0, sequence=99)
        timeout_context = _context(waiter_node)
        timeout_context.blackboard.set_shared("message", sentinel)
        timeout_node = _root(
            registry,
            _wait_plan("WaitTelemetry", timeout_ms=30),
            timeout_context,
        )
        assert _tick(timeout_node) is Status.RUNNING
        assert await _drive_node(timeout_node) is Status.FAILURE
        assert cast(Any, timeout_node).last_failure_reason == "WAIT_TIMEOUT"
        assert timeout_context.blackboard.get_shared("message") == sentinel
        assert _CountingEventNode.created == 1
        assert _CountingEventNode.subscription_calls == 1
        assert _CountingEventNode.closed == 1
        assert timeout_context.scope.pending_task_count == 0
        assert not waiter_node.is_closed


@pytest.mark.asyncio
async def test_wait_event_filter_failure_and_stop_during_wait_real_router(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-08: filter failure terminates the subscription; stop rejects late callbacks."""
    _CountingEventNode.reset()
    monkeypatch.setattr(binding_module, "Node", _CountingEventNode)
    failure_uid = "stage2/phase3/event/filter-failure"
    stop_uid = "stage2/phase3/event/stop-late"

    def failing_filter(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        raise RuntimeError("filter failed")

    async with (
        _sessions(isolated_router.endpoint, 2) as (publisher_session, waiter_session),
        Node("phase3-event-failure-publisher", publisher_session) as publisher_node,
        Node("phase3-event-failure-waiter", waiter_session) as waiter_node,
    ):
        publisher = publisher_node.create_publisher(
            failure_uid,
            telemetry_pb2.Telemetry,
        )
        sentinel = telemetry_pb2.Telemetry(source_id="sentinel", value=9.0, sequence=99)
        failure_context = _context(waiter_node)
        failure_context.blackboard.set_shared("message", sentinel)
        failure_node = _root(
            _wait_registry(
                name="WaitTelemetry",
                uid=failure_uid,
                event_filter=failing_filter,
            ),
            _wait_plan("WaitTelemetry", timeout_ms=1500),
            failure_context,
        )
        assert _tick(failure_node) is Status.RUNNING

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        status = Status.RUNNING
        while loop.time() < deadline:
            publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="trigger",
                    value=1.0,
                    sequence=7,
                )
            )
            status = _tick(failure_node)
            if status is not Status.RUNNING:
                break
            await asyncio.sleep(0.002)
        assert status is Status.FAILURE
        assert cast(Any, failure_node).last_failure_reason == "FILTER_ERROR:RuntimeError"
        assert failure_context.blackboard.get_shared("message") == sentinel
        assert _CountingEventNode.created == 1
        assert _CountingEventNode.closed == 1

        _CountingEventNode.reset()
        observed = asyncio.Event()

        def record_probe(
            _message: telemetry_pb2.Telemetry,
            _inputs: Mapping[str, object],
        ) -> bool:
            observed.set()
            return False

        stop_publisher = publisher_node.create_publisher(
            stop_uid,
            telemetry_pb2.Telemetry,
        )
        stop_context = _context(waiter_node)
        stop_context.blackboard.set_shared("message", sentinel)
        stop_node = _root(
            _wait_registry(
                name="WaitTelemetry",
                uid=stop_uid,
                event_filter=record_probe,
            ),
            _wait_plan("WaitTelemetry", timeout_ms=1500),
            stop_context,
        )
        assert _tick(stop_node) is Status.RUNNING
        deadline = loop.time() + 3.0
        while not observed.is_set():
            if loop.time() >= deadline:
                raise AssertionError("probe message was not delivered")
            stop_publisher.publish(
                telemetry_pb2.Telemetry(source_id="probe", value=1.0, sequence=8)
            )
            assert _tick(stop_node) is Status.RUNNING
            await asyncio.sleep(0.002)

        stop_node.stop(Status.INVALID)
        assert await stop_context.scope.wait_cleanup(deadline=stop_context.clock() + 1.0)
        stop_publisher.publish(telemetry_pb2.Telemetry(source_id="late", value=2.0, sequence=9))
        await asyncio.sleep(0.01)
        assert stop_context.blackboard.get_shared("message") == sentinel
        assert _CountingEventNode.created == 1
        assert _CountingEventNode.subscription_calls == 1
        assert _CountingEventNode.closed == 1
        assert stop_context.scope.pending_task_count == 0
        assert not waiter_session.is_closed()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_wait_event_100_real_loopback_activations_return_to_baseline(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-08: 100 real loopback activations close every short Node and subscription."""
    _CountingEventNode.reset()
    monkeypatch.setattr(binding_module, "Node", _CountingEventNode)
    uid = "stage2/phase3/event/cycles"

    async with (
        _sessions(isolated_router.endpoint, 2) as (publisher_session, waiter_session),
        Node("phase3-cycles-publisher", publisher_session) as publisher_node,
        Node("phase3-cycles-waiter", waiter_session) as waiter_node,
    ):
        publisher = publisher_node.create_publisher(uid, telemetry_pb2.Telemetry)

        def matches_cycle(
            message_value: telemetry_pb2.Telemetry,
            inputs: Mapping[str, object],
        ) -> bool:
            return message_value.source_id == inputs["source_id"]

        registry = _wait_registry(
            name="WaitTelemetry",
            uid=uid,
            filter_ports=(PortSpec("source_id", str),),
            event_filter=matches_cycle,
        )
        context = _context(waiter_node)
        node = _root(
            registry,
            _wait_plan(
                "WaitTelemetry",
                timeout_ms=3000,
                filter_input_names=("source_id",),
            ),
            context,
        )
        loop = asyncio.get_running_loop()
        for index in range(100):
            # In-flight samples from the previous activation are not SDK history;
            # bind each activation to its own phase so only the current cycle matches.
            context.blackboard.set_shared("source_id", f"cycle-{index}")
            assert _tick(node) is Status.RUNNING
            deadline = loop.time() + 3.0
            sequence = 10_000 + index
            status = Status.RUNNING
            while loop.time() < deadline:
                publisher.publish(
                    telemetry_pb2.Telemetry(
                        source_id=f"cycle-{index}",
                        value=float(index),
                        sequence=sequence,
                    )
                )
                status = _tick(node)
                if status is not Status.RUNNING:
                    break
                await asyncio.sleep(0.001)
            assert status is Status.SUCCESS
            output = cast(
                telemetry_pb2.Telemetry,
                context.blackboard.get_shared("message"),
            )
            assert output.source_id == f"cycle-{index}"
            assert output.sequence == sequence

        assert _CountingEventNode.created == 100
        assert _CountingEventNode.subscription_calls == 100
        assert _CountingEventNode.closed == 100
        assert context.scope.pending_task_count == 0
        assert not publisher_node.is_closed
        assert not waiter_node.is_closed
        assert not waiter_session.is_closed()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_publish_event_delivers_once_per_activation_and_without_subscribers(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-09: fixed-UID Publisher is reused; no-subscriber publish is local success."""
    uid = "stage2/phase3/event/published"
    no_subscriber_uid = "stage2/phase3/event/no-subscriber"
    received: list[telemetry_pb2.Telemetry] = []
    delivered = asyncio.Event()

    def receive(message_value: telemetry_pb2.Telemetry) -> None:
        captured = telemetry_pb2.Telemetry()
        captured.CopyFrom(message_value)
        received.append(captured)
        if captured.source_id == "publish":
            delivered.set()

    async with (
        _sessions(isolated_router.endpoint, 3) as (
            probe_session,
            publisher_session,
            subscriber_session,
        ),
        Node("phase3-event-probe", probe_session) as probe_node,
        Node("phase3-event-publish-root", publisher_session) as publisher_node,
        Node("phase3-event-subscriber", subscriber_session) as subscriber_node,
    ):
        subscriber_node.create_subscription(
            uid,
            telemetry_pb2.Telemetry,
            receive,
        )
        warmup = probe_node.create_publisher(uid, telemetry_pb2.Telemetry)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while not any(item.source_id == "probe" for item in received):
            if loop.time() >= deadline:
                raise AssertionError("LIVE subscription did not become active")
            warmup.publish(telemetry_pb2.Telemetry(source_id="probe", value=0.0, sequence=0))
            await asyncio.sleep(0.002)
        received.clear()

        registry = NodeRegistry()
        registry.register(
            bind_publish_event(
                name="PublishTelemetry",
                uid=uid,
                message_type=telemetry_pb2.Telemetry,
                inputs=["source_id", "value", "sequence"],
            )
        )
        registry.register(
            bind_publish_event(
                name="PublishNoSubscriber",
                uid=no_subscriber_uid,
                message_type=telemetry_pb2.Telemetry,
                inputs=["source_id", "value", "sequence"],
            )
        )
        registry.freeze()
        runtime = NodeRuntime(publisher_node)
        cached = runtime.publisher(uid, telemetry_pb2.Telemetry)
        context = _context(runtime=runtime)
        context.blackboard.set_shared("source_id", "publish")
        context.blackboard.set_shared("value", 2.5)
        context.blackboard.set_shared("sequence", 42)
        publish_plan = NodePlan(
            "PublishTelemetry",
            inputs={
                "source_id": ReferenceBinding("source_id", shared=True),
                "value": ReferenceBinding("value", shared=True),
                "sequence": ReferenceBinding("sequence", shared=True),
            },
        )
        node = _root(registry, publish_plan, context)

        assert _tick(node) is Status.SUCCESS
        await asyncio.wait_for(delivered.wait(), timeout=3.0)
        await _wait_until(
            lambda: any(item.source_id == "publish" and item.sequence == 42 for item in received)
        )
        assert not cached.is_closed

        delivered.clear()
        context.blackboard.set_shared("sequence", 43)
        assert _tick(node) is Status.SUCCESS
        await _wait_until(
            lambda: {item.sequence for item in received if item.source_id == "publish"} >= {42, 43}
        )
        publish_sequences = [item.sequence for item in received if item.source_id == "publish"]
        assert publish_sequences.count(42) == 1
        assert publish_sequences.count(43) == 1
        assert runtime.publisher(uid, telemetry_pb2.Telemetry) is cached
        assert not cached.is_closed

        no_subscriber_plan = NodePlan(
            "PublishNoSubscriber",
            inputs={
                "source_id": ConstantBinding("local"),
                "value": ConstantBinding(1.0),
                "sequence": ConstantBinding(7),
            },
        )
        no_subscriber = _root(registry, no_subscriber_plan, context)
        assert _tick(no_subscriber) is Status.SUCCESS
        assert not publisher_node.is_closed
        assert not subscriber_node.is_closed
        assert not subscriber_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
