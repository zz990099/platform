"""Integration coverage for shared Session and Node callback lifecycle."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import pytest
import zenoh

from command_platform_sdk import (
    InvalidUidError,
    Node,
    Subscription,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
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


async def _publish_until_received(
    publisher: Callable[[error_pb2.Error], None],
    message: error_pb2.Error,
    received: asyncio.Event,
    *,
    timeout_s: float = 5.0,
) -> None:
    """Publish a test probe until the explicit callback event arrives."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not received.is_set():
        publisher(message)
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(received.wait(), timeout=min(0.1, remaining))
        except TimeoutError:
            continue
    assert received.is_set(), f"subscriber did not receive {message.message!r} within {timeout_s}s"


async def _yield_loop() -> None:
    """Run callbacks that were queued before this barrier."""
    event = asyncio.Event()
    asyncio.get_running_loop().call_soon(event.set)
    await event.wait()


def _wait_for_each_pending(
    subscriptions: tuple[Subscription[error_pb2.Error], ...],
    *,
    minimum: int,
    timeout_s: float = 2.0,
) -> None:
    """Poll observable queue depth while keeping the event loop blocked."""
    deadline = time.monotonic() + timeout_s
    while True:
        pending = tuple(subscription.pending_count for subscription in subscriptions)
        if pending and all(count >= minimum for count in pending):
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"expected at least {minimum} per subscription, got {pending}")
        time.sleep(0.001)


@pytest.mark.asyncio
async def test_two_nodes_share_session_and_closing_one_keeps_other_usable(
    isolated_router: RouterEndpoint,
) -> None:
    """N04: closing one Node leaves the shared Session and another Node usable."""
    session = await open_session(_client_config(isolated_router.endpoint))
    try:
        async with (
            Node("node-a", session) as node_a,
            Node("node-b", session) as node_b,
        ):
            received_a = asyncio.Event()
            messages_a: list[str] = []

            def on_a(message: error_pb2.Error) -> None:
                messages_a.append(message.message)
                received_a.set()

            node_a.create_subscription("test/n04/first", error_pb2.Error, on_a)
            publisher_b = node_b.create_publisher("test/n04/first", error_pb2.Error)
            await _publish_until_received(
                publisher_b.publish,
                error_pb2.Error(message="first"),
                received_a,
            )
            assert "first" in messages_a

            await node_a.close()
            await node_a.close()
            assert node_a.is_closed
            assert not session.is_closed()

            received_b = asyncio.Event()
            messages_b: list[str] = []

            def on_b(message: error_pb2.Error) -> None:
                messages_b.append(message.message)
                received_b.set()

            async with Node("node-c", session) as node_c:
                node_b.create_subscription("test/n04/second", error_pb2.Error, on_b)
                publisher_c = node_c.create_publisher("test/n04/second", error_pb2.Error)
                await _publish_until_received(
                    publisher_c.publish,
                    error_pb2.Error(message="second"),
                    received_b,
                )
            assert "second" in messages_b
            assert not session.is_closed()
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]
    assert session.is_closed()


@pytest.mark.asyncio
async def test_failed_node_context_drops_queued_callbacks_and_reuses_uids(
    isolated_router: RouterEndpoint,
) -> None:
    """N03: rollback discards queued callbacks and earlier UIDs become reusable."""
    session = await open_session(_client_config(isolated_router.endpoint))
    publisher_node = Node("publisher", session)
    try:
        publisher_one = publisher_node.create_publisher("test/n03/one", error_pb2.Error)
        publisher_two = publisher_node.create_publisher("test/n03/two", error_pb2.Error)
        business_calls: list[str] = []

        def on_message(message: error_pb2.Error) -> None:
            business_calls.append(message.message)

        subscriptions: tuple[Subscription[error_pb2.Error], ...] = ()
        with pytest.raises(InvalidUidError, match="end with"):
            async with Node(
                "rollback",
                session,
                callback_capacity=8,
            ) as rollback_node:
                first = rollback_node.create_subscription(
                    "test/n03/one",
                    error_pb2.Error,
                    on_message,
                )
                second = rollback_node.create_subscription(
                    "test/n03/two",
                    error_pb2.Error,
                    on_message,
                )
                subscriptions = (first, second)
                rollback_node.create_publisher("test/n03/provider", error_pb2.Error)

                publisher_one.publish(error_pb2.Error(message="queued-one"))
                publisher_two.publish(error_pb2.Error(message="queued-two"))
                _wait_for_each_pending(subscriptions, minimum=1)
                rollback_node.create_subscription("invalid/", error_pb2.Error, on_message)

        await _yield_loop()
        assert business_calls == []
        assert all(subscription.pending_count == 0 for subscription in subscriptions)

        async with Node("replacement", session) as replacement:
            replacement.create_publisher("test/n03/provider", error_pb2.Error)
            received_one = asyncio.Event()
            received_two = asyncio.Event()

            def on_recreated_one(message: error_pb2.Error) -> None:
                business_calls.append(f"one:{message.message}")
                received_one.set()

            def on_recreated_two(message: error_pb2.Error) -> None:
                business_calls.append(f"two:{message.message}")
                received_two.set()

            replacement.create_subscription(
                "test/n03/one",
                error_pb2.Error,
                on_recreated_one,
            )
            replacement.create_subscription(
                "test/n03/two",
                error_pb2.Error,
                on_recreated_two,
            )
            await _publish_until_received(
                publisher_one.publish,
                error_pb2.Error(message="one-again"),
                received_one,
            )
            await _publish_until_received(
                publisher_two.publish,
                error_pb2.Error(message="two-again"),
                received_two,
            )
        assert any(call.startswith("one:") for call in business_calls)
        assert any(call.startswith("two:") for call in business_calls)
    finally:
        await publisher_node.close()
        session.close()  # pyright: ignore[reportUnknownMemberType]
