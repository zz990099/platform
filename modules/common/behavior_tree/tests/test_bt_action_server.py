"""Composed BtActionServer admission, scheduling, and root lifecycle tests."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import py_trees
import pytest
import zenoh
from py_trees.behaviour import Behaviour
from py_trees.common import Status

import command_platform_behavior_tree.xml as xml_module
from command_platform.examples.v1 import compute_pb2
from command_platform_behavior_tree import (
    BT_NODE_PLUGIN_GROUP,
    NODE_RUNTIME_DEPENDENCY,
    BtActionServer,
    CompletionDisposition,
    EngineAlreadyAttemptedError,
    EngineStoppedError,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeRuntime,
    NodeSpec,
    ParallelAll,
    PluginLoadError,
)
from command_platform_sdk import ActionSpec, Node
from command_platform_sdk.platform.contract.v1 import action_pb2
from tests.support.synchronization import ControllableSleep, ManualClock

pytestmark = pytest.mark.unit

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult] = ActionSpec(
    COMPUTE_METHOD,
    ComputeGoal,
    ComputeFeedback,
    ComputeResult,
)
type GoalCallback = Callable[[ExecutionContext, ComputeGoal], Awaitable[None]]
type LoopCallback = Callable[[ExecutionContext], Awaitable[ComputeFeedback | None]]
type CompletionCallback = Callable[
    [ExecutionContext, CompletionDisposition],
    Awaitable[ComputeResult | None],
]
type SleepCallback = Callable[[float], Awaitable[None]]


@dataclass
class _FakePublisher:
    uid: str
    puts: list[bytes] = field(default_factory=list[bytes])
    undeclared: bool = False

    def put(self, payload: bytes) -> None:
        self.puts.append(bytes(payload))

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("publisher already undeclared")
        self.undeclared = True


@dataclass
class _FakeQueryable:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True


@dataclass(slots=True)
class _DiscoveryEntry:
    name: str
    value: str
    target: object | None = None
    load_error: Exception | None = None
    load_calls: int = 0

    def load(self) -> object:
        self.load_calls += 1
        if self.load_error is not None:
            raise self.load_error
        return self.target


class _FakeSession:
    def __init__(self) -> None:
        self.publishers: list[_FakePublisher] = []
        self.queryables: list[_FakeQueryable] = []

    def is_closed(self) -> bool:
        return False

    def declare_publisher(self, uid: object) -> object:
        publisher = _FakePublisher(str(uid))
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(
        self,
        uid: object,
        _handler: object,
        *,
        complete: bool = False,
    ) -> object:
        assert complete
        queryable = _FakeQueryable(str(uid))
        self.queryables.append(queryable)
        return queryable


@asynccontextmanager
async def _node_harness() -> AsyncGenerator[tuple[Node, _FakeSession], None]:
    fake_session = _FakeSession()
    node = Node("bt-server-tests", cast(zenoh.Session, fake_session))
    try:
        yield node, fake_session
    finally:
        await node.close()


class RecordingSleep(ControllableSleep):
    """Controllable sleep retaining every requested delay for assertions."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock)
        self.calls: asyncio.Queue[float] = asyncio.Queue()

    async def __call__(self, delay: float) -> None:
        self.calls.put_nowait(delay)
        await super().__call__(delay)


class ServerLeaf(Behaviour):
    """Scripted leaf recording setup, ticks, termination, and shutdown."""

    def __init__(
        self,
        statuses: list[Status],
        *,
        on_tick: Callable[[int], None] | None = None,
        tick_error: Exception | None = None,
        on_terminate: Callable[[Status], None] | None = None,
        terminate_error: Exception | None = None,
        shutdown_error: Exception | None = None,
    ) -> None:
        super().__init__("leaf")
        self._statuses = list(statuses)
        self._on_tick = on_tick
        self._tick_error = tick_error
        self._on_terminate = on_terminate
        self._terminate_error = terminate_error
        self._shutdown_error = shutdown_error
        self.setup_count = 0
        self.tick_count = 0
        self.shutdown_count = 0
        self.terminations: list[Status] = []

    def setup(self, **kwargs: int) -> None:
        _ = kwargs
        self.setup_count += 1

    def update(self) -> Status:
        self.tick_count += 1
        if self._on_tick is not None:
            self._on_tick(self.tick_count)
        if self._tick_error is not None:
            raise self._tick_error
        if len(self._statuses) == 1:
            return self._statuses[0]
        return self._statuses.pop(0)

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)
        if self._on_terminate is not None:
            self._on_terminate(new_status)
        if self._terminate_error is not None:
            raise self._terminate_error

    def shutdown(self) -> None:
        self.shutdown_count += 1
        if self._shutdown_error is not None:
            raise self._shutdown_error


class StopExplodingLeaf(Behaviour):
    """Leaf that fails its required stop cleanup after recording one update."""

    def __init__(self, name: str, entered: asyncio.Event) -> None:
        super().__init__(name)
        self._entered = entered
        self.updates = 0
        self.stop_calls = 0
        self.terminations: list[Status] = []

    def update(self) -> Status:
        self.updates += 1
        self._entered.set()
        return Status.RUNNING

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)
        if new_status is Status.INVALID:
            self.stop_calls += 1
            raise RuntimeError(f"{self.name} stop failed")


def _install_tree(
    execution: ExecutionContext,
    statuses: list[Status],
    *,
    on_tick: Callable[[int], None] | None = None,
    tick_error: Exception | None = None,
    on_terminate: Callable[[Status], None] | None = None,
    terminate_error: Exception | None = None,
    shutdown_error: Exception | None = None,
) -> ServerLeaf:
    leaf = ServerLeaf(
        statuses,
        on_tick=on_tick,
        tick_error=tick_error,
        on_terminate=on_terminate,
        terminate_error=terminate_error,
        shutdown_error=shutdown_error,
    )
    root = py_trees.composites.Sequence("root", memory=False, children=[leaf])
    execution.create_engine(lambda _context, _blackboard: root)
    return leaf


def _make_server(
    node: Node,
    *,
    on_goal: GoalCallback,
    on_completion: CompletionCallback,
    on_loop: LoopCallback | None = None,
    max_concurrent_goals: int = 1,
    max_goals: int = 4,
    result_timeout: float = 30.0,
    tick_period_ms: int = 50,
    cleanup_timeout_s: float = 2.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: SleepCallback = asyncio.sleep,
    node_registry: NodeRegistry | None = None,
    bt_plugins: Sequence[str] | None = None,
    dependencies: Mapping[str, object] | None = None,
) -> BtActionServer[ComputeGoal, ComputeFeedback, ComputeResult]:
    return BtActionServer(
        node,
        COMPUTE_SPEC,
        "bt/test",
        on_goal,
        on_completion,
        on_loop=on_loop,
        max_concurrent_goals=max_concurrent_goals,
        max_goals=max_goals,
        result_timeout=result_timeout,
        tick_period_ms=tick_period_ms,
        cleanup_timeout_s=cleanup_timeout_s,
        clock=clock,
        sleep=sleep,
        node_registry=node_registry,
        bt_plugins=bt_plugins,
        dependencies=dependencies,
    )


