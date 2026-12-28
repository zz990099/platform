"""Service server/client ownership, error, capacity, and protocol tests."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import (
    InvalidUidError,
    Node,
    NodeClosedError,
    Service,
    ServiceCallError,
    ServiceHandler,
    ServiceHandlerError,
    ServiceMultipleRepliesError,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
    SessionClosedError,
    UidConflictError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2

pytestmark = pytest.mark.unit

PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
PING_CONTRACT = b"command-platform.service.v1:" + PING_SPEC.contract.encode("utf-8")


@dataclass(frozen=True)
class FakeMatchingStatus:
    """Minimal native matching status object."""

    matching: bool


@dataclass(frozen=True)
class FakeReplySpec:
    """One planned native reply."""

    ok: bool
    payload: bytes
    attachment: bytes | None = None
    kind: zenoh.SampleKind = field(default_factory=lambda: zenoh.SampleKind.PUT)


@dataclass
class FakeReplyPlan:
    """Replies (or a blocking wait) returned by one fake query call."""

    replies: list[FakeReplySpec]
    block_until_cancelled: bool = False


class FakeReplyHandler:
    """Thread-safe native callback driver matching Query completion semantics."""

    def __init__(
        self,
        plan: FakeReplyPlan,
        token: zenoh.CancellationToken | None,
        native_handler: object,
    ) -> None:
        self._replies: deque[FakeReplySpec] = deque(plan.replies)
        self._block_until_cancelled = plan.block_until_cancelled
        self._token = token
        callback_handler = cast(Any, native_handler)
        self._callback = cast(Callable[[object], None], callback_handler.callback)
        drop = callback_handler.drop
        if drop is None:
            raise AssertionError("fake callback handler requires a drop callback")
        self._drop = drop
        self.entered = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """Deliver planned replies through callbacks and signal completion via drop."""
        try:
            if self._block_until_cancelled:
                self.entered.set()
                if self._token is None:
                    raise AssertionError("blocking fake reply requires a cancellation token")
                deadline = time.monotonic() + 5.0
                while not self._token.is_cancelled:
                    if time.monotonic() >= deadline:
                        raise AssertionError("blocking fake reply was never cancelled")
                    time.sleep(0.001)
                return
            while self._replies:
                if self._token is not None and self._token.is_cancelled:
                    break
                self._callback(_materialize_reply(self._replies.popleft()))
        finally:
            self._drop()


def _materialize_reply(spec: FakeReplySpec) -> object:
    """Build one fake native Reply from a compact test specification."""
    if spec.ok:
        sample = SimpleNamespace(
            payload=zenoh.ZBytes(spec.payload),
            attachment=(zenoh.ZBytes(spec.attachment) if spec.attachment is not None else None),
            kind=spec.kind,
        )
        return SimpleNamespace(ok=sample, err=None)
    error = SimpleNamespace(payload=zenoh.ZBytes(spec.payload))
    return SimpleNamespace(ok=None, err=error)


@dataclass
class FakeQuery:
    """Minimal native Query double with explicit reply/drop observation."""

    uid: str
    payload: bytes | None
    attachment: bytes | None
    replies: list[tuple[str, bytes, bytes | None]] = field(
        default_factory=lambda: list[tuple[str, bytes, bytes | None]]()
    )
    drop_calls: int = 0
    fail_reply: bool = False
    fail_reply_error: bool = False
    fail_drop: bool = False
    finished: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def key_expr(self) -> str:
        """Return the native key expression used for replies."""
        return self.uid

    def reply(
        self,
        _key_expr: object,
        payload: object,
        *,
        attachment: object = None,
    ) -> None:
        """Record a successful reply."""
        if self.fail_reply or self.drop_calls:
            raise zenoh.ZError("Dropped query")
        raw_attachment = cast(bytes | None, attachment)
        self.replies.append(
            (
                "ok",
                bytes(cast(bytes, payload)),
                bytes(raw_attachment) if raw_attachment is not None else None,
            )
        )
        self.finished.set()

    def reply_err(self, payload: object) -> None:
        """Record a structured error reply."""
        if self.fail_reply_error or self.drop_calls:
            raise zenoh.ZError("Dropped query")
        self.replies.append(("err", bytes(cast(bytes, payload)), None))
        self.finished.set()

    def drop(self) -> None:
        """Record one native Query release."""
        self.drop_calls += 1
        self.finished.set()
        if self.fail_drop:
            raise zenoh.ZError("drop failed")


@dataclass
class FakeQueryable:
    """Minimal native Queryable double."""

    uid: str
    callback: Callable[[FakeQuery], None]
    session: FakeSession
    complete: bool | None = None
    undeclared: bool = False

    def receive(self, query: FakeQuery) -> None:
        """Deliver one query to the Node's native callback."""
        self.callback(query)

    def undeclare(self) -> None:
        """Record one native Queryable release."""
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True
        self.session.undeclare_log.append(f"queryable:{self.uid}")


