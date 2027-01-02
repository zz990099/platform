"""Bounded lifecycle tests for the resource-domain WithResource decorator."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import uuid4

import pytest
from google.protobuf import message
from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success
from py_trees.common import Status

from command_platform.common.v1 import task_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
)
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    DispatchClosedError,
    ExecutionContext,
    NodeCategory,
    NodeCreationError,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    NodeSpec,
    Operation,
    PortDirection,
    PortNode,
    ReferenceBinding,
    Scope,
    ScopeClosedError,
)
from command_platform_resource_bt_nodes import (
    DEFAULT_RESOURCE_RPC_TIMEOUT_S,
    RESOURCE_SITE_ID_DEPENDENCY,
    WITH_RESOURCE_NODE_ID,
    ResourceCleanupDiagnostic,
    create_with_resource_spec,
    register_nodes,
)
from command_platform_sdk import (
    ServiceClient,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2

pytestmark = pytest.mark.unit

SITE_ID = "site-a"
RESOURCE_ID = "UAV-001"
TASK_ID = "task-1"

type _Responder = Callable[
    [message.Message, float],
    Awaitable[object] | object,
]


def _copy_message[MessageT: message.Message](value: MessageT) -> MessageT:
    copied = type(value)()
    copied.CopyFrom(value)
    return copied


class _ScriptedClient:
    def __init__(self, responder: _Responder | None = None) -> None:
        self.responder = responder
        self.calls: list[tuple[message.Message, float]] = []

    async def call(self, request: message.Message, *, timeout: float) -> object:
        self.calls.append((_copy_message(request), timeout))
        if self.responder is None:
            raise AssertionError("unexpected resource RPC")
        raw = self.responder(request, timeout)
        if inspect.isawaitable(raw):
            return await raw
        return raw


class _FakeRuntime:
    def __init__(
        self,
        clients: Mapping[str, _ScriptedClient],
        *,
        lookup_errors: Mapping[str, BaseException] | None = None,
        on_lookup: Callable[[str], None] | None = None,
    ) -> None:
        self.clients = dict(clients)
        self.lookup_errors = {} if lookup_errors is None else dict(lookup_errors)
        self.on_lookup = on_lookup
        self.lookups: list[tuple[str, ServiceSpec[Any, Any]]] = []

    def service_client[
        RequestT: message.Message,
        ResponseT: message.Message,
    ](
        self,
        uid: str,
        spec: ServiceSpec[RequestT, ResponseT],
    ) -> ServiceClient[RequestT, ResponseT]:
        self.lookups.append((uid, spec))
        if self.on_lookup is not None:
            self.on_lookup(uid)
        error = self.lookup_errors.get(uid)
        if error is not None:
            raise error
        client = self.clients.get(uid)
        if client is None:
            raise AssertionError(f"unexpected client lookup {uid!r}")
        return cast(ServiceClient[RequestT, ResponseT], client)


def _acquire_granted(
    _request: message.Message,
    _timeout: float,
) -> resource_pb2.AcquireResponse:
    return resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)


def _release_released(
    _request: message.Message,
    _timeout: float,
) -> resource_pb2.ReleaseResponse:
    return resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)


def _withdraw_closed(
    _request: message.Message,
    _timeout: float,
) -> resource_pb2.WithdrawResponse:
    return resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_CLOSED)


def _claim_closed(
    _request: message.Message,
    _timeout: float,
) -> resource_pb2.GetResponse:
    return resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_CLOSED)


def _claim_granted(
    _request: message.Message,
    _timeout: float,
) -> resource_pb2.GetResponse:
    return resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED)


def _default_clients(
    *,
    acquire: _Responder | None = None,
    release: _Responder | None = None,
    withdraw: _Responder | None = None,
    get_claim: _Responder | None = None,
) -> dict[str, _ScriptedClient]:
    bindings = RESOURCE_SERVICE_BINDINGS
    return {
        bindings.acquire.uid: _ScriptedClient(acquire or _acquire_granted),
        bindings.release.uid: _ScriptedClient(release or _release_released),
        bindings.withdraw.uid: _ScriptedClient(withdraw or _withdraw_closed),
        bindings.get_claim.uid: _ScriptedClient(get_claim or _claim_closed),
    }


def _status_list() -> list[Status]:
    return []


def _string_list() -> list[str]:
    return []


@dataclass(slots=True)
class _ChildConfig:
    status: Status = Status.SUCCESS
    finish_gate: asyncio.Event | None = None
    cleanup_gate: asyncio.Event | None = None
    cleanup_error: BaseException | None = None
    stop_error: BaseException | None = None
    ticks: int = 0
    stop_calls: list[Status] = field(default_factory=_status_list)
    cleanup_started: bool = False
    cleanup_completed: bool = False
    events: list[str] = field(default_factory=_string_list)


class _ProbeChild(PortNode):
    def __init__(self, build: Any, config: _ChildConfig) -> None:
        super().__init__(build.spec.node_id, build)
        self._config = config
        self._operation: Any = None
        self._cleanup_task: asyncio.Task[None] | None = None

    def on_start(self) -> None:
        self._cleanup_task = None
        self._operation = self.scope.open_operation(label="probe-child")

    def execute(self) -> Status:
        self._config.ticks += 1
        if self._config.finish_gate is not None and not self._config.finish_gate.is_set():
            return Status.RUNNING
        return self._config.status

    def stop(self, new_status: Status) -> None:
        if self._config.stop_error is not None and self.status is Status.RUNNING:
            raise self._config.stop_error
        super().stop(new_status)

    def on_stop(self, new_status: Status) -> None:
        self._config.stop_calls.append(new_status)
        operation = self._operation
        if operation is None:
            return
        if self._config.cleanup_gate is not None or self._config.cleanup_error is not None:
            self._cleanup_task = operation.spawn_cleanup(self._cleanup(self._config))
        operation.stop()

    async def _cleanup(self, config: _ChildConfig) -> None:
        config.cleanup_started = True
        config.events.append("child_cleanup_started")
        if config.cleanup_gate is not None:
            await config.cleanup_gate.wait()
        if config.cleanup_error is not None:
            config.events.append("child_cleanup_failed")
            raise config.cleanup_error
        config.cleanup_completed = True
        config.events.append("child_cleanup_done")


def _context(
    runtime: _FakeRuntime,
    *,
    cleanup_timeout_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    site_id: str = SITE_ID,
) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        clock=clock,
        dependencies={
            NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime),
            RESOURCE_SITE_ID_DEPENDENCY: site_id,
        },
        cleanup_timeout_s=cleanup_timeout_s,
        node_registry=None,
    )


def _tree(
    runtime: _FakeRuntime,
    child_config: _ChildConfig,
    *,
    rpc_timeout_s: float = 2.0,
    cleanup_timeout_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Behaviour, ExecutionContext]:
    registry = NodeRegistry()

    def child_factory(build: Any) -> Behaviour:
        return _ProbeChild(build, child_config)

    registry.register(create_with_resource_spec(rpc_timeout_s=rpc_timeout_s))
    registry.register(NodeSpec("ProbeChild", NodeCategory.ACTION, child_factory))
    registry.freeze()
    context = _context(
        runtime,
        cleanup_timeout_s=cleanup_timeout_s,
        clock=clock,
    )
    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=TASK_ID))
    context.blackboard.set_shared("resource_id", RESOURCE_ID)
    node = registry.make_tree_factory(
        NodePlan(
            WITH_RESOURCE_NODE_ID,
            inputs={
                "header": ReferenceBinding("header", shared=True),
                "resource_id": ReferenceBinding("resource_id", shared=True),
            },
            children=(NodePlan("ProbeChild"),),
        )
    )(context, context.blackboard)
    return node, context


def _tick(node: Behaviour) -> Status:
    for _item in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 2.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.001)


async def _drive(node: Behaviour, *, timeout_s: float = 2.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("WithResource did not reach a terminal status")
        await asyncio.sleep(0.001)


async def _advance_until(
    node: Behaviour,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 2.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met while advancing the tree")
        assert _tick(node) is Status.RUNNING
        await asyncio.sleep(0.001)


def _claim_from(call: tuple[message.Message, float], expected: type[message.Message]) -> Any:
    request, _timeout = call
    assert isinstance(request, expected)
    return cast(Any, request).claim


def test_register_nodes_declares_exact_decorator_shape() -> None:
    registry = NodeRegistry()
    register_nodes(registry)
    registry.freeze()
    spec = registry.get_node_spec(WITH_RESOURCE_NODE_ID)
    assert spec.category is NodeCategory.DECORATOR
    assert spec.min_children == 1
    assert spec.max_children == 1
    assert spec.dependencies == (
        NODE_RUNTIME_DEPENDENCY,
        RESOURCE_SITE_ID_DEPENDENCY,
    )
    assert [(port.name, port.value_type, port.direction) for port in spec.ports] == [
        ("header", task_pb2.TaskHeader, PortDirection.IN),
        ("resource_id", str, PortDirection.IN),
    ]


@pytest.mark.parametrize("value", [True, False, 0, -1.0, math.nan, math.inf, -math.inf, "5"])
def test_create_with_resource_spec_rejects_invalid_rpc_timeout(value: object) -> None:
    with pytest.raises(ValueError, match="rpc_timeout_s"):
        create_with_resource_spec(rpc_timeout_s=cast(Any, value))


def test_create_with_resource_spec_accepts_default_timeout() -> None:
    spec = create_with_resource_spec()
    assert spec.node_id == WITH_RESOURCE_NODE_ID
    assert DEFAULT_RESOURCE_RPC_TIMEOUT_S > 0


@pytest.mark.asyncio
async def test_direct_factory_rejects_bad_dependencies_and_child_count() -> None:
    spec = create_with_resource_spec()
    context = ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
    )
    ports = _ports_for(spec, context)
    runtime = _FakeRuntime(_default_clients())
    valid_dependencies = {
        NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime),
        RESOURCE_SITE_ID_DEPENDENCY: SITE_ID,
    }
    build = _build_context(
        spec,
        context,
        ports=ports,
        children=(),
        dependencies=valid_dependencies,
    )
    with pytest.raises(TypeError, match="exactly one child"):
        spec.factory(build)
    build = _build_context(
        spec,
        context,
        ports=ports,
        children=(Success("one"), Success("two")),
        dependencies=valid_dependencies,
    )
    with pytest.raises(TypeError, match="exactly one child"):
        spec.factory(build)

    child = Success("child")
    build = _build_context(
        spec,
        context,
        ports=ports,
        children=(child,),
        dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
    )
    with pytest.raises(TypeError, match="server-scoped node_runtime"):
        spec.factory(build)

    build = _build_context(
        spec,
        context,
        ports=ports,
        children=(child,),
        dependencies={
            NODE_RUNTIME_DEPENDENCY: object(),
            RESOURCE_SITE_ID_DEPENDENCY: SITE_ID,
        },
    )
    with pytest.raises(TypeError, match="server-scoped node_runtime"):
        spec.factory(build)

    for site in (None, "", "   ", 1):
        build = _build_context(
            spec,
            context,
            ports=ports,
            children=(Success("fresh-child"),),
            dependencies={
                NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime),
                RESOURCE_SITE_ID_DEPENDENCY: site,
            },
        )
        with pytest.raises(ValueError, match="resource_site_id"):
            spec.factory(build)

    parented = Success("parented")
    parented.parent = Success("owner")
    build = _build_context(
        spec,
        context,
        ports=ports,
        children=(parented,),
        dependencies={
            NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime),
            RESOURCE_SITE_ID_DEPENDENCY: SITE_ID,
        },
    )
    with pytest.raises(ValueError, match="already has a parent"):
        spec.factory(build)


def _ports_for(spec: Any, context: ExecutionContext) -> Any:
    from command_platform_behavior_tree import PortBindings

    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=TASK_ID))
    context.blackboard.set_shared("resource_id", RESOURCE_ID)
    return PortBindings(
        spec.ports,
        context.blackboard,
        inputs={
            "header": ReferenceBinding("header", shared=True),
            "resource_id": ReferenceBinding("resource_id", shared=True),
        },
    )


def _build_context(
    spec: Any,
    context: ExecutionContext,
    *,
    ports: Any,
    children: tuple[Behaviour, ...],
    dependencies: Mapping[str, object],
) -> Any:
    from command_platform_behavior_tree import NodeBuildContext

    return NodeBuildContext(
        spec=spec,
        execution=context,
        scope=context.scope,
        blackboard=context.blackboard,
        ports=ports,
        dependencies=dependencies,
        children=children,
    )


@pytest.mark.asyncio
async def test_factory_requires_runtime_and_site_dependencies() -> None:
    child_config = _ChildConfig()
    runtime = _FakeRuntime(_default_clients())
    registry = NodeRegistry()
    registry.register(create_with_resource_spec())
    registry.register(
        NodeSpec(
            "ProbeChild",
            NodeCategory.ACTION,
            lambda build: _ProbeChild(build, child_config),
        )
    )
    registry.freeze()
    plan = NodePlan(
        WITH_RESOURCE_NODE_ID,
        inputs={
            "header": ReferenceBinding("header", shared=True),
            "resource_id": ReferenceBinding("resource_id", shared=True),
        },
        children=(NodePlan("ProbeChild"),),
    )
    for dependencies, message_text in (
        ({}, "node_runtime"),
        ({NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime)}, "resource_site_id"),
    ):
        context = ExecutionContext(
            goal_id=uuid4(),
            loop=asyncio.get_running_loop(),
            dependencies=dependencies,
        )
        context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=TASK_ID))
        context.blackboard.set_shared("resource_id", RESOURCE_ID)
        with pytest.raises(NodeCreationError, match=message_text):
            registry.make_tree_factory(plan)(context, context.blackboard)


@pytest.mark.asyncio
async def test_authorized_child_release_and_reentry_generate_independent_claims() -> None:
    child_config = _ChildConfig(status=Status.SUCCESS)
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)

    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: len(clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls) == 1)
    assert child_config.ticks == 0
    assert await _drive(node) is Status.SUCCESS

    acquire = clients[RESOURCE_SERVICE_BINDINGS.acquire.uid]
    release = clients[RESOURCE_SERVICE_BINDINGS.release.uid]
    withdraw = clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid]
    get_claim = clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid]
    assert child_config.ticks >= 1
    assert len(acquire.calls) == 1
    assert len(release.calls) == 1
    assert withdraw.calls == []
    assert get_claim.calls == []
    first_claim = _claim_from(acquire.calls[0], resource_pb2.AcquireRequest)
    released_claim = _claim_from(release.calls[0], resource_pb2.ReleaseRequest)
    assert released_claim == first_claim
    assert first_claim.resource.site_id == SITE_ID
    assert first_claim.resource.resource_id == RESOURCE_ID
    assert first_claim.task_id == TASK_ID
    assert first_claim.claim_id
    assert context.scope.cleanup_failure_reason is None

    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id="task-2"))
    context.blackboard.set_shared("resource_id", "UAV-002")
    assert await _drive(node) is Status.SUCCESS
    assert len(acquire.calls) == 2
    assert len(release.calls) == 2
    second_claim = _claim_from(acquire.calls[1], resource_pb2.AcquireRequest)
    assert second_claim.claim_id != first_claim.claim_id
    assert second_claim.resource.resource_id == "UAV-002"
    assert second_claim.task_id == "task-2"
    assert _claim_from(release.calls[1], resource_pb2.ReleaseRequest) == second_claim


@pytest.mark.asyncio
async def test_input_snapshot_survives_inflight_acquire() -> None:
    acquire_started = asyncio.Event()
    acquire_release = asyncio.Event()

    async def acquire(_request: message.Message, _timeout: float) -> object:
        acquire_started.set()
        await acquire_release.wait()
        return _acquire_granted(_request, _timeout)

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await acquire_started.wait()
    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id="mutated"))
    context.blackboard.set_shared("resource_id", "mutated-resource")
    acquire_release.set()
    assert await _drive(node) is Status.SUCCESS
    claim = _claim_from(
        clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls[0],
        resource_pb2.AcquireRequest,
    )
    assert claim.task_id == TASK_ID
    assert claim.resource.resource_id == RESOURCE_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("busy", "ACQUIRE_BUSY"),
        ("closed", "ACQUIRE_CLOSED"),
        ("unavailable", "ACQUIRE_UNAVAILABLE"),
        ("rejected", "ACQUIRE_REJECTED"),
    ],
)
async def test_acquire_no_hold_outcomes_fail_without_child_or_cleanup(
    case: str,
    expected_reason: str,
) -> None:
    def acquire(_request: message.Message, _timeout: float) -> object:
        if case == "busy":
            return resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_BUSY)
        if case == "closed":
            return resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_CLOSED)
        if case == "unavailable":
            raise ServiceUnavailableError()
        raise ServiceRejectedError(
            error_pb2.Error(code=error_pb2.ERROR_CODE_INVALID_REQUEST),
            visible_replies=1,
        )

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert await _drive(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert child_config.ticks == 0
    assert len(clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("missing-header", "INPUT_ERROR:PortMissingError"),
        ("wrong-header", "INPUT_ERROR:PortTypeError"),
        ("missing-resource", "INPUT_ERROR:PortMissingError"),
        ("wrong-resource", "INPUT_ERROR:PortTypeError"),
        ("blank-task", "INPUT_ERROR:ResourceValidationError"),
        ("blank-resource", "INPUT_ERROR:ResourceValidationError"),
    ],
)
async def test_invalid_inputs_fail_with_zero_rpc_and_child_ticks(
    case: str,
    expected_reason: str,
) -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    if case == "missing-header":
        context.blackboard.delete_shared("header")
    elif case == "wrong-header":
        context.blackboard.set_shared("header", object())
    elif case == "missing-resource":
        context.blackboard.delete_shared("resource_id")
    elif case == "wrong-resource":
        context.blackboard.set_shared("resource_id", 1)
    elif case == "blank-task":
        context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=" "))
    else:
        context.blackboard.set_shared("resource_id", " ")

    assert await _drive(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert runtime.lookups == []
    assert child_config.ticks == 0


@pytest.mark.asyncio
async def test_stop_before_dispatch_and_after_runtime_lookup_send_no_rpc() -> None:
    clients = _default_clients()
    context_holder: list[ExecutionContext] = []

    def stop_after_lookup(uid: str) -> None:
        if uid == RESOURCE_SERVICE_BINDINGS.acquire.uid:
            context_holder[0].request_stop()

    runtime = _FakeRuntime(clients, on_lookup=stop_after_lookup)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    context_holder.append(context)
    assert await _drive(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert len(runtime.lookups) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls == []
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    assert child_config.ticks == 0

    stopped_clients = _default_clients()
    stopped_runtime = _FakeRuntime(stopped_clients)
    stopped_child = _ChildConfig()
    stopped_node, stopped_context = _tree(stopped_runtime, stopped_child)
    cast(Any, stopped_node).initialise()
    stopped_node.status = Status.RUNNING
    stopped_context.request_stop()
    assert _tick(stopped_node) is Status.FAILURE
    assert cast(Any, stopped_node).last_failure_reason == "DISPATCH_CLOSED"
    assert stopped_runtime.lookups == []
    assert stopped_child.ticks == 0


@pytest.mark.asyncio
async def test_acquire_inflight_stop_cancels_wait_and_withdraws_once() -> None:
    acquire_started = asyncio.Event()
    acquire_cancelled = asyncio.Event()
    never = asyncio.Event()

    async def acquire(_request: message.Message, _timeout: float) -> object:
        acquire_started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            acquire_cancelled.set()
            raise
        raise AssertionError("acquire was not cancelled")

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await acquire_started.wait()
    node.stop(Status.INVALID)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    await acquire_cancelled.wait()
    assert child_config.ticks == 0
    acquire_claim = _claim_from(
        clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls[0],
        resource_pb2.AcquireRequest,
    )
    withdraw_claim = _claim_from(
        clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls[0],
        resource_pb2.WithdrawRequest,
    )
    assert withdraw_claim == acquire_claim
    assert len(clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_granted_acquire_with_stop_releases_without_ticking_child() -> None:
    context_holder: list[ExecutionContext] = []

    def acquire(_request: message.Message, _timeout: float) -> object:
        context_holder[0].request_stop()
        return _acquire_granted(_request, _timeout)

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    context_holder.append(context)
    assert await _drive(node) is Status.FAILURE
    assert child_config.ticks == 0
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_acquire_unknown_withdraws_and_child_never_ticks() -> None:
    def acquire(_request: message.Message, _timeout: float) -> object:
        raise ServiceTimeoutError(visible_replies=0)

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert await _drive(node) is Status.FAILURE
    assert child_config.ticks == 0
    assert len(clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    assert clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_status", "clean", "reason_part"),
    [
        ("CLOSED", True, "GET_CLAIM_CLOSED"),
        ("BUSY", True, "GET_CLAIM_BUSY"),
        ("GRANTED", False, "WITHDRAW_UNRESOLVED"),
        ("NOT_FOUND", False, "WITHDRAW_UNRESOLVED"),
        ("ERROR", False, "WITHDRAW_UNRESOLVED"),
    ],
)
async def test_acquire_unknown_withdraw_unknown_verification_matrix(
    query_status: str,
    clean: bool,
    reason_part: str,
) -> None:
    def acquire(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("acquire response unknown")

    def withdraw(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("withdraw response unknown")

    def get_claim(_request: message.Message, _timeout: float) -> object:
        if query_status == "ERROR":
            raise RuntimeError("query failed")
        return resource_pb2.GetResponse(
            status=getattr(resource_pb2.GetResponse, f"STATUS_{query_status}")
        )

    clients = _default_clients(
        acquire=acquire,
        withdraw=withdraw,
        get_claim=get_claim,
    )
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert await _drive(node) is Status.FAILURE
    assert len(clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert len(clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls) == 1
    assert child_config.ticks == 0
    if clean:
        assert context.scope.cleanup_failure_reason is None
        assert reason_part in (cast(Any, node).last_failure_reason or "")
    else:
        assert context.scope.cleanup_failure_reason is not None
        diagnostic = cast(Any, node).last_cleanup_diagnostic
        assert isinstance(diagnostic, ResourceCleanupDiagnostic)
        assert diagnostic.reason == "WITHDRAW_UNRESOLVED"
        assert diagnostic.phase == "WITHDRAWING"
        assert diagnostic.claim_id in context.scope.cleanup_failure_reason
        assert "resource_id=UAV-001" in context.scope.cleanup_failure_reason


@pytest.mark.asyncio
async def test_acquire_and_withdraw_invalid_responses_are_unknown_then_verified() -> None:
    clients = _default_clients(
        acquire=lambda _request, _timeout: resource_pb2.AcquireResponse(status=cast(Any, 99)),
        withdraw=lambda _request, _timeout: resource_pb2.WithdrawResponse(status=cast(Any, 99)),
        get_claim=_claim_closed,
    )
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    assert len(clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert len(clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls) == 1
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_withdraw_runtime_and_budget_failures_mark_cleanup_unresolved() -> None:
    def acquire(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("unknown acquire")

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(
        clients,
        lookup_errors={
            RESOURCE_SERVICE_BINDINGS.withdraw.uid: RuntimeError("withdraw client unavailable")
        },
    )
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "WITHDRAW_RUNTIME_ERROR:RuntimeError"
    assert diagnostic.phase == "WITHDRAWING"
    assert context.scope.cleanup_failure_reason is not None

    now = [0.0]

    def advance_acquire(_request: message.Message, _timeout: float) -> object:
        now[0] = 2.0
        raise RuntimeError("unknown acquire after budget")

    def advance_withdraw(_request: message.Message, _timeout: float) -> object:
        now[0] = 3.0
        raise RuntimeError("withdraw response unknown after budget")

    budget_clients = _default_clients(
        acquire=advance_acquire,
        withdraw=advance_withdraw,
    )
    budget_runtime = _FakeRuntime(budget_clients)
    budget_node, budget_context = _tree(
        budget_runtime,
        _ChildConfig(),
        cleanup_timeout_s=1.0,
        rpc_timeout_s=1.0,
        clock=lambda: now[0],
    )
    assert await _drive(budget_node) is Status.FAILURE
    assert len(budget_clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert budget_clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls == []
    budget_diag = cast(Any, budget_node).last_cleanup_diagnostic
    assert isinstance(budget_diag, ResourceCleanupDiagnostic)
    assert budget_diag.reason == "WITHDRAW_UNRESOLVED"
    assert budget_diag.observed_status == "NO_BUDGET"
    assert budget_diag.deadline_exhausted is True
    assert budget_context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
async def test_child_failure_releases_parent_before_failure() -> None:
    child_config = _ChildConfig(status=Status.FAILURE)
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)
    assert await _drive(node) is Status.FAILURE
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert context.scope.cleanup_failure_reason is None
    assert cast(Any, node).last_failure_reason is not None


@pytest.mark.asyncio
async def test_invalid_child_status_releases_then_fails_cleanly() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig(status=Status.INVALID))
    assert await _drive(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "INVALID_CHILD_STATUS"
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_child_success_waits_for_required_cleanup_before_release() -> None:
    cleanup_gate = asyncio.Event()
    events: list[str] = []
    child_config = _ChildConfig(cleanup_gate=cleanup_gate, events=events)

    def release(_request: message.Message, _timeout: float) -> object:
        events.append("release")
        return _release_released(_request, _timeout)

    clients = _default_clients(release=release)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await _advance_until(node, lambda: child_config.cleanup_started)
    assert _tick(node) is Status.RUNNING
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    cleanup_gate.set()
    assert await _drive(node) is Status.SUCCESS
    assert child_config.cleanup_completed
    assert events[-2:] == ["child_cleanup_done", "release"]
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_child_cleanup_failure_preserves_parent_claim() -> None:
    child_config = _ChildConfig(cleanup_error=RuntimeError("child cleanup failed"))
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)
    assert await _drive(node) is Status.FAILURE
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "CHILD_CLEANUP_UNRESOLVED"
    assert diagnostic.phase == "CLEANUP_CHILD"
    assert context.scope.cleanup_failure_reason is not None
    assert context.scope.cleanup_diagnostic is not None
    assert "RESOURCE_CLEANUP_UNRESOLVED" in context.scope.cleanup_diagnostic


@pytest.mark.asyncio
async def test_child_cleanup_timeout_keeps_claim_without_release() -> None:
    cleanup_gate = asyncio.Event()
    child_config = _ChildConfig(cleanup_gate=cleanup_gate)
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config, cleanup_timeout_s=0.03)
    assert await _drive(node, timeout_s=1.0) is Status.FAILURE
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.deadline_exhausted is True
    assert diagnostic.reason == "CHILD_CLEANUP_UNRESOLVED"
    assert context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
async def test_external_stop_during_child_waits_cleanup_then_releases() -> None:
    finish_gate = asyncio.Event()
    cleanup_gate = asyncio.Event()
    child_config = _ChildConfig(
        finish_gate=finish_gate,
        cleanup_gate=cleanup_gate,
    )
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await _advance_until(node, lambda: child_config.ticks > 0)
    node.stop(Status.INVALID)
    await _wait_until(lambda: child_config.cleanup_started)
    assert child_config.stop_calls[-1] is Status.INVALID
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    cleanup_gate.set()
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert child_config.cleanup_completed
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_stop_during_release_does_not_abort_confirmed_cleanup() -> None:
    cleanup_gate = asyncio.Event()
    release_started = asyncio.Event()
    release_gate = asyncio.Event()
    child_config = _ChildConfig(cleanup_gate=cleanup_gate)

    async def release(_request: message.Message, _timeout: float) -> object:
        release_started.set()
        await release_gate.wait()
        return _release_released(_request, _timeout)

    clients = _default_clients(release=release)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await _advance_until(node, lambda: child_config.cleanup_started)
    cleanup_gate.set()
    await release_started.wait()
    node.stop(Status.INVALID)
    release_gate.set()
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert context.scope.cleanup_failure_reason is None
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_release_calls", "expected_query_calls", "reason"),
    [
        ("initial-released", 1, 0, None),
        ("initial-unknown-query-closed", 1, 1, None),
        ("initial-unknown-query-granted-retry-released", 2, 1, None),
        ("initial-mismatch", 1, 0, "RELEASE_MISMATCH"),
        ("retry-mismatch", 2, 1, "RELEASE_MISMATCH"),
    ],
)
async def test_release_confirmation_paths(
    mode: str,
    expected_release_calls: int,
    expected_query_calls: int,
    reason: str | None,
) -> None:
    release_number = 0
    query_number = 0

    def release(_request: message.Message, _timeout: float) -> object:
        nonlocal release_number
        release_number += 1
        if mode == "initial-mismatch":
            return resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_MISMATCH)
        if mode == "retry-mismatch" and release_number == 2:
            return resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_MISMATCH)
        if (
            mode
            in {
                "initial-unknown-query-closed",
                "initial-unknown-query-granted-retry-released",
                "retry-mismatch",
            }
            and release_number == 1
        ):
            raise RuntimeError("release response unknown")
        return _release_released(_request, _timeout)

    def get_claim(_request: message.Message, _timeout: float) -> object:
        nonlocal query_number
        query_number += 1
        if mode == "initial-unknown-query-closed":
            return _claim_closed(_request, _timeout)
        return _claim_granted(_request, _timeout)

    clients = _default_clients(release=release, get_claim=get_claim)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is (Status.FAILURE if reason is not None else Status.SUCCESS)
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == expected_release_calls
    assert len(clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls) == expected_query_calls
    if reason is None:
        assert context.scope.cleanup_failure_reason is None
    else:
        diagnostic = cast(Any, node).last_cleanup_diagnostic
        assert isinstance(diagnostic, ResourceCleanupDiagnostic)
        assert diagnostic.reason == reason
        assert diagnostic.phase == "RELEASING"
        assert context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("query_status", ["BUSY", "NOT_FOUND", "UNAVAILABLE"])
async def test_release_first_verification_failures_do_not_retry(
    query_status: str,
) -> None:
    def release(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("release unknown")

    def get_claim(_request: message.Message, _timeout: float) -> object:
        if query_status == "UNAVAILABLE":
            raise RuntimeError("query unavailable")
        return resource_pb2.GetResponse(
            status=getattr(resource_pb2.GetResponse, f"STATUS_{query_status}")
        )

    clients = _default_clients(release=release, get_claim=get_claim)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert len(clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls) == 1
    assert context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_status", "clean"),
    [
        ("CLOSED", True),
        ("GRANTED", False),
        ("BUSY", False),
        ("NOT_FOUND", False),
        ("UNAVAILABLE", False),
    ],
)
async def test_release_retry_unknown_final_verification_matrix(
    final_status: str,
    clean: bool,
) -> None:
    release_number = 0
    query_number = 0

    def release(_request: message.Message, _timeout: float) -> object:
        nonlocal release_number
        release_number += 1
        raise RuntimeError(f"release {release_number} unknown")

    def get_claim(_request: message.Message, _timeout: float) -> object:
        nonlocal query_number
        query_number += 1
        if query_number == 1:
            return _claim_granted(_request, _timeout)
        if final_status == "UNAVAILABLE":
            raise RuntimeError("final query unavailable")
        return resource_pb2.GetResponse(
            status=getattr(resource_pb2.GetResponse, f"STATUS_{final_status}")
        )

    clients = _default_clients(release=release, get_claim=get_claim)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is (Status.SUCCESS if clean else Status.FAILURE)
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 2
    assert len(clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls) == 2
    assert (context.scope.cleanup_failure_reason is None) is clean
    if not clean:
        diagnostic = cast(Any, node).last_cleanup_diagnostic
        assert isinstance(diagnostic, ResourceCleanupDiagnostic)
        assert diagnostic.reason == "RELEASE_UNCONFIRMED"


@pytest.mark.asyncio
async def test_release_runtime_and_query_lookup_failures_are_unresolved() -> None:
    clients = _default_clients()
    release_runtime = _FakeRuntime(
        clients,
        lookup_errors={
            RESOURCE_SERVICE_BINDINGS.release.uid: RuntimeError("release client unavailable")
        },
    )
    node, context = _tree(release_runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "RELEASE_RUNTIME_ERROR:RuntimeError"
    assert context.scope.cleanup_failure_reason is not None

    def release_unknown(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("release unknown")

    query_clients = _default_clients(release=release_unknown)
    query_runtime = _FakeRuntime(
        query_clients,
        lookup_errors={
            RESOURCE_SERVICE_BINDINGS.get_claim.uid: RuntimeError("query client unavailable")
        },
    )
    query_node, query_context = _tree(query_runtime, _ChildConfig())
    assert await _drive(query_node) is Status.FAILURE
    query_diagnostic = cast(Any, query_node).last_cleanup_diagnostic
    assert isinstance(query_diagnostic, ResourceCleanupDiagnostic)
    assert query_diagnostic.reason == "RELEASE_UNCONFIRMED"
    assert query_diagnostic.observed_status == "RUNTIME_ERROR:RuntimeError"
    assert query_context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
async def test_rpc_timeouts_shrink_with_one_shared_cleanup_deadline() -> None:
    now = [0.0]
    release_number = 0
    query_number = 0

    async def acquire(_request: message.Message, _timeout: float) -> object:
        now[0] = 1.0
        return _acquire_granted(_request, _timeout)

    async def release(_request: message.Message, timeout: float) -> object:
        nonlocal release_number
        release_number += 1
        assert timeout == (4.0 if release_number == 1 else 2.0)
        now[0] += timeout
        raise ServiceTimeoutError(visible_replies=0)

    async def get_claim(_request: message.Message, timeout: float) -> object:
        nonlocal query_number
        query_number += 1
        assert query_number == 1
        assert timeout == 4.0
        now[0] += timeout
        return _claim_granted(_request, timeout)

    clients = _default_clients(
        acquire=acquire,
        release=release,
        get_claim=get_claim,
    )
    runtime = _FakeRuntime(clients)
    node, context = _tree(
        runtime,
        _ChildConfig(),
        cleanup_timeout_s=10.0,
        rpc_timeout_s=4.0,
        clock=lambda: now[0],
    )
    assert await _drive(node) is Status.FAILURE
    assert [
        timeout for _request, timeout in clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls
    ] == [4.0, 2.0]
    assert [
        timeout for _request, timeout in clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls
    ] == [4.0]
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.observed_status == "NO_BUDGET"
    assert diagnostic.deadline_exhausted is True
    assert context.scope.cleanup_failure_reason is not None


@pytest.mark.asyncio
async def test_diagnostic_renderer_contains_all_cleanup_identity_fields() -> None:
    diagnostic = ResourceCleanupDiagnostic(
        site_id="site-a",
        resource_id="UAV-001",
        task_id="task-1",
        claim_id="11111111-1111-4111-8111-111111111111",
        phase="RELEASING",
        observed_status="GRANTED",
        reason="RELEASE_UNCONFIRMED",
        deadline_exhausted=True,
    )
    rendered = diagnostic.render_scope_reason()
    for fragment in (
        "RESOURCE_CLEANUP_UNRESOLVED",
        "site_id=site-a",
        "resource_id=UAV-001",
        "task_id=task-1",
        "claim_id=11111111-1111-4111-8111-111111111111",
        "phase=RELEASING",
        "observed=GRANTED",
        "reason=RELEASE_UNCONFIRMED",
        "deadline_exhausted=true",
    ):
        assert fragment in rendered


@pytest.mark.asyncio
async def test_factory_rejects_non_behaviour_child() -> None:
    spec = create_with_resource_spec()
    runtime = _FakeRuntime(_default_clients())
    context = _context(runtime)
    build = _build_context(
        spec,
        context,
        ports=_ports_for(spec, context),
        children=(cast(Any, object()),),
        dependencies={
            NODE_RUNTIME_DEPENDENCY: cast(NodeRuntime, runtime),
            RESOURCE_SITE_ID_DEPENDENCY: SITE_ID,
        },
    )
    with pytest.raises(TypeError, match="py_trees Behaviour"):
        spec.factory(build)


@pytest.mark.asyncio
async def test_node_terminate_before_initialise_update_guard_and_clean_diagnostic() -> None:
    runtime = _FakeRuntime(_default_clients())
    node, _context_value = _tree(runtime, _ChildConfig())
    assert cast(Any, node).last_cleanup_diagnostic is None
    assert cast(Any, node).update() is Status.INVALID
    node.stop(Status.INVALID)

    second, _context_value = _tree(runtime, _ChildConfig())
    cast(Any, second).initialise()
    second.stop(Status.INVALID)
    assert cast(Any, second).last_cleanup_diagnostic is None


@pytest.mark.asyncio
async def test_activation_spawn_failure_closes_scope_without_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime(_default_clients())
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)

    def reject_spawn(operation: Operation, coroutine: Any) -> Any:
        _ = operation
        coroutine.close()
        raise DispatchClosedError("closed during spawn")

    monkeypatch.setattr(Operation, "spawn", reject_spawn)
    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert runtime.lookups == []
    assert child_config.ticks == 0
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["open-operation", "create-child"])
async def test_activation_scope_creation_failure_closes_without_rpc(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime(_default_clients())
    node, context = _tree(runtime, _ChildConfig())
    if stage == "open-operation":

        def reject_open(_scope: Scope, *, label: str = "") -> Operation:
            _ = label
            raise ScopeClosedError("closed before operation")

        monkeypatch.setattr(Scope, "open_operation", reject_open)
    else:
        original_create_child = Scope.create_child
        create_calls = 0

        def reject_child(scope: Scope) -> Scope:
            nonlocal create_calls
            create_calls += 1
            if create_calls == 2:
                raise ScopeClosedError("closed before child scope")
            return original_create_child(scope)

        monkeypatch.setattr(Scope, "create_child", reject_child)
    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert runtime.lookups == []
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_worker_sees_stop_before_first_acquire_without_rpc() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert _tick(node) is Status.RUNNING
    node.stop(Status.INVALID)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert runtime.lookups == []
    assert clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_acquire_runtime_lookup_failure_is_before_send() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(
        clients,
        lookup_errors={RESOURCE_SERVICE_BINDINGS.acquire.uid: RuntimeError("acquire unavailable")},
    )
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "ACQUIRE_RUNTIME_ERROR:RuntimeError"
    assert clients[RESOURCE_SERVICE_BINDINGS.acquire.uid].calls == []
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_self_cancelled_acquire_task_is_unknown_and_withdraws() -> None:
    async def cancel_acquire(_request: message.Message, _timeout: float) -> object:
        raise asyncio.CancelledError()

    clients = _default_clients(acquire=cancel_acquire)
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert await _drive(node) is Status.FAILURE
    assert len(clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_stop_after_grant_before_child_tick_releases_without_child() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig()
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: cast(Any, node)._state.phase.value == "HELD")
    node.stop(Status.INVALID)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert child_config.ticks == 0
    assert len(clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls) == 1
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []


@pytest.mark.asyncio
async def test_child_stop_exception_marks_cleanup_failed_without_release() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    child_config = _ChildConfig(
        finish_gate=asyncio.Event(),
        stop_error=RuntimeError("stop failed"),
    )
    node, context = _tree(runtime, child_config)
    assert _tick(node) is Status.RUNNING
    await _advance_until(node, lambda: child_config.ticks > 0)
    node.stop(Status.INVALID)
    assert not await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "CHILD_CLEANUP_UNRESOLVED"
    assert context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
    assert context.scope.cleanup_diagnostic is not None


@pytest.mark.asyncio
async def test_release_with_no_remaining_budget_never_dispatches_rpc() -> None:
    now = [10.0]
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(
        runtime,
        _ChildConfig(),
        cleanup_timeout_s=5.0,
        rpc_timeout_s=2.0,
        clock=lambda: now[0],
    )
    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: cast(Any, node)._state.phase.value == "HELD")
    context.scope.set_cleanup_deadline(9.0)
    assert await _drive(node) is Status.FAILURE
    assert clients[RESOURCE_SERVICE_BINDINGS.release.uid].calls == []
    assert clients[RESOURCE_SERVICE_BINDINGS.get_claim.uid].calls == []
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "RELEASE_UNCONFIRMED"
    assert diagnostic.observed_status == "NO_BUDGET"
    assert diagnostic.deadline_exhausted is True


@pytest.mark.asyncio
async def test_withdraw_with_no_remaining_budget_never_dispatches_rpc() -> None:
    acquire_started = asyncio.Event()
    never = asyncio.Event()
    now = [0.0]

    async def acquire(_request: message.Message, _timeout: float) -> object:
        acquire_started.set()
        await never.wait()
        raise AssertionError("acquire was not cancelled")

    clients = _default_clients(acquire=acquire)
    runtime = _FakeRuntime(clients)
    node, context = _tree(
        runtime,
        _ChildConfig(),
        cleanup_timeout_s=1.0,
        rpc_timeout_s=1.0,
        clock=lambda: now[0],
    )
    assert _tick(node) is Status.RUNNING
    await acquire_started.wait()
    node.stop(Status.INVALID)
    now[0] = 2.0
    state = cast(Any, node)._state
    await _wait_until(lambda: state.task.done())
    assert clients[RESOURCE_SERVICE_BINDINGS.withdraw.uid].calls == []
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "WITHDRAW_NO_BUDGET"
    assert diagnostic.deadline_exhausted is True
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["withdraw", "release", "get-claim"])
async def test_cancellation_during_cleanup_rpc_propagates(stage: str) -> None:
    started = asyncio.Event()
    never = asyncio.Event()

    async def blocking(_request: message.Message, _timeout: float) -> object:
        started.set()
        await never.wait()
        raise AssertionError("blocking RPC was not cancelled")

    def unknown(_request: message.Message, _timeout: float) -> object:
        raise RuntimeError("unknown response")

    if stage == "withdraw":
        clients = _default_clients(
            acquire=unknown,
            withdraw=blocking,
        )
    elif stage == "release":
        clients = _default_clients(release=blocking)
    else:
        clients = _default_clients(
            release=unknown,
            get_claim=blocking,
        )
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())
    assert _tick(node) is Status.RUNNING
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while not started.is_set():
        assert loop.time() < deadline
        if node.status is Status.RUNNING:
            assert _tick(node) is Status.RUNNING
        await asyncio.sleep(0.001)
    state = cast(Any, node)._state
    assert state.task is not None
    state.task.cancel()
    await asyncio.gather(state.task, return_exceptions=True)
    assert _tick(node) is Status.FAILURE
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_unexpected_lifecycle_exception_is_recorded_as_unresolved() -> None:
    clients = _default_clients()
    runtime = _FakeRuntime(clients)
    node, context = _tree(runtime, _ChildConfig())

    async def boom(_state: Any) -> Any:
        raise RuntimeError("unexpected lifecycle error")

    cast(Any, node)._acquire = boom
    assert await _drive(node) is Status.FAILURE
    diagnostic = cast(Any, node).last_cleanup_diagnostic
    assert isinstance(diagnostic, ResourceCleanupDiagnostic)
    assert diagnostic.reason == "RESOURCE_INTERNAL_ERROR:RuntimeError"
    assert diagnostic.observed_status == "ERROR"
    assert context.scope.cleanup_failure_reason is not None
    assert context.scope.cleanup_diagnostic is not None
