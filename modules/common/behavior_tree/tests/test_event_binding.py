"""Descriptor Event bindings, short-lived subscriptions, and Publisher reuse."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from py_trees.behaviour import Behaviour
from py_trees.common import Status

import command_platform_behavior_tree.binding as binding_module
from command_platform.examples.v1 import ping_pb2, telemetry_pb2
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    ActivationClosedError,
    ConstantBinding,
    ContractBindingError,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeCreationError,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    NodeRuntimeError,
    Operation,
    OutputBinding,
    PortBindings,
    PortDirection,
    PortSpec,
    ReferenceBinding,
    Scope,
    ScopeClosedError,
    bind_publish_event,
    bind_wait_event,
)
from command_platform_sdk import Node

pytestmark = pytest.mark.unit

_EVENT_UID = "stage2/phase3/probe-event"


def _context(
    *,
    dependencies: dict[str, object] | None = None,
    cleanup_timeout_s: float = 1.0,
) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies=dependencies,
        cleanup_timeout_s=cleanup_timeout_s,
    )


def _root(
    context: ExecutionContext,
    node_spec: Any,
    *,
    inputs: Mapping[str, object],
    outputs: Mapping[str, object] | None = None,
) -> Behaviour:
    registry = NodeRegistry()
    registry.register(node_spec)
    registry.freeze()
    factory = registry.make_tree_factory(
        NodePlan(node_spec.node_id, inputs=inputs, outputs=outputs or {})
    )
    return factory(context, context.blackboard)


def _tick(node: Behaviour) -> Status:
    for _ in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 1.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.001)


async def _drive_node(node: Behaviour, *, timeout_s: float = 1.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("bound Event node did not reach a terminal status")
        await asyncio.sleep(0.001)


class _FakeSubscription:
    def __init__(
        self,
        uid: str,
        message_type: type[Any],
        callback: Callable[[Any], None],
    ) -> None:
        self.uid = uid
        self.message_type = message_type
        self.callback = callback
        self.closed = False


_created_event_nodes: list[_FakeEventNode] = []
_next_init_action: Callable[[], None] | None = None


class _FakeEventNode:
    next_init_error: BaseException | None = None
    next_subscribe_error: BaseException | None = None
    next_close_gate: asyncio.Event | None = None
    next_close_error: BaseException | None = None

    def __init__(self, name: str, session: object) -> None:
        global _next_init_action
        self.name = name
        self.session = session
        self.close_calls = 0
        self.closed = False
        self.close_gate = type(self).next_close_gate
        self.close_error = type(self).next_close_error
        self.init_error = type(self).next_init_error
        self.init_action = _next_init_action
        self.subscribe_error = type(self).next_subscribe_error
        type(self).next_init_error = None
        _next_init_action = None
        type(self).next_subscribe_error = None
        type(self).next_close_gate = None
        type(self).next_close_error = None
        self.subscription: _FakeSubscription | None = None
        _created_event_nodes.append(self)
        if self.init_error is not None:
            raise self.init_error
        if self.init_action is not None:
            self.init_action()

    def create_subscription(
        self,
        uid: str,
        message_type: type[Any],
        callback: Callable[[Any], None],
    ) -> _FakeSubscription:
        if self.subscribe_error is not None:
            raise self.subscribe_error
        self.subscription = _FakeSubscription(uid, message_type, callback)
        return self.subscription

    def emit(self, message_value: object) -> None:
        if self.subscription is None:
            raise AssertionError("subscription was not created")
        self.subscription.callback(message_value)

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_gate is not None:
            await self.close_gate.wait()
        if self.close_error is not None:
            raise self.close_error
        self.closed = True
        if self.subscription is not None:
            self.subscription.closed = True


@pytest.fixture(autouse=True)
def _reset_fake_event_nodes() -> None:
    global _next_init_action
    _created_event_nodes.clear()
    _FakeEventNode.next_init_error = None
    _next_init_action = None
    _FakeEventNode.next_subscribe_error = None
    _FakeEventNode.next_close_gate = None
    _FakeEventNode.next_close_error = None


def _wait_spec(
    *,
    name: str = "WaitTelemetry",
    inputs: object = None,
    event_filter: object = None,
    uid: str = _EVENT_UID,
    message_type: object = telemetry_pb2.Telemetry,
) -> Any:
    return bind_wait_event(
        name=name,
        uid=uid,
        message_type=cast(Any, message_type),
        inputs=cast(Any, inputs),
        filter=cast(Any, event_filter),
    )


def _publish_spec(
    *,
    name: str = "PublishTelemetry",
    inputs: object = None,
    uid: str = _EVENT_UID,
    message_type: object = telemetry_pb2.Telemetry,
) -> Any:
    return bind_publish_event(
        name=name,
        uid=uid,
        message_type=cast(Any, message_type),
        inputs=cast(Any, inputs),
    )


def test_bind_wait_event_declares_filter_timeout_and_message_ports() -> None:
    def matches(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        return True

    node_spec = _wait_spec(
        inputs=[
            PortSpec("source_id", str),
            PortSpec("minimum", float, default=1.5),
        ],
        event_filter=matches,
    )
    inputs = {port.name: port for port in node_spec.inputs}
    outputs = {port.name: port for port in node_spec.outputs}

    assert node_spec.category is NodeCategory.EVENT
    assert node_spec.dependencies == ("node",)
    assert set(inputs) == {"source_id", "minimum", "wait_timeout_ms"}
    assert inputs["source_id"].required is True
    assert inputs["minimum"].value_type is float
    assert inputs["minimum"].required is False
    assert inputs["minimum"].default == 1.5
    assert inputs["wait_timeout_ms"].value_type is int
    assert inputs["wait_timeout_ms"].required is True
    assert set(outputs) == {"message"}
    assert outputs["message"].value_type is telemetry_pb2.Telemetry
    assert outputs["message"].direction is PortDirection.OUT
    assert outputs["message"].required is False


def test_bind_publish_event_declares_explicit_message_inputs() -> None:
    node_spec = _publish_spec(
        inputs={
            "source_id": "source",
            "value": PortSpec("level", float, default=2.5),
            "sequence": "sequence",
        }
    )
    inputs = {port.name: port for port in node_spec.inputs}

    assert node_spec.category is NodeCategory.EVENT
    assert node_spec.dependencies == (NODE_RUNTIME_DEPENDENCY,)
    assert node_spec.outputs == ()
    assert set(inputs) == {"source", "level", "sequence"}
    assert inputs["source"].value_type is str
    assert inputs["level"].default == 2.5
    assert inputs["sequence"].value_type is int
    assert _publish_spec().ports == ()


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    (
        ({"uid": "bad/"}, "UID"),
        ({"message_type": object()}, "generated Protobuf message class"),
        ({"name": ""}, "node_id"),
        ({"event_filter": None}, "must be a synchronous callable"),
    ),
)
def test_bind_wait_event_rejects_invalid_static_arguments(
    kwargs: object,
    expected_message: str,
) -> None:
    values: dict[str, object] = dict(cast(dict[str, object], kwargs))
    if values.get("event_filter") is None and "event_filter" in values:
        values["event_filter"] = None
        # None is valid; replace with an explicitly non-callable value.
        values["event_filter"] = 7
    if "name" in values and values["name"] == "":
        with pytest.raises(ContractBindingError, match=expected_message):
            _wait_spec(name="")
        return
    with pytest.raises(ContractBindingError, match=expected_message):
        _wait_spec(**cast(dict[str, Any], values))


@pytest.mark.asyncio
async def test_bind_wait_event_rejects_async_filters() -> None:
    async def async_filter(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        return True

    class AsyncFilter:
        async def __call__(
            self,
            _message: telemetry_pb2.Telemetry,
            _inputs: Mapping[str, object],
        ) -> bool:
            return True

    with pytest.raises(ContractBindingError, match="synchronous callable"):
        _wait_spec(event_filter=async_filter)
    with pytest.raises(ContractBindingError, match="synchronous callable"):
        _wait_spec(event_filter=AsyncFilter())


@pytest.mark.parametrize(
    ("inputs", "expected_message"),
    (
        ("source_id", "sequence of PortSpec"),
        ({"source_id": PortSpec("source_id", str)}, "sequence of PortSpec"),
        (["source_id"], "only PortSpec"),
        ([PortSpec("source_id", str, direction=PortDirection.OUT)], "must be IN"),
        ([PortSpec("wait_timeout_ms", int)], "built-in port"),
        ([PortSpec("message", str)], "built-in port"),
        (
            [PortSpec("source_id", str), PortSpec("source_id", int)],
            "duplicate filter input",
        ),
    ),
)
def test_bind_wait_event_rejects_invalid_filter_input_declarations(
    inputs: object,
    expected_message: str,
) -> None:
    with pytest.raises(ContractBindingError, match=expected_message):
        _wait_spec(inputs=inputs)


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    (
        ({"uid": "bad/"}, "UID"),
        ({"message_type": object()}, "generated Protobuf message class"),
        ({"name": ""}, "node_id"),
        ({"inputs": ["missing"]}, "unknown Event field"),
        ({"inputs": ["value", "value"]}, "duplicate Event field"),
        ({"inputs": ["source_id", "source_id"]}, "duplicate Event field"),
        ({"inputs": {"source_id": 1}}, "must map"),
        ({"inputs": {"value": PortSpec("value", str)}}, "requires"),
    ),
)
def test_bind_publish_event_rejects_invalid_static_arguments(
    kwargs: object,
    expected_message: str,
) -> None:
    values: dict[str, object] = {"inputs": ["source_id"], **cast(dict[str, object], kwargs)}
    with pytest.raises(ContractBindingError, match=expected_message):
        _publish_spec(**cast(dict[str, Any], values))


@pytest.mark.asyncio
async def test_node_runtime_reuses_fixed_uid_publisher_and_rejects_type_conflict() -> None:
    class _NativePublisher:
        def __init__(self, uid: str) -> None:
            self.uid = uid
            self.undeclared = False

        def undeclare(self) -> None:
            self.undeclared = True

    class _PublisherSession:
        def __init__(self) -> None:
            self.publishers: list[_NativePublisher] = []

        def is_closed(self) -> bool:
            return False

        def declare_publisher(self, uid: str) -> _NativePublisher:
            publisher = _NativePublisher(uid)
            self.publishers.append(publisher)
            return publisher

    session = _PublisherSession()
    node = Node("runtime-publisher-test", cast(Any, session))
    try:
        runtime = NodeRuntime(node)
        first = runtime.publisher(_EVENT_UID, telemetry_pb2.Telemetry)
        second = runtime.publisher(_EVENT_UID, telemetry_pb2.Telemetry)
        assert second is first
        assert len(session.publishers) == 1
        with pytest.raises(NodeRuntimeError, match="already bound"):
            runtime.publisher(_EVENT_UID, ping_pb2.PingRequest)
        with pytest.raises(TypeError, match="generated Protobuf message class"):
            runtime.publisher(_EVENT_UID, cast(Any, object()))
        assert len(session.publishers) == 1
        invalid_runtime = NodeRuntime(cast(Any, object()))
        with pytest.raises(TypeError, match="node must provide create_publisher"):
            invalid_runtime.publisher(_EVENT_UID, telemetry_pb2.Telemetry)
    finally:
        await node.close()
    assert session.publishers[0].undeclared


@pytest.mark.asyncio
async def test_bound_wait_event_filters_snapshots_and_reenters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)

    def matches(
        message: telemetry_pb2.Telemetry,
        inputs: Mapping[str, object],
    ) -> bool:
        return message.source_id == inputs["source_id"] and message.value >= cast(
            float, inputs["minimum"]
        )

    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    context.blackboard.set_shared("source_id", "match")
    node = _root(
        context,
        _wait_spec(
            inputs=[
                PortSpec("source_id", str),
                PortSpec("minimum", float, default=2.0),
            ],
            event_filter=matches,
        ),
        inputs={
            "source_id": ReferenceBinding("source_id", shared=True),
            "wait_timeout_ms": ConstantBinding(500),
        },
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    first_temp = _created_event_nodes[0]
    assert first_temp.name.startswith("WaitTelemetry:event:")
    assert first_temp.subscription is not None
    assert first_temp.subscription.uid == _EVENT_UID
    assert first_temp.subscription.message_type is telemetry_pb2.Telemetry

    context.blackboard.set_shared("source_id", "mutated")
    first_temp.emit(telemetry_pb2.Telemetry(source_id="other", value=5.0, sequence=1))
    first_temp.emit(telemetry_pb2.Telemetry(source_id="match", value=1.0, sequence=2))
    assert _tick(node) is Status.RUNNING
    first_temp.emit(telemetry_pb2.Telemetry(source_id="match", value=3.0, sequence=3))
    first_temp.emit(telemetry_pb2.Telemetry(source_id="match", value=4.0, sequence=4))
    assert await _drive_node(node) is Status.SUCCESS
    assert context.blackboard.get_shared("message") == telemetry_pb2.Telemetry(
        source_id="match",
        value=3.0,
        sequence=3,
    )
    assert first_temp.close_calls == 1
    assert first_temp.closed
    assert first_temp.subscription.closed
    assert context.scope.pending_task_count == 0

    assert _tick(node) is Status.RUNNING
    await _wait_until(lambda: len(_created_event_nodes) == 2)
    second_temp = _created_event_nodes[1]
    assert second_temp is not first_temp
    second_temp.emit(telemetry_pb2.Telemetry(source_id="mutated", value=4.0, sequence=4))
    assert await _drive_node(node) is Status.SUCCESS
    assert context.blackboard.get_shared("message") == telemetry_pb2.Telemetry(
        source_id="mutated",
        value=4.0,
        sequence=4,
    )


@pytest.mark.asyncio
async def test_bound_wait_event_without_filter_accepts_first_message_and_unbound_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    message_value = telemetry_pb2.Telemetry(source_id="first", value=1.0, sequence=9)
    _created_event_nodes[0].emit(message_value)
    assert await _drive_node(node) is Status.SUCCESS
    assert context.blackboard.get_shared("message", None) is None
    assert _created_event_nodes[0].closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_stop_after_node_creation_builds_no_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global _next_init_action
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )

    def stop_after_node() -> None:
        context.request_stop(deadline=context.clock() + 0.5)

    _next_init_action = stop_after_node
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert len(_created_event_nodes) == 1
    assert _created_event_nodes[0].subscription is None
    assert _created_event_nodes[0].close_calls == 1
    assert _created_event_nodes[0].closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_stop_after_filter_match_wins_without_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    sentinel = telemetry_pb2.Telemetry(source_id="sentinel", sequence=99)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    context.blackboard.set_shared("message", sentinel)

    def stop_on_match(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        context.request_stop()
        return True

    node = _root(
        context,
        _wait_spec(event_filter=stop_on_match),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(telemetry_pb2.Telemetry(source_id="match", sequence=1))
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert context.blackboard.get_shared("message") == sentinel
    assert _created_event_nodes[0].closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_reason"),
    (
        ("missing-filter", "INPUT_ERROR:PortMissingError"),
        ("wrong-filter", "INPUT_ERROR:PortTypeError"),
        ("zero-timeout", "INPUT_ERROR:PortBindingError"),
        ("wrong-timeout-type", "INPUT_ERROR:PortTypeError"),
        ("overflow-timeout", "INPUT_ERROR:PortBindingError"),
    ),
)
async def test_bound_wait_event_dynamic_input_errors_create_no_subscription(
    case: str,
    expected_reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    context.blackboard.set_shared("source_id", "match")
    context.blackboard.set_shared("wait_timeout_ms", 500)
    if case == "missing-filter":
        context.blackboard.delete_shared("source_id")
    elif case == "wrong-filter":
        context.blackboard.set_shared("source_id", 1)
    elif case == "zero-timeout":
        context.blackboard.set_shared("wait_timeout_ms", 0)
    elif case == "wrong-timeout-type":
        context.blackboard.set_shared("wait_timeout_ms", "500")
    else:
        context.blackboard.set_shared("wait_timeout_ms", 10**400)
    node = _root(
        context,
        _wait_spec(inputs=[PortSpec("source_id", str)]),
        inputs={
            "source_id": ReferenceBinding("source_id", shared=True),
            "wait_timeout_ms": ReferenceBinding("wait_timeout_ms", shared=True),
        },
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert _created_event_nodes == []
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_requires_node_dependency_at_construction() -> None:
    context = _context()
    with pytest.raises(NodeCreationError, match="missing execution dependency"):
        _root(
            context,
            _wait_spec(),
            inputs={"wait_timeout_ms": ConstantBinding(500)},
        )

    node_spec = _wait_spec()
    direct_build = NodeBuildContext(
        spec=node_spec,
        execution=context,
        scope=context.scope,
        blackboard=context.blackboard,
        ports=PortBindings(
            node_spec.ports,
            context.blackboard,
            inputs={"wait_timeout_ms": ConstantBinding(500)},
        ),
        dependencies={},
        children=(),
    )
    with pytest.raises(TypeError, match="requires an SDK node dependency"):
        node_spec.factory(direct_build)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ("open", "spawn"))
async def test_bound_wait_event_operation_registration_closure_fails_without_dispatch(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    if mode == "open":

        def reject_open(_scope: Scope, *, label: str = "") -> Operation:
            _ = label
            raise ScopeClosedError("scope closed during operation open")

        monkeypatch.setattr(Scope, "open_operation", reject_open)
    else:

        def reject_spawn(_operation: Operation, _coroutine: Any) -> Any:
            _coroutine.close()
            raise ScopeClosedError("scope closed during task spawn")

        monkeypatch.setattr(Operation, "spawn", reject_spawn)

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert _created_event_nodes == []
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_direct_execute_without_activation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert cast(Any, node).execute() is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert _created_event_nodes == []


@pytest.mark.asyncio
async def test_bound_wait_event_external_task_cancellation_fails_after_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    state = cast(Any, node)._state
    assert state is not None
    assert state.task is not None
    state.task.cancel()
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "CANCELED"
    assert _created_event_nodes[0].closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason", "expected_created", "expected_close_calls"),
    (
        ("no-session", "NODE_SESSION_UNAVAILABLE", 0, 0),
        ("session-error", "EVENT_ERROR:RuntimeError", 0, 0),
        ("node-error", "EVENT_NODE_ERROR:RuntimeError", 1, 0),
        ("subscribe-error", "EVENT_SUBSCRIBE_ERROR:RuntimeError", 1, 1),
    ),
)
async def test_bound_wait_event_dependency_node_and_subscription_errors_fail_cleanly(
    mode: str,
    expected_reason: str,
    expected_created: int,
    expected_close_calls: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    if mode == "node-error":
        _FakeEventNode.next_init_error = RuntimeError("node failed")
    elif mode == "subscribe-error":
        _FakeEventNode.next_subscribe_error = RuntimeError("subscribe failed")
    if mode == "no-session":
        dependency: object = SimpleNamespace()
    elif mode == "session-error":

        class _BrokenSessionDependency:
            @property
            def session(self) -> object:
                raise RuntimeError("session unavailable")

        dependency = _BrokenSessionDependency()
    else:
        dependency = SimpleNamespace(session=object())
    context = _context(dependencies={"node": dependency})
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert _tick(node) is Status.RUNNING
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert len(_created_event_nodes) == expected_created
    if expected_created:
        assert _created_event_nodes[0].close_calls == expected_close_calls
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("raises", "FILTER_ERROR:RuntimeError"),
        ("invalid", "INVALID_EVENT_FILTER_RESULT"),
        ("async-result", "ASYNC_EVENT_FILTER"),
        ("awaitable", "ASYNC_EVENT_FILTER"),
        ("wrong-message", "INVALID_EVENT_MESSAGE"),
    ),
)
async def test_bound_wait_event_filter_and_message_faults_fail_cleanly(
    mode: str,
    expected_reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    coroutines: list[Any] = []

    async def never_awaited() -> bool:
        return True

    def event_filter(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        if mode == "raises":
            raise RuntimeError("filter failed")
        if mode == "invalid":
            return cast(Any, 1)
        if mode == "awaitable":
            return cast(Any, asyncio.get_running_loop().create_future())
        coroutine = never_awaited()
        coroutines.append(coroutine)
        return cast(Any, coroutine)

    sentinel = telemetry_pb2.Telemetry(source_id="sentinel", value=9.0, sequence=99)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    context.blackboard.set_shared("message", sentinel)
    node = _root(
        context,
        _wait_spec(event_filter=None if mode == "wrong-message" else event_filter),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(
        "not-a-message"
        if mode == "wrong-message"
        else telemetry_pb2.Telemetry(source_id="match", value=1.0, sequence=1)
    )
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert context.blackboard.get_shared("message") == sentinel
    assert _created_event_nodes[0].close_calls == 1
    assert _created_event_nodes[0].closed
    if mode == "async-result":
        assert inspect.iscoroutine(coroutines[0])
        assert coroutines[0].cr_frame is None


@pytest.mark.asyncio
async def test_bound_wait_event_times_out_and_stop_before_subscription_creates_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    sentinel = telemetry_pb2.Telemetry(source_id="sentinel", value=9.0, sequence=99)
    timeout_context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    timeout_context.blackboard.set_shared("message", sentinel)
    timeout_node = _root(
        timeout_context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(25)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(timeout_node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    assert await _drive_node(timeout_node) is Status.FAILURE
    assert cast(Any, timeout_node).last_failure_reason == "WAIT_TIMEOUT"
    assert timeout_context.blackboard.get_shared("message") == sentinel
    assert _created_event_nodes[0].close_calls == 1
    assert _created_event_nodes[0].closed

    _created_event_nodes.clear()
    stop_context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    stop_node = _root(
        stop_context,
        _wait_spec(name="StopBeforeSubscribe"),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )
    assert _tick(stop_node) is Status.RUNNING
    stop_node.stop(Status.INVALID)
    assert await stop_context.scope.wait_cleanup(deadline=stop_context.clock() + 1.0)
    assert _created_event_nodes == []
    assert stop_context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_stop_during_wait_ignores_late_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    sentinel = telemetry_pb2.Telemetry(source_id="sentinel", value=9.0, sequence=99)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    context.blackboard.set_shared("message", sentinel)
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    temp_node = _created_event_nodes[0]
    node.stop(Status.INVALID)
    temp_node.emit(telemetry_pb2.Telemetry(source_id="late", value=1.0, sequence=1))
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert context.blackboard.get_shared("message") == sentinel
    assert temp_node.close_calls == 1
    assert temp_node.closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_bound_wait_event_cleanup_timeout_marks_scope_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    _FakeEventNode.next_close_gate = asyncio.Event()
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.02,
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(telemetry_pb2.Telemetry(source_id="match", value=1.0, sequence=1))
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "CLEANUP_TIMEOUT"
    assert context.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
    assert context.blackboard.get_shared("message") == telemetry_pb2.Telemetry(
        source_id="match",
        value=1.0,
        sequence=1,
    )
    assert _created_event_nodes[0].close_calls == 1
    assert not _created_event_nodes[0].closed


@pytest.mark.asyncio
async def test_bound_wait_event_deadline_wins_over_late_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    now = [0.0]

    def matches(
        _message: telemetry_pb2.Telemetry,
        _inputs: Mapping[str, object],
    ) -> bool:
        now[0] = 1.0
        return True

    context = ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        clock=lambda: now[0],
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    context.blackboard.set_shared("message", telemetry_pb2.Telemetry(sequence=99))
    node = _root(
        context,
        _wait_spec(event_filter=matches),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(telemetry_pb2.Telemetry(source_id="late", value=1.0, sequence=1))
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "WAIT_TIMEOUT"
    assert context.blackboard.get_shared("message") == telemetry_pb2.Telemetry(sequence=99)
    assert _created_event_nodes[0].closed


@pytest.mark.asyncio
async def test_bound_wait_event_context_stop_wakes_without_node_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.5,
    )
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    context.request_stop()
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
    assert _created_event_nodes[0].close_calls == 1
    assert _created_event_nodes[0].closed
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "expected_reason"),
    (
        (RuntimeError, "EVENT_OUTPUT_ERROR:RuntimeError"),
        (ActivationClosedError, "DISPATCH_CLOSED"),
    ),
)
async def test_bound_wait_event_output_write_failures_do_not_write(
    error_type: type[Exception],
    expected_reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    sentinel = telemetry_pb2.Telemetry(source_id="sentinel", sequence=99)

    def reject_write(
        _self: PortBindings,
        _name: str,
        _value: object,
        *,
        activation: object = None,
    ) -> bool:
        _ = activation
        raise error_type("write failed")

    monkeypatch.setattr(PortBindings, "write_output", reject_write)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
    )
    context.blackboard.set_shared("message", sentinel)
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(telemetry_pb2.Telemetry(source_id="valid", sequence=1))
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert context.blackboard.get_shared("message") == sentinel
    assert _created_event_nodes[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason", "expected_scope_reason", "expected_close_calls"),
    (
        ("expired", "CLEANUP_TIMEOUT", "CLEANUP_TIMEOUT", 0),
        ("error", "EVENT_CLEANUP_ERROR:RuntimeError", "CLEANUP_FAILED", 1),
        ("cancelled", "EVENT_CLEANUP_ERROR:CancelledError", "CLEANUP_FAILED", 1),
    ),
)
async def test_bound_wait_event_close_failures_mark_cleanup_incomplete(
    mode: str,
    expected_reason: str,
    expected_scope_reason: str,
    expected_close_calls: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(binding_module, "Node", _FakeEventNode)
    context = _context(
        dependencies={"node": SimpleNamespace(session=object())},
        cleanup_timeout_s=0.1,
    )
    if mode == "expired":
        context.scope.set_cleanup_deadline(context.clock() - 0.1)
    elif mode == "error":
        _FakeEventNode.next_close_error = RuntimeError("close failed")
    else:
        _FakeEventNode.next_close_error = asyncio.CancelledError()
    node = _root(
        context,
        _wait_spec(),
        inputs={"wait_timeout_ms": ConstantBinding(500)},
        outputs={"message": OutputBinding("message", shared=True)},
    )

    assert _tick(node) is Status.RUNNING
    await _wait_until(
        lambda: len(_created_event_nodes) == 1 and _created_event_nodes[0].subscription is not None
    )
    _created_event_nodes[0].emit(telemetry_pb2.Telemetry(source_id="valid", sequence=1))
    assert await _drive_node(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert context.scope.cleanup_failure_reason == expected_scope_reason
    assert _created_event_nodes[0].close_calls == expected_close_calls
    assert not _created_event_nodes[0].closed


class _FakePublisher:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.messages: list[telemetry_pb2.Telemetry] = []
        self.publish_calls = 0
        self.close_calls = 0

    def publish(self, message_value: telemetry_pb2.Telemetry) -> None:
        self.publish_calls += 1
        if self.error is not None:
            raise self.error
        captured = telemetry_pb2.Telemetry()
        captured.CopyFrom(message_value)
        self.messages.append(captured)

    async def close(self) -> None:
        self.close_calls += 1


class _FakeEventRuntime:
    def __init__(
        self,
        publisher: _FakePublisher | None = None,
        *,
        error: Exception | None = None,
        on_lookup: Callable[[], None] | None = None,
    ) -> None:
        self.publisher_value = _FakePublisher() if publisher is None else publisher
        self.error = error
        self.on_lookup = on_lookup
        self.calls: list[tuple[str, object]] = []

    def publisher(self, uid: str, message_type: object) -> _FakePublisher:
        self.calls.append((uid, message_type))
        if self.on_lookup is not None:
            self.on_lookup()
        if self.error is not None:
            raise self.error
        return self.publisher_value


def _publish_node(
    context: ExecutionContext,
    *,
    inputs: object = None,
    name: str = "PublishTelemetry",
) -> Behaviour:
    return _root(
        context,
        _publish_spec(name=name, inputs=inputs),
        inputs={
            "source_id": ReferenceBinding("source_id", shared=True),
            "value": ReferenceBinding("value", shared=True),
            "sequence": ReferenceBinding("sequence", shared=True),
        },
    )


def _seed_publish_inputs(context: ExecutionContext, *, sequence: int = 7) -> None:
    context.blackboard.set_shared("source_id", "source-a")
    context.blackboard.set_shared("value", 1.5)
    context.blackboard.set_shared("sequence", sequence)


@pytest.mark.asyncio
async def test_bound_publish_event_builds_once_and_rewrites_only_on_reentry() -> None:
    runtime = _FakeEventRuntime()
    context = _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})
    _seed_publish_inputs(context)
    node = _publish_node(
        context,
        inputs=["source_id", "value", "sequence"],
    )
    assert runtime.calls == []

    assert _tick(node) is Status.SUCCESS
    assert runtime.calls == [(_EVENT_UID, telemetry_pb2.Telemetry)]
    assert runtime.publisher_value.messages == [
        telemetry_pb2.Telemetry(source_id="source-a", value=1.5, sequence=7)
    ]
    assert cast(Any, node).update() is Status.SUCCESS
    assert len(runtime.publisher_value.messages) == 1

    context.blackboard.set_shared("sequence", 8)
    assert _tick(node) is Status.SUCCESS
    assert len(runtime.calls) == 2
    assert runtime.publisher_value.messages[-1] == telemetry_pb2.Telemetry(
        source_id="source-a",
        value=1.5,
        sequence=8,
    )
    assert runtime.publisher_value.close_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value", "reason"),
    (
        (None, None, "INPUT_ERROR:PortMissingError"),
        ("value", "not-a-number", "INPUT_ERROR:PortTypeError"),
        ("sequence", -1, "INPUT_ERROR:PortBindingError"),
    ),
)
async def test_bound_publish_event_bad_inputs_make_zero_publications(
    key: str | None,
    value: object,
    reason: str,
) -> None:
    runtime = _FakeEventRuntime()
    context = _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})
    _seed_publish_inputs(context)
    if key is None:
        context.blackboard.delete_shared("source_id")
    else:
        context.blackboard.set_shared(key, value)
    node = _publish_node(
        context,
        inputs=["source_id", "value", "sequence"],
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == reason
    assert runtime.calls == []
    assert runtime.publisher_value.messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("runtime", "PUBLISH_RUNTIME_ERROR:NodeRuntimeError"),
        ("publish", "PUBLISH_ERROR:RuntimeError"),
    ),
)
async def test_bound_publish_event_failures_do_not_retry(
    mode: str,
    expected_reason: str,
) -> None:
    publisher = _FakePublisher(error=RuntimeError("publish failed") if mode == "publish" else None)
    runtime = _FakeEventRuntime(
        publisher,
        error=NodeRuntimeError("conflict") if mode == "runtime" else None,
    )
    context = _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})
    _seed_publish_inputs(context)
    node = _publish_node(
        context,
        inputs=["source_id", "value", "sequence"],
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == expected_reason
    assert len(runtime.calls) == 1
    assert publisher.publish_calls == (1 if mode == "publish" else 0)


@pytest.mark.asyncio
async def test_bound_publish_event_rechecks_stop_after_runtime_lookup() -> None:
    context_holder: list[ExecutionContext] = []
    runtime = _FakeEventRuntime(
        on_lookup=lambda: context_holder[0].request_stop(),
    )
    context = _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})
    context_holder.append(context)
    _seed_publish_inputs(context)
    node = _publish_node(
        context,
        inputs=["source_id", "value", "sequence"],
    )

    assert _tick(node) is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert len(runtime.calls) == 1
    assert runtime.publisher_value.messages == []


@pytest.mark.asyncio
async def test_bound_publish_event_direct_execute_without_activation_fails() -> None:
    runtime = _FakeEventRuntime()
    context = _context(dependencies={NODE_RUNTIME_DEPENDENCY: runtime})
    _seed_publish_inputs(context)
    node = _publish_node(
        context,
        inputs=["source_id", "value", "sequence"],
    )

    assert cast(Any, node).execute() is Status.FAILURE
    assert cast(Any, node).last_failure_reason == "DISPATCH_CLOSED"
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_bound_publish_event_requires_runtime_dependency() -> None:
    context = _context()
    with pytest.raises(NodeCreationError, match="missing execution dependency"):
        _publish_node(context, inputs=["source_id", "value", "sequence"])

    node_spec = _publish_spec(inputs=["source_id", "value", "sequence"])
    direct_build = NodeBuildContext(
        spec=node_spec,
        execution=context,
        scope=context.scope,
        blackboard=context.blackboard,
        ports=PortBindings(
            node_spec.ports,
            context.blackboard,
            inputs={
                "source_id": ConstantBinding("source-a"),
                "value": ConstantBinding(1.5),
                "sequence": ConstantBinding(1),
            },
        ),
        dependencies={},
        children=(),
    )
    with pytest.raises(TypeError, match="requires a server-scoped node_runtime"):
        node_spec.factory(direct_build)