@dataclass
class FakeQuerier:
    """Minimal native Querier double with configurable reply plans."""

    uid: str
    session: FakeSession
    target: object
    consolidation: object
    matching: bool = True
    plans: deque[FakeReplyPlan] = field(default_factory=lambda: deque[FakeReplyPlan]())
    calls: list[dict[str, object]] = field(default_factory=lambda: list[dict[str, object]]())
    undeclared: bool = False
    fail_undeclare: Exception | None = None
    raise_on_get: Exception | None = None
    last_handler: FakeReplyHandler | None = None

    @property
    def matching_status(self) -> FakeMatchingStatus:
        """Return the configured native matching state."""
        return FakeMatchingStatus(self.matching)

    def get(
        self,
        *,
        handler: object,
        payload: object = None,
        attachment: object = None,
        cancellation_token: object = None,
    ) -> object:
        """Capture one native get call and return the planned reply handler."""
        if self.raise_on_get is not None:
            failure = self.raise_on_get
            self.raise_on_get = None
            raise failure
        raw_payload = bytes(cast(bytes, payload))
        raw_attachment = cast(bytes | None, attachment)
        self.calls.append(
            {
                "handler": handler,
                "payload": raw_payload,
                "attachment": bytes(raw_attachment) if raw_attachment is not None else None,
                "token": cancellation_token,
            }
        )
        plan = self.plans.popleft() if self.plans else FakeReplyPlan([])
        token = cast(zenoh.CancellationToken | None, cancellation_token)
        self.last_handler = FakeReplyHandler(plan, token, handler)
        return None

    def undeclare(self) -> None:
        """Record one native Querier release."""
        if self.undeclared:
            raise RuntimeError("querier already undeclared")
        self.undeclared = True
        if self.fail_undeclare is not None:
            failure = self.fail_undeclare
            self.fail_undeclare = None
            raise failure
        self.session.undeclare_log.append(f"querier:{self.uid}")


@dataclass
class FakePublisher:
    """Minimal native publisher double for provider conflict tests."""

    uid: str
    session: FakeSession
    undeclared: bool = False

    def put(self, _payload: bytes) -> None:
        """Accept one publish without transport work."""

    def undeclare(self) -> None:
        """Record one native publisher release."""
        self.undeclared = True
        self.session.undeclare_log.append(f"publisher:{self.uid}")


@dataclass
class FakeSubscriber:
    """Minimal native subscriber double for provider conflict tests."""

    uid: str
    session: FakeSession
    undeclared: bool = False

    def undeclare(self) -> None:
        """Record one native subscriber release."""
        self.undeclared = True
        self.session.undeclare_log.append(f"subscriber:{self.uid}")


class FakeSession:
    """Shared-session double covering Node, Service, and ServiceClient creation."""

    def __init__(self) -> None:
        self.closed = False
        self.queryables: list[FakeQueryable] = []
        self.queriers: list[FakeQuerier] = []
        self.publishers: list[FakePublisher] = []
        self.subscribers: list[FakeSubscriber] = []
        self.undeclare_log: list[str] = []
        self.querier_matching = True
        self.fail_declare_queryable: Exception | None = None
        self.fail_declare_querier: Exception | None = None
        self.fail_declare_publisher: Exception | None = None

    def is_closed(self) -> bool:
        """Return the configured native Session state."""
        return self.closed

    def declare_queryable(
        self,
        uid: object,
        handler: object,
        *,
        complete: object = None,
        allowed_origin: object = None,
    ) -> object:
        """Create a fake Queryable and extract the direct callback."""
        if self.fail_declare_queryable is not None:
            failure = self.fail_declare_queryable
            self.fail_declare_queryable = None
            raise failure
        callback = getattr(handler, "callback", handler)
        if not callable(callback):
            raise TypeError("queryable handler must be callable")
        queryable = FakeQueryable(
            uid=str(uid),
            callback=cast(Callable[[FakeQuery], None], callback),
            session=self,
            complete=cast(bool | None, complete),
        )
        self.queryables.append(queryable)
        return queryable

    def declare_querier(
        self,
        uid: object,
        *,
        target: object = None,
        consolidation: object = None,
        allowed_origin: object = None,
        timeout: object = None,
    ) -> object:
        """Create a fake Querier with the requested native options."""
        if self.fail_declare_querier is not None:
            failure = self.fail_declare_querier
            self.fail_declare_querier = None
            raise failure
        querier = FakeQuerier(
            uid=str(uid),
            session=self,
            target=target,
            consolidation=consolidation,
            matching=self.querier_matching,
        )
        self.queriers.append(querier)
        return querier

    def declare_publisher(self, uid: object) -> object:
        """Create a fake Publisher unless an injected failure is configured."""
        if self.fail_declare_publisher is not None:
            failure = self.fail_declare_publisher
            self.fail_declare_publisher = None
            raise failure
        publisher = FakePublisher(uid=str(uid), session=self)
        self.publishers.append(publisher)
        return publisher

    def declare_subscriber(self, uid: object, _handler: object) -> object:
        """Create a fake Subscriber."""
        subscriber = FakeSubscriber(uid=str(uid), session=self)
        self.subscribers.append(subscriber)
        return subscriber


async def _handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
    """Return a normal echo response."""
    return ping_pb2.PingReply(message=request.message)


def _sync_handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
    """Return a synchronous handler rejected by Service registration."""
    return ping_pb2.PingReply(message=request.message)


def _session() -> tuple[FakeSession, zenoh.Session]:
    """Create one fake session behind the native type boundary."""
    fake = FakeSession()
    return fake, cast(zenoh.Session, fake)


def _ping_query(
    message: str = "hello",
    *,
    uid: str = "test/service/ping",
    attachment: bytes | None = PING_CONTRACT,
) -> FakeQuery:
    """Build one fake native Query carrying a Ping request."""
    return FakeQuery(
        uid=uid,
        payload=ping_pb2.PingRequest(message=message).SerializeToString(),
        attachment=attachment,
    )


def _decode_error(query: FakeQuery) -> error_pb2.Error:
    """Decode the single structured error reply from a fake Query."""
    assert len(query.replies) == 1
    kind, payload, _attachment = query.replies[0]
    assert kind == "err"
    return error_pb2.Error.FromString(payload)


async def _wait_finished(query: FakeQuery, timeout: float = 1.0) -> None:
    """Wait until a fake query receives a reply or is dropped."""
    await asyncio.wait_for(query.finished.wait(), timeout=timeout)


def _wait_handler_entered(querier: FakeQuerier) -> None:
    """Block a worker thread until the fake reply reader starts."""
    assert querier.last_handler is not None
    assert querier.last_handler.entered.wait(1.0)


async def _wait_reader_started(querier: FakeQuerier) -> None:
    """Wait until the call task has issued its native get and started reading."""
    while querier.last_handler is None:
        await asyncio.sleep(0)
    await asyncio.to_thread(_wait_handler_entered, querier)


class _ClosedLoop:
    """Fake loop whose scheduler rejects new callbacks."""

    def call_soon_threadsafe(self, _callback: object, *_args: object) -> None:
        """Simulate scheduling after the owning loop has closed."""
        raise RuntimeError("loop is closed")

    def create_task(self, _coroutine: object) -> object:
        """Fail if the closed loop ever attempts to create a task."""
        raise AssertionError("closed loop must not create tasks")


class _ManualLoop:
    """Fake loop that queues callbacks until a test explicitly runs them."""

    def __init__(self) -> None:
        self.callbacks: list[tuple[Callable[..., object], tuple[object, ...]]] = []

    def call_soon_threadsafe(self, callback: Callable[..., object], *args: object) -> None:
        """Queue a callback without executing it."""
        self.callbacks.append((callback, args))

    def create_task(self, _coroutine: object) -> object:
        """Fail because a queued query must not start on this fake loop."""
        raise AssertionError("manual loop must not create tasks")

    def run_one(self) -> None:
        """Run the oldest queued callback once."""
        callback, args = self.callbacks.pop(0)
        callback(*args)


