"""Integration coverage for unary Service calls over an isolated Router."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2
from command_platform_sdk import (
    Node,
    NodeClosedError,
    ServiceMultipleRepliesError,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
PING_CONTRACT = b"command-platform.service.v1:" + PING_SPEC.contract.encode("utf-8")


def _client_config(
    endpoint: str,
    *,
    queries_default_timeout: int | None = None,
) -> zenoh.Config:
    """Build a client-only configuration for one isolated Router endpoint."""
    timeout_key = (
        ""
        if queries_default_timeout is None
        else f", queries_default_timeout: {queries_default_timeout}"
    )
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        f"{timeout_key}"
        "}"
    )


@asynccontextmanager
async def _sessions(
    endpoint: str,
    *,
    client_default_query_timeout: int | None = None,
) -> AsyncGenerator[tuple[zenoh.Session, zenoh.Session]]:
    """Open independent server and client Sessions connected to the same Router."""
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(
        _client_config(
            endpoint,
            queries_default_timeout=client_default_query_timeout,
        )
    )
    try:
        yield server_session, client_session
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


def _native_matching(querier: zenoh.Querier) -> bool:
    """Read the runtime MatchingStatus object despite the outdated stub type."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Wait for an explicit observable condition without assuming a fixed delay."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _wait_matching(client: Callable[[], bool]) -> None:
    """Wait until the client observes a matching Queryable."""
    await _wait_until(client)


async def _raw_query(
    querier: zenoh.Querier,
    payload: bytes,
    attachment: bytes,
) -> list[tuple[bool, bytes, bytes | None]]:
    """Issue one native query and return all visible replies."""
    token = zenoh.CancellationToken()
    handler = querier.get(
        handler=zenoh.handlers.FifoChannel(8),
        payload=payload,
        attachment=attachment,
        cancellation_token=token,  # pyright: ignore[reportArgumentType]
    )

    def read() -> list[tuple[bool, bytes, bytes | None]]:
        replies: list[tuple[bool, bytes, bytes | None]] = []
        while True:
            try:
                reply = handler.recv()
            except zenoh.ZError:
                return replies
            sample = reply.ok
            if sample is not None:
                raw_attachment = sample.attachment
                replies.append(
                    (
                        True,
                        bytes(sample.payload),
                        bytes(raw_attachment) if raw_attachment is not None else None,
                    )
                )
                continue
            error = reply.err
            if error is not None:
                replies.append((False, bytes(error.payload), None))

    return await asyncio.to_thread(read)


@pytest.mark.asyncio
async def test_s01_ping_normal_and_structured_rejection(
    isolated_router: RouterEndpoint,
) -> None:
    """S01: Ping returns a typed result or a structured business rejection."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):

        async def handle(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
            if request.message == "reject":
                return ping_pb2.PingReply(
                    error=error_pb2.Error(
                        code=error_pb2.ERROR_CODE_REJECTED,
                        reason="TEST_REJECT",
                        message="rejected by handler",
                    )
                )
            return ping_pb2.PingReply(message=f"echo:{request.message}")

        server_node.create_service("test/s01/ping", PING_SPEC, handle)
        client = client_node.create_client("test/s01/ping", PING_SPEC)
        await _wait_matching(lambda: client.is_matching)

        normal = await client.call(
            ping_pb2.PingRequest(message="hello"),
            timeout=2.0,
        )
        assert normal.WhichOneof("outcome") == "message"
        assert normal.message == "echo:hello"

        rejected = await client.call(
            ping_pb2.PingRequest(message="reject"),
            timeout=2.0,
        )
        assert rejected.WhichOneof("outcome") == "error"
        assert rejected.error.code == error_pb2.ERROR_CODE_REJECTED
        assert rejected.error.reason == "TEST_REJECT"


@pytest.mark.asyncio
async def test_call_timeout_is_not_truncated_by_short_session_default(
    isolated_router: RouterEndpoint,
) -> None:
    """The client Querier timeout does not inherit a short Session query default."""
    async with (
        _sessions(
            isolated_router.endpoint,
            client_default_query_timeout=100,
        ) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):

        async def delayed(_request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
            await asyncio.sleep(0.25)
            return ping_pb2.PingReply(message="delayed-ok")

        server_node.create_service("test/timeout/default", PING_SPEC, delayed)
        client = client_node.create_client("test/timeout/default", PING_SPEC)
        await _wait_matching(lambda: client.is_matching)
        response = await client.call(
            ping_pb2.PingRequest(message="delay"),
            timeout=1.0,
        )
        assert response.message == "delayed-ok"


@pytest.mark.asyncio
async def test_s02_unavailable_no_response_and_multiple_replies(
    isolated_router: RouterEndpoint,
) -> None:
    """S02: separate unavailable, timeout, and multiple visible replies."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):
        unavailable = client_node.create_client("test/s02/missing", PING_SPEC)
        await _wait_until(lambda: not unavailable.is_matching)
        with pytest.raises(ServiceUnavailableError) as missing:
            await unavailable.call(ping_pb2.PingRequest(message="missing"), timeout=1.0)
        assert missing.value.visible_replies == 0
        assert not missing.value.result_unknown

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_handler(
            request: ping_pb2.PingRequest,
        ) -> ping_pb2.PingReply:
            entered.set()
            await release.wait()
            return ping_pb2.PingReply(message=f"late:{request.message}")

        service = server_node.create_service("test/s02/slow", PING_SPEC, slow_handler)
        slow_client = client_node.create_client("test/s02/slow", PING_SPEC)
        await _wait_matching(lambda: slow_client.is_matching)
        call = asyncio.create_task(
            slow_client.call(ping_pb2.PingRequest(message="wait"), timeout=0.2)
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(ServiceTimeoutError) as timed_out:
            await call
        assert timed_out.value.visible_replies == 0
        assert timed_out.value.result_unknown
        assert service.inflight == 1
        release.set()
        await _wait_until(lambda: service.inflight == 0)

        def multi_handler(query: zenoh.Query) -> None:
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                ping_pb2.PingReply(message="one").SerializeToString(),
                attachment=PING_CONTRACT,
            )
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                ping_pb2.PingReply(message="two").SerializeToString(),
                attachment=PING_CONTRACT,
            )
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with server_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            "test/s02/multiple",
            zenoh.handlers.Callback(multi_handler, indirect=False),
            complete=True,
        ):
            multiple = client_node.create_client("test/s02/multiple", PING_SPEC)
            await _wait_matching(lambda: multiple.is_matching)
            with pytest.raises(ServiceMultipleRepliesError) as many:
                await multiple.call(ping_pb2.PingRequest(message="many"), timeout=2.0)
            assert many.value.visible_replies == 2
            assert many.value.result_unknown