def _result_payload(result: action_pb2.GoalResult) -> ComputeResult:
    assert result.HasField("result")
    return ComputeResult.FromString(result.result)


@pytest.mark.asyncio
async def test_constructor_validation_and_async_callable_support() -> None:
    """Public parameters and callbacks are validated before registering a server."""

    async def goal_callback(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        return None

    async def completion_callback(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    def sync_callback(_argument: object) -> None:
        return None

    class AsyncGoal:
        async def __call__(self, _execution: ExecutionContext, _goal: ComputeGoal) -> None:
            return None

    class AsyncCompletion:
        async def __call__(
            self,
            _execution: ExecutionContext,
            _disposition: CompletionDisposition,
        ) -> ComputeResult | None:
            return None

    class AsyncLoop:
        async def __call__(self, _execution: ExecutionContext) -> ComputeFeedback | None:
            return None

    async with _node_harness() as (node, _fake_session):
        with pytest.raises(TypeError, match="node"):
            BtActionServer(
                cast(Any, object()),
                COMPUTE_SPEC,
                "bt/test",
                goal_callback,
                completion_callback,
            )
        with pytest.raises(TypeError, match="on_goal"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                cast(Any, sync_callback),
                completion_callback,
            )
        with pytest.raises(TypeError, match="on_goal"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                cast(Any, 3),
                completion_callback,
            )
        with pytest.raises(TypeError, match="on_completion"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                goal_callback,
                cast(Any, sync_callback),
            )
        with pytest.raises(TypeError, match="on_loop"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                goal_callback,
                completion_callback,
                on_loop=cast(Any, sync_callback),
            )
        with pytest.raises(TypeError, match="clock"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                goal_callback,
                completion_callback,
                clock=cast(Any, object()),
            )
        with pytest.raises(TypeError, match="sleep"):
            BtActionServer(
                node,
                COMPUTE_SPEC,
                "bt/test",
                goal_callback,
                completion_callback,
                sleep=cast(Any, sync_callback),
            )
        with pytest.raises(ValueError, match="max_concurrent_goals"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                max_concurrent_goals=0,
            )
        with pytest.raises(TypeError, match="max_concurrent_goals"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                max_concurrent_goals=True,
            )
        with pytest.raises(ValueError, match="max_goals"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                max_concurrent_goals=2,
                max_goals=2,
            )
        with pytest.raises(ValueError, match="result_timeout"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                result_timeout=0.0,
            )
        with pytest.raises(ValueError, match="result_timeout"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                result_timeout=math.inf,
            )
        with pytest.raises(TypeError, match="result_timeout"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                result_timeout=cast(Any, "fast"),
            )
        with pytest.raises(ValueError, match="tick_period_ms"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                tick_period_ms=0,
            )
        with pytest.raises(TypeError, match="tick_period_ms"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                tick_period_ms=cast(Any, False),
            )
        with pytest.raises(ValueError, match="cleanup_timeout_s"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                cleanup_timeout_s=0.0,
            )
        with pytest.raises(ValueError, match="cleanup_timeout_s"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                cleanup_timeout_s=math.nan,
            )
        with pytest.raises(TypeError, match="cleanup_timeout_s"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                cleanup_timeout_s=cast(Any, "slow"),
            )
        with pytest.raises(TypeError, match="node_registry"):
            _make_server(
                node,
                on_goal=goal_callback,
                on_completion=completion_callback,
                node_registry=cast(Any, object()),
            )

        async with BtActionServer(
            node,
            COMPUTE_SPEC,
            "bt/async-callables",
            AsyncGoal(),
            AsyncCompletion(),
            on_loop=AsyncLoop(),
        ) as server:
            assert server.uid == "bt/async-callables"
            assert server.spec is COMPUTE_SPEC
            assert server.tick_period_ms == 50
            assert server.max_concurrent_goals == 1
            assert server.max_goals == 64
            assert server.result_timeout == 3600.0
            assert server.cleanup_timeout_s == 5.0
            assert server.node_registry.frozen
            assert {
                "Sequence",
                "Fallback",
                "IfThenElse",
                "ParallelAll",
                "ParallelAny",
                "RecoveryNode",
                "Inverter",
            } <= server.node_registry.node_ids
            await server.close()
            await server.close()
            assert server.is_closed
        assert server.is_closed


@pytest.mark.asyncio
async def test_servers_discover_plugins_with_independent_registries_and_goals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two servers auto-discover the same installed plugin into isolated registries."""
    xml_path = tmp_path / "plugin.xml"
    xml_path.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main"><PluginLeaf/></BehaviorTree>'
        "</BehaviorTrees>",
        encoding="utf-8",
    )
    registrations = 0
    instances: list[tuple[UUID, int]] = []

    def plugin_factory(build: NodeBuildContext) -> Behaviour:
        token = cast(int, build.execution.blackboard.get("token"))
        instances.append((build.execution.goal_id, token))
        return py_trees.behaviours.Success(name=build.spec.node_id)

    def register_plugin(registry: NodeRegistry) -> None:
        nonlocal registrations
        registrations += 1
        registry.register(
            NodeSpec("PluginLeaf", NodeCategory.ACTION, plugin_factory),
        )

    entry = _DiscoveryEntry(
        "example_nodes",
        "example_plugin:register_nodes",
        target=register_plugin,
    )

    def fake_entry_points(*, group: str) -> tuple[_DiscoveryEntry, ...]:
        assert group == BT_NODE_PLUGIN_GROUP
        return (entry,)

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)

    async def on_goal(execution: ExecutionContext, goal: ComputeGoal) -> None:
        execution.blackboard.set("token", goal.steps)
        await execution.load_behavior_tree(xml_path)

    async def on_completion(
        execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        if disposition is not CompletionDisposition.SUCCEEDED:
            return None
        return ComputeResult(done=cast(int, execution.blackboard.get("token")))

    async with (
        _node_harness() as (first_node, _first_session),
        _node_harness() as (second_node, _second_session),
        _make_server(
            first_node,
            on_goal=on_goal,
            on_completion=on_completion,
        ) as first_server,
        _make_server(
            second_node,
            on_goal=on_goal,
            on_completion=on_completion,
        ) as second_server,
    ):
        assert first_server.node_registry is not second_server.node_registry
        assert first_server.node_registry.node_ids == second_server.node_registry.node_ids
        assert "PluginLeaf" in first_server.node_registry.node_ids
        assert registrations == 2
        assert entry.load_calls == 2
        assert instances == []

        first_id = uuid4()
        second_id = uuid4()
        assert (
            first_server.submit_goal(first_id, ComputeGoal(steps=11)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        assert (
            second_server.submit_goal(second_id, ComputeGoal(steps=22)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        first_result, second_result = await asyncio.gather(
            first_server.wait_for_result(first_id),
            second_server.wait_for_result(second_id),
        )
        assert first_result is not None
        assert second_result is not None
        assert first_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert second_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert _result_payload(first_result) == ComputeResult(done=11)
        assert _result_payload(second_result) == ComputeResult(done=22)
        assert set(instances) == {(first_id, 11), (second_id, 22)}
        assert entry.load_calls == 2


@pytest.mark.asyncio
async def test_server_plugin_selection_preserves_local_registry_and_rejects_bad_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server filtering imports only selected plugins and leaves injected registries untouched."""

    def plugin_factory(build: NodeBuildContext) -> Behaviour:
        return py_trees.behaviours.Success(name=build.spec.node_id)

    def register_selected(registry: NodeRegistry) -> None:
        registry.register(
            NodeSpec("PluginOK", NodeCategory.ACTION, plugin_factory),
        )

    selected = _DiscoveryEntry(
        "selected",
        "selected_plugin:register_nodes",
        target=register_selected,
    )
    broken = _DiscoveryEntry(
        "broken",
        "broken_plugin:register_nodes",
        load_error=ImportError("broken import must stay unloaded"),
    )

    def fake_entry_points(*, group: str) -> tuple[_DiscoveryEntry, ...]:
        assert group == BT_NODE_PLUGIN_GROUP
        return (selected, broken)

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)

    local = NodeRegistry()
    local.register(
        NodeSpec("HostOnly", NodeCategory.ACTION, plugin_factory),
        source="host-test",
    )

    async def on_goal(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        return None

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with _node_harness() as (node, session):
        async with _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            node_registry=local,
            bt_plugins=["selected"],
        ) as server:
            assert {"HostOnly", "PluginOK"} <= server.node_registry.node_ids
            assert not local.frozen
            assert local.node_ids == frozenset({"HostOnly"})
            assert selected.load_calls == 1
            assert broken.load_calls == 0

        async with _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            node_registry=local,
            bt_plugins=[],
        ) as server:
            assert "HostOnly" in server.node_registry.node_ids
            assert "PluginOK" not in server.node_registry.node_ids
            assert not local.frozen
            assert selected.load_calls == 1
            assert broken.load_calls == 0

        publisher_count = len(session.publishers)
        queryable_count = len(session.queryables)
        with pytest.raises(PluginLoadError, match="broken"):
            _make_server(
                node,
                on_goal=on_goal,
                on_completion=on_completion,
                node_registry=local,
                bt_plugins=["broken"],
            )
        assert broken.load_calls == 1
        assert not local.frozen
        assert len(session.publishers) == publisher_count
        assert len(session.queryables) == queryable_count


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ("cancel", "early_decision"))
async def test_parallel_stop_exception_returns_single_cleanup_failed_terminal(
    mode: str,
) -> None:
    """Parallel stop exceptions stop siblings once and yield one ABORTED terminal."""
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    leaves: dict[str, Behaviour] = {}
    completion_calls = 0

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        first = StopExplodingLeaf("A", first_entered)
        second = ServerLeaf(
            [Status.RUNNING],
            on_tick=lambda _tick: second_entered.set(),
        )
        children: list[Behaviour] = [first, second]
        if mode == "early_decision":
            children.append(ServerLeaf([Status.FAILURE]))
        root = ParallelAll("parallel", execution=execution, children=children)
        execution.create_engine(lambda _context, _board: root)
        leaves["A"] = first
        leaves["B"] = second

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        nonlocal completion_calls
        completion_calls += 1
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            tick_period_ms=5,
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        if mode == "cancel":
            await asyncio.wait_for(
                asyncio.gather(first_entered.wait(), second_entered.wait()),
                timeout=1.0,
            )
            assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(
            server.wait_for_result(goal_id),
            timeout=2.0,
        )
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_FAILED"
        assert result.stop_reason == ("USER_CANCEL" if mode == "cancel" else "")
        assert completion_calls == 0
        assert server.unfinished_goal_count == 0
        assert server.goal_count == 1
        first = cast(StopExplodingLeaf, leaves["A"])
        second = cast(ServerLeaf, leaves["B"])
        assert first.stop_calls == 1
        assert first.terminations == [Status.INVALID]
        assert second.terminations == [Status.INVALID]


