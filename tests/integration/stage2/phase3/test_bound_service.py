"""Real SDK/Router coverage for Descriptor-bound standard Service nodes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any, cast
from uuid import uuid4

import pytest
import zenoh
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.devices.v1 import navigation_pb2
from command_platform.devices.v1.bindings import GET_LIMITS_SPEC, GET_LIMITS_UID
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    ExecutionContext,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    OutputBinding,
    ReferenceBinding,
    bind_service,
)
from command_platform_sdk import Node, client_session_config, open_session
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

_GET_LIMITS_CONTRACT = b"command-platform.service.v1:" + GET_LIMITS_SPEC.contract.encode("utf-8")


def _limits_ok(reply: navigation_pb2.GetLimitsReply) -> bool:
    return reply.WhichOneof("outcome") == "limits"


def _registry(
    name: str = "GetLimits",
    *,
    output_port: str = "limits_reply",
    predicate: Callable[[navigation_pb2.GetLimitsReply], bool] = _limits_ok,
    timeout_s: float = 1.0,
) -> NodeRegistry:
    registry = NodeRegistry()
    registry.register(
        bind_service(
            name=name,
            uid=GET_LIMITS_UID,
            spec=GET_LIMITS_SPEC,
            inputs=["device_id"],
            outputs={"response": output_port},
            is_success=predicate,
            timeout_s=timeout_s,
        )
    )
    registry.freeze()
    return registry


def _plan(name: str = "GetLimits", *, output_port: str = "limits_reply") -> NodePlan:
    return NodePlan(
        name,
        inputs={"device_id": ReferenceBinding("device_id", shared=True)},
        outputs={output_port: OutputBinding(output_port, shared=True)},
    )


def _context(
    client_node: Node,
    runtime: NodeRuntime,
    registry: NodeRegistry,
) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies={
            "node": client_node,
            NODE_RUNTIME_DEPENDENCY: runtime,
        },
        cleanup_timeout_s=1.0,
        node_registry=registry,
    )


def _tick(node: Behaviour) -> Status:
    for _ in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 3.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.005)


async def _drive_node(node: Behaviour, *, timeout_s: float = 3.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("bound Service node did not reach a terminal status")
        await asyncio.sleep(0.005)


async def _drive_engine(engine: Any, *, timeout_s: float = 3.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = engine.tick()
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("behavior-tree engine did not reach a terminal status")
        await asyncio.sleep(0.005)


@asynccontextmanager
async def _sessions(
    endpoint: str,
    count: int,
) -> AsyncGenerator[tuple[zenoh.Session, ...], None]:
    sessions: list[zenoh.Session] = []
    try:
        for _index in range(count):
            sessions.append(await open_session(client_session_config(endpoint)))
        yield tuple(sessions)
    finally:
        for session in reversed(sessions):
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _limits(minimum: float, maximum: float) -> navigation_pb2.GetLimitsReply:
    return navigation_pb2.GetLimitsReply(
        limits=navigation_pb2.NavigationLimits(
            min_speed_mps=minimum,
            max_speed_mps=maximum,
        )
    )


def _business_error(reason: str) -> navigation_pb2.GetLimitsReply:
    return navigation_pb2.GetLimitsReply(
        error=error_pb2.Error(
            code=error_pb2.ERROR_CODE_UNAVAILABLE,
            reason=reason,
            message="limits are unavailable",
        )
    )


@pytest.mark.asyncio
async def test_bound_get_limits_success_business_error_and_always_true_are_real_sdk(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-05: GetLimits limits/error oneof drives explicit success predicates."""
    received: list[str] = []

    async def handle(
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        received.append(request.device_id)
        if request.device_id == "UAV-OK":
            return _limits(0.2, 2.0)
        return _business_error("DEVICE_OFFLINE")

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-limits-upstream", upstream_session) as upstream_node,
        Node("phase3-limits-client", client_session) as client_node,
    ):
        upstream_node.create_service(GET_LIMITS_UID, GET_LIMITS_SPEC, handle)
        runtime = NodeRuntime(client_node)
        cached = runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        await _wait_until(lambda: cached.is_matching)

        registry = _registry()
        context = _context(client_node, runtime, registry)
        context.blackboard.set_shared("device_id", "UAV-OK")
        base_factory = registry.make_tree_factory(_plan())
        built: list[Behaviour] = []

        def capture(
            execution: ExecutionContext,
            _blackboard: object,
        ) -> Behaviour:
            node = base_factory(execution, execution.blackboard)
            built.append(node)
            return node

        engine = context.create_engine(capture)
        try:
            assert await _drive_engine(engine) is Status.SUCCESS
            node = built[0]
            assert context.blackboard.get_shared("limits_reply") == _limits(0.2, 2.0)
            assert received == ["UAV-OK"]
            assert context.scope.pending_task_count == 0

            context.blackboard.set_shared("device_id", "UAV-ERROR")
            assert _tick(node) is Status.RUNNING
            assert await _drive_node(node) is Status.FAILURE
            assert cast(Any, node).last_failure_reason == "BUSINESS_FAILURE"
            assert context.blackboard.get_shared("limits_reply") == _business_error(
                "DEVICE_OFFLINE"
            )
            assert received == ["UAV-OK", "UAV-ERROR"]
            assert context.scope.pending_task_count == 0

            always_registry = _registry(
                "GetLimitsAlways",
                output_port="limits_reply_any",
                predicate=lambda _reply: True,
            )
            always_context = _context(client_node, runtime, always_registry)
            always_context.blackboard.set_shared("device_id", "UAV-ERROR")
            always_engine = always_context.create_engine(
                always_registry.make_tree_factory(
                    _plan("GetLimitsAlways", output_port="limits_reply_any")
                )
            )
            try:
                assert await _drive_engine(always_engine) is Status.SUCCESS
                assert always_context.blackboard.get_shared("limits_reply_any") == _business_error(
                    "DEVICE_OFFLINE"
                )
                assert received == ["UAV-OK", "UAV-ERROR", "UAV-ERROR"]
                assert always_context.scope.pending_task_count == 0
                assert runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC) is cached
                assert not cached.is_closed
                assert not client_node.is_closed
            finally:
                always_engine.stop()
                always_engine.shutdown()
        finally:
            engine.shutdown()


