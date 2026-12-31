"""Node ownership, shared Session, UID conflict, and callback-dispatch tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast

import pytest
import zenoh
from google.protobuf import message

from command_platform_sdk import (
    InvalidUidError,
    Node,
    NodeClosedError,
    SessionClosedError,
    UidConflictError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2, options_pb2

pytestmark = pytest.mark.unit


@dataclass
class FakePublisher:
    """Minimal native publisher double for unit lifecycle tests."""

    uid: str
    session: FakeSession
    puts: list[bytes] = field(default_factory=list[bytes])
    undeclared: bool = False

    def put(self, payload: bytes) -> None:
        self.puts.append(bytes(payload))

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("publisher already undeclared")
        self.undeclared = True
        self.session.undeclare_log.append(self.uid)


@dataclass
class FakeSubscriber:
    """Minimal native subscriber double that emits samples deterministically."""

    uid: str
    handler: Callable[[object], object]
    session: FakeSession
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("subscriber already undeclared")
        self.undeclared = True
        self.session.undeclare_log.append(self.uid)

    def emit(self, payload: bytes) -> None:
        self.handler(
            cast(
                zenoh.Sample,
                SimpleNamespace(payload=zenoh.ZBytes(payload)),
            )
        )


class FakeSession:
    """Minimal shared-session double for synchronous Node unit tests."""

    def __init__(self) -> None:
        self.closed = False
        self.publishers: list[FakePublisher] = []
        self.subscribers: list[FakeSubscriber] = []
        self.undeclare_log: list[str] = []
        self.fail_declare_publisher: Exception | None = None
        self.fail_declare_subscriber: Exception | None = None

    def is_closed(self) -> bool:
        return self.closed

    def declare_publisher(self, uid: object) -> object:
        if self.fail_declare_publisher is not None:
            failure = self.fail_declare_publisher
            self.fail_declare_publisher = None
            raise failure
        publisher = FakePublisher(str(uid), self)
        self.publishers.append(publisher)
        return publisher

    def declare_subscriber(self, uid: object, handler: object) -> object:
        if self.fail_declare_subscriber is not None:
            failure = self.fail_declare_subscriber
            self.fail_declare_subscriber = None
            raise failure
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
    """Create a fake session behind the native Session type boundary."""
    fake = FakeSession()
    return fake, cast(zenoh.Session, fake)


async def _run_loop_turn() -> None:
    """Let all callbacks queued before this call run once."""
    event = asyncio.Event()
    asyncio.get_running_loop().call_soon(event.set)
    await event.wait()


def test_node_requires_a_running_event_loop() -> None:
    """Node construction is bound to the caller's running asyncio loop."""
    _, native_session = _session()
    with pytest.raises(RuntimeError, match="running asyncio event loop"):
        Node("outside-loop", native_session)


@pytest.mark.asyncio
async def test_node_rejects_closed_session_and_invalid_queue_parameters() -> None:
    """Closed Sessions and non-positive internal bounds fail explicitly."""
    fake, native_session = _session()
    with pytest.raises(ValueError, match="callback_capacity"):
        Node("bad-capacity", native_session, callback_capacity=0)
    with pytest.raises(ValueError, match="max_message_bytes"):
        Node("bad-size", native_session, max_message_bytes=0)

    fake.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        Node("closed", native_session)


@pytest.mark.asyncio
async def test_node_publisher_lifecycle_conflict_and_typed_publish() -> None:
    """Publishers claim provider UIDs, publish typed messages, and close cleanly."""
    fake, native_session = _session()
    node = Node("publisher-node", native_session)
    assert node.name == "publisher-node"
    assert node.session is native_session
    publisher = node.create_publisher("compute_xxx", error_pb2.Error)
    assert publisher.message_type is error_pb2.Error

    message = error_pb2.Error(code=error_pb2.ERROR_CODE_BUSY, reason="BUSY", message="wait")
    publisher.publish(message)
    assert len(fake.publishers) == 1
    assert fake.publishers[0].puts == [message.SerializeToString()]

    with pytest.raises(TypeError, match="expects Error"):
        publisher.publish(cast(error_pb2.Error, options_pb2.ActionMethodOptions()))
    with pytest.raises(UidConflictError, match="provider 'publisher'"):
        node.create_publisher("compute_xxx", error_pb2.Error)

    fake_subscriber = node.create_subscription(
        "compute_xxx",
        error_pb2.Error,
        lambda _message: None,
    )
    assert fake_subscriber.uid == "compute_xxx"
    assert fake_subscriber.message_type is error_pb2.Error
    assert len(fake.subscribers) == 1

    await node.close()
    assert node.is_closed
    assert publisher.is_closed
    assert fake_subscriber.is_closed
    assert fake.undeclare_log == ["compute_xxx", "compute_xxx"]
    assert not fake.closed
    await node.close()
    assert fake.undeclare_log == ["compute_xxx", "compute_xxx"]

    with pytest.raises(NodeClosedError, match="closed"):
        publisher.publish(message)
    with pytest.raises(NodeClosedError, match="closed"):
        node.create_publisher("new_uid", error_pb2.Error)

    replacement = Node("replacement", native_session)
    replacement.create_publisher("compute_xxx", error_pb2.Error)
    await replacement.close()