@pytest.mark.asyncio
async def test_success_maps_feedback_and_completion_result() -> None:
    """A valid run publishes loop feedback, latches success, and shuts down once."""
    clock = ManualClock(0.0)
    sleep = RecordingSleep(clock)
    leaves: dict[UUID, ServerLeaf] = {}
    on_loop_calls = 0
    dispositions: list[CompletionDisposition] = []

    async def on_goal(execution: ExecutionContext, goal: ComputeGoal) -> None:
        assert execution.dependencies["node"] is node
        execution.blackboard.set("steps", goal.steps)
        leaves[execution.goal_id] = _install_tree(
            execution,
            [Status.RUNNING, Status.SUCCESS],
        )

    async def on_loop(execution: ExecutionContext) -> ComputeFeedback | None:
        nonlocal on_loop_calls
        on_loop_calls += 1
        steps = cast(int, execution.blackboard.get("steps"))
        return ComputeFeedback(done=steps + leaves[execution.goal_id].tick_count)

    async def on_completion(
        execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return ComputeResult(done=cast(int, execution.blackboard.get("steps")))

    async with _node_harness() as (node, fake_session):
        async with _make_server(
            node,
            on_goal=on_goal,
            on_loop=on_loop,
            on_completion=on_completion,
            max_goals=4,
            result_timeout=30.0,
            tick_period_ms=50,
            cleanup_timeout_s=2.0,
            clock=clock.now,
            sleep=sleep,
        ) as server:
            goal_id = uuid4()
            reply = server.submit_goal(goal_id, ComputeGoal(steps=3))
            assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
            first_delay = await asyncio.wait_for(sleep.calls.get(), timeout=1.0)
            assert abs(first_delay - 0.05) < 1e-12
            assert server.result_waiter_capacity == 64
            assert server.result_waiter_count == 0
            assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_EXECUTING

            sleep.advance(0.05)
            terminal = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
            assert terminal is not None
            assert terminal.status == action_pb2.GOAL_STATUS_SUCCEEDED
            assert _result_payload(terminal) == ComputeResult(done=3)
            assert dispositions == [CompletionDisposition.SUCCEEDED]
            assert on_loop_calls == 1
            leaf = leaves[goal_id]
            assert leaf.setup_count == 1
            assert leaf.tick_count == 2
            assert leaf.shutdown_count == 1
            assert server.unfinished_goal_count == 0
            assert server.goal_count == 1
            assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED
            assert server.goal_result(goal_id) == terminal
            assert await server.wait_for_result(goal_id) == terminal

            feedback_publisher = next(
                publisher
                for publisher in fake_session.publishers
                if publisher.uid.endswith("/feedback")
            )
            events = [
                action_pb2.FeedbackEvent.FromString(payload) for payload in feedback_publisher.puts
            ]
            assert len(events) == 1
            assert ComputeFeedback.FromString(events[0].payload) == ComputeFeedback(done=4)
        assert server.is_closed


@pytest.mark.asyncio
async def test_server_injects_one_shared_node_runtime_across_goals() -> None:
    """Every Goal receives the same Server-scoped runtime and owning SDK Node."""
    observed: list[tuple[object, object]] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        runtime = execution.dependencies[NODE_RUNTIME_DEPENDENCY]
        assert isinstance(runtime, NodeRuntime)
        observed.append((execution.dependencies["node"], runtime))
        _install_tree(execution, [Status.SUCCESS])

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            max_goals=4,
            result_timeout=30.0,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
        ) as server,
    ):
        for _ in range(2):
            goal_id = uuid4()
            response = server.submit_goal(goal_id, ComputeGoal(steps=1))
            assert response.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
            terminal = await asyncio.wait_for(
                server.wait_for_result(goal_id),
                timeout=1.0,
            )
            assert terminal is not None
            assert terminal.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert len(observed) == 2
        assert observed[0][0] is node
        assert observed[1][0] is node
        assert observed[0][1] is observed[1][1]


