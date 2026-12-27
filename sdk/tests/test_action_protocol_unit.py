"""White-box protocol edge tests for ActionServer and ActionClient."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_sdk import (
    ActionCallError,
    ActionCancelTimeoutError,
    ActionClient,
    ActionProtocolError,
    ActionResultTimeoutError,
    ActionServer,
    ActionSpec,
    ActionUnavailableError,
    GoalContext,
    InvalidUidError,
    LiveRouter,
    Node,
    NodeClosedError,
    Outcome,
    SessionClosedError,
    SubmissionUnknown,
    action_endpoints,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from command_platform_sdk.query_transport import RawReply, capture_reply

pytestmark = pytest.mark.unit

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
type ComputeContext = GoalContext[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
]
type ComputeOutcome = Outcome[compute_pb2.ComputeResult]
type ComputeServer = ActionServer[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
]

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult] = ActionSpec(
    COMPUTE_METHOD,
    ComputeGoal,
    ComputeFeedback,
    ComputeResult,
)


def _allow_submit(_goal: ComputeGoal) -> bool:
    return True


def _allow_cancel(_context: ComputeContext) -> bool:
    return True


async def _execute_ok(context: ComputeContext) -> ComputeOutcome:
    return Outcome.succeeded(ComputeResult(done=context.goal.steps))


def _noop() -> None:
    return None


@dataclass
class FakeQuery:
    """Duck-typed native Query recording reply, error, and drop calls."""

    payload: bytes | None
    key_expr: str = "fake/key"
    replies: list[bytes] = field(default_factory=list[bytes])
    errors: list[bytes] = field(default_factory=list[bytes])
    dropped: bool = False

    def reply(self, _key_expr: object, payload: bytes) -> None:
        self.replies.append(bytes(payload))

    def reply_err(self, payload: bytes) -> None:
        self.errors.append(bytes(payload))

    def drop(self) -> None:
        self.dropped = True


@dataclass
class FakeQueryable:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True


class FakeQueryableSession:
    def __init__(
        self,
        *,
        closed: bool = False,
        fail_at: int | None = None,
    ) -> None:
        self.closed = closed
        self.fail_at = fail_at
        self.queryables: list[FakeQueryable] = []

    def is_closed(self) -> bool:
        return self.closed

    def declare_queryable(
        self,
        uid: object,
        _handler: object,
        *,
        complete: bool = False,
    ) -> object:
        assert complete
        if self.fail_at == len(self.queryables):
            raise RuntimeError("queryable declaration failed")
        queryable = FakeQueryable(uid=str(uid))
        self.queryables.append(queryable)
        return queryable


class BrokenLoop:
    def call_soon_threadsafe(self, _callback: object, *_args: object) -> None:
        raise RuntimeError("event loop is closed")


@dataclass
class FakeSample:
    payload: zenoh.ZBytes
    kind: zenoh.SampleKind
    attachment: bytes | None = None


@dataclass
class FakeReply:
    ok: FakeSample | None
    err: SimpleNamespace | None


class FakeHandler:
    def __init__(
        self,
        replies: list[FakeReply],
        token: zenoh.CancellationToken,
        *,
        block: bool,
    ) -> None:
        self._replies = replies
        self._token = token
        self._block = block

    def recv(self) -> zenoh.Reply:
        if self._block:
            while not self._token.is_cancelled:  # pyright: ignore[reportUnknownMemberType]
                time.sleep(0.001)
            raise zenoh.ZError("channel is empty and closed")
        if self._replies:
            return cast(zenoh.Reply, self._replies.pop(0))
        raise zenoh.ZError("channel is empty and closed")


class FakeQuerier:
    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.matching = True
        self.replies: list[FakeReply] = []
        self.block = False
        self.get_error: Exception | None = None
        self.undeclared = False
        self.handlers: list[FakeHandler] = []

    @property
    def matching_status(self) -> SimpleNamespace:
        return SimpleNamespace(matching=self.matching)

    def get(self, **kwargs: object) -> object:
        if self.get_error is not None:
            raise self.get_error
        token = cast(zenoh.CancellationToken, kwargs["cancellation_token"])
        handler = FakeHandler(list(self.replies), token, block=self.block)
        self.replies.clear()
        self.handlers.append(handler)
        return handler

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("querier already undeclared")
        self.undeclared = True


class FakeClientSession:
    def __init__(
        self,
        *,
        closed: bool = False,
        fail_at: int | None = None,
    ) -> None:
        self.closed = closed
        self.fail_at = fail_at
        self.queriers: list[FakeQuerier] = []
        self.subscribers: list[FakeSubscriber] = []

    def is_closed(self) -> bool:
        return self.closed

    def declare_querier(self, uid: object, **_kwargs: object) -> object:
        if self.fail_at == len(self.queriers):
            raise RuntimeError("querier declaration failed")
        querier = FakeQuerier(str(uid))
        self.queriers.append(querier)
        return querier

    def declare_subscriber(self, uid: object, _handler: object) -> object:
        subscriber = FakeSubscriber(uid=str(uid))
        self.subscribers.append(subscriber)
        return subscriber


@dataclass
class FakeSubscriber:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("subscriber already undeclared")
        self.undeclared = True


class FakeRouter:
    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.handlers: dict[str, Callable[[object], None]] = {}
        self.closed = False
        self.fail_register = False

    def register(self, key: str, callback: object) -> None:
        if self.fail_register:
            raise RuntimeError("route registration failed")
        if key in self.handlers:
            raise ValueError(f"duplicate key {key}")
        self.handlers[key] = cast(Callable[[object], None], callback)

    def unregister(self, key: str) -> bool:
        return self.handlers.pop(key, None) is not None

    def close(self) -> None:
        self.closed = True
        self.handlers.clear()

    def emit(self, key: str, message: object) -> None:
        handler = self.handlers.get(key)
        if handler is not None:
            handler(message)


def _ok_reply(payload: bytes) -> FakeReply:
    return FakeReply(
        ok=FakeSample(
            payload=zenoh.ZBytes(payload),
            kind=zenoh.SampleKind.PUT,
        ),
        err=None,
    )


def _accepted_submit_reply() -> bytes:
    return action_pb2.SubmitReply(decision=action_pb2.SUBMIT_DECISION_ACCEPTED).SerializeToString()


def _make_client(
    session: FakeClientSession,
    *,
    uid: str = "test/action/client",
) -> tuple[ActionClient[ComputeGoal, ComputeFeedback, ComputeResult], FakeRouter, FakeRouter]:
    endpoints = action_endpoints(uid)
    feedback_router = FakeRouter(endpoints.feedback)
    status_router = FakeRouter(endpoints.status)
    client = ActionClient(
        session=cast(zenoh.Session, session),
        uid=uid,
        spec=COMPUTE_SPEC,
        feedback_router=cast(LiveRouter[action_pb2.FeedbackEvent], feedback_router),
        status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
    )
    return client, feedback_router, status_router


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 1.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0)


def _query(payload: bytes | None) -> FakeQuery:
    return FakeQuery(payload=payload)


def _as_native_query(query: FakeQuery) -> zenoh.Query:
    return cast(zenoh.Query, query)


def _error_from(query: FakeQuery) -> error_pb2.Error:
    assert query.errors
    return error_pb2.Error.FromString(query.errors[-1])


def _server(
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    session: FakeQueryableSession | None = None,
    feedback_sink: Callable[[action_pb2.FeedbackEvent], None] | None = None,
    status_sink: Callable[[action_pb2.StatusEvent], None] | None = None,
    on_close: Callable[[], None] = _noop,
) -> ComputeServer:
    return ActionServer(
        uid="test/action/unit",
        spec=COMPUTE_SPEC,
        on_submit=_allow_submit,
        on_cancel=_allow_cancel,
        on_execute=_execute_ok,
        loop=asyncio.get_running_loop() if loop is None else loop,
        max_goals=4,
        result_timeout=2.0,
        on_close=on_close,
        feedback_sink=feedback_sink,
        status_sink=status_sink,
        session=None if session is None else cast(zenoh.Session, session),
    )


def _submit_payload(
    goal_id: object,
    *,
    goal: bytes | None = None,
    contract: str = COMPUTE_SPEC.contract,
) -> bytes:
    return action_pb2.SubmitRequest(
        goal_id=str(goal_id),
        contract=contract,
        payload=(ComputeGoal(steps=1).SerializeToString() if goal is None else goal),
    ).SerializeToString()


def _cancel_payload(
    goal_id: object,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> bytes:
    return action_pb2.CancelRequest(
        goal_id=str(goal_id),
        contract=contract,
    ).SerializeToString()


def _get_result_payload(
    goal_id: object,
    *,
    contract: str = COMPUTE_SPEC.contract,
) -> bytes:
    return action_pb2.GetResultRequest(
        goal_id=str(goal_id),
        contract=contract,
    ).SerializeToString()


@pytest.mark.asyncio
async def test_action_server_native_constructor_and_partial_declaration_cleanup() -> None:
    """Native server requires sinks and a live Session and rolls back partial declarations."""
    open_session = FakeQueryableSession()

    with pytest.raises(ValueError, match="feedback_sink"):
        _server(session=open_session)

    closed_session = FakeQueryableSession(closed=True)
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        _server(
            session=closed_session,
            feedback_sink=lambda _event: None,
            status_sink=lambda _event: None,
        )

    partial = FakeQueryableSession(fail_at=1)
    with pytest.raises(RuntimeError, match="queryable declaration failed"):
        _server(
            session=partial,
            feedback_sink=lambda _event: None,
            status_sink=lambda _event: None,
        )
    assert len(partial.queryables) == 1
    assert partial.queryables[0].undeclared

    valid = FakeQueryableSession()
    server = _server(
        session=valid,
        feedback_sink=lambda _event: None,
        status_sink=lambda _event: None,
    )
    assert [queryable.uid for queryable in valid.queryables] == [
        "test/action/unit/submit",
        "test/action/unit/cancel",
        "test/action/unit/get_result",
    ]
    await server.close()
    assert all(queryable.undeclared for queryable in valid.queryables)


@pytest.mark.asyncio
async def test_action_server_query_handlers_cover_closed_missing_and_invalid_requests() -> None:
    """Native query handlers fail closed on closing state and malformed payloads."""
    server = _server()
    await server.close()

    for handler in (
        server._handle_submit_query,  # pyright: ignore[reportPrivateUsage]
        server._handle_cancel_query,  # pyright: ignore[reportPrivateUsage]
        server._handle_get_result_query,  # pyright: ignore[reportPrivateUsage]
    ):
        closed_query = _query(b"unused")
        handler(_as_native_query(closed_query))
        assert _error_from(closed_query).code == error_pb2.ERROR_CODE_SERVER_CLOSING
        assert closed_query.dropped

    server = _server()
    for handler in (
        server._handle_submit_query,  # pyright: ignore[reportPrivateUsage]
        server._handle_cancel_query,  # pyright: ignore[reportPrivateUsage]
        server._handle_get_result_query,  # pyright: ignore[reportPrivateUsage]
    ):
        for payload in (None, b"\xff"):
            query = _query(payload)
            handler(_as_native_query(query))
            assert _error_from(query).reason == "INVALID_REQUEST"
            assert query.dropped

    goal_id = uuid4()
    wrong_contract = _query(_submit_payload(goal_id, contract="wrong"))
    server._handle_submit_query(_as_native_query(wrong_contract))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(wrong_contract).reason == "CONTRACT_MISMATCH"

    bad_id = _query(_submit_payload("not-a-uuid"))
    server._handle_submit_query(_as_native_query(bad_id))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(bad_id).reason == "INVALID_REQUEST"

    bad_goal = _query(_submit_payload(goal_id, goal=b"\xff"))
    server._handle_submit_query(_as_native_query(bad_goal))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(bad_goal).reason == "INVALID_REQUEST"

    submit_ok = _query(_submit_payload(goal_id))
    server._handle_submit_query(_as_native_query(submit_ok))  # pyright: ignore[reportPrivateUsage]
    assert submit_ok.replies
    assert (
        action_pb2.SubmitReply.FromString(submit_ok.replies[0]).decision
        == action_pb2.SUBMIT_DECISION_ACCEPTED
    )

    bad_cancel = _query(_cancel_payload("not-a-uuid"))
    server._handle_cancel_query(_as_native_query(bad_cancel))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(bad_cancel).reason == "INVALID_REQUEST"
    wrong_cancel = _query(_cancel_payload(goal_id, contract="wrong"))
    server._handle_cancel_query(_as_native_query(wrong_cancel))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(wrong_cancel).reason == "CONTRACT_MISMATCH"
    cancel_ok = _query(_cancel_payload(goal_id))
    server._handle_cancel_query(_as_native_query(cancel_ok))  # pyright: ignore[reportPrivateUsage]
    assert cancel_ok.replies

    bad_result_id = _query(_get_result_payload("not-a-uuid"))
    server._handle_get_result_query(_as_native_query(bad_result_id))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(bad_result_id).reason == "INVALID_REQUEST"
    wrong_result = _query(_get_result_payload(uuid4(), contract="wrong"))
    server._handle_get_result_query(_as_native_query(wrong_result))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(wrong_result).reason == "CONTRACT_MISMATCH"
    terminal_result = _query(_get_result_payload(goal_id))
    server._handle_get_result_query(_as_native_query(terminal_result))  # pyright: ignore[reportPrivateUsage]
    assert terminal_result.replies
    assert terminal_result.dropped


@pytest.mark.asyncio
async def test_action_server_handlers_map_closed_and_unexpected_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected and closed-server failures map to structured native errors."""
    server = _server()
    goal_id = uuid4()

    def raise_closed(_goal_id: object, _goal: object = None) -> object:
        raise NodeClosedError("closed")

    def raise_internal(_goal_id: object, _goal: object = None) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "submit_goal", raise_closed)
    submit_closed = _query(_submit_payload(goal_id))
    server._handle_submit_query(_as_native_query(submit_closed))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(submit_closed).code == error_pb2.ERROR_CODE_SERVER_CLOSING

    monkeypatch.setattr(server, "submit_goal", raise_internal)
    submit_internal = _query(_submit_payload(goal_id))
    server._handle_submit_query(_as_native_query(submit_internal))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(submit_internal).code == error_pb2.ERROR_CODE_INTERNAL

    monkeypatch.setattr(server, "cancel_goal", raise_closed)
    cancel_closed = _query(_cancel_payload(goal_id))
    server._handle_cancel_query(_as_native_query(cancel_closed))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(cancel_closed).code == error_pb2.ERROR_CODE_SERVER_CLOSING

    monkeypatch.setattr(server, "cancel_goal", raise_internal)
    cancel_internal = _query(_cancel_payload(goal_id))
    server._handle_cancel_query(_as_native_query(cancel_internal))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(cancel_internal).code == error_pb2.ERROR_CODE_INTERNAL

    def purge_failure(_now: float) -> None:
        raise RuntimeError("purge failed")

    monkeypatch.setattr(server, "_purge_expired", purge_failure)
    result_internal = _query(_get_result_payload(goal_id))
    server._handle_get_result_query(_as_native_query(result_internal))  # pyright: ignore[reportPrivateUsage]
    assert _error_from(result_internal).code == error_pb2.ERROR_CODE_INTERNAL