@pytest.mark.asyncio
async def test_create_service_validates_registers_and_conflicts() -> None:
    """Node create_service validates inputs, claims providers, and closes in order."""
    fake, native_session = _session()
    node = Node("service-node", native_session)

    with pytest.raises(InvalidUidError, match="end with"):
        node.create_service("bad/", PING_SPEC, _handler)
    with pytest.raises(InvalidUidError, match="empty"):
        node.create_service("", PING_SPEC, _handler)
    assert fake.queryables == []

    invalid_spec = cast(ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply], object())
    with pytest.raises(TypeError, match="ServiceSpec"):
        node.create_service("invalid/spec", invalid_spec, _handler)
    with pytest.raises(TypeError, match="async callable"):
        node.create_service(
            "invalid/sync-handler",
            PING_SPEC,
            cast(
                ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply],
                _sync_handler,
            ),
        )
    with pytest.raises(TypeError, match="async callable"):
        node.create_service(
            "invalid/non-callable",
            PING_SPEC,
            cast(ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply], object()),
        )

    class AsyncCallableHandler:
        async def __call__(
            self,
            request: ping_pb2.PingRequest,
        ) -> ping_pb2.PingReply:
            return ping_pb2.PingReply(message=request.message)

    callable_service = node.create_service(
        "test/service/callable-object",
        PING_SPEC,
        cast(
            ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply],
            AsyncCallableHandler(),
        ),
    )
    await callable_service.close()
    with pytest.raises(ValueError, match="positive"):
        node.create_service("invalid/capacity", PING_SPEC, _handler, capacity=0)
    with pytest.raises(TypeError, match="positive integer"):
        node.create_service("invalid/capacity", PING_SPEC, _handler, capacity=True)
    with pytest.raises(TypeError, match="positive integer"):
        node.create_service(
            "invalid/capacity",
            PING_SPEC,
            _handler,
            capacity=cast(int, 1.5),
        )

    service = node.create_service("test/service/ping", PING_SPEC, _handler, capacity=2)
    assert service.uid == "test/service/ping"
    assert service.spec is PING_SPEC
    assert service.capacity == 2
    assert not service.is_closed
    assert fake.queryables[0].complete is True

    with pytest.raises(UidConflictError, match="provider"):
        node.create_service("test/service/ping", PING_SPEC, _handler)
    with pytest.raises(UidConflictError, match="provider"):
        node.create_publisher("test/service/ping", ping_pb2.PingReply)

    client = node.create_client("test/service/ping", PING_SPEC)
    assert client.uid == "test/service/ping"
    assert client.spec is PING_SPEC
    assert client.is_matching
    assert fake.queriers[0].target == zenoh.QueryTarget.ALL
    assert fake.queriers[0].consolidation == zenoh.ConsolidationMode.NONE

    await node.close()
    assert service.is_closed
    assert client.is_closed
    assert fake.undeclare_log == [
        "queryable:test/service/callable-object",
        "querier:test/service/ping",
        "queryable:test/service/ping",
    ]

    replacement = Node("replacement", native_session)
    replacement.create_service("test/service/ping", PING_SPEC, _handler)
    await replacement.close()


@pytest.mark.asyncio
async def test_create_service_failure_and_closed_states_do_not_leak() -> None:
    """Declaration failures release claims; closed Node/Session reject creation."""
    fake, native_session = _session()
    node = Node("failure-node", native_session)
    fake.fail_declare_queryable = RuntimeError("queryable declaration failed")
    with pytest.raises(RuntimeError, match="queryable declaration failed"):
        node.create_service("retry/service", PING_SPEC, _handler)
    retry = node.create_service("retry/service", PING_SPEC, _handler)
    assert retry.uid == "retry/service"

    fake.fail_declare_querier = RuntimeError("querier declaration failed")
    with pytest.raises(RuntimeError, match="querier declaration failed"):
        node.create_client("retry/service", PING_SPEC)

    fake.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        node.create_service("closed/session", PING_SPEC, _handler)
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        node.create_client("closed/session", PING_SPEC)
    await node.close()
    with pytest.raises(NodeClosedError, match="closed"):
        node.create_service("closed/node", PING_SPEC, _handler)
    with pytest.raises(NodeClosedError, match="closed"):
        node.create_client("closed/node", PING_SPEC)

    direct_fake, direct_native = _session()
    direct_fake.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        Service(
            session=direct_native,
            uid="direct/service",
            spec=PING_SPEC,
            handler=_handler,
            loop=asyncio.get_running_loop(),
            capacity=1,
            on_close=lambda: None,
        )