@pytest.mark.asyncio
async def test_server_injects_extra_dependencies_as_read_only_context() -> None:
    """Trusted application dependencies are merged without allowing internal overrides."""
    observed: list[object] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        assert execution.dependencies["resource_site_id"] == "site-a"
        with pytest.raises(TypeError):
            cast(Any, execution.dependencies)["resource_site_id"] = "changed"
        observed.append(execution.dependencies["resource_site_id"])
        _install_tree(execution, [Status.SUCCESS])

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            tick_period_ms=5,
            dependencies={"resource_site_id": "site-a"},
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
    assert observed == ["site-a"]


@pytest.mark.asyncio
async def test_server_rejects_invalid_or_reserved_extra_dependencies() -> None:
    """Caller dependencies are validated before a server Action endpoint is created."""

    async def on_goal(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        return None

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with _node_harness() as (node, _fake_session):
        with pytest.raises(TypeError, match="dependencies"):
            _make_server(
                node,
                on_goal=on_goal,
                on_completion=on_completion,
                dependencies=cast(Any, [("resource_site_id", "site-a")]),
            )
        for dependencies in (
            {"node": object()},
            {NODE_RUNTIME_DEPENDENCY: object()},
            {"": "site-a"},
            {"   ": "site-a"},
        ):
            with pytest.raises(ValueError, match="dependency"):
                _make_server(
                    node,
                    on_goal=on_goal,
                    on_completion=on_completion,
                    dependencies=dependencies,
                )


@pytest.mark.asyncio
async def test_capacity_business_rejection_duplicate_and_record_busy() -> None:
    """Business slots and retained SDK records enforce distinct rejection outcomes."""
    gates = {index: asyncio.Event() for index in range(1, 6)}
    started = {index: asyncio.Event() for index in range(1, 6)}

    async def on_goal(execution: ExecutionContext, goal: ComputeGoal) -> None:
        index = goal.steps
        started[index].set()
        await gates[index].wait()
        _install_tree(execution, [Status.SUCCESS])

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            max_concurrent_goals=2,
            max_goals=3,
        ) as server,
    ):
        first, second = uuid4(), uuid4()
        assert (
            server.submit_goal(first, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        assert (
            server.submit_goal(second, ComputeGoal(steps=2)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await asyncio.gather(started[1].wait(), started[2].wait())

        rejected = server.submit_goal(uuid4(), ComputeGoal(steps=3))
        assert rejected.decision == action_pb2.SUBMIT_DECISION_REJECTED
        assert rejected.reason == "REJECTED"
        duplicate = server.submit_goal(second, ComputeGoal(steps=2))
        assert duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert duplicate.reason == "DUPLICATE"
        conflict = server.submit_goal(second, ComputeGoal(steps=20))
        assert conflict.decision == action_pb2.SUBMIT_DECISION_GOAL_CONFLICT

        gates[1].set()
        first_result = await asyncio.wait_for(server.wait_for_result(first), timeout=1.0)
        assert first_result is not None
        assert first_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert server.unfinished_goal_count == 1
        assert server.goal_count == 2

        third = uuid4()
        assert (
            server.submit_goal(third, ComputeGoal(steps=3)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await started[3].wait()
        busy = server.submit_goal(uuid4(), ComputeGoal(steps=4))
        assert busy.decision == action_pb2.SUBMIT_DECISION_BUSY
        assert busy.reason == "CAPACITY_EXHAUSTED"
        assert server.goal_count == 3
        assert server.unfinished_goal_count == 2

        gates[2].set()
        gates[3].set()
        await asyncio.gather(
            server.wait_for_result(second),
            server.wait_for_result(third),
        )
        assert server.unfinished_goal_count == 0
        assert server.goal_count == 3
        later = server.submit_goal(uuid4(), ComputeGoal(steps=5))
        assert later.decision == action_pb2.SUBMIT_DECISION_BUSY
        assert later.reason == "CAPACITY_EXHAUSTED"


@pytest.mark.asyncio
async def test_accepted_cancel_skips_business_and_duplicate_cancel_is_idempotent() -> None:
    """Pre-start cancellation never invokes on_goal and remains single-terminal."""
    goal_started = False

    async def on_goal(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        nonlocal goal_started
        goal_started = True

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        raise AssertionError("accepted-before-execute cancellation must skip on_execute")

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        first_cancel = server.cancel_goal(goal_id)
        assert first_cancel.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert result.stop_reason == "USER_CANCEL"
        late_cancel = server.cancel_goal(goal_id)
        assert late_cancel.decision == action_pb2.CANCEL_DECISION_DENIED
        assert late_cancel.reason == "GOAL_TERMINAL"
        assert not goal_started


@pytest.mark.asyncio
async def test_cancel_during_preparation_wakes_and_rejects_late_engine_creation() -> None:
    """Preparation cancellation wins, late construction is discarded, and repeat cancel is safe."""
    started = asyncio.Event()
    late_construction_rejected = asyncio.Event()
    leaves: list[ServerLeaf] = []
    dispositions: list[CompletionDisposition] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            try:
                leaves.append(_install_tree(execution, [Status.SUCCESS]))
            except EngineStoppedError:
                late_construction_rejected.set()

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await started.wait()
        accepted = server.cancel_goal(goal_id)
        assert accepted.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        repeated = server.cancel_goal(goal_id)
        assert repeated.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        assert repeated.reason == "ALREADY_CANCELING"
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert result.stop_reason == "USER_CANCEL"
        assert late_construction_rejected.is_set()
        assert leaves == []
        assert dispositions == [CompletionDisposition.CANCELED]


@pytest.mark.asyncio
async def test_xml_load_cancel_is_terminal_and_other_goal_is_unaffected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Root cancellation during XML loading discards its plan while another Goal succeeds."""
    blocked_path = tmp_path / "blocked.xml"
    valid_path = tmp_path / "valid.xml"
    xml_text = (
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>'
    )
    blocked_path.write_text(xml_text, encoding="utf-8")
    valid_path.write_text(xml_text, encoding="utf-8")
    registry = NodeRegistry()
    factory_calls = 0

    def leaf_factory(_build: NodeBuildContext) -> Behaviour:
        nonlocal factory_calls
        factory_calls += 1
        return py_trees.behaviours.Success("leaf")

    registry.register(
        NodeSpec("Leaf", NodeCategory.ACTION, leaf_factory),
        source="server-xml-test",
    )
    real_loader = xml_module.load_behavior_tree_plan
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def delayed_loader(
        path_value: object,
        registry_value: NodeRegistry,
    ) -> object:
        if Path(cast(Any, path_value)) == blocked_path:
            started.set()
            try:
                if not release.wait(3.0):
                    raise RuntimeError("server XML loader test barrier timed out")
            finally:
                finished.set()
        return real_loader(cast(Any, path_value), registry_value)

    monkeypatch.setattr(xml_module, "load_behavior_tree_plan", delayed_loader)

    async def on_goal(execution: ExecutionContext, goal: ComputeGoal) -> None:
        path = blocked_path if goal.steps == 1 else valid_path
        await execution.load_behavior_tree(path)

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=2) if disposition is CompletionDisposition.SUCCEEDED else None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            max_concurrent_goals=2,
            max_goals=4,
            node_registry=registry,
        ) as server,
    ):
        canceled_id = uuid4()
        succeeded_id = uuid4()
        assert (
            server.submit_goal(canceled_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        assert await asyncio.to_thread(started.wait, 2.0)
        assert (
            server.submit_goal(succeeded_id, ComputeGoal(steps=2)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        succeeded = await asyncio.wait_for(
            server.wait_for_result(succeeded_id),
            timeout=2.0,
        )
        assert succeeded is not None
        assert succeeded.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert _result_payload(succeeded) == ComputeResult(done=2)

        assert server.cancel_goal(canceled_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        canceled = await asyncio.wait_for(
            server.wait_for_result(canceled_id),
            timeout=2.0,
        )
        assert canceled is not None
        assert canceled.status == action_pb2.GOAL_STATUS_CANCELED
        assert canceled.stop_reason == "USER_CANCEL"
        release.set()
        assert await asyncio.to_thread(finished.wait, 2.0)
        assert factory_calls == 1
        assert server.unfinished_goal_count == 0
        assert server.goal_status(canceled_id) == action_pb2.GOAL_STATUS_CANCELED
        assert server.goal_status(succeeded_id) == action_pb2.GOAL_STATUS_SUCCEEDED


@pytest.mark.asyncio
async def test_cancel_wakes_running_goal_without_waiting_for_tick_deadline() -> None:
    """Cancellation wakes a Goal waiting on a far-off tick deadline and prevents new ticks."""
    clock = ManualClock(0.0)
    sleep = RecordingSleep(clock)
    leaves: dict[UUID, ServerLeaf] = {}
    dispositions: list[CompletionDisposition] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaves[execution.goal_id] = _install_tree(execution, [Status.RUNNING])

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            tick_period_ms=5000,
            clock=clock.now,
            sleep=sleep,
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        delay = await asyncio.wait_for(sleep.calls.get(), timeout=1.0)
        assert abs(delay - 5.0) < 1e-12
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert leaves[goal_id].tick_count == 1
        assert dispositions == [CompletionDisposition.CANCELED]


@pytest.mark.asyncio
async def test_cancel_wakes_blocked_on_loop_hook_and_stops_future_ticks() -> None:
    """A suspended on_loop hook does not prevent cancellation or add another tick."""
    loop_started = asyncio.Event()
    leaf_holder: list[ServerLeaf] = []
    loop_calls = 0

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaf_holder.append(_install_tree(execution, [Status.RUNNING]))

    async def on_loop(_execution: ExecutionContext) -> ComputeFeedback | None:
        nonlocal loop_calls
        loop_calls += 1
        loop_started.set()
        await asyncio.Event().wait()
        return None

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_loop=on_loop,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(loop_started.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert loop_calls == 1
        assert leaf_holder[0].tick_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("period_ms", "expected_delay"),
    ((50, 0.05), (10, 0.01)),
)
async def test_tick_period_and_skipped_deadlines(
    period_ms: int,
    expected_delay: float,
) -> None:
    """Configured periods wait monotonically and slow ticks skip overdue periods."""
    clock = ManualClock(0.0)
    sleep = RecordingSleep(clock)
    tick_count = 0

    def advance_clock_once(_tick: int) -> None:
        nonlocal tick_count
        tick_count += 1
        if tick_count == 1:
            clock.advance(expected_delay * 2.4)

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(
            execution,
            [Status.RUNNING, Status.SUCCESS],
            on_tick=advance_clock_once,
        )

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
            tick_period_ms=period_ms,
            clock=clock.now,
            sleep=sleep,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        delay = await asyncio.wait_for(sleep.calls.get(), timeout=1.0)
        assert abs(delay - expected_delay * 0.6) < 1e-12
        sleep.advance(delay)
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED


@pytest.mark.asyncio
async def test_concurrent_goals_make_independent_progress_around_hanging_hook() -> None:
    """A blocked on_loop hook in one Goal does not block another Goal's ticks or result."""
    clock = ManualClock(0.0)
    sleep = RecordingSleep(clock)
    blocked_goal_id: list[UUID] = []
    hook_entered = asyncio.Event()
    leaves: dict[UUID, ServerLeaf] = {}

    async def on_goal(execution: ExecutionContext, goal: ComputeGoal) -> None:
        leaves[execution.goal_id] = _install_tree(
            execution,
            [Status.RUNNING, Status.SUCCESS],
        )
        if goal.steps == 1:
            blocked_goal_id.append(execution.goal_id)

    async def on_loop(execution: ExecutionContext) -> ComputeFeedback | None:
        if execution.goal_id in blocked_goal_id:
            hook_entered.set()
            await asyncio.Event().wait()
        return None

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_loop=on_loop,
            on_completion=on_completion,
            max_concurrent_goals=2,
            max_goals=4,
            clock=clock.now,
            sleep=sleep,
        ) as server,
    ):
        blocked_id, progressing_id = uuid4(), uuid4()
        assert (
            server.submit_goal(blocked_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        assert (
            server.submit_goal(progressing_id, ComputeGoal(steps=2)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        await asyncio.wait_for(hook_entered.wait(), timeout=1.0)
        delay = await asyncio.wait_for(sleep.calls.get(), timeout=1.0)
        assert abs(delay - 0.05) < 1e-12
        sleep.advance(0.05)
        progressing_result = await asyncio.wait_for(
            server.wait_for_result(progressing_id),
            timeout=1.0,
        )
        assert progressing_result is not None
        assert progressing_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert server.goal_status(blocked_id) == action_pb2.GOAL_STATUS_EXECUTING
        assert server.unfinished_goal_count == 1

        assert server.cancel_goal(blocked_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        blocked_result = await asyncio.wait_for(
            server.wait_for_result(blocked_id),
            timeout=1.0,
        )
        assert blocked_result is not None
        assert blocked_result.status == action_pb2.GOAL_STATUS_CANCELED


@pytest.mark.asyncio
async def test_preparation_and_loop_failures_map_to_aborted_with_business_result() -> None:
    """Goal preparation and feedback mapping failures clean up and run completion as failed."""
    completion_calls: list[CompletionDisposition] = []

    async def failing_goal(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        raise RuntimeError("prepare failed")

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        completion_calls.append(disposition)
        return ComputeResult(done=7)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=failing_goal,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "EXECUTION_ERROR"
        assert _result_payload(result) == ComputeResult(done=7)
        assert completion_calls == [CompletionDisposition.FAILED]

    loop_dispositions: list[CompletionDisposition] = []
    leaf_holder: list[ServerLeaf] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaf_holder.append(_install_tree(execution, [Status.RUNNING]))

    async def failing_loop(_execution: ExecutionContext) -> ComputeFeedback | None:
        raise RuntimeError("feedback failed")

    async def loop_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        loop_dispositions.append(disposition)
        return ComputeResult(done=8)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_loop=failing_loop,
            on_completion=loop_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert _result_payload(result) == ComputeResult(done=8)
        assert loop_dispositions == [CompletionDisposition.FAILED]
        assert leaf_holder[0].tick_count == 1
        assert Status.INVALID in leaf_holder[0].terminations
        assert leaf_holder[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_missing_engine_and_invalid_feedback_or_result_abort() -> None:
    """Missing engine, wrong feedback type, and wrong completion result cannot succeed."""

    async def no_engine(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        return None

    async def failed_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=no_engine,
            on_completion=failed_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED

    async def install_running(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.RUNNING])

    async def wrong_feedback(_execution: ExecutionContext) -> ComputeFeedback | None:
        return cast(Any, ComputeResult(done=1))

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_running,
            on_loop=wrong_feedback,
            on_completion=failed_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def wrong_result(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return cast(Any, ComputeFeedback(done=1))

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=wrong_result,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert not result.HasField("result")


@pytest.mark.asyncio
async def test_on_goal_cannot_swallow_duplicate_construction() -> None:
    """Swallowing a second create_engine call still makes the root Goal fail."""
    leaf_holder: list[ServerLeaf] = []
    dispositions: list[CompletionDisposition] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaf = _install_tree(execution, [Status.SUCCESS])
        leaf_holder.append(leaf)
        with suppress(EngineAlreadyAttemptedError):
            execution.create_engine(
                lambda _context, _blackboard: py_trees.behaviours.Success(name="duplicate")
            )

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return ComputeResult(done=6)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert _result_payload(result) == ComputeResult(done=6)
        assert dispositions == [CompletionDisposition.FAILED]
        assert leaf_holder[0].setup_count == 1
        assert leaf_holder[0].tick_count == 0
        assert leaf_holder[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_tree_failure_and_completion_exception_abort_but_cancel_wins() -> None:
    """Tree/completion failures abort normally and cannot overwrite accepted cancellation."""

    async def install_failure(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.FAILURE])

    async def valid_result(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=4)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_failure,
            on_completion=valid_result,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert _result_payload(result) == ComputeResult(done=4)

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def completion_raises(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        raise RuntimeError("completion failed")

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=completion_raises,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED

    completion_started = asyncio.Event()
    release_completion = asyncio.Event()

    async def install_running(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.RUNNING])

    async def completion_raises_on_cancel(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        assert disposition is CompletionDisposition.CANCELED
        completion_started.set()
        await release_completion.wait()
        raise RuntimeError("must not override cancellation")

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_running,
            on_completion=completion_raises_on_cancel,
            cleanup_timeout_s=42.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        while server.goal_status(goal_id) == action_pb2.GOAL_STATUS_ACCEPTED:
            await asyncio.sleep(0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        await asyncio.wait_for(completion_started.wait(), timeout=1.0)
        release_completion.set()
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert result.stop_reason == "USER_CANCEL"


@pytest.mark.asyncio
async def test_tick_and_cleanup_failures_abort_even_when_cancel_was_accepted() -> None:
    """Tick errors abort normally; a failing engine stop marks necessary cleanup failed."""
    dispositions: list[CompletionDisposition] = []
    leaf_holder: list[ServerLeaf] = []

    async def install_tick_failure(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaf_holder.append(
            _install_tree(
                execution,
                [Status.SUCCESS],
                tick_error=RuntimeError("tick exploded"),
            )
        )

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return ComputeResult(done=9)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_tick_failure,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "EXECUTION_ERROR"
        assert _result_payload(result) == ComputeResult(done=9)
        assert dispositions == [CompletionDisposition.FAILED]
        assert leaf_holder[0].tick_count == 1
        assert leaf_holder[0].setup_count == 1
        assert leaf_holder[0].shutdown_count == 1

    completed_tick = asyncio.Event()
    stop_failure_leaf: list[ServerLeaf] = []

    async def install_stop_failure(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        stop_failure_leaf.append(
            _install_tree(
                execution,
                [Status.RUNNING],
                on_tick=lambda _tick: completed_tick.set(),
                terminate_error=RuntimeError("terminate failed"),
            )
        )

    completion_called = False

    async def map_stop_failure(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        nonlocal completion_called
        completion_called = True
        return ComputeResult(done=11)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_stop_failure,
            on_completion=map_stop_failure,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(completed_tick.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_FAILED"
        assert result.stop_reason == "USER_CANCEL"
        assert not result.HasField("result")
        assert not completion_called
        assert stop_failure_leaf[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_internal_scope_stop_aborts_without_sdk_stop_fact() -> None:
    """Stopping only the execution scope is a failure, not an accepted user cancellation."""
    dispositions: list[CompletionDisposition] = []
    leaves: list[ServerLeaf] = []

    async def on_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaves.append(_install_tree(execution, [Status.RUNNING]))

    async def on_loop(execution: ExecutionContext) -> ComputeFeedback | None:
        execution.request_stop()
        return None

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        dispositions.append(disposition)
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=on_goal,
            on_loop=on_loop,
            on_completion=on_completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "EXECUTION_ERROR"
        assert result.stop_reason == ""
        assert dispositions == [CompletionDisposition.FAILED]
        assert leaves[0].tick_count == 1


@pytest.mark.asyncio
async def test_completion_none_or_self_cancel_aborts() -> None:
    """Missing business result and a canceled completion task cannot report success."""

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def returns_none(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=returns_none,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert not result.HasField("result")

    async def self_cancels(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        raise asyncio.CancelledError

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=self_cancels,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED


@pytest.mark.asyncio
async def test_cancel_during_completion_overrides_candidate_success() -> None:
    """A stop accepted while completion is running wins at the final sync decision."""
    completion_started = asyncio.Event()
    release_completion = asyncio.Event()

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def slow_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        completion_started.set()
        await release_completion.wait()
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=slow_completion,
            cleanup_timeout_s=42.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(completion_started.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        release_completion.set()
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED


@pytest.mark.asyncio
async def test_natural_terminal_rejects_late_cancel() -> None:
    """A late cancel after terminal publication is denied and preserves success."""

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=completion,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        denied = server.cancel_goal(goal_id)
        assert denied.decision == action_pb2.CANCEL_DECISION_DENIED
        assert denied.reason == "GOAL_TERMINAL"
        assert server.goal_status(goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED
        assert server.goal_result(goal_id) == result


@pytest.mark.asyncio
async def test_uncooperative_completion_hits_cleanup_timeout_and_retains_task() -> None:
    """A hook that ignores cancellation triggers ABORTED and remains strongly retained."""
    completion_started = asyncio.Event()
    release = asyncio.Event()
    cancellation_count = 0

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def uncooperative_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        nonlocal cancellation_count
        completion_started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellation_count += 1
        return ComputeResult(done=1)

    async with _node_harness() as (node, fake_session):
        _ = fake_session
        async with _make_server(
            node,
            on_goal=install_success,
            on_completion=uncooperative_completion,
            cleanup_timeout_s=0.01,
        ) as server:
            goal_id = uuid4()
            server.submit_goal(goal_id, ComputeGoal(steps=1))
            await asyncio.wait_for(completion_started.wait(), timeout=1.0)
            result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
            assert result is not None
            assert result.status == action_pb2.GOAL_STATUS_ABORTED
            assert result.reason == "CLEANUP_TIMEOUT"
            assert cancellation_count >= 1
            assert len(server._retained_tasks) == 1  # pyright: ignore[reportPrivateUsage]
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert len(server._retained_tasks) == 0  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_uncooperative_preparation_timeout_skips_completion_and_retains_task() -> None:
    """Preparation cleanup timeout aborts and skips completion when the first budget expires."""
    preparation_started = asyncio.Event()
    preparation_canceled = asyncio.Event()
    release = asyncio.Event()
    completion_called = False

    async def uncooperative_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _ = execution
        preparation_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            preparation_canceled.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        nonlocal completion_called
        completion_called = True
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=uncooperative_goal,
            on_completion=completion,
            cleanup_timeout_s=0.01,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(preparation_started.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_TIMEOUT"
        assert result.stop_reason == "USER_CANCEL"
        assert preparation_canceled.is_set()
        assert not completion_called
        assert len(server._retained_tasks) == 1  # pyright: ignore[reportPrivateUsage]
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(server._retained_tasks) == 0  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_prepare_self_cancel_shuts_down_constructed_tree_without_ticking() -> None:
    """Issue #74: a preparation hook's own cancellation still releases its built tree."""
    leaves: list[ServerLeaf] = []
    dispositions: list[CompletionDisposition] = []

    async def self_cancelling_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaves.append(_install_tree(execution, [Status.SUCCESS]))
        raise asyncio.CancelledError

    async def on_completion(
        _execution: ExecutionContext,
        disposition: CompletionDisposition,
    ) -> ComputeResult:
        dispositions.append(disposition)
        return ComputeResult(done=1)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=self_cancelling_goal,
            on_completion=on_completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        assert (
            server.submit_goal(goal_id, ComputeGoal(steps=1)).decision
            == action_pb2.SUBMIT_DECISION_ACCEPTED
        )
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "EXECUTION_ERROR"
        assert result.stop_reason == ""
        assert _result_payload(result) == ComputeResult(done=1)
        assert dispositions == [CompletionDisposition.FAILED]
        assert leaves[0].setup_count == 1
        assert leaves[0].tick_count == 0
        assert leaves[0].shutdown_count == 1

        retained = server.goal_result(goal_id)
        denied = server.cancel_goal(goal_id)
        assert denied.decision == action_pb2.CANCEL_DECISION_DENIED
        assert denied.reason == "GOAL_TERMINAL"
        assert server.goal_result(goal_id) == retained


@pytest.mark.asyncio
async def test_outer_execution_cancellation_shuts_down_owned_engine_once() -> None:
    """Issue #74: direct cancellation before engine handoff still releases setup resources."""
    prepared = asyncio.Event()
    leaves: list[ServerLeaf] = []

    async def blocked_goal(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaves.append(_install_tree(execution, [Status.SUCCESS]))
        prepared.set()
        await asyncio.Event().wait()

    async def noop_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=blocked_goal,
            on_completion=noop_completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        fake_goal_context = SimpleNamespace(
            goal_id=goal_id,
            goal=ComputeGoal(steps=1),
            stop_requested=False,
            stop_requested_at=None,
            stop_reason="",
        )
        execution_task = asyncio.create_task(
            server._execute_goal(  # pyright: ignore[reportPrivateUsage]
                cast(Any, fake_goal_context)
            )
        )
        await asyncio.wait_for(prepared.wait(), timeout=1.0)
        execution_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution_task
        await asyncio.sleep(0)
        assert leaves[0].setup_count == 1
        assert leaves[0].tick_count == 0
        assert leaves[0].shutdown_count == 1
        assert server._executions == {}  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_required_cleanup_exception_aborts_natural_success() -> None:
    """Issue #74: an exception from a required cleanup task cannot report SUCCEEDED."""
    leaves: list[ServerLeaf] = []
    cleanup_started = asyncio.Event()

    async def failing_cleanup() -> None:
        cleanup_started.set()
        await asyncio.sleep(0)
        raise RuntimeError("required cleanup failed")

    async def prepare_cleanup(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        leaves.append(_install_tree(execution, [Status.SUCCESS]))
        operation = execution.scope.open_operation(label="required-cleanup")
        operation.spawn_cleanup(failing_cleanup())

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=2)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=prepare_cleanup,
            on_completion=completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_FAILED"
        assert result.stop_reason == ""
        assert not result.HasField("result")
        assert cleanup_started.is_set()
        assert leaves[0].tick_count == 1
        assert leaves[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_terminate_cleanup_exception_aborts_cancel_and_preserves_stop_reason() -> None:
    """Issue #74: required cleanup failure overrides cancellation without losing USER_CANCEL."""
    ticked = asyncio.Event()
    leaf_holder: list[ServerLeaf] = []

    async def failing_cleanup() -> None:
        await asyncio.sleep(0)
        raise RuntimeError("terminate cleanup failed")

    async def install_cleanup_on_terminate(
        execution: ExecutionContext,
        _goal: ComputeGoal,
    ) -> None:
        operation = execution.scope.open_operation(label="terminate-cleanup")

        def register_cleanup(new_status: Status) -> None:
            if new_status is Status.INVALID:
                operation.spawn_cleanup(failing_cleanup())

        leaf_holder.append(
            _install_tree(
                execution,
                [Status.RUNNING],
                on_tick=lambda _tick: ticked.set(),
                on_terminate=register_cleanup,
            )
        )

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=3)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_cleanup_on_terminate,
            on_completion=completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(ticked.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_FAILED"
        assert result.stop_reason == "USER_CANCEL"
        assert not result.HasField("result")
        assert leaf_holder[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_shutdown_failure_closes_all_nodes_and_aborts() -> None:
    """Issue #74: every node shutdown is attempted; any failure aborts the root."""
    leaves: list[ServerLeaf] = []

    async def install_failing_shutdown(
        execution: ExecutionContext,
        _goal: ComputeGoal,
    ) -> None:
        first = ServerLeaf([Status.SUCCESS])
        second = ServerLeaf(
            [Status.SUCCESS],
            shutdown_error=RuntimeError("node shutdown failed"),
        )
        leaves.extend((first, second))
        root = py_trees.composites.Sequence(
            "root",
            memory=False,
            children=[first, second],
        )
        execution.create_engine(lambda _context, _blackboard: root)

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=4)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_failing_shutdown,
            on_completion=completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_FAILED"
        assert result.stop_reason == ""
        assert _result_payload(result) == ComputeResult(done=4)
        assert [leaf.shutdown_count for leaf in leaves] == [1, 1]
        assert [leaf.tick_count for leaf in leaves] == [1, 1]


@pytest.mark.asyncio
async def test_completion_finishing_after_deadline_aborts_success_and_cancel() -> None:
    """Issue #74: task completion time, not waiter resume time, decides deadline compliance."""
    success_clock = ManualClock(0.0)

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(execution, [Status.SUCCESS])

    async def late_completion_success(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        success_clock.advance(3.0)
        return ComputeResult(done=5)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=late_completion_success,
            cleanup_timeout_s=2.0,
            clock=success_clock.now,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_TIMEOUT"
        assert result.stop_reason == ""
        assert not result.HasField("result")

    cancel_clock = ManualClock(0.0)
    ticked = asyncio.Event()

    async def install_running(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        _install_tree(
            execution,
            [Status.RUNNING],
            on_tick=lambda _tick: ticked.set(),
        )

    async def late_completion_cancel(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        cancel_clock.advance(3.0)
        return ComputeResult(done=6)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_running,
            on_completion=late_completion_cancel,
            cleanup_timeout_s=2.0,
            clock=cancel_clock.now,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(ticked.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_ABORTED
        assert result.reason == "CLEANUP_TIMEOUT"
        assert result.stop_reason == "USER_CANCEL"
        assert not result.HasField("result")


@pytest.mark.asyncio
async def test_normal_success_and_cancel_controls_remain_unchanged() -> None:
    """Issue #74 controls: ordinary success and prompt user cancellation keep their outcomes."""
    success_leaves: list[ServerLeaf] = []

    async def install_success(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        success_leaves.append(_install_tree(execution, [Status.SUCCESS]))

    async def completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=7)

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_success,
            on_completion=completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert _result_payload(result) == ComputeResult(done=7)
        assert success_leaves[0].shutdown_count == 1

    cancel_ticked = asyncio.Event()
    cancel_leaves: list[ServerLeaf] = []

    async def install_running(execution: ExecutionContext, _goal: ComputeGoal) -> None:
        cancel_leaves.append(
            _install_tree(
                execution,
                [Status.RUNNING],
                on_tick=lambda _tick: cancel_ticked.set(),
            )
        )

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=install_running,
            on_completion=completion,
            cleanup_timeout_s=2.0,
        ) as server,
    ):
        goal_id = uuid4()
        server.submit_goal(goal_id, ComputeGoal(steps=1))
        await asyncio.wait_for(cancel_ticked.wait(), timeout=1.0)
        assert server.cancel_goal(goal_id).decision == action_pb2.CANCEL_DECISION_ACCEPTED
        result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=1.0)
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert result.reason == "USER_CANCEL"
        assert result.stop_reason == "USER_CANCEL"
        assert cancel_leaves[0].shutdown_count == 1


@pytest.mark.asyncio
async def test_wait_helpers_cover_already_completed_and_expired_boundaries() -> None:
    """Boundary helpers handle pre-stopped scopes, completed tasks, and expired deadlines."""

    async def noop_goal(_execution: ExecutionContext, _goal: ComputeGoal) -> None:
        return None

    async def noop_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult | None:
        return None

    async with (
        _node_harness() as (node, _fake_session),
        _make_server(
            node,
            on_goal=noop_goal,
            on_completion=noop_completion,
        ) as server,
    ):
        execution = ExecutionContext(
            goal_id=uuid4(),
            loop=asyncio.get_running_loop(),
        )
        fake_goal_context = cast(Any, SimpleNamespace(stop_requested=False))
        completed_task = asyncio.create_task(asyncio.sleep(0))
        await completed_task
        assert (
            await server._wait_for_task_or_stop(  # pyright: ignore[reportPrivateUsage]
                completed_task,
                execution,
                fake_goal_context,
            )
            is False
        )
        execution.request_stop()
        assert (
            await server._wait_for_task_or_stop(  # pyright: ignore[reportPrivateUsage]
                completed_task,
                execution,
                fake_goal_context,
            )
            is True
        )

        active_execution = ExecutionContext(
            goal_id=uuid4(),
            loop=asyncio.get_running_loop(),
        )
        assert (
            await server._wait_until_or_stop(  # pyright: ignore[reportPrivateUsage]
                time.monotonic() - 1.0,
                active_execution,
                fake_goal_context,
            )
            is False
        )
        active_execution.request_stop()
        assert (
            await server._wait_until_or_stop(  # pyright: ignore[reportPrivateUsage]
                time.monotonic() + 1.0,
                active_execution,
                fake_goal_context,
            )
            is True
        )
