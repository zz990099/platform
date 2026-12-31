"""Node ownership, shared Session use, and bounded LIVE callback dispatch."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from types import TracebackType
from typing import TYPE_CHECKING, Protocol, Self, cast

import zenoh
from google.protobuf import message

from command_platform_sdk.callbacks import require_sync_callback
from command_platform_sdk.platform.contract.v1 import action_pb2
from command_platform_sdk.spec import ActionSpec, ServiceHandler, ServiceSpec
from command_platform_sdk.uid import action_endpoints, validate_uid

if TYPE_CHECKING:
    from command_platform_sdk.action import (
        ActionServer,
        GoalContext,
        GoalScheduler,
        Outcome,
    )
    from command_platform_sdk.action_client import ActionClient
    from command_platform_sdk.service import Service, ServiceClient

_DEFAULT_CALLBACK_CAPACITY = 256
_DEFAULT_MAX_MESSAGE_BYTES = 1024 * 1024


class NodeClosedError(RuntimeError):
    """Raised when an operation targets a Node that has already closed."""


class SessionClosedError(RuntimeError):
    """Raised when a Node or Node operation uses a closed Zenoh Session."""


class UidConflictError(ValueError):
    """Raised when one Node already provides another binding on the same UID."""


class ActiveGoalsError(RuntimeError):
    """Raised when Node close is blocked by unfinished Action Goals."""

    def __init__(self, active_goals: dict[str, int]) -> None:
        self.active_goals = dict(active_goals)
        details = ", ".join(f"{uid} ({count})" for uid, count in sorted(active_goals.items()))
        super().__init__(f"cannot close Node with unfinished Action Goals: {details}")


type SubscriptionCallback[MessageT: message.Message] = Callable[[MessageT], None]


class _ActionServerControl(Protocol):
    """Lifecycle view required by Node close checks."""

    @property
    def unfinished_goal_count(self) -> int:
        """Return the number of non-terminal Goals."""
        ...

    async def close(self) -> None:
        """Release server resources without terminating active Goals."""
        ...


def _require_message_type(message_type: object) -> type[message.Message]:
    """Require one generated Protobuf message class."""
    if (
        not isinstance(message_type, type)
        or not issubclass(message_type, message.Message)
        or getattr(message_type, "DESCRIPTOR", None) is None
    ):
        raise TypeError("message_type must be a generated Protobuf message class")
    return message_type


class _CallbackDispatcher[MessageT: message.Message]:
    """Thread-safe bounded queue with coalesced asyncio wakeups."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        callback: SubscriptionCallback[MessageT],
        message_type: type[MessageT],
        capacity: int,
        max_message_bytes: int,
    ) -> None:
        self._loop = loop
        self._callback = callback
        self._message_type = message_type
        self._capacity = capacity
        self._max_message_bytes = max_message_bytes
        self._lock = threading.Lock()
        self._queue: deque[bytes] = deque()
        self._closed = False
        self._wake_scheduled = False
        self._dropped_count = 0
        self._rejected_count = 0

    def submit(self, sample: zenoh.Sample) -> None:
        """Accept one native-thread sample into the bounded local queue."""
        payload = sample.payload
        if len(payload) > self._max_message_bytes:
            with self._lock:
                if not self._closed:
                    self._rejected_count += 1
            return

        raw_payload = bytes(payload)
        with self._lock:
            if self._closed:
                return
            if len(self._queue) >= self._capacity:
                self._queue.popleft()
                self._dropped_count += 1
            self._queue.append(raw_payload)
        self._schedule_wake()

    def _schedule_wake(self) -> None:
        """Schedule one drain if no wakeup is already pending."""
        with self._lock:
            if self._closed or self._wake_scheduled:
                return
            self._wake_scheduled = True
        self._call_soon_drain()

    def _call_soon_drain(self) -> None:
        """Ask the owning event loop to run a drain callback."""
        try:
            self._loop.call_soon_threadsafe(self._drain)
        except RuntimeError:
            with self._lock:
                self._wake_scheduled = False

    def _drain(self) -> None:
        """Decode and invoke callbacks on the owning event loop."""
        try:
            while True:
                with self._lock:
                    if self._closed:
                        self._queue.clear()
                        return
                    if not self._queue:
                        return
                    raw_payload = self._queue.popleft()

                try:
                    decoded = self._message_type.FromString(raw_payload)
                except message.DecodeError:
                    with self._lock:
                        if not self._closed:
                            self._rejected_count += 1
                    continue

                try:
                    self._callback(decoded)
                except Exception as exc:
                    self._loop.call_exception_handler(
                        {
                            "message": "subscription callback failed for "
                            f"{self._message_type.__name__}",
                            "exception": exc,
                        }
                    )
        finally:
            with self._lock:
                if self._closed:
                    self._queue.clear()
                reschedule = bool(self._queue) and not self._closed
                self._wake_scheduled = reschedule
            if reschedule:
                self._call_soon_drain()

    def close(self) -> None:
        """Discard queued messages and reject any later native callback."""
        with self._lock:
            self._closed = True
            self._queue.clear()
            self._wake_scheduled = False

    @property
    def pending_count(self) -> int:
        """Return the current queue depth."""
        with self._lock:
            return len(self._queue)

    @property
    def dropped_count(self) -> int:
        """Return how many oldest queued messages were evicted."""
        with self._lock:
            return self._dropped_count

    @property
    def rejected_count(self) -> int:
        """Return oversized or undecodable messages that were rejected."""
        with self._lock:
            return self._rejected_count