@pytest.mark.asyncio
async def test_service_rejects_bad_contract_payload_and_missing_payload() -> None:
    """Server validates contract identity and request bytes before calling handlers."""
    fake, native_session = _session()
    node = Node("validation-node", native_session)
    calls: list[str] = []

    async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
        calls.append(request.message)
        return ping_pb2.PingReply(message=request.message)

    service = node.create_service("test/service/validation", PING_SPEC, handler)
    queryable = fake.queryables[-1]

    wrong_contract = _ping_query(uid="test/service/validation", attachment=b"wrong")
    queryable.receive(wrong_contract)
    await _wait_finished(wrong_contract)
    error = _decode_error(wrong_contract)
    assert error.code == error_pb2.ERROR_CODE_INVALID_REQUEST
    assert error.reason == "CONTRACT_MISMATCH"
    assert calls == []
    assert wrong_contract.drop_calls == 1

    missing_contract = _ping_query(uid="test/service/validation", attachment=None)
    queryable.receive(missing_contract)
    await _wait_finished(missing_contract)
    assert _decode_error(missing_contract).reason == "CONTRACT_MISMATCH"

    missing_payload = FakeQuery(
        uid="test/service/validation",
        payload=None,
        attachment=PING_CONTRACT,
    )
    queryable.receive(missing_payload)
    await _wait_finished(missing_payload)
    assert _decode_error(missing_payload).reason == "INVALID_REQUEST"

    invalid_payload = FakeQuery(
        uid="test/service/validation",
        payload=b"\xff",
        attachment=PING_CONTRACT,
    )
    queryable.receive(invalid_payload)
    await _wait_finished(invalid_payload)
    assert _decode_error(invalid_payload).code == error_pb2.ERROR_CODE_INVALID_REQUEST
    assert invalid_payload.drop_calls == 1
    assert service.inflight == 0
    await node.close()


@pytest.mark.asyncio
async def test_service_handles_success_handler_error_and_wrong_response_type() -> None:
    """A valid reply succeeds; handler and response type failures return INTERNAL."""
    fake, native_session = _session()
    node = Node("handler-node", native_session)
    calls: list[str] = []

    async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
        calls.append(request.message)
        if request.message == "boom":
            raise RuntimeError("handler exploded")
        if request.message == "structured":
            raise ServiceHandlerError(
                error_pb2.Error(
                    code=error_pb2.ERROR_CODE_REJECTED,
                    reason="REQUEST_CONFLICT",
                    message="request id already used",
                )
            )
        if request.message == "wrong":
            return cast(ping_pb2.PingReply, telemetry_pb2.Telemetry(source_id="bad"))
        return ping_pb2.PingReply(message=f"echo:{request.message}")

    service = node.create_service("test/service/handler", PING_SPEC, handler)
    queryable = fake.queryables[-1]

    good = _ping_query("hello", uid="test/service/handler")
    queryable.receive(good)
    await _wait_finished(good)
    assert len(good.replies) == 1
    kind, payload, attachment = good.replies[0]
    assert kind == "ok"
    assert ping_pb2.PingReply.FromString(payload) == ping_pb2.PingReply(message="echo:hello")
    assert attachment == PING_CONTRACT
    assert good.drop_calls == 1
    assert service.inflight == 0

    failed = _ping_query("boom", uid="test/service/handler")
    queryable.receive(failed)
    await _wait_finished(failed)
    error = _decode_error(failed)
    assert error.code == error_pb2.ERROR_CODE_INTERNAL
    assert error.reason == "HANDLER_ERROR"
    assert error.message == "RuntimeError"

    wrong = _ping_query("wrong", uid="test/service/handler")
    queryable.receive(wrong)
    await _wait_finished(wrong)
    wrong_error = _decode_error(wrong)
    assert wrong_error.code == error_pb2.ERROR_CODE_INTERNAL
    assert wrong_error.reason == "INVALID_RESPONSE"
    structured = _ping_query("structured", uid="test/service/handler")
    queryable.receive(structured)
    await _wait_finished(structured)
    structured_error = _decode_error(structured)
    assert structured_error.code == error_pb2.ERROR_CODE_REJECTED
    assert structured_error.reason == "REQUEST_CONFLICT"
    assert structured_error.message == "request id already used"
    assert calls == ["hello", "boom", "wrong", "structured"]
    assert service.inflight == 0
    await node.close()

    with pytest.raises(TypeError, match=r"platform\.contract\.v1\.Error"):
        ServiceHandlerError(cast(Any, object()))