@pytest.mark.asyncio
async def test_action_server_dispatch_reports_closing_when_loop_is_closed() -> None:
    """Native callbacks fail closed when the owning loop refuses dispatch."""
    server = _server(loop=cast(asyncio.AbstractEventLoop, BrokenLoop()))
    for callback in (
        server._on_submit_query,  # pyright: ignore[reportPrivateUsage]
        server._on_cancel_query,  # pyright: ignore[reportPrivateUsage]
        server._on_get_result_query,  # pyright: ignore[reportPrivateUsage]
    ):
        query = _query(b"payload")
        callback(_as_native_query(query))
        assert _error_from(query).code == error_pb2.ERROR_CODE_SERVER_CLOSING
        assert query.dropped


@pytest.mark.asyncio
async def test_action_server_wait_reply_cancellation_error_and_close_cleanup() -> None:
    """Result wait tasks release Queries on cancellation, failure, and server close."""
    server = _server()
    loop = asyncio.get_running_loop()

    pending_future: asyncio.Future[action_pb2.GoalResult] = loop.create_future()
    pending_query = _query(b"payload")
    task = asyncio.create_task(
        server._wait_and_reply_get_result(  # pyright: ignore[reportPrivateUsage]
            _as_native_query(pending_query),
            pending_future,
        )
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pending_query.dropped

    error_future: asyncio.Future[action_pb2.GoalResult] = loop.create_future()
    error_future.set_exception(RuntimeError("future failed"))
    error_query = _query(b"payload")
    await server._wait_and_reply_get_result(  # pyright: ignore[reportPrivateUsage]
        _as_native_query(error_query),
        error_future,
    )
    assert _error_from(error_query).code == error_pb2.ERROR_CODE_INTERNAL
    assert error_query.dropped

    dummy_task = asyncio.create_task(asyncio.sleep(10))
    server._result_wait_tasks.add(dummy_task)  # pyright: ignore[reportPrivateUsage]
    await server.close()
    assert dummy_task.cancelled()

    closed_future: asyncio.Future[action_pb2.GoalResult] = loop.create_future()
    closed_future.set_result(action_pb2.GoalResult(status=action_pb2.GOAL_STATUS_SUCCEEDED))
    closed_query = _query(b"payload")
    await server._wait_and_reply_get_result(  # pyright: ignore[reportPrivateUsage]
        _as_native_query(closed_query),
        closed_future,
    )
    assert closed_query.replies == []
    assert closed_query.errors == []
    assert closed_query.dropped


def test_capture_reply_handles_empty_native_reply() -> None:
    """A native reply with neither sample nor error is captured as a non-ok reply."""
    reply = cast(zenoh.Reply, SimpleNamespace(ok=None, err=None))
    captured = capture_reply(reply)
    assert captured == RawReply(
        ok=False,
        payload=b"",
        attachment=None,
        is_put=False,
    )


@pytest.mark.asyncio
async def test_action_client_constructor_validation_and_partial_querier_cleanup() -> None:
    """ActionClient validates spec, UID, routers, Session, and partial declarations."""
    session = FakeClientSession()
    endpoints = action_endpoints("test/action/unit-client")
    feedback_router = FakeRouter(endpoints.feedback)
    status_router = FakeRouter(endpoints.status)

    with pytest.raises(TypeError, match="spec must be an ActionSpec"):
        ActionClient(
            session=cast(zenoh.Session, session),
            uid="test/action/unit-client",
            spec=cast(ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult], object()),
            feedback_router=cast(
                LiveRouter[action_pb2.FeedbackEvent],
                feedback_router,
            ),
            status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
        )

    with pytest.raises(InvalidUidError):
        ActionClient(
            session=cast(zenoh.Session, session),
            uid="bad/",
            spec=COMPUTE_SPEC,
            feedback_router=cast(
                LiveRouter[action_pb2.FeedbackEvent],
                feedback_router,
            ),
            status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
        )

    wrong_router = FakeRouter("wrong/uid")
    with pytest.raises(ValueError, match="LIVE routers"):
        ActionClient(
            session=cast(zenoh.Session, session),
            uid="test/action/unit-client",
            spec=COMPUTE_SPEC,
            feedback_router=cast(
                LiveRouter[action_pb2.FeedbackEvent],
                wrong_router,
            ),
            status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
        )

    closed_session = FakeClientSession(closed=True)
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        ActionClient(
            session=cast(zenoh.Session, closed_session),
            uid="test/action/unit-client",
            spec=COMPUTE_SPEC,
            feedback_router=cast(
                LiveRouter[action_pb2.FeedbackEvent],
                feedback_router,
            ),
            status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
        )

    partial = FakeClientSession(fail_at=1)
    with pytest.raises(RuntimeError, match="querier declaration failed"):
        ActionClient(
            session=cast(zenoh.Session, partial),
            uid="test/action/unit-client",
            spec=COMPUTE_SPEC,
            feedback_router=cast(
                LiveRouter[action_pb2.FeedbackEvent],
                feedback_router,
            ),
            status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
        )
    assert len(partial.queriers) == 1
    assert partial.queriers[0].undeclared


