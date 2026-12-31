"""Unit tests for threadless native Query reply collection."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import cast

import pytest
import zenoh

from command_platform_sdk.query_transport import NativeReplyCollector, RawReply, capture_reply

pytestmark = pytest.mark.unit


def _reply(payload: bytes, *, attachment: bytes | None = None) -> object:
    sample = SimpleNamespace(
        payload=zenoh.ZBytes(payload),
        attachment=zenoh.ZBytes(attachment) if attachment is not None else None,
        kind=zenoh.SampleKind.PUT,
    )
    return SimpleNamespace(ok=sample, err=None)


def _callback(collector: NativeReplyCollector) -> Callable[[object], None]:
    return cast(Callable[[object], None], collector.handler.callback)


def _drop(collector: NativeReplyCollector) -> Callable[[], None]:
    drop = collector.handler.drop
    assert drop is not None
    return cast(Callable[[], None], drop)


@pytest.mark.asyncio
async def test_collector_captures_callbacks_and_completes_on_drop() -> None:
    """Native replies are copied in order and drop resolves the asyncio future."""
    loop = asyncio.get_running_loop()
    token = zenoh.CancellationToken()
    collector = NativeReplyCollector(loop=loop, token=token, max_replies=4)
    callback = _callback(collector)
    callback(_reply(b"one", attachment=b"a"))
    callback(_reply(b"two"))
    _drop(collector)()
    _drop(collector)()
    callback(_reply(b"late"))

    replies = await collector.wait()
    assert replies == [
        RawReply(ok=True, payload=b"one", attachment=b"a", is_put=True),
        RawReply(ok=True, payload=b"two", attachment=None, is_put=True),
    ]


@pytest.mark.asyncio
async def test_collector_reply_cap_cancels_token_once_and_ignores_later_replies() -> None:
    """The capture cap cancels the native token and stops accepting later replies."""

    class FakeToken:
        def __init__(self) -> None:
            self.cancel_calls = 0

        def cancel(self) -> None:
            self.cancel_calls += 1

    token = FakeToken()
    loop = asyncio.get_running_loop()
    collector = NativeReplyCollector(
        loop=loop,
        token=cast(zenoh.CancellationToken, token),
        max_replies=2,
    )
    callback = _callback(collector)
    callback(_reply(b"one"))
    callback(_reply(b"two"))
    callback(_reply(b"three"))
    assert token.cancel_calls == 1
    _drop(collector)()

    replies = await collector.wait()
    assert [reply.payload for reply in replies] == [b"one", b"two"]
    collector._complete(tuple(replies))  # pyright: ignore[reportPrivateUsage]
    assert await collector.wait() == replies


@pytest.mark.asyncio
async def test_collector_drop_survives_closed_loop_and_validates_capacity() -> None:
    """Drop must not raise from a native thread after the event loop has closed."""

    class BrokenLoop:
        def call_soon_threadsafe(self, _callback: object, *_args: object) -> None:
            raise RuntimeError("loop is closed")

    loop = asyncio.get_running_loop()
    collector = NativeReplyCollector(
        loop=loop,
        token=zenoh.CancellationToken(),
        max_replies=1,
    )
    collector._loop = cast(asyncio.AbstractEventLoop, BrokenLoop())  # pyright: ignore[reportPrivateUsage]
    _drop(collector)()
    collector._future.cancel()  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="max_replies"):
        NativeReplyCollector(
            loop=loop,
            token=zenoh.CancellationToken(),
            max_replies=0,
        )


def test_capture_reply_maps_native_error() -> None:
    """Native error replies remain error RawReply values without payload attachment."""
    reply = SimpleNamespace(
        ok=None,
        err=SimpleNamespace(payload=zenoh.ZBytes(b"failed")),
    )
    assert capture_reply(cast(zenoh.Reply, reply)) == RawReply(
        ok=False,
        payload=b"failed",
        attachment=None,
        is_put=False,
    )
