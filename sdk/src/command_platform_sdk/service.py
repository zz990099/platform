"""Unary Service client and server built on native Zenoh Query/Queryable."""

from __future__ import annotations

import asyncio
import inspect
import math
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Self, cast

import zenoh
from google.protobuf import message

from command_platform_sdk.node import NodeClosedError, SessionClosedError
from command_platform_sdk.platform.contract.v1 import error_pb2
from command_platform_sdk.spec import ServiceHandler, ServiceSpec

_SERVICE_CONTRACT_PREFIX = b"command-platform.service.v1:"
DEFAULT_SERVICE_CAPACITY = 64
_MAX_CAPTURED_REPLIES = 64
_REPLY_CHANNEL_CAPACITY = 8
_NATIVE_QUERY_TIMEOUT_SECONDS = 365 * 24 * 60 * 60


class ServiceCallError(RuntimeError):
    """Base error for a failed Service call."""

    def __init__(
        self,
        message_text: str,
        *,
        code: error_pb2.ErrorCode = error_pb2.ERROR_CODE_UNSPECIFIED,
        reason: str = "",
        visible_replies: int = 0,
        result_unknown: bool = False,
    ) -> None:
        super().__init__(message_text)
        self.code = code
        self.reason = reason
        self.visible_replies = visible_replies
        self.result_unknown = result_unknown


class ServiceRejectedError(ServiceCallError):
    """Raised when the remote service returns a structured Platform Error."""

    def __init__(self, error: error_pb2.Error, *, visible_replies: int) -> None:
        self.error = error
        detail = error.message or error.reason or f"service rejected the call ({error.code})"
        super().__init__(
            detail,
            code=error.code,
            reason=error.reason,
            visible_replies=visible_replies,
            result_unknown=False,
        )