@pytest.mark.asyncio
async def test_service_capacity_busy_and_release() -> None:
    """Capacity exhaustion returns BUSY without running a handler, then recovers."""
    fake, native_session = _session()
    node = Node("capacity-node", native_session)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
        nonlocal calls
        calls += 1
        if request.message == "block":
            entered.set()
            await release.wait()
        return ping_pb2.PingReply(message="done")

    service = node.create_service(
        "test/service/capacity",
        PING_SPEC,
        handler,
        capacity=1,
    )
    queryable = fake.queryables[-1]

    first = _ping_query("block", uid="test/service/capacity")
    queryable.receive(first)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    assert service.inflight == 1

    second = _ping_query("other", uid="test/service/capacity")
    queryable.receive(second)
    await _wait_finished(second)
    busy = _decode_error(second)
    assert busy.code == error_pb2.ERROR_CODE_BUSY
    assert busy.reason == "BUSY"
    assert second.drop_calls == 1
    assert calls == 1
    assert service.inflight == 1

    release.set()
    await _wait_finished(first)
    assert len(first.replies) == 1
    assert first.replies[0][0] == "ok"
    assert service.inflight == 0

    third = _ping_query("again", uid="test/service/capacity")
    queryable.receive(third)
    await _wait_finished(third)
    assert third.replies[0][0] == "ok"
    assert calls == 2
    await node.close()


@pytest.mark.asyncio
async def test_service_close_cancels_inflight_and_pending_queries() -> None:
    """Service close cancels handlers, drops pending queries, and is idempotent."""
    fake, native_session = _session()
    node = Node("close-node", native_session)
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(_request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ping_pb2.PingReply(message="unreachable")

    service = node.create_service("test/service/close", PING_SPEC, handler)
    queryable = fake.queryables[-1]

    in_flight = _ping_query("wait", uid="test/service/close")
    queryable.receive(in_flight)
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    # Schedule one more query without yielding so it is still pending at close.
    not_started = _ping_query("queued", uid="test/service/close")
    queryable.receive(not_started)
    await service.close()
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)
    await _wait_finished(in_flight)
    await _wait_finished(not_started)
    assert service.is_closed
    assert service.inflight == 0
    assert in_flight.drop_calls == 1
    assert not_started.drop_calls == 1
    assert queryable.undeclared
    await service.close()

    # A late callback after close receives SERVER_CLOSING and is released.
    late = _ping_query("late", uid="test/service/close")
    queryable.receive(late)
    await _wait_finished(late)
    late_error = _decode_error(late)
    assert late_error.code == error_pb2.ERROR_CODE_SERVER_CLOSING
    assert late.drop_calls == 1
    await node.close()


@pytest.mark.asyncio
async def test_service_close_handles_closed_loop_and_suppressed_reply_errors() -> None:
    """Closed-loop scheduling and dropped native replies still release capacity."""
    fake2, native2 = _session()
    loop = cast(asyncio.AbstractEventLoop, _ClosedLoop())
    service = Service(
        session=native2,
        uid="test/service/closed-loop",
        spec=PING_SPEC,
        handler=_handler,
        loop=loop,
        capacity=1,
        on_close=lambda: None,
    )
    queryable2 = fake2.queryables[-1]
    closed_loop_query = _ping_query(uid="test/service/closed-loop")
    queryable2.receive(closed_loop_query)
    await _wait_finished(closed_loop_query)
    assert _decode_error(closed_loop_query).code == error_pb2.ERROR_CODE_SERVER_CLOSING
    assert closed_loop_query.drop_calls == 1
    assert service.inflight == 0
    await service.close()

    # A native reply/drop failure is suppressed while capacity is still released.
    fake3, native3 = _session()
    node3 = Node("suppressed-node", native3)
    service3 = node3.create_service("test/service/suppressed", PING_SPEC, _handler)
    queryable3 = fake3.queryables[-1]
    failed_reply = _ping_query(uid="test/service/suppressed")
    failed_reply.fail_reply = True
    queryable3.receive(failed_reply)
    await _wait_finished(failed_reply)
    assert failed_reply.drop_calls == 1
    assert service3.inflight == 0

    failed_drop = _ping_query(uid="test/service/suppressed")
    failed_drop.fail_drop = True
    queryable3.receive(failed_drop)
    await _wait_finished(failed_drop)
    assert failed_drop.drop_calls == 1
    assert service3.inflight == 0
    await node3.close()


@pytest.mark.asyncio
async def test_service_close_drains_unscheduled_queries_and_late_start_is_noop() -> None:
    """Closing drains pending queries; a callback scheduled later is a no-op."""
    fake, native_session = _session()
    manual = _ManualLoop()
    service = Service(
        session=native_session,
        uid="test/service/manual",
        spec=PING_SPEC,
        handler=_handler,
        loop=cast(asyncio.AbstractEventLoop, manual),
        capacity=1,
        on_close=lambda: None,
    )
    queryable = fake.queryables[-1]
    query = _ping_query(uid="test/service/manual")
    queryable.receive(query)
    assert service.inflight == 1
    assert len(manual.callbacks) == 1

    await service.close()
    await _wait_finished(query)
    assert query.drop_calls == 1
    assert service.inflight == 0

    manual.run_one()
    assert query.drop_calls == 1
    assert service.inflight == 0


