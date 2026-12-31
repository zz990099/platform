"""Shared native one-shot Query transport helpers for Service and Action clients."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass

import zenoh

NATIVE_QUERY_TIMEOUT_SECONDS = 365 * 24 * 60 * 60
MAX_CAPTURED_REPLIES = 64


@dataclass(frozen=True, slots=True)
class RawReply:
    """Captured native reply bytes safe to carry from a reader thread."""

    ok: bool
    payload: bytes
    attachment: bytes | None
    is_put: bool


def capture_reply(reply: zenoh.Reply) -> RawReply:
    """Capture one native Reply into immutable bytes."""
    sample = reply.ok
    if sample is not None:
        attachment = sample.attachment
        return RawReply(
            ok=True,
            payload=bytes(sample.payload),
            attachment=bytes(attachment) if attachment is not None else None,
            is_put=sample.kind == zenoh.SampleKind.PUT,
        )
    error = reply.err
    if error is not None:
        return RawReply(
            ok=False,
            payload=bytes(error.payload),
            attachment=None,
            is_put=False,
        )
    return RawReply(ok=False, payload=b"", attachment=None, is_put=False)


class NativeReplyCollector:
    """Bridge native Query replies to asyncio without a blocked reader thread."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        token: zenoh.CancellationToken,
        max_replies: int = MAX_CAPTURED_REPLIES,
    ) -> None:
        if max_replies <= 0:
            raise ValueError("max_replies must be positive")
        self._loop = loop
        self._token = token
        self._max_replies = max_replies
        self._lock = threading.Lock()
        self._replies: list[RawReply] = []
        self._finished = False
        self._capture_stopped = False
        self._future: asyncio.Future[list[RawReply]] = loop.create_future()
        self._handler: zenoh.handlers.Callback[zenoh.Reply] = zenoh.handlers.Callback(
            self._on_reply,
            self._on_drop,
            indirect=False,
        )

    @property
    def handler(self) -> zenoh.handlers.Callback[zenoh.Reply]:
        """Return the single native handler consumed by one Query."""
        return self._handler

    async def wait(self) -> list[RawReply]:
        """Wait until native Query completion or cancellation invokes drop."""
        return list(await asyncio.shield(self._future))

    def _on_reply(self, reply: zenoh.Reply) -> None:
        """Capture one native reply and stop after the configured maximum."""
        should_cancel = False
        with self._lock:
            if self._finished or self._capture_stopped:
                return
            self._replies.append(capture_reply(reply))
            if len(self._replies) >= self._max_replies:
                self._capture_stopped = True
                should_cancel = True
        if should_cancel:
            self._token.cancel()  # pyright: ignore[reportUnknownMemberType]

    def _on_drop(self, *_args: object) -> None:
        """Signal Query completion from the native callback thread exactly once."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            replies = tuple(self._replies)
        try:
            self._loop.call_soon_threadsafe(self._complete, replies)
        except RuntimeError:
            return

    def _complete(self, replies: tuple[RawReply, ...]) -> None:
        """Resolve the awaited future on the owning event loop."""
        if not self._future.done():
            self._future.set_result(list(replies))


def querier_matches(querier: zenoh.Querier) -> bool:
    """Return the native matching state for one Querier."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )
