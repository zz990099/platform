"""Issue #84 regressions for branch handoff, stop isolation, and scope release."""

from __future__ import annotations

# White-box assertions inspect the internal Scope tree and reuse test-only hooks.
# pyright: reportPrivateUsage=false
import asyncio
import uuid
from collections.abc import Callable
from collections.abc import Sequence as SequenceCollection
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree import (
    Activation,
    ActivationClosedError,
    BehaviorTreeEngine,
    DispatchClosedError,
    ExecutionContext,
    Fallback,
    IfThenElse,
    Inverter,
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
    Operation,
    ParallelAll,
    ParallelAny,
    RecoveryNode,
    Scope,
    ScopeState,
    Sequence,
    register_control_nodes,
)
from tests.support.synchronization import ManualClock

pytestmark = pytest.mark.unit


def _new_context(
    *,
    clock: Callable[[], float] | None = None,
    cleanup_timeout_s: float = 5.0,
) -> ExecutionContext:
    kwargs: dict[str, object] = {
        "goal_id": uuid.uuid4(),
        "loop": asyncio.get_running_loop(),
        "cleanup_timeout_s": cleanup_timeout_s,
    }
    if clock is not None:
        kwargs["clock"] = clock
    return ExecutionContext(**cast(Any, kwargs))


def _scope_tree_size(scope: Scope) -> int:
    with scope._lock:
        return len(scope._subtree_locked())


def _drive(engine: BehaviorTreeEngine, *, limit: int = 100) -> Status:
    for _ in range(limit):
        status = engine.tick()
        if status in (Status.SUCCESS, Status.FAILURE):
            return status
    raise AssertionError(f"engine did not terminate in {limit} ticks")


class _StatusLeaf(Behaviour):
    """Immediate leaf that exposes initialization and tick counts."""

    def __init__(self, name: str, status: Status) -> None:
        super().__init__(name)
        self._status = status
        self.initializations = 0
        self.ticks = 0
        self.terminations: list[Status] = []

    def initialise(self) -> None:
        super().initialise()
        self.initializations += 1

    def update(self) -> Status:
        self.ticks += 1
        return self._status

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)


class _InlineScopeLeaf(Behaviour):
    """Leaf that owns an operation directly on the current control branch scope."""

    def __init__(
        self,
        name: str,
        context: ExecutionContext,
        plans: SequenceCollection[SequenceCollection[Status]],
        *,
        cleanup_deferred: bool = True,
        cleanup_fails: bool = False,
        explode_on_stop: bool = False,
    ) -> None:
        super().__init__(name)
        normalized = tuple(tuple(plan) for plan in plans)
        if not normalized or any(not plan for plan in normalized):
            raise ValueError("plans must contain non-empty status sequences")
        self._context = context
        self._plans = normalized
        self.cleanup_deferred = cleanup_deferred
        self._cleanup_fails = cleanup_fails
        self._explode_on_stop = explode_on_stop
        self.cleanup_started = asyncio.Event()
        self.cleanup_release = asyncio.Event()
        self.cleanup_done = asyncio.Event()
        self.initializations = 0
        self.ticks = 0
        self.stop_count = 0
        self.cleanup_scheduled_count = 0
        self.terminations: list[Status] = []
        self.scopes: list[Scope] = []
        self.tick_scopes: list[Scope] = []
        self.activations: list[Activation] = []
        self.operations: list[Operation] = []
        self._plan: tuple[Status, ...] = normalized[0]
        self._tick_index = 0
        self._operation: Operation | None = None
        self._cleanup_scheduled = False

    def initialise(self) -> None:
        super().initialise()
        plan_index = min(self.initializations, len(self._plans) - 1)
        self.initializations += 1
        self._plan = self._plans[plan_index]
        self._tick_index = 0
        self._operation = None
        self._cleanup_scheduled = False

    def update(self) -> Status:
        current_scope = self._context.current_scope
        self.tick_scopes.append(current_scope)
        if self._operation is None:
            self.scopes.append(current_scope)
            operation = current_scope.open_operation(label=f"inline:{self.name}")
            self._operation = operation
            self.operations.append(operation)
            self.activations.append(operation.activation)
        status = self._plan[min(self._tick_index, len(self._plan) - 1)]
        self._tick_index += 1
        self.ticks += 1
        return status

    async def _cleanup(self) -> None:
        self.cleanup_started.set()
        try:
            await self.cleanup_release.wait()
            if self._cleanup_fails:
                raise RuntimeError("cleanup failed")
        finally:
            self.cleanup_done.set()

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)
        if new_status is Status.INVALID:
            self.stop_count += 1
        if self._operation is not None and self.cleanup_deferred and not self._cleanup_scheduled:
            self._cleanup_scheduled = True
            self.cleanup_scheduled_count += 1
            self._operation.spawn_cleanup(self._cleanup())
        if self._explode_on_stop and new_status is Status.INVALID:
            raise RuntimeError(f"{self.name} stop failed")


def _success_leaf(name: str = "success") -> _StatusLeaf:
    return _StatusLeaf(name, Status.SUCCESS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    (
        "sequence",
        "fallback",
        "if_then_else",
        "inverter",
        "recovery",
    ),
)
async def test_control_handoffs_reuse_and_wait_for_original_branch_scope(
    kind: str,
) -> None:
    """Multi-tick branches reuse one scope and do not pass through pending cleanup."""
    context = _new_context()
    secondary = _success_leaf("secondary")
    if kind == "sequence":
        subject = _InlineScopeLeaf(
            "subject",
            context,
            ((Status.RUNNING, Status.SUCCESS),),
        )
        root: Behaviour = Sequence("root", execution=context, children=[subject, secondary])
        expected = Status.SUCCESS
        subject_activations = 1
        secondary_initializations = 1
    elif kind == "fallback":
        subject = _InlineScopeLeaf(
            "subject",
            context,
            ((Status.RUNNING, Status.FAILURE),),
        )
        root = Fallback("root", execution=context, children=[subject, secondary])
        expected = Status.SUCCESS
        subject_activations = 1
        secondary_initializations = 1
    elif kind == "if_then_else":
        subject = _InlineScopeLeaf(
            "subject",
            context,
            ((Status.RUNNING, Status.SUCCESS),),
        )
        root = IfThenElse(
            "root",
            execution=context,
            condition=True,
            then_child=subject,
            else_child=secondary,
        )
        expected = Status.SUCCESS
        subject_activations = 1
        secondary_initializations = 0
    elif kind == "inverter":
        subject = _InlineScopeLeaf(
            "subject",
            context,
            ((Status.RUNNING, Status.SUCCESS),),
        )
        root = Inverter("root", execution=context, children=[subject])
        expected = Status.FAILURE
        subject_activations = 1
        secondary_initializations = 0
    else:
        subject = _InlineScopeLeaf(
            "subject",
            context,
            (
                (Status.RUNNING, Status.FAILURE),
                (Status.FAILURE,),
            ),
        )
        root = RecoveryNode(
            "root",
            execution=context,
            number_of_retries=1,
            primary=subject,
            recovery=secondary,
        )
        expected = Status.FAILURE
        subject_activations = 2
        secondary_initializations = 1

    engine = context.create_engine(lambda _context, _blackboard: root)
    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)

    original_scope = subject.scopes[0]
    assert len(subject.scopes) == 1
    assert subject.tick_scopes == [original_scope, original_scope]
    assert original_scope.state is ScopeState.STOPPED

    assert engine.tick() is Status.RUNNING
    assert len(subject.scopes) == 1
    assert secondary.initializations == 0

    subject.cleanup_deferred = False
    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert _drive(engine) is expected
    assert len(subject.scopes) == subject_activations
    assert len({id(scope) for scope in subject.scopes}) == subject_activations
    assert secondary.initializations == secondary_initializations
    engine.stop()
    await asyncio.sleep(0)
    engine.shutdown()
    assert _scope_tree_size(context.scope) == 1


@pytest.mark.asyncio
async def test_nested_control_handoff_waits_for_inner_cleanup_and_releases_scopes() -> None:
    """An enclosing sequence cannot advance until an inner fallback finishes cleanup."""
    context = _new_context()
    subject = _InlineScopeLeaf(
        "subject",
        context,
        ((Status.RUNNING, Status.FAILURE),),
    )
    inner_recovery = _success_leaf("inner-recovery")
    final = _success_leaf("final")
    inner = Fallback(
        "inner",
        execution=context,
        children=[subject, inner_recovery],
    )
    root = Sequence("outer", execution=context, children=[inner, final])
    engine = context.create_engine(lambda _context, _blackboard: root)

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    assert inner_recovery.initializations == 0
    assert final.initializations == 0
    assert len(subject.scopes) == 1
    assert subject.scopes[0].state is ScopeState.STOPPED

    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert _drive(engine) is Status.SUCCESS
    assert inner_recovery.initializations == 1
    assert final.initializations == 1
    engine.stop()
    await asyncio.sleep(0)
    engine.shutdown()
    assert _scope_tree_size(context.scope) == 1


@pytest.mark.asyncio
async def test_long_running_leaf_reuses_scope_and_releases_after_stop() -> None:
    """A sequence does not create a fresh branch scope on every long-task tick."""
    context = _new_context()
    subject = _InlineScopeLeaf(
        "long-running",
        context,
        ((Status.RUNNING,),),
    )
    root = Sequence("root", execution=context, children=[subject])
    engine = context.create_engine(lambda _context, _blackboard: root)
    counts: dict[int, int] = {}
    for index in range(1, 1201):
        assert engine.tick() is Status.RUNNING
        if index in (1, 100, 1200):
            counts[index] = _scope_tree_size(context.scope)
    assert counts == {1: 3, 100: 3, 1200: 3}
    assert len(subject.scopes) == 1
    assert len({id(scope) for scope in subject.tick_scopes}) == 1

    context.request_stop(deadline=context.clock() + 5.0)
    engine.stop()
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 5.0)
    engine.shutdown()
    assert _scope_tree_size(context.scope) == 1


@pytest.mark.asyncio
async def test_released_branch_scope_rejects_late_cleanup_and_old_activation_writes() -> None:
    """A completed branch cannot register new cleanup or write through an old activation."""
    context = _new_context()
    subject = _InlineScopeLeaf(
        "subject",
        context,
        ((Status.RUNNING, Status.SUCCESS),),
    )
    successor = _success_leaf("successor")
    root = Sequence("root", execution=context, children=[subject, successor])
    engine = context.create_engine(lambda _context, _blackboard: root)

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert _drive(engine) is Status.SUCCESS
    engine.stop()
    await asyncio.sleep(0)
    engine.shutdown()

    old_activation = subject.activations[0]
    old_operation = subject.operations[0]
    late_write_rejected = False
    try:
        context.blackboard.set("late-write", 1, activation=old_activation)
    except ActivationClosedError:
        late_write_rejected = True
    assert late_write_rejected
    assert not old_activation.is_active

    async def late_cleanup() -> None:
        return None

    coroutine = late_cleanup()
    try:
        task = old_operation.spawn_cleanup(coroutine)
    except DispatchClosedError:
        assert coroutine.cr_frame is None
    else:
        await task
        raise AssertionError("released branch scope accepted new cleanup")
    assert _scope_tree_size(context.scope) == 1


@pytest.mark.asyncio
async def test_scope_release_waits_for_pending_tasks_and_seals_operations() -> None:
    """Scope pruning never hides unfinished tasks or permits later cleanup work."""
    context = _new_context()
    child = context.scope.create_child()
    operation = child.open_operation(label="retained")
    started = asyncio.Event()
    release = asyncio.Event()

    async def cleanup() -> None:
        started.set()
        await release.wait()

    assert not child._release_from_parent_if_idle()
    child.stop()
    task = operation.spawn_cleanup(cleanup())
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert child.pending_task_count == 1
    assert not child._release_from_parent_if_idle()
    assert _scope_tree_size(context.scope) == 2

    release.set()
    await task
    await asyncio.sleep(0)
    assert child.pending_task_count == 0
    assert child._release_from_parent_if_idle()
    assert _scope_tree_size(context.scope) == 1

    async def late() -> None:
        return None

    coroutine = late()
    with pytest.raises(DispatchClosedError, match="released"):
        operation.spawn_cleanup(coroutine)
    assert coroutine.cr_frame is None


@pytest.mark.asyncio
async def test_multitick_cleanup_failure_prevents_sequence_handoff() -> None:
    """A failed cleanup on the reused branch scope blocks the next child."""
    context = _new_context()
    subject = _InlineScopeLeaf(
        "subject",
        context,
        ((Status.RUNNING, Status.SUCCESS),),
        cleanup_fails=True,
    )
    successor = _success_leaf("successor")
    root = Sequence("root", execution=context, children=[subject, successor])
    engine = context.create_engine(lambda _context, _blackboard: root)

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    assert successor.initializations == 0
    assert context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
    engine.stop()


@pytest.mark.asyncio
async def test_multitick_cleanup_timeout_prevents_sequence_handoff() -> None:
    """A branch cleanup timeout blocks the next child and propagates the failure."""
    clock = ManualClock(0.0)
    context = _new_context(clock=clock.now, cleanup_timeout_s=10.0)
    subject = _InlineScopeLeaf(
        "subject",
        context,
        ((Status.RUNNING, Status.SUCCESS),),
    )
    successor = _success_leaf("successor")
    root = Sequence("root", execution=context, children=[subject, successor])
    engine = context.create_engine(lambda _context, _blackboard: root)

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    clock.advance(11.0)
    assert engine.tick() is Status.FAILURE
    assert successor.initializations == 0
    assert context.scope.cleanup_failure_reason == "CLEANUP_TIMEOUT"
    subject.cleanup_release.set()
    await asyncio.sleep(0)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0) is False
    engine.stop()