@pytest.mark.asyncio
async def test_action_client_input_and_closed_state_validation() -> None:
    """Invalid timeouts, goal types, callbacks, and closed clients fail locally."""
    session = FakeClientSession()
    client, feedback_router, status_router = _make_client(session)
    assert client.uid == "test/action/client"
    assert client.spec is COMPUTE_SPEC

    for bad_timeout, expected in (
        (cast(float, True), TypeError),
        (cast(float, "1"), TypeError),
        (0.0, ValueError),
        (-1.0, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
    ):
        with pytest.raises(expected, match="timeout"):
            await client.send_goal(ComputeGoal(steps=1), timeout=bad_timeout)

    with pytest.raises(TypeError, match="expects ComputeGoal"):
        await client.send_goal(
            cast(ComputeGoal, object()),
            timeout=1.0,
        )

    async def async_feedback(_feedback: ComputeFeedback) -> None:
        return None

    with pytest.raises(TypeError, match="feedback callback"):
        await client.send_goal(
            ComputeGoal(steps=1),
            feedback=cast(Callable[[ComputeFeedback], None], async_feedback),
            timeout=1.0,
        )

    session.closed = True
    with pytest.raises(SessionClosedError, match="closed Zenoh Session"):
        await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    session.closed = False

    async with client as entered:
        assert entered is client
    assert client.is_closed
    assert feedback_router.closed
    assert status_router.closed
    await client.close()
    with pytest.raises(NodeClosedError, match="closed"):
        await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    with pytest.raises(NodeClosedError, match="closed"):
        async with client:
            raise AssertionError("closed client must not enter its context")


@pytest.mark.asyncio
async def test_action_client_query_failures_unavailable_and_timeouts() -> None:
    """Transport failures map to unknown, unavailable, timeout, or protocol errors."""
    session = FakeClientSession()
    client, _feedback_router, _status_router = _make_client(session)
    submit, cancel, get_result = session.queriers

    submit.matching = False
    with pytest.raises(SubmissionUnknown) as unavailable_submit:
        await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    assert unavailable_submit.value.code == error_pb2.ERROR_CODE_UNAVAILABLE
    assert client.active_route_count == 0

    submit.matching = True
    submit.get_error = zenoh.ZError("send failed")
    with pytest.raises(SubmissionUnknown) as send_failed_submit:
        await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    assert send_failed_submit.value.reason == "QUERY_ERROR"

    submit.get_error = None
    submit.replies = [_ok_reply(_accepted_submit_reply())]
    handle = await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    assert handle.accepted

    get_result.matching = False
    with pytest.raises(ActionUnavailableError):
        await handle.result(timeout=1.0)
    cancel.matching = False
    with pytest.raises(ActionUnavailableError):
        await handle.cancel(timeout=1.0)

    get_result.matching = True
    cancel.matching = True
    get_result.get_error = zenoh.ZError("result send failed")
    with pytest.raises(ActionResultTimeoutError) as result_send:
        await handle.result(timeout=1.0)
    assert result_send.value.reason == "QUERY_ERROR"
    cancel.get_error = zenoh.ZError("cancel send failed")
    with pytest.raises(ActionCancelTimeoutError) as cancel_send:
        await handle.cancel(timeout=1.0)
    assert cancel_send.value.reason == "QUERY_ERROR"

    get_result.get_error = None
    get_result.block = True
    with pytest.raises(ActionResultTimeoutError) as result_timeout:
        await handle.result(timeout=0.02)
    assert result_timeout.value.reason == "TIMEOUT"
    assert client.active_call_count == 0

    cancel.block = True
    cancel.get_error = None
    with pytest.raises(ActionCancelTimeoutError) as cancel_timeout:
        await handle.cancel(timeout=0.02)
    assert cancel_timeout.value.reason == "TIMEOUT"

    submit.block = True
    with pytest.raises(SubmissionUnknown) as submit_timeout:
        await client.send_goal(ComputeGoal(steps=1), timeout=0.02)
    assert submit_timeout.value.reason == "TIMEOUT"

    non_put = RawReply(ok=True, payload=b"", attachment=None, is_put=False)
    with pytest.raises(ActionProtocolError, match="NON_PUT_REPLY"):
        client._select_single_reply(  # pyright: ignore[reportPrivateUsage]
            [non_put],
            empty_error=lambda: ActionCallError("empty"),
            native_timeout_error=lambda: ActionCallError("timeout"),
        )
    await client.close()


@pytest.mark.asyncio
async def test_action_client_close_and_cancellation_cleanup() -> None:
    """Closing or cancelling an in-flight query releases the active call and routes."""
    session = FakeClientSession()
    client, feedback_router, status_router = _make_client(session)
    submit = session.queriers[0]
    submit.block = True
    pending = asyncio.create_task(client.send_goal(ComputeGoal(steps=1), timeout=5.0))
    await _wait_until(lambda: client.active_call_count == 1)
    await client.close()
    with pytest.raises(NodeClosedError, match="closed"):
        await pending
    assert client.active_call_count == 0
    assert client.active_route_count == 0
    assert feedback_router.closed
    assert status_router.closed

    session2 = FakeClientSession()
    client2, _feedback2, _status2 = _make_client(session2)
    session2.queriers[0].block = True
    cancelled_task = asyncio.create_task(client2.send_goal(ComputeGoal(steps=1), timeout=5.0))
    await _wait_until(lambda: client2.active_call_count == 1)
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task
    assert client2.active_call_count == 0
    assert client2.active_route_count == 0
    await client2.close()


@pytest.mark.asyncio
async def test_action_client_feedback_status_routes_and_stale_route_guards() -> None:
    """Temporary LIVE routes drop malformed/stale events and apply valid status events."""
    session = FakeClientSession()
    client, feedback_router, status_router = _make_client(session)
    session.queriers[0].replies = [_ok_reply(_accepted_submit_reply())]
    received: list[int] = []
    handle = await client.send_goal(
        ComputeGoal(steps=1),
        feedback=lambda event: received.append(event.done),
        timeout=1.0,
    )
    assert handle.accepted
    key = str(handle.goal_id)

    feedback_router.emit(
        key,
        action_pb2.FeedbackEvent(goal_id=key, sequence=1, payload=b"\xff"),
    )
    assert received == []
    valid_feedback = ComputeFeedback(done=2).SerializeToString()
    feedback_router.emit(
        key,
        action_pb2.FeedbackEvent(goal_id=key, sequence=2, payload=valid_feedback),
    )
    assert received == [2]

    status_router.emit(
        key,
        action_pb2.StatusEvent(
            goal_id=key,
            status=action_pb2.GOAL_STATUS_EXECUTING,
            revision=2,
        ),
    )
    assert handle.status == action_pb2.GOAL_STATUS_EXECUTING
    assert handle.revision == 2
    status_router.emit(
        key,
        action_pb2.StatusEvent(
            goal_id=key,
            status=action_pb2.GOAL_STATUS_ACCEPTED,
            revision=1,
        ),
    )
    assert handle.status == action_pb2.GOAL_STATUS_EXECUTING
    assert handle.revision == 2
    handle._apply_terminal_status(  # pyright: ignore[reportPrivateUsage]
        action_pb2.GOAL_STATUS_SUCCEEDED
    )
    status_router.emit(
        key,
        action_pb2.StatusEvent(
            goal_id=key,
            status=action_pb2.GOAL_STATUS_CANCELING,
            revision=3,
        ),
    )
    assert handle.status == action_pb2.GOAL_STATUS_SUCCEEDED

    session.queriers[0].replies = [_ok_reply(_accepted_submit_reply())]
    no_feedback_handle = await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    assert no_feedback_handle.accepted
    feedback_router.emit(
        str(no_feedback_handle.goal_id),
        action_pb2.FeedbackEvent(
            goal_id=str(no_feedback_handle.goal_id),
            sequence=1,
            payload=valid_feedback,
        ),
    )

    state = client._routes[handle.goal_id]  # pyright: ignore[reportPrivateUsage]
    client._unregister_routes(handle.goal_id)  # pyright: ignore[reportPrivateUsage]
    client._on_feedback(  # pyright: ignore[reportPrivateUsage]
        state,
        action_pb2.FeedbackEvent(goal_id=key, sequence=3, payload=valid_feedback),
    )
    client._on_status(  # pyright: ignore[reportPrivateUsage]
        state,
        action_pb2.StatusEvent(
            goal_id=key,
            status=action_pb2.GOAL_STATUS_CANCELING,
            revision=3,
        ),
    )
    assert client.active_route_count == 1
    await client.close()
    assert client.active_route_count == 0


@pytest.mark.asyncio
async def test_action_client_route_registration_rolls_back_on_second_router_failure() -> None:
    """A failed status-route registration removes the already registered feedback route."""
    session = FakeClientSession()
    endpoints = action_endpoints("test/action/route-failure")
    feedback_router = FakeRouter(endpoints.feedback)
    status_router = FakeRouter(endpoints.status)
    status_router.fail_register = True
    client = ActionClient(
        session=cast(zenoh.Session, session),
        uid="test/action/route-failure",
        spec=COMPUTE_SPEC,
        feedback_router=cast(LiveRouter[action_pb2.FeedbackEvent], feedback_router),
        status_router=cast(LiveRouter[action_pb2.StatusEvent], status_router),
    )
    with pytest.raises(RuntimeError, match="route registration failed"):
        await client.send_goal(ComputeGoal(steps=1), timeout=1.0)
    assert feedback_router.handlers == {}
    assert status_router.handlers == {}
    assert client.active_route_count == 0
    await client.close()


@pytest.mark.asyncio
async def test_node_create_action_client_failure_closes_live_routers() -> None:
    """Node.create_action_client rolls back both LIVE subscriptions on querier failure."""
    session = FakeClientSession(fail_at=0)
    node = Node("action-client-failure", cast(zenoh.Session, session))
    with pytest.raises(RuntimeError, match="querier declaration failed"):
        node.create_action_client("test/action/node-failure", COMPUTE_SPEC)
    assert len(session.subscribers) == 2
    assert all(subscriber.undeclared for subscriber in session.subscribers)
    await node.close()