@pytest.mark.asyncio
async def test_client_validation_unavailable_and_local_closed_errors() -> None:
    """Client rejects bad inputs, unavailable services, and closed resources."""
    fake, native_session = _session()
    node = Node("client-validation", native_session)
    client = node.create_client("test/service/client", PING_SPEC)
    request = ping_pb2.PingRequest(message="hello")
    assert client.is_matching

    invalid_spec = cast(ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply], object())
    with pytest.raises(TypeError, match="ServiceSpec"):
        node.create_client("test/service/invalid-spec", invalid_spec)

    fake.queriers[-1].matching = False
    assert not client.is_matching
    with pytest.raises(ServiceUnavailableError) as unavailable:
        await client.call(request, timeout=1.0)
    assert unavailable.value.code == error_pb2.ERROR_CODE_UNAVAILABLE
    assert unavailable.value.visible_replies == 0
    assert not unavailable.value.result_unknown
    assert fake.queriers[-1].calls == []

    fake.queriers[-1].matching = True
    with pytest.raises(TypeError, match="expects PingRequest"):
        await client.call(cast(ping_pb2.PingRequest, telemetry_pb2.Telemetry()), timeout=1.0)
    with pytest.raises(ValueError, match="positive finite"):
        await client.call(request, timeout=0)
    with pytest.raises(ValueError, match="positive finite"):
        await client.call(request, timeout=-1)
    with pytest.raises(ValueError, match="positive finite"):
        await client.call(request, timeout=math.nan)
    with pytest.raises(ValueError, match="positive finite"):
        await client.call(request, timeout=math.inf)
    with pytest.raises(TypeError, match="positive finite"):
        await client.call(request, timeout=cast(float, True))
    with pytest.raises(TypeError, match="positive finite"):
        await client.call(request, timeout=cast(float, "1"))

    fake.queriers[-1].raise_on_get = zenoh.ZError("forced get failure")
    with pytest.raises(ServiceCallError, match="failed to send") as query_error:
        await client.call(request, timeout=1.0)
    assert query_error.value.reason == "QUERY_ERROR"
    assert query_error.value.result_unknown

    fake.queriers[-1].fail_undeclare = zenoh.ZError("already undeclared")
    await client.close()
    await client.close()
    with pytest.raises(NodeClosedError, match="closed"):
        await client.call(request, timeout=1.0)
    with pytest.raises(NodeClosedError, match="closed"):
        async with client:
            pass

    other = node.create_client("test/service/other", PING_SPEC)
    fake.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        await other.call(request, timeout=1.0)
    await node.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan", "expected_type", "expected_reason", "expected_replies"),
    [
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        True, ping_pb2.PingReply(message="one").SerializeToString(), PING_CONTRACT
                    )
                ]
            ),
            None,
            None,
            1,
        ),
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        False,
                        error_pb2.Error(
                            code=error_pb2.ERROR_CODE_BUSY,
                            reason="BUSY",
                            message="full",
                        ).SerializeToString(),
                    )
                ]
            ),
            ServiceRejectedError,
            "BUSY",
            1,
        ),
        (
            FakeReplyPlan([FakeReplySpec(False, b"\xff")]),
            ServiceProtocolError,
            "INVALID_ERROR_PAYLOAD",
            1,
        ),
        (
            FakeReplyPlan([FakeReplySpec(False, b"Timeout")]),
            ServiceTimeoutError,
            "NATIVE_TIMEOUT",
            1,
        ),
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        True, ping_pb2.PingReply(message="one").SerializeToString(), PING_CONTRACT
                    ),
                    FakeReplySpec(
                        True, ping_pb2.PingReply(message="two").SerializeToString(), PING_CONTRACT
                    ),
                ]
            ),
            ServiceMultipleRepliesError,
            "MULTIPLE_REPLIES",
            2,
        ),
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        True, ping_pb2.PingReply(message="one").SerializeToString(), b"other"
                    )
                ]
            ),
            ServiceProtocolError,
            "CONTRACT_MISMATCH",
            1,
        ),
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        True,
                        ping_pb2.PingReply(message="one").SerializeToString(),
                        None,
                    )
                ]
            ),
            ServiceProtocolError,
            "CONTRACT_MISMATCH",
            1,
        ),
        (
            FakeReplyPlan([FakeReplySpec(True, b"\xff", PING_CONTRACT)]),
            ServiceProtocolError,
            "INVALID_RESPONSE",
            1,
        ),
        (
            FakeReplyPlan(
                [
                    FakeReplySpec(
                        True,
                        ping_pb2.PingReply(message="one").SerializeToString(),
                        PING_CONTRACT,
                        zenoh.SampleKind.DELETE,
                    )
                ]
            ),
            ServiceProtocolError,
            "NON_PUT_REPLY",
            1,
        ),
        (
            FakeReplyPlan([]),
            ServiceTimeoutError,
            "NO_RESPONSE",
            0,
        ),
    ],
)
async def test_client_reply_outcomes(
    plan: FakeReplyPlan,
    expected_type: type[ServiceCallError] | None,
    expected_reason: str | None,
    expected_replies: int,
) -> None:
    """Client maps unique, rejected, multiple, invalid, and empty replies."""
    fake, native_session = _session()
    node = Node("reply-node", native_session)
    client = node.create_client("test/service/replies", PING_SPEC)
    querier = fake.queriers[-1]
    querier.plans.append(plan)
    request = ping_pb2.PingRequest(message="hello")

    if expected_type is None:
        reply = await client.call(request, timeout=1.0)
        assert reply == ping_pb2.PingReply(message="one")
    else:
        with pytest.raises(expected_type) as caught:
            await client.call(request, timeout=1.0)
        assert caught.value.visible_replies == expected_replies
        if expected_reason is not None:
            assert caught.value.reason == expected_reason
    assert querier.calls[0]["payload"] == request.SerializeToString()
    assert querier.calls[0]["attachment"] == PING_CONTRACT
    await node.close()