@pytest.mark.asyncio
async def test_node_operations_fail_after_external_session_close() -> None:
    """A Node cannot create entities after its borrowed Session closes."""
    fake, native_session = _session()
    node = Node("session-watch", native_session)
    fake.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        node.create_publisher("after-close", error_pb2.Error)
    await node.close()


@pytest.mark.asyncio
async def test_node_close_releases_entities_in_reverse_creation_order() -> None:
    """The Node ExitStack undeclares later resources before earlier ones."""
    fake, native_session = _session()
    node = Node("reverse-close", native_session)
    node.create_publisher("endpoint/one", error_pb2.Error)
    node.create_publisher("endpoint/two", error_pb2.Error)
    node.create_subscription("endpoint/three", error_pb2.Error, lambda _message: None)

    await node.close()
    assert fake.undeclare_log == ["endpoint/three", "endpoint/two", "endpoint/one"]


@pytest.mark.asyncio
async def test_entity_context_close_is_idempotent_with_node_close() -> None:
    """Closing an entity directly is safe when Node later closes its stack."""
    fake, native_session = _session()
    node = Node("entity-close", native_session)
    with node.create_publisher("entity/publisher", error_pb2.Error) as publisher:
        assert not publisher.is_closed
    assert publisher.is_closed
    with node.create_subscription(
        "entity/live",
        error_pb2.Error,
        lambda _message: None,
    ) as subscription:
        assert not subscription.is_closed
    assert subscription.is_closed

    await node.close()
    assert fake.undeclare_log == ["entity/publisher", "entity/live"]


@pytest.mark.asyncio
async def test_declare_failure_releases_provider_claim_and_allows_retry() -> None:
    """Native declaration failures do not leave UID claims or half-created state."""
    fake, native_session = _session()
    node = Node("declare-failure", native_session)

    fake.fail_declare_publisher = RuntimeError("publisher declaration failed")
    with pytest.raises(RuntimeError, match="publisher declaration failed"):
        node.create_publisher("retry/endpoint", error_pb2.Error)
    retry_publisher = node.create_publisher("retry/endpoint", error_pb2.Error)
    assert retry_publisher.uid == "retry/endpoint"

    fake.fail_declare_subscriber = RuntimeError("subscriber declaration failed")
    with pytest.raises(RuntimeError, match="subscriber declaration failed"):
        node.create_subscription("retry/live", error_pb2.Error, lambda _message: None)
    retry_subscription = node.create_subscription(
        "retry/live",
        error_pb2.Error,
        lambda _message: None,
    )
    assert retry_subscription.uid == "retry/live"
    await node.close()


@pytest.mark.asyncio
async def test_invalid_message_types_and_callbacks_are_rejected() -> None:
    """Type errors fail before native publishers or subscribers are declared."""
    fake, native_session = _session()
    node = Node("type-errors", native_session)

    non_message_type = cast(type[error_pb2.Error], str)
    with pytest.raises(TypeError, match="Protobuf message class"):
        node.create_publisher("type/one", non_message_type)
    with pytest.raises(TypeError, match="Protobuf message class"):
        node.create_subscription("type/two", non_message_type, lambda _message: None)

    abstract_message_type = cast(type[error_pb2.Error], message.Message)
    with pytest.raises(TypeError, match="Protobuf message class"):
        node.create_publisher("type/abstract", abstract_message_type)
    with pytest.raises(TypeError, match="Protobuf message class"):
        node.create_subscription(
            "type/abstract",
            abstract_message_type,
            lambda _message: None,
        )

    non_callable = cast(Callable[[error_pb2.Error], None], object())
    with pytest.raises(TypeError, match="synchronous callable"):
        node.create_subscription("type/three", error_pb2.Error, non_callable)

    async def async_callback(_message: error_pb2.Error) -> None:
        return None

    with pytest.raises(TypeError, match="synchronous callable"):
        node.create_subscription(
            "type/four",
            error_pb2.Error,
            cast(Callable[[error_pb2.Error], None], async_callback),
        )

    class AsyncCallable:
        async def __call__(self, _message: error_pb2.Error) -> None:
            return None

    with pytest.raises(TypeError, match="synchronous callable"):
        node.create_subscription(
            "type/five",
            error_pb2.Error,
            cast(Callable[[error_pb2.Error], None], AsyncCallable()),
        )
    assert fake.publishers == []
    assert fake.subscribers == []