class ServiceTimeoutError(ServiceCallError):
    """Raised when a Service call receives no reply before its deadline."""

    def __init__(self, *, visible_replies: int, reason: str = "NO_RESPONSE") -> None:
        super().__init__(
            "service call did not complete before the deadline",
            code=error_pb2.ERROR_CODE_TIMEOUT,
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ServiceUnavailableError(ServiceCallError):
    """Raised when no Queryable is matched for the requested Service UID."""

    def __init__(self) -> None:
        super().__init__(
            "no matching service provider is available",
            code=error_pb2.ERROR_CODE_UNAVAILABLE,
            reason="NO_MATCHING_SERVICE",
            visible_replies=0,
            result_unknown=False,
        )


class ServiceMultipleRepliesError(ServiceCallError):
    """Raised when one Service call observes more than one visible reply."""

    def __init__(self, *, visible_replies: int) -> None:
        super().__init__(
            f"service call received {visible_replies} visible replies; expected exactly one",
            reason="MULTIPLE_REPLIES",
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ServiceProtocolError(ServiceCallError):
    """Raised when a Service reply violates the bound contract or encoding."""

    def __init__(self, reason: str, *, visible_replies: int) -> None:
        super().__init__(
            f"service reply violated the wire protocol: {reason}",
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


def _require_async_callback(callback: object) -> None:
    """Require an async callable suitable for a Service handler."""
    if not callable(callback):
        raise TypeError("service handler must be an async callable")
    if inspect.iscoroutinefunction(callback):
        return
    if inspect.iscoroutinefunction(type(callback).__call__):
        return
    raise TypeError("service handler must be an async callable")


def _require_capacity(capacity: object) -> int:
    """Require a positive integer handler capacity."""
    if isinstance(capacity, bool) or not isinstance(capacity, int):
        raise TypeError("capacity must be a positive integer")
    if capacity <= 0:
        raise ValueError("capacity must be positive")
    return capacity


def _require_timeout(timeout: object) -> float:
    """Require a positive finite timeout in seconds."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError("timeout must be a positive finite number")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    return float(timeout)


def _encode_contract(contract: str) -> bytes:
    """Encode the service contract identity for native Query attachments."""
    return _SERVICE_CONTRACT_PREFIX + contract.encode("utf-8")


def _encode_error(code: error_pb2.ErrorCode, reason: str, detail: str) -> bytes:
    """Serialize a structured Platform Error for a native reply error."""
    return error_pb2.Error(code=code, reason=reason, message=detail).SerializeToString()


def _try_reply(query: zenoh.Query, payload: bytes, attachment: bytes) -> None:
    """Send one reply, ignoring a query already released by the client."""
    with suppress(zenoh.ZError):
        query.reply(  # pyright: ignore[reportUnknownMemberType]
            query.key_expr,
            payload,
            attachment=attachment,
        )


def _try_reply_error(query: zenoh.Query, payload: bytes) -> None:
    """Send one structured error reply, ignoring a dropped query."""
    with suppress(zenoh.ZError):
        query.reply_err(payload)  # pyright: ignore[reportUnknownMemberType]


def _drop_query(query: zenoh.Query) -> None:
    """Release one native Query exactly once."""
    with suppress(zenoh.ZError):
        query.drop()  # pyright: ignore[reportUnknownMemberType]


def _queryable_matches(querier: zenoh.Querier) -> bool:
    """Return the native matching state for one Querier."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


@dataclass
class _PendingQuery:
    """One accepted Query waiting for its async handler slot or completion."""

    request_id: int
    query: zenoh.Query
    dropped: bool = False


class Service[RequestT: message.Message, ResponseT: message.Message]:
    """A Node-owned unary Service backed by one native Queryable."""

    def __init__(
        self,
        *,
        session: zenoh.Session,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
        handler: ServiceHandler[RequestT, ResponseT],
        loop: asyncio.AbstractEventLoop,
        capacity: int,
        on_close: Callable[[], None],
    ) -> None:
        if not isinstance(spec, ServiceSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be a ServiceSpec")
        _require_async_callback(handler)
        validated_capacity = _require_capacity(capacity)

        self._uid = uid
        self._spec = spec
        self._handler = handler
        self._loop = loop
        self._capacity = validated_capacity
        self._on_close = on_close
        self._contract_bytes = _encode_contract(spec.contract)
        self._lock = threading.Lock()
        self._closed = False
        self._inflight = 0
        self._next_request_id = 0
        self._pending: dict[int, _PendingQuery] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        if session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError(
                f"cannot construct Service {uid!r} with a closed Zenoh Session"
            )
        self._native = cast(
            zenoh.Queryable[object],
            session.declare_queryable(
                uid,
                zenoh.handlers.Callback(self._on_query, indirect=False),
                complete=True,
            ),
        )

    @property
    def uid(self) -> str:
        """Return the concrete Zenoh UID."""
        return self._uid

    @property
    def spec(self) -> ServiceSpec[RequestT, ResponseT]:
        """Return the validated Service binding."""
        return self._spec

    @property
    def is_closed(self) -> bool:
        """Return whether this Service has stopped accepting queries."""
        with self._lock:
            return self._closed

    @property
    def inflight(self) -> int:
        """Return the number of handlers currently occupying capacity."""
        with self._lock:
            return self._inflight

    @property
    def capacity(self) -> int:
        """Return the maximum number of concurrent handlers."""
        return self._capacity

    def _on_query(self, query: zenoh.Query) -> None:
        """Direct native callback: check limits and schedule async handling."""
        pending, error_code = self._reserve_query(query)
        if pending is None:
            reason = (
                "SERVER_CLOSING" if error_code == error_pb2.ERROR_CODE_SERVER_CLOSING else "BUSY"
            )
            detail = (
                "service is closing"
                if error_code == error_pb2.ERROR_CODE_SERVER_CLOSING
                else "service capacity exhausted"
            )
            _try_reply_error(query, _encode_error(error_code, reason, detail))
            _drop_query(query)
            return

        try:
            self._loop.call_soon_threadsafe(self._start_query, pending)
        except RuntimeError:
            self._reply_error_and_finish(
                pending,
                error_pb2.ERROR_CODE_SERVER_CLOSING,
                "SERVER_CLOSING",
                "service event loop is closed",
            )

    def _reserve_query(
        self,
        query: zenoh.Query,
    ) -> tuple[_PendingQuery | None, error_pb2.ErrorCode]:
        """Reserve one handler slot or return the native error to send."""
        with self._lock:
            if self._closed:
                return None, error_pb2.ERROR_CODE_SERVER_CLOSING
            if self._inflight >= self._capacity:
                return None, error_pb2.ERROR_CODE_BUSY
            self._inflight += 1
            self._next_request_id += 1
            pending = _PendingQuery(request_id=self._next_request_id, query=query)
            self._pending[pending.request_id] = pending
            return pending, error_pb2.ERROR_CODE_UNSPECIFIED

    def _start_query(self, pending: _PendingQuery) -> None:
        """Start one asyncio task for an accepted Query on the Node loop."""
        with self._lock:
            ready = not self._closed and not pending.dropped
        if not ready:
            self._finish_pending(pending)
            return
        task = self._loop.create_task(self._handle_query(pending))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle_query(self, pending: _PendingQuery) -> None:
        """Validate one request, invoke the async handler, and reply once."""
        try:
            attachment = pending.query.attachment
            if attachment is None or bytes(attachment) != self._contract_bytes:
                self._reply_error_for_pending(
                    pending,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "CONTRACT_MISMATCH",
                    "service contract does not match",
                )
                return

            payload = pending.query.payload
            if payload is None:
                self._reply_error_for_pending(
                    pending,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "service request payload is missing",
                )
                return

            try:
                request = self._spec.request_type.FromString(bytes(payload))
            except message.DecodeError:
                self._reply_error_for_pending(
                    pending,
                    error_pb2.ERROR_CODE_INVALID_REQUEST,
                    "INVALID_REQUEST",
                    "service request payload is invalid",
                )
                return

            try:
                response = await self._handler(request)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._reply_error_for_pending(
                    pending,
                    error_pb2.ERROR_CODE_INTERNAL,
                    "HANDLER_ERROR",
                    type(exc).__name__,
                )
                return

            if not isinstance(response, self._spec.response_type):
                self._reply_error_for_pending(
                    pending,
                    error_pb2.ERROR_CODE_INTERNAL,
                    "INVALID_RESPONSE",
                    "service handler returned an invalid response type",
                )
                return
            _try_reply(pending.query, response.SerializeToString(), self._contract_bytes)
        finally:
            self._finish_pending(pending)

    def _reply_error_for_pending(
        self,
        pending: _PendingQuery,
        code: error_pb2.ErrorCode,
        reason: str,
        detail: str,
    ) -> None:
        _try_reply_error(pending.query, _encode_error(code, reason, detail))

    def _reply_error_and_finish(
        self,
        pending: _PendingQuery,
        code: error_pb2.ErrorCode,
        reason: str,
        detail: str,
    ) -> None:
        self._reply_error_for_pending(pending, code, reason, detail)
        self._finish_pending(pending)

    def _finish_pending(self, pending: _PendingQuery) -> None:
        """Release one pending Query, its capacity slot, and native resources."""
        with self._lock:
            if pending.dropped:
                return
            pending.dropped = True
            self._pending.pop(pending.request_id, None)
            if self._inflight > 0:
                self._inflight -= 1
        _drop_query(pending.query)

    async def close(self) -> None:
        """Stop accepting queries, cancel handlers, and release the Queryable."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            try:
                with suppress(zenoh.ZError):
                    self._native.undeclare()  # pyright: ignore[reportUnknownMemberType]
            finally:
                tasks = list(self._tasks)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                with self._lock:
                    pending_queries = list(self._pending.values())
                for pending in pending_queries:
                    self._finish_pending(pending)
        finally:
            self._on_close()

    async def __aenter__(self) -> Self:
        if self.is_closed:
            raise NodeClosedError(f"service {self._uid!r} is closed")
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()


@dataclass(frozen=True)
class _RawReply:
    """Captured native reply bytes safe to carry from a reader thread."""

    ok: bool
    payload: bytes
    attachment: bytes | None
    is_put: bool


def _capture_reply(reply: zenoh.Reply) -> _RawReply:
    """Capture one native Reply into immutable bytes."""
    sample = reply.ok
    if sample is not None:
        attachment = sample.attachment
        return _RawReply(
            ok=True,
            payload=bytes(sample.payload),
            attachment=bytes(attachment) if attachment is not None else None,
            is_put=sample.kind == zenoh.SampleKind.PUT,
        )
    error = reply.err
    if error is not None:
        return _RawReply(
            ok=False,
            payload=bytes(error.payload),
            attachment=None,
            is_put=False,
        )
    return _RawReply(ok=False, payload=b"", attachment=None, is_put=False)


def _read_replies(
    handler: zenoh.Handler[zenoh.Reply],
    token: zenoh.CancellationToken,
    max_replies: int,
) -> list[_RawReply]:
    """Read all native replies until the Query channel closes or a cap is hit."""
    replies: list[_RawReply] = []
    while True:
        try:
            reply = handler.recv()
        except zenoh.ZError:
            return replies
        replies.append(_capture_reply(reply))
        if len(replies) >= max_replies:
            token.cancel()  # pyright: ignore[reportUnknownMemberType]
            return replies


@dataclass(eq=False)
class _ActiveCall:
    """One in-flight client call used for cancellation and shutdown cleanup."""

    token: zenoh.CancellationToken
    reader: asyncio.Task[list[_RawReply]]


class ServiceClient[RequestT: message.Message, ResponseT: message.Message]:
    """A Node-owned typed client for one unary Service UID."""

    def __init__(
        self,
        *,
        session: zenoh.Session,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
    ) -> None:
        if not isinstance(spec, ServiceSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be a ServiceSpec")
        self._uid = uid
        self._spec = spec
        self._session = session
        self._contract_bytes = _encode_contract(spec.contract)
        self._closed = False
        self._active_calls: list[_ActiveCall] = []
        self._native = session.declare_querier(
            uid,
            target=zenoh.QueryTarget.ALL,
            consolidation=zenoh.ConsolidationMode.NONE,
            timeout=_NATIVE_QUERY_TIMEOUT_SECONDS,
        )

    @property
    def uid(self) -> str:
        """Return the concrete Zenoh UID."""
        return self._uid

    @property
    def spec(self) -> ServiceSpec[RequestT, ResponseT]:
        """Return the validated Service binding."""
        return self._spec

    @property
    def is_closed(self) -> bool:
        """Return whether this client has been closed."""
        return self._closed

    @property
    def is_matching(self) -> bool:
        """Return whether a matching native Queryable is currently visible."""
        return not self._closed and _queryable_matches(self._native)

    def _require_open(self) -> None:
        if self._closed:
            raise NodeClosedError(f"service client {self._uid!r} is closed")
        if self._session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError(f"service client {self._uid!r} uses a closed Zenoh Session")

    async def call(
        self,
        request: RequestT,
        *,
        timeout: float,
    ) -> ResponseT:
        """Send one unary request and return the unique typed response."""
        self._require_open()
        timeout_s = _require_timeout(timeout)
        if not isinstance(request, self._spec.request_type):
            raise TypeError(
                f"service {self._uid!r} expects {self._spec.request_type.__name__}, "
                f"got {type(request).__name__}"
            )
        if not _queryable_matches(self._native):
            raise ServiceUnavailableError()

        token = zenoh.CancellationToken()
        try:
            handler = self._native.get(
                handler=zenoh.handlers.FifoChannel(_REPLY_CHANNEL_CAPACITY),
                payload=request.SerializeToString(),
                attachment=self._contract_bytes,
                cancellation_token=token,  # pyright: ignore[reportArgumentType]
            )
        except zenoh.ZError as exc:
            token.cancel()  # pyright: ignore[reportUnknownMemberType]
            raise ServiceCallError(
                f"failed to send service query: {exc}",
                reason="QUERY_ERROR",
                result_unknown=True,
            ) from exc

        reader = asyncio.create_task(
            asyncio.to_thread(_read_replies, handler, token, _MAX_CAPTURED_REPLIES)
        )
        active = _ActiveCall(token=token, reader=reader)
        self._active_calls.append(active)
        try:
            try:
                raw_replies = await asyncio.wait_for(
                    asyncio.shield(reader),
                    timeout=timeout_s,
                )
            except TimeoutError:
                token.cancel()  # pyright: ignore[reportUnknownMemberType]
                raw_replies = await reader
                if self._closed:
                    raise NodeClosedError(f"service client {self._uid!r} is closed") from None
                raise ServiceTimeoutError(visible_replies=len(raw_replies)) from None
            except asyncio.CancelledError:
                token.cancel()  # pyright: ignore[reportUnknownMemberType]
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(reader)
                raise

            if self._closed:
                raise NodeClosedError(f"service client {self._uid!r} is closed")
            return self._decode_replies(raw_replies)
        finally:
            with suppress(ValueError):
                self._active_calls.remove(active)
            token.cancel()  # pyright: ignore[reportUnknownMemberType]

    def _decode_replies(self, raw_replies: list[_RawReply]) -> ResponseT:
        """Validate the visible reply count, contract identity, and response type."""
        count = len(raw_replies)
        if count == 0:
            raise ServiceTimeoutError(visible_replies=0)
        if count > 1:
            raise ServiceMultipleRepliesError(visible_replies=count)

        reply = raw_replies[0]
        if not reply.ok:
            try:
                error = error_pb2.Error.FromString(reply.payload)
            except message.DecodeError:
                if reply.payload.strip().lower() == b"timeout":
                    raise ServiceTimeoutError(
                        visible_replies=1,
                        reason="NATIVE_TIMEOUT",
                    ) from None
                raise ServiceProtocolError("INVALID_ERROR_PAYLOAD", visible_replies=1) from None
            raise ServiceRejectedError(error, visible_replies=1)
        if not reply.is_put:
            raise ServiceProtocolError("NON_PUT_REPLY", visible_replies=1)
        if reply.attachment != self._contract_bytes:
            raise ServiceProtocolError("CONTRACT_MISMATCH", visible_replies=1)
        try:
            response = self._spec.response_type.FromString(reply.payload)
        except message.DecodeError:
            raise ServiceProtocolError("INVALID_RESPONSE", visible_replies=1) from None
        return response

    async def close(self) -> None:
        """Cancel local waits and undeclare the native Querier."""
        if self._closed:
            return
        self._closed = True
        active = list(self._active_calls)
        for call in active:
            call.token.cancel()  # pyright: ignore[reportUnknownMemberType]
        try:
            with suppress(zenoh.ZError):
                self._native.undeclare()  # pyright: ignore[reportUnknownMemberType]
        finally:
            readers = [call.reader for call in active]
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
            self._active_calls.clear()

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
