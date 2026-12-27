"""Shared native one-shot Query transport helpers for Service and Action clients."""

from __future__ import annotations

from dataclasses import dataclass

import zenoh

NATIVE_QUERY_TIMEOUT_SECONDS = 365 * 24 * 60 * 60
MAX_CAPTURED_REPLIES = 64
REPLY_CHANNEL_CAPACITY = 8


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


def read_replies(
    handler: zenoh.Handler[zenoh.Reply],
    token: zenoh.CancellationToken,
    max_replies: int = MAX_CAPTURED_REPLIES,
) -> list[RawReply]:
    """Read all native replies until the Query channel closes or a cap is hit."""
    replies: list[RawReply] = []
    while True:
        try:
            reply = handler.recv()
        except zenoh.ZError:
            return replies
        replies.append(capture_reply(reply))
        if len(replies) >= max_replies:
            token.cancel()  # pyright: ignore[reportUnknownMemberType]
            return replies


def querier_matches(querier: zenoh.Querier) -> bool:
    """Return the native matching state for one Querier."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )
