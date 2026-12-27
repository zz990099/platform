"""Client-side LIVE dispatch by an internal key such as an Action goal_id."""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType
from typing import TYPE_CHECKING, Self

from google.protobuf import message

from command_platform_sdk.callbacks import require_sync_callback
from command_platform_sdk.node import (
    NodeClosedError,
    Subscription,
    SubscriptionCallback,
)

if TYPE_CHECKING:
    from command_platform_sdk.node import Node


def _require_live_key(key: object) -> str:
    """Require a non-empty string key for one temporary route."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("live key must be a non-empty string")
    return key


class LiveRouter[MessageT: message.Message]:
    """Route one LIVE Subscription to temporary handlers keyed by message identity.

    Messages for keys without a registered handler are dropped immediately and
    counted; no history, snapshot, or latest-value cache is retained.
    """

    def __init__(
        self,
        node: Node,
        uid: str,
        message_type: type[MessageT],
        key: Callable[[MessageT], str],
    ) -> None:
        self._key = key
        self._handlers: dict[str, SubscriptionCallback[MessageT]] = {}
        self._dropped_unknown = 0
        self._closed = False
        self._subscription: Subscription[MessageT] = node.create_subscription(
            uid,
            message_type,
            self._dispatch,
        )

    @property
    def uid(self) -> str:
        """Return the concrete Zenoh UID."""
        return self._subscription.uid

    @property
    def message_type(self) -> type[MessageT]:
        """Return the bound Protobuf message class."""
        return self._subscription.message_type

    @property
    def is_closed(self) -> bool:
        """Return whether this router or its Subscription has closed."""
        return self._closed or self._subscription.is_closed

    @property
    def handlers_count(self) -> int:
        """Return the number of active temporary handlers."""
        return len(self._handlers)

    @property
    def dropped_unknown_count(self) -> int:
        """Return how many messages had no registered handler."""
        return self._dropped_unknown

    @property
    def pending_count(self) -> int:
        """Return the underlying bounded queue depth."""
        return self._subscription.pending_count

    @property
    def dropped_count(self) -> int:
        """Return how many oldest queued samples were evicted."""
        return self._subscription.dropped_count

    @property
    def rejected_count(self) -> int:
        """Return oversized or undecodable samples rejected by the Subscription."""
        return self._subscription.rejected_count

    def register(
        self,
        key: str,
        callback: SubscriptionCallback[MessageT],
    ) -> None:
        """Register one temporary synchronous handler for a key."""
        if self.is_closed:
            raise NodeClosedError(f"live router {self.uid!r} is closed")
        validated_key = _require_live_key(key)
        require_sync_callback(callback, label="live handler")
        if validated_key in self._handlers:
            raise ValueError(f"live key {validated_key!r} is already registered")
        self._handlers[validated_key] = callback

    def unregister(self, key: str) -> bool:
        """Remove a temporary handler without replaying buffered events."""
        return self._handlers.pop(key, None) is not None

    def _dispatch(self, message_value: MessageT) -> None:
        """Deliver one message only to its current keyed handler."""
        handler = self._handlers.get(self._key(message_value))
        if handler is None:
            self._dropped_unknown += 1
            return
        handler(message_value)

    def close(self) -> None:
        """Stop routing, clear handlers, and close the underlying Subscription."""
        if self._closed:
            return
        self._closed = True
        self._handlers.clear()
        self._subscription.close()

    def __enter__(self) -> Self:
        if self.is_closed:
            raise NodeClosedError(f"live router {self.uid!r} is closed")
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()