@pytest.mark.asyncio
async def test_subscription_dispatch_is_bounded_coalesced_and_stops_on_close() -> None:
    """Callbacks use one bounded queue, coalesce wakeups, and stop after close."""
    fake, native_session = _session()
    node = Node(
        "bounded-live",
        native_session,
        callback_capacity=1,
        max_message_bytes=8,
    )
    received: list[str] = []
    callback_errors: list[dict[str, object]] = []
    first_message = asyncio.Event()

    def on_message(message: error_pb2.Error) -> None:
        if message.message == "boom":
            raise RuntimeError("callback failed")
        received.append(message.message)
        if received:
            first_message.set()

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: callback_errors.append(context))
    try:
        subscription = node.create_subscription(
            "bounded/uid",
            error_pb2.Error,
            on_message,
        )
        native_subscriber = fake.subscribers[-1]

        for value in ("a", "b", "c"):
            native_subscriber.emit(error_pb2.Error(message=value).SerializeToString())
        assert subscription.pending_count == 1
        assert subscription.dropped_count == 2
        assert received == []

        native_subscriber.emit(b"123456789")
        assert subscription.rejected_count == 1
        assert subscription.pending_count == 1

        await asyncio.wait_for(first_message.wait(), timeout=1.0)
        assert received == ["c"]

        native_subscriber.emit(b"\xff")
        await _run_loop_turn()
        assert subscription.rejected_count == 2

        native_subscriber.emit(error_pb2.Error(message="boom").SerializeToString())
        await _run_loop_turn()
        assert len(callback_errors) == 1
        assert isinstance(callback_errors[0].get("exception"), RuntimeError)

        native_subscriber.emit(error_pb2.Error(message="after").SerializeToString())
        await _run_loop_turn()
        assert received == ["c", "after"]

        late_handler = native_subscriber.handler
        native_subscriber.emit(error_pb2.Error(message="queued").SerializeToString())
        assert subscription.pending_count == 1
        await node.close()
        assert not subscription.pending_count
        late_handler(
            cast(
                zenoh.Sample,
                SimpleNamespace(
                    payload=zenoh.ZBytes(error_pb2.Error(message="late").SerializeToString())
                ),
            )
        )
        await _run_loop_turn()
        assert received == ["c", "after"]
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_base_exception_in_callback_does_not_wedge_dispatcher() -> None:
    """A callback raising BaseException still allows later samples to drain."""
    fake, native_session = _session()
    node = Node("base-exception", native_session)
    received: list[str] = []
    callback_errors: list[dict[str, object]] = []
    first_received = asyncio.Event()
    after_received = asyncio.Event()

    def on_message(message_value: error_pb2.Error) -> None:
        if message_value.message == "cancel":
            raise asyncio.CancelledError
        received.append(message_value.message)
        if message_value.message == "first":
            first_received.set()
        elif message_value.message == "after":
            after_received.set()

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: callback_errors.append(context))
    try:
        node.create_subscription(
            "base-exception/uid",
            error_pb2.Error,
            on_message,
        )
        native_subscriber = fake.subscribers[-1]
        native_subscriber.emit(error_pb2.Error(message="first").SerializeToString())
        await asyncio.wait_for(first_received.wait(), timeout=1.0)

        native_subscriber.emit(error_pb2.Error(message="cancel").SerializeToString())
        native_subscriber.emit(error_pb2.Error(message="after").SerializeToString())
        await asyncio.wait_for(after_received.wait(), timeout=1.0)
        assert len(callback_errors) == 1
        assert isinstance(callback_errors[0].get("exception"), asyncio.CancelledError)
        assert received == ["first", "after"]
    finally:
        loop.set_exception_handler(previous_handler)
        await node.close()


@pytest.mark.asyncio
async def test_node_context_rolls_back_on_failure_and_releases_claims() -> None:
    """A failed construction-like context closes earlier resources in reverse order."""
    fake, native_session = _session()
    node = Node("rollback", native_session)
    with pytest.raises(InvalidUidError, match="end with"):
        async with node:
            node.create_publisher("rollback/one", error_pb2.Error)
            node.create_publisher("rollback/two", error_pb2.Error)
            node.create_subscription("invalid/", error_pb2.Error, lambda _message: None)

    assert fake.undeclare_log == ["rollback/two", "rollback/one"]
    assert node.is_closed

    replacement = Node("replacement", native_session)
    replacement.create_publisher("rollback/one", error_pb2.Error)
    replacement.create_publisher("rollback/two", error_pb2.Error)
    await replacement.close()