@pytest.mark.asyncio
async def test_s03_write_count_and_dropped_reply_do_not_retry(
    isolated_router: RouterEndpoint,
) -> None:
    """S03: a lost response reports unknown and the write executes exactly once."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):
        entered = asyncio.Event()
        release = asyncio.Event()
        writes = 0

        async def write_handler(
            _request: ping_pb2.PingRequest,
        ) -> ping_pb2.PingReply:
            nonlocal writes
            writes += 1
            entered.set()
            await release.wait()
            return ping_pb2.PingReply(message="late-result")

        service = server_node.create_service("test/s03/write", PING_SPEC, write_handler)
        client = client_node.create_client("test/s03/write", PING_SPEC)
        await _wait_matching(lambda: client.is_matching)

        call = asyncio.create_task(client.call(ping_pb2.PingRequest(message="write"), timeout=0.15))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(ServiceTimeoutError) as unknown:
            await call
        assert unknown.value.result_unknown
        assert unknown.value.visible_replies == 0
        assert writes == 1

        release.set()
        await _wait_until(lambda: service.inflight == 0)
        assert writes == 1


@pytest.mark.asyncio
async def test_s04_handler_exception_busy_and_capacity_release(
    isolated_router: RouterEndpoint,
) -> None:
    """S04: handler failure is INTERNAL, capacity is BUSY, and slots recover."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
            if request.message == "boom":
                raise RuntimeError("handler failed")
            if request.message == "block":
                entered.set()
                await release.wait()
            return ping_pb2.PingReply(message=f"ok:{request.message}")

        service = server_node.create_service(
            "test/s04/capacity",
            PING_SPEC,
            handler,
            capacity=1,
        )
        client = client_node.create_client("test/s04/capacity", PING_SPEC)
        await _wait_matching(lambda: client.is_matching)

        with pytest.raises(ServiceRejectedError) as internal:
            await client.call(ping_pb2.PingRequest(message="boom"), timeout=2.0)
        assert internal.value.code == error_pb2.ERROR_CODE_INTERNAL
        assert internal.value.reason == "HANDLER_ERROR"
        assert internal.value.visible_replies == 1
        assert not internal.value.result_unknown

        first = await client.call(ping_pb2.PingRequest(message="after-error"), timeout=2.0)
        assert first.message == "ok:after-error"

        blocked = asyncio.create_task(
            client.call(ping_pb2.PingRequest(message="block"), timeout=2.0)
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert service.inflight == 1

        with pytest.raises(ServiceRejectedError) as busy:
            await client.call(ping_pb2.PingRequest(message="overload"), timeout=2.0)
        assert busy.value.code == error_pb2.ERROR_CODE_BUSY
        assert busy.value.reason == "BUSY"
        assert busy.value.visible_replies == 1
        assert not busy.value.result_unknown

        release.set()
        result = await blocked
        assert result.message == "ok:block"
        await _wait_until(lambda: service.inflight == 0)
        recovered = await client.call(
            ping_pb2.PingRequest(message="recovered"),
            timeout=2.0,
        )
        assert recovered.message == "ok:recovered"


@pytest.mark.asyncio
async def test_contract_mismatch_and_invalid_response_are_reported(
    isolated_router: RouterEndpoint,
) -> None:
    """Contract identity and response bytes are checked on both sides."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):
        handler_calls = 0

        async def handler(
            _request: ping_pb2.PingRequest,
        ) -> ping_pb2.PingReply:
            nonlocal handler_calls
            handler_calls += 1
            return ping_pb2.PingReply(message="ok")

        server_node.create_service("test/protocol/real", PING_SPEC, handler)
        with client_session.declare_querier(  # pyright: ignore[reportUnknownMemberType]
            "test/protocol/real",
            target=zenoh.QueryTarget.ALL,
            consolidation=zenoh.ConsolidationMode.NONE,
        ) as raw_querier:
            await _wait_until(lambda: _native_matching(raw_querier))
            raw_replies = await _raw_query(
                raw_querier,
                ping_pb2.PingRequest(message="wrong").SerializeToString(),
                b"wrong-contract",
            )
        assert len(raw_replies) == 1
        assert not raw_replies[0][0]
        error = error_pb2.Error.FromString(raw_replies[0][1])
        assert error.code == error_pb2.ERROR_CODE_INVALID_REQUEST
        assert error.reason == "CONTRACT_MISMATCH"
        assert handler_calls == 0

        def wrong_contract_handler(query: zenoh.Query) -> None:
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                ping_pb2.PingReply(message="bad").SerializeToString(),
                attachment=b"wrong-contract",
            )
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with server_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            "test/protocol/bad-contract",
            zenoh.handlers.Callback(wrong_contract_handler, indirect=False),
            complete=True,
        ):
            client = client_node.create_client("test/protocol/bad-contract", PING_SPEC)
            await _wait_matching(lambda: client.is_matching)
            with pytest.raises(ServiceProtocolError) as mismatch:
                await client.call(ping_pb2.PingRequest(message="bad"), timeout=2.0)
            assert mismatch.value.reason == "CONTRACT_MISMATCH"
            assert mismatch.value.visible_replies == 1

        def invalid_payload_handler(query: zenoh.Query) -> None:
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                b"\xff",
                attachment=PING_CONTRACT,
            )
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        with server_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            "test/protocol/invalid-response",
            zenoh.handlers.Callback(invalid_payload_handler, indirect=False),
            complete=True,
        ):
            client = client_node.create_client(
                "test/protocol/invalid-response",
                PING_SPEC,
            )
            await _wait_matching(lambda: client.is_matching)
            with pytest.raises(ServiceProtocolError) as invalid:
                await client.call(ping_pb2.PingRequest(message="invalid"), timeout=2.0)
            assert invalid.value.reason == "INVALID_RESPONSE"
            assert invalid.value.visible_replies == 1


@pytest.mark.asyncio
async def test_client_close_and_service_close_release_waits(
    isolated_router: RouterEndpoint,
) -> None:
    """Closing a client or server releases local waits and in-flight handlers."""
    async with (
        _sessions(isolated_router.endpoint) as (server_session, client_session),
        Node("server", server_session) as server_node,
        Node("client", client_session) as client_node,
    ):
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        cancelled = asyncio.Event()
        call_index = 0

        async def handler(_request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
            nonlocal call_index
            current = call_index
            call_index += 1
            entered[current].set()
            try:
                await release[current].wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return ping_pb2.PingReply(message="done")

        service = server_node.create_service("test/close/ping", PING_SPEC, handler)
        client = client_node.create_client("test/close/ping", PING_SPEC)
        await _wait_matching(lambda: client.is_matching)

        call = asyncio.create_task(client.call(ping_pb2.PingRequest(message="wait"), timeout=5.0))
        await asyncio.wait_for(entered[0].wait(), timeout=1.0)
        await client.close()
        with pytest.raises(NodeClosedError, match="closed"):
            await call
        assert service.inflight == 1

        release[0].set()
        await _wait_until(lambda: service.inflight == 0)

        second_client = client_node.create_client("test/close/ping", PING_SPEC)
        await _wait_matching(lambda: second_client.is_matching)
        second_call = asyncio.create_task(
            second_client.call(ping_pb2.PingRequest(message="wait"), timeout=5.0)
        )
        await asyncio.wait_for(entered[1].wait(), timeout=1.0)
        await server_node.close()
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        with pytest.raises(ServiceTimeoutError):
            await second_call
        assert service.inflight == 0
        await second_client.close()