@pytest.mark.asyncio
async def test_client_reply_cap_and_blocking_timeout_cleanup() -> None:
    """Reply collection is bounded and timeout cancels a blocked native read."""
    fake, native_session = _session()
    node = Node("bounded-node", native_session)
    client = node.create_client("test/service/bounded", PING_SPEC)
    querier = fake.queriers[-1]
    request = ping_pb2.PingRequest(message="hello")

    many = [
        FakeReplySpec(
            True,
            ping_pb2.PingReply(message=str(index)).SerializeToString(),
            PING_CONTRACT,
        )
        for index in range(100)
    ]
    querier.plans.append(FakeReplyPlan(many))
    with pytest.raises(ServiceMultipleRepliesError) as capped:
        await client.call(request, timeout=1.0)
    assert capped.value.visible_replies == 64

    querier.plans.append(FakeReplyPlan([], block_until_cancelled=True))
    with pytest.raises(ServiceTimeoutError) as timeout:
        await client.call(request, timeout=0.02)
    assert timeout.value.visible_replies == 0
    assert timeout.value.result_unknown
    assert querier.last_handler is not None
    assert querier.last_handler.entered.is_set()
    await node.close()


@pytest.mark.asyncio
async def test_client_close_and_task_cancel_unblock_active_calls() -> None:
    """Client close and caller cancellation release active native reads."""
    fake, native_session = _session()
    node = Node("active-client-node", native_session)
    client = node.create_client("test/service/active", PING_SPEC)
    querier = fake.queriers[-1]
    request = ping_pb2.PingRequest(message="block")

    querier.plans.append(FakeReplyPlan([], block_until_cancelled=True))
    first = asyncio.create_task(client.call(request, timeout=5.0))
    await _wait_reader_started(querier)
    await client.close()
    with pytest.raises(NodeClosedError, match="closed"):
        await first
    assert querier.undeclared

    # A separate client verifies external task cancellation cleanup.
    node2 = Node("cancel-client-node", native_session)
    client2 = node2.create_client("test/service/cancel", PING_SPEC)
    querier2 = fake.queriers[-1]
    querier2.plans.append(FakeReplyPlan([], block_until_cancelled=True))
    second = asyncio.create_task(client2.call(request, timeout=5.0))
    await _wait_reader_started(querier2)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    await client2.close()
    await node.close()
    await node2.close()


@pytest.mark.asyncio
async def test_async_context_managers_close_service_and_client() -> None:
    """Service and client async contexts close idempotently."""
    _, native_session = _session()
    node = Node("context-node", native_session)
    async with node.create_service("test/service/context", PING_SPEC, _handler) as service:
        assert not service.is_closed
    assert service.is_closed
    with pytest.raises(NodeClosedError, match="closed"):
        async with service:
            pass

    async with node.create_client("test/service/context", PING_SPEC) as client:
        assert not client.is_closed
    assert client.is_closed
    with pytest.raises(NodeClosedError, match="closed"):
        async with client:
            pass
    await node.close()