@pytest.mark.asyncio
async def test_root_cancel_during_multitick_branch_cleanup_keeps_single_cleanup() -> None:
    """Root cancellation while the original branch cleans cannot duplicate cleanup."""
    context = _new_context()
    subject = _InlineScopeLeaf(
        "subject",
        context,
        ((Status.RUNNING, Status.SUCCESS),),
    )
    root = Sequence("root", execution=context, children=[subject])
    engine = context.create_engine(lambda _context, _blackboard: root)

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    context.request_stop(deadline=context.clock() + 5.0)
    engine.stop()
    assert subject.cleanup_scheduled_count == 1
    assert subject.stop_count == 0

    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert await context.scope.wait_cleanup(deadline=context.clock() + 5.0)
    engine.shutdown()
    assert subject.cleanup_scheduled_count == 1
    assert _scope_tree_size(context.scope) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_type", (ParallelAll, ParallelAny))
@pytest.mark.parametrize("trigger", ("external_stop", "early_decision"))
async def test_parallel_stop_failure_isolated_and_never_repeated(
    parallel_type: type[ParallelAll] | type[ParallelAny],
    trigger: str,
) -> None:
    """One child's stop exception cannot skip siblings or cause duplicate stops."""
    context = _new_context()
    failing = _InlineScopeLeaf(
        "A",
        context,
        ((Status.RUNNING,),),
        cleanup_deferred=False,
        explode_on_stop=True,
    )
    sibling = _InlineScopeLeaf(
        "B",
        context,
        ((Status.RUNNING,),),
        cleanup_deferred=False,
    )
    children: list[Behaviour] = [failing, sibling]
    if trigger == "early_decision":
        decision = Status.FAILURE if parallel_type is ParallelAll else Status.SUCCESS
        children.append(_StatusLeaf("decision", decision))
    root = parallel_type("parallel", execution=context, children=children)
    engine = context.create_engine(lambda _context, _blackboard: root)

    if trigger == "external_stop":
        assert engine.tick() is Status.RUNNING
        context.request_stop(deadline=context.clock() + 5.0)
        with pytest.raises(RuntimeError, match="A stop failed"):
            engine.stop()
    else:
        with pytest.raises(RuntimeError, match="A stop failed"):
            engine.tick()
        context.request_stop(deadline=context.clock() + 5.0)
        with suppress(RuntimeError):
            engine.stop()

    assert failing.stop_count == 1
    assert sibling.stop_count == 1
    assert context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
    with suppress(RuntimeError):
        root.stop(Status.INVALID)
    assert failing.stop_count == 1
    assert sibling.stop_count == 1


@pytest.mark.asyncio
async def test_xml_sequence_waits_for_multitick_branch_cleanup(tmp_path: Path) -> None:
    """XML trees use the same fixed multi-tick branch handoff as code trees."""
    created: dict[str, _InlineScopeLeaf | _StatusLeaf] = {}
    registry = NodeRegistry()
    register_control_nodes(registry)

    def subject_factory(build: NodeBuildContext) -> Behaviour:
        subject = _InlineScopeLeaf(
            build.spec.node_id,
            build.execution,
            ((Status.RUNNING, Status.SUCCESS),),
        )
        created["subject"] = subject
        return subject

    def successor_factory(build: NodeBuildContext) -> Behaviour:
        successor = _success_leaf(build.spec.node_id)
        created["successor"] = successor
        return successor

    registry.register(
        NodeSpec("Probe", NodeCategory.ACTION, subject_factory),
    )
    registry.register(
        NodeSpec("Successor", NodeCategory.ACTION, successor_factory),
    )
    registry.freeze()
    xml_path = tmp_path / "multi-tick.xml"
    xml_path.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main"><Sequence>'
        "<Probe/><Successor/>"
        "</Sequence></BehaviorTree></BehaviorTrees>",
        encoding="utf-8",
    )
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        node_registry=registry,
    )
    engine = await context.load_behavior_tree(xml_path)
    subject = cast(_InlineScopeLeaf, created["subject"])
    successor = cast(_StatusLeaf, created["successor"])

    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(subject.cleanup_started.wait(), timeout=1.0)
    assert len(subject.scopes) == 1
    assert subject.scopes[0].state is ScopeState.STOPPED
    assert engine.tick() is Status.RUNNING
    assert successor.initializations == 0

    subject.cleanup_release.set()
    await asyncio.wait_for(subject.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert _drive(engine) is Status.SUCCESS
    assert successor.initializations == 1
    engine.stop()
    await asyncio.sleep(0)
    engine.shutdown()
    assert _scope_tree_size(context.scope) == 1
