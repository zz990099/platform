"""LiveRouter key dispatch, membership, backpressure counters, and close tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import cast

import pytest
import zenoh

from command_platform.contracts.v1 import telemetry_pb2
from command_platform_sdk import (
    LiveRouter,
    Node,
    NodeClosedError,
    SubscriptionCallback,
)

pytestmark = pytest.mark.unit


@dataclass
class FakeSubscriber:
    """Minimal native subscriber double that emits serialized samples."""

    uid: str
    handler: Callable[[object], object]
    session: FakeSession
    undeclared: bool = False

    def emit(self, payload: bytes) -> None:
        """Deliver one payload through the native callback boundary."""
        self.handler(
            cast(
                zenoh.Sample,
                SimpleNamespace(payload=zenoh.ZBytes(payload)),
            )
        )

    def undeclare(self) -> None:
        """Record one native subscriber release."""
        if self.undeclared:
            raise RuntimeError("subscriber already undeclared")
        self.undeclared = True
        self.session.undeclare_log.append(self.uid)


class FakeSession:
    """Minimal shared-session double for LiveRouter unit tests."""

    def __init__(self) -> None:
        self.closed = False
        self.subscribers: list[FakeSubscriber] = []
        self.undeclare_log: list[str] = []

    def is_closed(self) -> bool:
        """Return the configured native Session state."""
        return self.closed

    def declare_subscriber(self, uid: object, handler: object) -> object:
        """Create a fake Subscriber backed by the provided callback handler."""
        if not callable(handler):
            raise TypeError("subscriber handler must be callable")
        subscriber = FakeSubscriber(
            uid=str(uid),
            handler=cast(Callable[[object], object], handler),
            session=self,
        )
        self.subscribers.append(subscriber)
        return subscriber


def _session() -> tuple[FakeSession, zenoh.Session]:
    """Create one fake session behind the native type boundary."""
    fake = FakeSession()
    return fake, cast(zenoh.Session, fake)


def _telemetry(source_id: str, sequence: int = 0) -> bytes:
    """Build one serialized Telemetry sample."""
    return telemetry_pb2.Telemetry(
        source_id=source_id,
        value=1.5,
        sequence=sequence,
    ).SerializeToString()


async def _run_loop_turn() -> None:
    """Run callbacks queued before this barrier."""
    event = asyncio.Event()
    asyncio.get_running_loop().call_soon(event.set)
    await event.wait()


@pytest.mark.asyncio
async def test_live_router_dispatch_unknown_and_no_history() -> None:
    """Routes are keyed, unknown messages drop, and unregistered history is not cached."""
    fake, native_session = _session()
    node = Node("live-node", native_session)
    router = LiveRouter(
        node,
        "test/live/telemetry",
        telemetry_pb2.Telemetry,
        lambda message: message.source_id,
    )
    subscriber = fake.subscribers[-1]

    old = _telemetry("old")
    subscriber.emit(old)
    await _run_loop_turn()
    assert router.dropped_unknown_count == 1
    assert router.handlers_count == 0

    received_a: list[str] = []
    received_b: list[str] = []
    router.register("a", lambda message: received_a.append(message.source_id))
    router.register("b", lambda message: received_b.append(message.source_id))
    assert router.handlers_count == 2

    subscriber.emit(_telemetry("a", 1))
    subscriber.emit(_telemetry("b", 2))
    subscriber.emit(_telemetry("a", 3))
    await _run_loop_turn()
    assert received_a == ["a", "a"]
    assert received_b == ["b"]

    # A key registered after an event does not receive that event.
    subscriber.emit(_telemetry("late", 4))
    await _run_loop_turn()
    received_late: list[int] = []
    router.register("late", lambda message: received_late.append(message.sequence))
    await _run_loop_turn()
    assert received_late == []
    subscriber.emit(_telemetry("late", 5))
    await _run_loop_turn()
    assert received_late == [5]

    assert router.unregister("a")
    assert not router.unregister("missing")
    subscriber.emit(_telemetry("a", 6))
    await _run_loop_turn()
    assert received_a == ["a", "a"]
    assert router.dropped_unknown_count == 3
    assert router.handlers_count == 2
    assert router.uid == "test/live/telemetry"
    assert router.message_type is telemetry_pb2.Telemetry
    assert not router.is_closed

    with pytest.raises(ValueError, match="non-empty string"):
        router.register("", lambda _message: None)
    with pytest.raises(ValueError, match="non-empty string"):
        router.register("   ", lambda _message: None)
    with pytest.raises(ValueError, match="already registered"):
        router.register("b", lambda _message: None)
    with pytest.raises(TypeError, match="synchronous callable"):
        router.register(
            "bad-non-callable",
            cast(
                SubscriptionCallback[telemetry_pb2.Telemetry],
                object(),
            ),
        )

    async def async_handler(_message: telemetry_pb2.Telemetry) -> None:
        return None

    with pytest.raises(TypeError, match="synchronous callable"):
        router.register(
            "bad-async",
            cast(
                SubscriptionCallback[telemetry_pb2.Telemetry],
                async_handler,
            ),
        )

    class AsyncCallable:
        async def __call__(self, _message: telemetry_pb2.Telemetry) -> None:
            return None

    with pytest.raises(TypeError, match="synchronous callable"):
        router.register(
            "bad-async-callable",
            cast(
                SubscriptionCallback[telemetry_pb2.Telemetry],
                AsyncCallable(),
            ),
        )

    class SyncCallable:
        def __call__(self, message: telemetry_pb2.Telemetry) -> None:
            received_b.append(f"callable:{message.source_id}")

    router.register(
        "callable",
        cast(
            SubscriptionCallback[telemetry_pb2.Telemetry],
            SyncCallable(),
        ),
    )
    subscriber.emit(_telemetry("callable", 7))
    await _run_loop_turn()
    assert received_b == ["b", "callable:callable"]

    router.close()
    assert router.is_closed
    assert router.handlers_count == 0
    assert subscriber.undeclared
    router.close()
    assert fake.undeclare_log == ["test/live/telemetry"]
    with pytest.raises(NodeClosedError, match="closed"):
        router.register("after-close", lambda _message: None)
    with pytest.raises(NodeClosedError, match="closed"), router:
        pass
    await node.close()


@pytest.mark.asyncio
async def test_live_router_exposes_backpressure_and_node_close() -> None:
    """Router counters mirror the bounded Subscription and Node close is idempotent."""
    fake, native_session = _session()
    node = Node(
        "backpressure-node",
        native_session,
        callback_capacity=1,
        max_message_bytes=64,
    )
    router = LiveRouter(
        node,
        "test/live/bounded",
        telemetry_pb2.Telemetry,
        lambda message: message.source_id,
    )
    subscriber = fake.subscribers[-1]
    received: list[int] = []
    router.register("bounded", lambda message: received.append(message.sequence))

    subscriber.emit(_telemetry("bounded", 1))
    subscriber.emit(_telemetry("bounded", 2))
    assert router.pending_count == 1
    assert router.dropped_count == 1
    subscriber.emit(b"x" * 65)
    assert router.rejected_count == 1
    await _run_loop_turn()
    assert received == [2]
    assert router.pending_count == 0

    subscriber.emit(b"\xff")
    await _run_loop_turn()
    assert router.rejected_count == 2

    # Closing the Node also closes the router-owned Subscription.
    await node.close()
    assert router.is_closed
    assert subscriber.undeclared
    late_handler = subscriber.handler
    late_handler(
        cast(
            zenoh.Sample,
            SimpleNamespace(payload=zenoh.ZBytes(_telemetry("bounded", 3))),
        )
    )
    await _run_loop_turn()
    assert received == [2]
    with pytest.raises(NodeClosedError, match="closed"):
        router.register("after-node-close", lambda _message: None)

    # Explicit context-manager close is also idempotent with Node.close().
    node2 = Node("context-live-node", native_session)
    with LiveRouter(
        node2,
        "test/live/context",
        telemetry_pb2.Telemetry,
        lambda message: message.source_id,
    ) as context_router:
        assert not context_router.is_closed
    assert context_router.is_closed
    await node2.close()