class Publisher[MessageT: message.Message]:
    """One Node-owned native publisher with a typed Protobuf message class."""

    def __init__(
        self,
        *,
        uid: str,
        message_type: type[MessageT],
        native: zenoh.Publisher,
        on_close: Callable[[], None],
    ) -> None:
        self._uid = uid
        self._message_type = message_type
        self._native = native
        self._on_close = on_close
        self._closed = False

    @property
    def uid(self) -> str:
        """Return the concrete Zenoh UID."""
        return self._uid

    @property
    def message_type(self) -> type[MessageT]:
        """Return the bound Protobuf message class."""
        return self._message_type

    @property
    def is_closed(self) -> bool:
        """Return whether this publisher has been undeclared."""
        return self._closed

    def publish(self, message_value: MessageT) -> None:
        """Serialize and publish one message to this UID."""
        if self._closed:
            raise NodeClosedError(f"publisher {self._uid!r} is closed")
        if not isinstance(message_value, self._message_type):
            raise TypeError(
                f"publisher {self._uid!r} expects {self._message_type.__name__}, "
                f"got {type(message_value).__name__}"
            )
        payload = message_value.SerializeToString()
        self._native.put(payload)  # pyright: ignore[reportUnknownMemberType]

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Undeclare this publisher and release its Provider claim."""
        if self._closed:
            return
        self._closed = True
        try:
            self._native.undeclare()  # pyright: ignore[reportUnknownMemberType]
        finally:
            self._on_close()


class Subscription[MessageT: message.Message]:
    """One Node-owned subscription with bounded asyncio callback dispatch."""

    def __init__(
        self,
        *,
        uid: str,
        message_type: type[MessageT],
        native: zenoh.Subscriber[object],
        dispatcher: _CallbackDispatcher[MessageT],
    ) -> None:
        self._uid = uid
        self._message_type = message_type
        self._native = native
        self._dispatcher = dispatcher
        self._closed = False

    @property
    def uid(self) -> str:
        """Return the concrete Zenoh UID."""
        return self._uid

    @property
    def message_type(self) -> type[MessageT]:
        """Return the bound Protobuf message class."""
        return self._message_type

    @property
    def is_closed(self) -> bool:
        """Return whether this subscription has been undeclared."""
        return self._closed

    @property
    def pending_count(self) -> int:
        """Return how many received samples are waiting for the event loop."""
        return self._dispatcher.pending_count

    @property
    def dropped_count(self) -> int:
        """Return how many oldest queued samples were evicted under backpressure."""
        return self._dispatcher.dropped_count

    @property
    def rejected_count(self) -> int:
        """Return how many oversized or undecodable samples were rejected."""
        return self._dispatcher.rejected_count

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Discard queued samples and undeclare this subscription."""
        if self._closed:
            return
        self._dispatcher.close()
        self._closed = True
        self._native.undeclare()  # pyright: ignore[reportUnknownMemberType]