@pytest.mark.asyncio
async def test_bound_get_limits_timeout_multiple_replies_and_protocol_mismatch_keep_history(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-06: wire faults fail once, preserve old output, and reenter cleanly."""
    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-wire-client", client_session) as client_node,
    ):
        registry = _registry(timeout_s=0.05)
        runtime = NodeRuntime(client_node)
        cached = runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        context = _context(client_node, runtime, registry)
        sentinel = _limits(9.0, 10.0)
        context.blackboard.set_shared("device_id", "UAV-RAW")
        context.blackboard.set_shared("limits_reply", sentinel)
        node = registry.make_tree_factory(_plan())(context, context.blackboard)
        loop = asyncio.get_running_loop()

        entered = asyncio.Event()
        held_queries: list[zenoh.Query] = []

        def hold_without_reply(query: zenoh.Query) -> None:
            held_queries.append(query)
            loop.call_soon_threadsafe(entered.set)

        queryable = upstream_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            GET_LIMITS_UID,
            zenoh.handlers.Callback(hold_without_reply, indirect=False),
            complete=True,
        )
        try:
            await _wait_until(lambda: cached.is_matching)
            assert _tick(node) is Status.RUNNING
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            assert await _drive_node(node) is Status.FAILURE
            assert cast(Any, node).last_failure_reason == "SERVICE_TIMEOUT"
            assert len(held_queries) == 1
            assert context.blackboard.get_shared("limits_reply") == sentinel
        finally:
            for query in held_queries:
                with suppress(zenoh.ZError):
                    query.drop()  # pyright: ignore[reportUnknownMemberType]
            queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
        await _wait_until(lambda: not cached.is_matching)

        multiple_calls = 0

        def reply_twice(query: zenoh.Query) -> None:
            nonlocal multiple_calls
            multiple_calls += 1
            payload = _limits(0.1, 1.0).SerializeToString()
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                payload,
                attachment=_GET_LIMITS_CONTRACT,
            )
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                payload,
                attachment=_GET_LIMITS_CONTRACT,
            )
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        queryable = upstream_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            GET_LIMITS_UID,
            zenoh.handlers.Callback(reply_twice, indirect=False),
            complete=True,
        )
        try:
            await _wait_until(lambda: cached.is_matching)
            assert _tick(node) is Status.RUNNING
            assert await _drive_node(node) is Status.FAILURE
            assert cast(Any, node).last_failure_reason == "SERVICE_MULTIPLE_REPLIES"
            assert multiple_calls == 1
            assert context.blackboard.get_shared("limits_reply") == sentinel
        finally:
            queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
        await _wait_until(lambda: not cached.is_matching)

        mismatch_calls = 0

        def reply_with_wrong_contract(query: zenoh.Query) -> None:
            nonlocal mismatch_calls
            mismatch_calls += 1
            query.reply(  # pyright: ignore[reportUnknownMemberType]
                query.key_expr,
                _limits(0.1, 1.0).SerializeToString(),
                attachment=b"wrong-contract",
            )
            query.drop()  # pyright: ignore[reportUnknownMemberType]

        queryable = upstream_session.declare_queryable(  # pyright: ignore[reportUnknownMemberType]
            GET_LIMITS_UID,
            zenoh.handlers.Callback(reply_with_wrong_contract, indirect=False),
            complete=True,
        )
        try:
            await _wait_until(lambda: cached.is_matching)
            assert _tick(node) is Status.RUNNING
            assert await _drive_node(node) is Status.FAILURE
            assert cast(Any, node).last_failure_reason == "SERVICE_PROTOCOL:CONTRACT_MISMATCH"
            assert mismatch_calls == 1
            assert context.blackboard.get_shared("limits_reply") == sentinel
            assert context.scope.pending_task_count == 0
            assert not cached.is_closed
            assert not client_node.is_closed
        finally:
            queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_bound_get_limits_stop_before_send_and_during_inflight_ignores_late_response(
    isolated_router: RouterEndpoint,
) -> None:
    """R1/A2-3-06: stop before dispatch sends nothing and late replies never write."""
    entered = asyncio.Event()
    release = asyncio.Event()
    received: list[str] = []

    async def handle(
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        received.append(request.device_id)
        entered.set()
        await release.wait()
        return _limits(0.3, 1.8)

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-stop-upstream", upstream_session) as upstream_node,
        Node("phase3-stop-client", client_session) as client_node,
    ):
        service = upstream_node.create_service(GET_LIMITS_UID, GET_LIMITS_SPEC, handle)
        runtime = NodeRuntime(client_node)
        cached = runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
        await _wait_until(lambda: cached.is_matching)

        registry = _registry(timeout_s=2.0)
        context = _context(client_node, runtime, registry)
        sentinel = _limits(7.0, 8.0)
        context.blackboard.set_shared("device_id", "UAV-NEVER-SENT")
        context.blackboard.set_shared("limits_reply", sentinel)
        node = registry.make_tree_factory(_plan())(context, context.blackboard)

        assert _tick(node) is Status.RUNNING
        node.stop(Status.INVALID)
        assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
        await asyncio.sleep(0.05)
        assert received == []
        assert service.inflight == 0
        assert context.blackboard.get_shared("limits_reply") == sentinel

        context.blackboard.set_shared("device_id", "UAV-INFLIGHT")
        assert _tick(node) is Status.RUNNING
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert received == ["UAV-INFLIGHT"]
        assert service.inflight == 1
        node.stop(Status.INVALID)
        assert await context.scope.wait_cleanup(deadline=context.clock() + 0.5)

        release.set()
        await _wait_until(lambda: service.inflight == 0)
        assert context.blackboard.get_shared("limits_reply") == sentinel
        assert context.scope.pending_task_count == 0
        assert not cached.is_closed
        assert not client_node.is_closed
