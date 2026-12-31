"""Bounded WebSocket event hub for Gateway LIVE broadcasts."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from command_platform_runtime import MetricsRegistry
from web_gateway.models import DeviceStateEvent, ReadyData, ReadyEvent, TaskStateEvent

_LOGGER = logging.getLogger(__name__)
_READY_EVENT = ReadyEvent(type="ready", data=ReadyData())
_READY_PAYLOAD = _READY_EVENT.model_dump_json(exclude_none=True)
_GOING_AWAY_CODE = 1001
_INTERNAL_ERROR_CODE = 1011
_TRY_AGAIN_CODE = 1013

type PublishedEvent = DeviceStateEvent | TaskStateEvent


def _require_queue_capacity(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError("queue_capacity must be a positive integer")
    return value


class WebSocketLike(Protocol):
    """The minimal Starlette WebSocket surface used by the event hub."""

    async def accept(self) -> None:
        """Accept the browser handshake."""
        ...

    async def receive(self) -> object:
        """Receive one client event."""
        ...

    async def send_text(self, data: str) -> None:
        """Send one text JSON frame."""
        ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        """Close the connection."""
        ...


@dataclass(slots=True, eq=False)
class _Connection:
    """One registered WebSocket and its bounded send queue."""

    websocket: WebSocketLike
    queue: asyncio.Queue[str]
    sender_task: asyncio.Task[None] | None = None
    serve_task: asyncio.Task[None] | None = None
    ready_dequeued: bool = False
    ready_delivered: bool = False
    closed: bool = False
    closing_code: int | None = None


class WebSocketHub:
    """Broadcast strict events to per-connection bounded queues without history."""

    def __init__(
        self,
        *,
        queue_capacity: int,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._queue_capacity = _require_queue_capacity(queue_capacity)
        self._metrics = metrics
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._connections: set[_Connection] = set()
        self._closed = False
        self._max_queue_depth = 0

    @property
    def is_closed(self) -> bool:
        """Return whether this hub has stopped accepting connections and events."""
        return self._closed

    @property
    def connection_count(self) -> int:
        """Return how many WebSocket connections are currently registered."""
        return len(self._connections)

    def publish(self, event: PublishedEvent) -> None:
        """Schedule one event on the owning loop without blocking the caller."""
        if self._closed:
            return
        if threading.get_ident() == self._loop_thread_id:
            self._publish_on_loop(event)
            return
        try:
            self._loop.call_soon_threadsafe(self._publish_on_loop, event)
        except RuntimeError:
            _LOGGER.debug("dropping event after gateway event loop closed")

    async def serve(self, websocket: WebSocketLike) -> None:
        """Serve one WebSocket with ready-first ordering and one sender coroutine."""
        if self._closed:
            await self._close_quietly(websocket, _TRY_AGAIN_CODE)
            return
        try:
            await websocket.accept()
        except Exception as exc:
            _LOGGER.debug("WebSocket accept failed: %s", exc)
            return
        if self._closed:
            await self._close_quietly(websocket, _GOING_AWAY_CODE)
            return

        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._queue_capacity + 1)
        queue.put_nowait(_READY_PAYLOAD)
        connection = _Connection(websocket=websocket, queue=queue)
        connection.serve_task = asyncio.current_task()
        self._connections.add(connection)
        sender_task = asyncio.create_task(
            self._sender_loop(connection),
            name="gateway-ws-sender",
        )
        connection.sender_task = sender_task
        self._update_runtime_metrics()
        receiver_task = asyncio.create_task(
            self._receiver_loop(websocket),
            name="gateway-ws-receiver",
        )
        try:
            done, _pending = await asyncio.wait(
                (sender_task, receiver_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if sender_task in done:
                if not receiver_task.done():
                    receiver_task.cancel()
                await self._close_quietly(
                    websocket,
                    connection.closing_code or _INTERNAL_ERROR_CODE,
                )
                await asyncio.gather(receiver_task, return_exceptions=True)
        finally:
            connection.closed = True
            self._connections.discard(connection)
            self._update_runtime_metrics()
            await self._stop_task(sender_task)
            await self._stop_task(receiver_task)

    async def close(self) -> None:
        """Stop admission, close all connections, and await sender cleanup."""
        if self._closed:
            return
        self._closed = True
        connections = list(self._connections)
        self._connections.clear()
        self._update_runtime_metrics()
        current = asyncio.current_task()
        tasks: list[asyncio.Task[None]] = []
        for connection in connections:
            connection.closed = True
            if connection.closing_code is None:
                connection.closing_code = _GOING_AWAY_CODE
            for task in (connection.sender_task, connection.serve_task):
                if task is not None and task is not current and task not in tasks:
                    tasks.append(task)
            sender = connection.sender_task
            if sender is not None and sender is not current and not sender.done():
                sender.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _publish_on_loop(self, event: PublishedEvent) -> None:
        if self._closed or not self._connections:
            return
        payload = event.model_dump_json(exclude_none=True)
        published = False
        for connection in tuple(self._connections):
            if connection.closed:
                continue
            # The queue holds the ready control frame until the sender dequeues it.
            # While ready is in flight, only broadcast events count against capacity.
            limit = self._queue_capacity
            if not connection.ready_dequeued:
                limit += 1
            if connection.queue.qsize() >= limit:
                if connection.ready_delivered:
                    self._overflow_connection(connection)
                continue
            connection.queue.put_nowait(payload)
            published = True
        if published:
            self._update_runtime_metrics()

    def _overflow_connection(self, connection: _Connection) -> None:
        connection.closed = True
        if connection.closing_code is None:
            connection.closing_code = _TRY_AGAIN_CODE
        self._connections.discard(connection)
        self._update_runtime_metrics()
        sender = connection.sender_task
        current = asyncio.current_task()
        if sender is not None and sender is not current and not sender.done():
            sender.cancel()

    async def _sender_loop(self, connection: _Connection) -> None:
        first_frame = True
        try:
            while True:
                payload = await connection.queue.get()
                if first_frame:
                    connection.ready_dequeued = True
                self._update_runtime_metrics()
                await connection.websocket.send_text(payload)
                if first_frame:
                    connection.ready_delivered = True
                    first_frame = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if connection.closing_code is None:
                connection.closing_code = _INTERNAL_ERROR_CODE
            _LOGGER.debug("WebSocket send failed: %s", exc)
        finally:
            connection.closed = True

    async def _receiver_loop(self, websocket: WebSocketLike) -> None:
        try:
            while True:
                message = await websocket.receive()
                if isinstance(message, Mapping):
                    typed_message = cast(Mapping[str, object], message)
                    if typed_message.get("type") == "websocket.disconnect":
                        return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("WebSocket receive failed: %s", exc)

    @staticmethod
    async def _stop_task(task: asyncio.Task[None]) -> None:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    async def _close_quietly(websocket: WebSocketLike, code: int) -> None:
        try:
            await websocket.close(code=code)
        except Exception as exc:
            _LOGGER.debug("WebSocket close failed: %s", exc)

    @staticmethod
    def _business_queue_depth(connection: _Connection) -> int:
        reserved_ready = 0 if connection.ready_dequeued else 1
        return max(0, connection.queue.qsize() - reserved_ready)

    def _update_runtime_metrics(self) -> None:
        if self._metrics is None:
            return
        connections = tuple(self._connections)
        depths = tuple(self._business_queue_depth(connection) for connection in connections)
        self._max_queue_depth = max(self._max_queue_depth, max(depths, default=0))
        open_senders = sum(
            1
            for connection in connections
            if connection.sender_task is not None and not connection.sender_task.done()
        )
        self._metrics.set(
            "command_platform_gateway_websocket_connections",
            len(connections),
            help="Current WebSocket connections held by the Web Gateway",
        )
        self._metrics.set(
            "command_platform_gateway_websocket_queued_frames",
            sum(depths),
            help="Current queued WebSocket broadcast frames across Gateway connections",
        )
        self._metrics.set(
            "command_platform_gateway_websocket_sender_tasks",
            open_senders,
            help="Open WebSocket sender tasks held by the Web Gateway",
        )
        self._metrics.set(
            "command_platform_gateway_websocket_max_queue_depth",
            self._max_queue_depth,
            help="Maximum WebSocket broadcast queue depth observed by the Web Gateway",
        )


__all__ = ["PublishedEvent", "WebSocketHub", "WebSocketLike"]