class Node:
    """Own native SDK entities attached to one shared Zenoh Session."""

    def __init__(
        self,
        name: str,
        session: zenoh.Session,
        *,
        callback_capacity: int = _DEFAULT_CALLBACK_CAPACITY,
        max_message_bytes: int = _DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        if callback_capacity <= 0:
            raise ValueError("callback_capacity must be positive")
        if max_message_bytes <= 0:
            raise ValueError("max_message_bytes must be positive")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError("Node must be constructed in a running asyncio event loop") from exc
        if session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError("cannot construct Node with a closed Zenoh Session")

        self._name = name
        self._session = session
        self._loop = loop
        self._callback_capacity = callback_capacity
        self._max_message_bytes = max_message_bytes
        self._resources = AsyncExitStack()
        self._providers: dict[str, str] = {}
        self._action_servers: dict[str, _ActionServerControl] = {}
        self._closed = False

    @property
    def name(self) -> str:
        """Return the diagnostic Node name."""
        return self._name

    @property
    def session(self) -> zenoh.Session:
        """Return the borrowed shared Zenoh Session."""
        return self._session

    @property
    def is_closed(self) -> bool:
        """Return whether all Node-owned entities have been released."""
        return self._closed

    def create_publisher[MessageT: message.Message](
        self,
        uid: str,
        message_type: type[MessageT],
    ) -> Publisher[MessageT]:
        """Create and register one typed publisher on this Node."""
        self._require_open()
        validated_uid = validate_uid(uid)
        validated_type = cast(type[MessageT], _require_message_type(message_type))
        self._claim_provider(validated_uid, "publisher")
        try:
            native = self._session.declare_publisher(
                validated_uid  # pyright: ignore[reportUnknownMemberType]
            )
        except BaseException:
            self._release_provider(validated_uid)
            raise

        publisher = Publisher(
            uid=validated_uid,
            message_type=validated_type,
            native=native,
            on_close=lambda: self._release_provider(validated_uid),
        )
        self._resources.enter_context(publisher)
        return publisher

    def create_subscription[MessageT: message.Message](
        self,
        uid: str,
        message_type: type[MessageT],
        callback: SubscriptionCallback[MessageT],
    ) -> Subscription[MessageT]:
        """Create and register one typed subscription with bounded dispatch."""
        self._require_open()
        validated_uid = validate_uid(uid)
        validated_type = cast(type[MessageT], _require_message_type(message_type))
        require_sync_callback(callback, label="subscription callback")
        dispatcher = _CallbackDispatcher(
            loop=self._loop,
            callback=callback,
            message_type=validated_type,
            capacity=self._callback_capacity,
            max_message_bytes=self._max_message_bytes,
        )
        native_handler = zenoh.handlers.Callback(dispatcher.submit, indirect=False)
        try:
            native = self._session.declare_subscriber(
                validated_uid,
                native_handler,  # pyright: ignore[reportArgumentType]
            )
        except BaseException:
            dispatcher.close()
            raise

        subscription = Subscription(
            uid=validated_uid,
            message_type=validated_type,
            native=cast(zenoh.Subscriber[object], native),
            dispatcher=dispatcher,
        )
        self._resources.enter_context(subscription)
        return subscription

    def create_service[RequestT: message.Message, ResponseT: message.Message](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
        handler: ServiceHandler[RequestT, ResponseT],
        *,
        capacity: int | None = None,
    ) -> Service[RequestT, ResponseT]:
        """Create and register one unary Service on this Node."""
        from command_platform_sdk.service import DEFAULT_SERVICE_CAPACITY, Service

        self._require_open()
        validated_uid = validate_uid(uid)
        resolved_capacity = DEFAULT_SERVICE_CAPACITY if capacity is None else capacity
        self._claim_provider(validated_uid, "service")
        try:
            service = Service(
                session=self._session,
                uid=validated_uid,
                spec=spec,
                handler=handler,
                loop=self._loop,
                capacity=resolved_capacity,
                on_close=lambda: self._release_provider(validated_uid),
            )
        except BaseException:
            self._release_provider(validated_uid)
            raise
        self._resources.push_async_callback(service.close)
        return service

    def create_client[RequestT: message.Message, ResponseT: message.Message](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
    ) -> ServiceClient[RequestT, ResponseT]:
        """Create and register one typed unary Service client on this Node."""
        from command_platform_sdk.service import ServiceClient

        self._require_open()
        validated_uid = validate_uid(uid)
        client = ServiceClient(
            session=self._session,
            uid=validated_uid,
            spec=spec,
        )
        self._resources.push_async_callback(client.close)
        return client

    def create_action_client[
        GoalT: message.Message,
        FeedbackT: message.Message,
        ResultT: message.Message,
    ](
        self,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
    ) -> ActionClient[GoalT, FeedbackT, ResultT]:
        """Create and register one typed ActionClient on this Node."""
        from command_platform_sdk.action_client import ActionClient
        from command_platform_sdk.live import LiveRouter

        self._require_open()
        validated_uid = validate_uid(uid)
        endpoints = action_endpoints(validated_uid)
        feedback_router = LiveRouter(
            self,
            endpoints.feedback,
            action_pb2.FeedbackEvent,
            lambda event: event.goal_id,
        )
        status_router = LiveRouter(
            self,
            endpoints.status,
            action_pb2.StatusEvent,
            lambda event: event.goal_id,
        )
        try:
            client = ActionClient(
                session=self._session,
                uid=validated_uid,
                spec=spec,
                feedback_router=feedback_router,
                status_router=status_router,
            )
        except BaseException:
            status_router.close()
            feedback_router.close()
            raise
        self._resources.push_async_callback(client.close)
        return client

    def create_action_server[
        GoalT: message.Message,
        FeedbackT: message.Message,
        ResultT: message.Message,
    ](
        self,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        *,
        on_submit: Callable[[GoalT], bool],
        on_cancel: Callable[[GoalContext[GoalT, FeedbackT]], bool],
        on_execute: Callable[
            [GoalContext[GoalT, FeedbackT]],
            Awaitable[Outcome[ResultT]],
        ],
        max_goals: int | None = None,
        result_timeout: float | None = None,
        scheduler: GoalScheduler[GoalT, FeedbackT, ResultT] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> ActionServer[GoalT, FeedbackT, ResultT]:
        """Create and register one concurrent ActionServer on this Node."""
        from command_platform_sdk.action import (
            DEFAULT_ACTION_MAX_GOALS,
            DEFAULT_ACTION_RESULT_TIMEOUT,
            ActionServer,
        )

        self._require_open()
        validated_uid = validate_uid(uid)
        endpoints = action_endpoints(validated_uid)
        resolved_max_goals = DEFAULT_ACTION_MAX_GOALS if max_goals is None else max_goals
        resolved_result_timeout = (
            DEFAULT_ACTION_RESULT_TIMEOUT if result_timeout is None else result_timeout
        )
        action_uids = (
            validated_uid,
            endpoints.submit,
            endpoints.cancel,
            endpoints.get_result,
        )
        claimed_uids: list[str] = []
        feedback_publisher: Publisher[action_pb2.FeedbackEvent] | None = None
        status_publisher: Publisher[action_pb2.StatusEvent] | None = None

        def close_resources() -> None:
            if status_publisher is not None:
                status_publisher.close()
            if feedback_publisher is not None:
                feedback_publisher.close()
            self._release_action_server(validated_uid, action_uids)

        try:
            for provider_uid in action_uids:
                self._claim_provider(provider_uid, "action server")
                claimed_uids.append(provider_uid)
            feedback_publisher = self.create_publisher(
                endpoints.feedback,
                action_pb2.FeedbackEvent,
            )
            status_publisher = self.create_publisher(
                endpoints.status,
                action_pb2.StatusEvent,
            )
            server = ActionServer(
                uid=validated_uid,
                spec=spec,
                on_submit=on_submit,
                on_cancel=on_cancel,
                on_execute=on_execute,
                loop=self._loop,
                max_goals=resolved_max_goals,
                result_timeout=resolved_result_timeout,
                on_close=close_resources,
                scheduler=scheduler,
                clock=clock,
                feedback_sink=feedback_publisher.publish,
                status_sink=status_publisher.publish,
                session=self._session,
            )
        except BaseException:
            if status_publisher is not None:
                status_publisher.close()
            if feedback_publisher is not None:
                feedback_publisher.close()
            for provider_uid in reversed(claimed_uids):
                self._release_provider(provider_uid)
            raise
        self._action_servers[validated_uid] = server
        self._resources.push_async_callback(server.close)
        return server

    async def close(self) -> None:
        """Close Node-owned entities in reverse creation order; the Session stays open."""
        if self._closed:
            return
        active_goals: dict[str, int] = {}
        for uid, server in self._action_servers.items():
            unfinished = server.unfinished_goal_count
            if unfinished:
                active_goals[uid] = unfinished
        if active_goals:
            raise ActiveGoalsError(active_goals)
        await self._close_resources()

    async def __aenter__(self) -> Self:
        self._require_open()
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise NodeClosedError(f"Node {self._name!r} is closed")
        if self._session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError(f"Node {self._name!r} uses a closed Zenoh Session")

    def _claim_provider(self, uid: str, kind: str) -> None:
        existing = self._providers.get(uid)
        if existing is not None:
            raise UidConflictError(
                f"UID {uid!r} already has provider {existing!r} on Node {self._name!r}"
            )
        self._providers[uid] = kind

    def _release_provider(self, uid: str) -> None:
        self._providers.pop(uid, None)

    def _release_action_server(self, uid: str, claimed_uids: tuple[str, ...]) -> None:
        self._action_servers.pop(uid, None)
        for claimed_uid in claimed_uids:
            self._release_provider(claimed_uid)

    async def _close_resources(self) -> None:
        self._closed = True
        try:
            await self._resources.aclose()
        finally:
            self._providers.clear()
            self._action_servers.clear()
