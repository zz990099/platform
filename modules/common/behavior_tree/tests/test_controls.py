"""Control-node semantics, bounded handoff, subtree mapping, and R1 races."""

from __future__ import annotations

# White-box corruption test intentionally mutates the execution scope stack.
# pyright: reportPrivateUsage=false
import asyncio
import uuid
from collections.abc import Callable
from collections.abc import Sequence as SequenceCollection
from dataclasses import dataclass
from typing import Any, cast

import pytest
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree import (
    ActivationClosedError,
    BehaviorTreeEngine,
    Blackboard,
    BlackboardReadOnlyError,
    ControlConfigError,
    ExecutionContext,
    Fallback,
    IfThenElse,
    Inverter,
    NodeBuildContext,
    NodeCategory,
    NodeCreationError,
    NodePlan,
    NodeRegistrationError,
    NodeRegistry,
    NodeSpec,
    ParallelAll,
    ParallelAny,
    PortBindings,
    PortDirection,
    PortMissingError,
    PortNode,
    PortSpec,
    RecoveryNode,
    Sequence,
    SubTree,
    SubTreeError,
    TreeDepthError,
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


def _drive(engine: BehaviorTreeEngine, *, limit: int = 100) -> Status:
    for _ in range(limit):
        status = engine.tick()
        if status in (Status.SUCCESS, Status.FAILURE):
            return status
    raise AssertionError(f"engine did not terminate in {limit} ticks")


def _normalize_plans(
    plans: SequenceCollection[Status | SequenceCollection[Status]],
) -> tuple[tuple[Status, ...], ...]:
    if not plans:
        raise ValueError("plans must not be empty")
    if all(isinstance(item, Status) for item in plans):
        return (tuple(cast(SequenceCollection[Status], plans)),)
    normalized: list[tuple[Status, ...]] = []
    for plan in plans:
        if isinstance(plan, Status):
            raise ValueError("all plans must use one shape")
        values = tuple(plan)
        if not values:
            raise ValueError("activation plans must not be empty")
        normalized.append(values)
    return tuple(normalized)


class ScriptedLeaf(Behaviour):
    """One-leaf node whose terminal path can vary by activation."""

    def __init__(
        self,
        name: str,
        plans: SequenceCollection[Status | SequenceCollection[Status]],
        *,
        on_initialise: Callable[[], None] | None = None,
        on_update: Callable[[], Status | None] | None = None,
        on_terminate: Callable[[Status], None] | None = None,
    ) -> None:
        super().__init__(name)
        self._plans = _normalize_plans(plans)
        self._on_initialise = on_initialise
        self._on_update = on_update
        self._on_terminate = on_terminate
        self.initializations = 0
        self.ticks = 0
        self.ticks_by_activation: list[int] = []
        self.terminations: list[Status] = []
        self._activation_index = 0
        self._tick_index = 0

    def initialise(self) -> None:
        super().initialise()
        self._activation_index = min(self.initializations, len(self._plans) - 1)
        self.initializations += 1
        self._tick_index = 0
        self.ticks_by_activation.append(0)
        if self._on_initialise is not None:
            self._on_initialise()

    def update(self) -> Status:
        plan = self._plans[self._activation_index]
        status = plan[min(self._tick_index, len(plan) - 1)]
        self._tick_index += 1
        self.ticks += 1
        self.ticks_by_activation[self._activation_index] += 1
        if self._on_update is not None:
            override = self._on_update()
            if override is not None:
                return override
        return status

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)
        if self._on_terminate is not None:
            self._on_terminate(new_status)


class AsyncGateLeaf(Behaviour):
    """Controllable asynchronous leaf with optional deferred required cleanup."""

    def __init__(
        self,
        name: str,
        *,
        context: ExecutionContext,
        modes: SequenceCollection[str] = ("queue",),
        cleanup_deferred: bool = False,
        cleanup_fails: bool = False,
    ) -> None:
        super().__init__(name)
        self._context = context
        self._modes = tuple(modes)
        self._cleanup_deferred = cleanup_deferred
        self._cleanup_fails = cleanup_fails
        self.prepared = asyncio.Event()
        self.release = asyncio.Event()
        self.business_done = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.cleanup_release = asyncio.Event()
        self.cleanup_done = asyncio.Event()
        self.activation_count = 0
        self.sent = 0
        self.rejected = 0
        self.stop_count = 0
        self.termination_records: list[tuple[Status, bool]] = []
        self.activation_scope_ids: list[int] = []
        self.operations: list[object] = []
        self._mode = ""
        self._scope: Any = None
        self._operation: Any = None
        self._update_started = False
        self._cleanup_scheduled = False

    @property
    def cleanup_deferred(self) -> bool:
        return self._cleanup_deferred

    @cleanup_deferred.setter
    def cleanup_deferred(self, value: bool) -> None:
        self._cleanup_deferred = value

    def initialise(self) -> None:
        super().initialise()
        index = min(self.activation_count, len(self._modes) - 1)
        self._mode = self._modes[index]
        if self._mode not in {"queue", "sent", "success", "failure", "invalid"}:
            raise ValueError(f"unknown mode {self._mode!r}")
        self.activation_count += 1
        self._scope = None
        self._operation = None
        self._update_started = False
        self._cleanup_scheduled = False

    def _ensure_operation(self) -> None:
        if self._operation is not None:
            return
        self._scope = self._context.current_scope.create_child()
        self.activation_scope_ids.append(id(self._scope))
        self._operation = self._scope.open_operation(label=f"leaf:{self.name}")
        self.operations.append(self._operation)

    def update(self) -> Status:
        self._ensure_operation()
        if self._mode == "success":
            return Status.SUCCESS
        if self._mode == "failure":
            return Status.FAILURE
        if self._mode == "invalid":
            return Status.INVALID
        if not self._update_started:
            self._update_started = True
            if self._mode == "queue":
                self._operation.spawn(self._queued_business())
            else:
                self.sent += 1
                self._operation.spawn(self._inflight_business())
        return Status.RUNNING

    async def _queued_business(self) -> None:
        self.prepared.set()
        try:
            await self.release.wait()
            try:
                self._operation.activation.ensure_active()
            except ActivationClosedError:
                self.rejected += 1
            else:
                self.sent += 1
        finally:
            self.business_done.set()

    async def _inflight_business(self) -> None:
        self.prepared.set()
        try:
            await self.release.wait()
        finally:
            self.business_done.set()

    async def _cleanup(self) -> None:
        self.cleanup_started.set()
        try:
            await self.cleanup_release.wait()
            if self._cleanup_fails:
                raise RuntimeError("cleanup failed")
        finally:
            self.cleanup_done.set()

    def terminate(self, new_status: Status) -> None:
        closed_before_stop = self._operation is not None and not self._operation.scope.is_open
        self.termination_records.append((new_status, closed_before_stop))
        if new_status is Status.INVALID:
            self.stop_count += 1
        if self._cleanup_deferred and self._operation is not None and not self._cleanup_scheduled:
            self._cleanup_scheduled = True
            self._operation.spawn_cleanup(self._cleanup())


class CallbackLeaf(Behaviour):
    """Synchronous side-effect leaf used by subtree reentry tests."""

    def __init__(self, name: str, callback: Callable[[], Status]) -> None:
        super().__init__(name)
        self._callback = callback
        self.ticks = 0
        self.terminations: list[Status] = []

    def update(self) -> Status:
        self.ticks += 1
        return self._callback()

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)


class AsyncNoopLeaf(Behaviour):
    """Leaf that genuinely starts one scoped asyncio operation before RUNNING."""

    def __init__(self, name: str, context: ExecutionContext) -> None:
        super().__init__(name)
        self._context = context
        self.dispatches = 0
        self.started = False

    def initialise(self) -> None:
        super().initialise()
        self.started = False

    async def _finish(self) -> None:
        await asyncio.sleep(0)

    def update(self) -> Status:
        if not self.started:
            scope = self._context.current_scope.create_child()
            operation = scope.open_operation(label="async-depth-leaf")
            operation.spawn(self._finish())
            self.started = True
            self.dispatches += 1
            return Status.RUNNING
        return Status.SUCCESS


@dataclass(slots=True)
class _PortEnvironment:
    execution: ExecutionContext
    scope: Any
    blackboard: Blackboard
    ports: PortBindings


class _SubTreeProbe(PortNode):
    def __init__(
        self,
        name: str,
        environment: _PortEnvironment,
        *,
        activations: list[Any],
        scratch_present: list[bool],
        inputs_read: list[int],
        input_readonly: list[bool],
    ) -> None:
        super().__init__(name, environment)
        self._activations = activations
        self._scratch_present = scratch_present
        self._inputs_read = inputs_read
        self._input_readonly = input_readonly

    def execute(self) -> Status:
        activation = self.activation
        assert activation is not None
        self._activations.append(activation)
        self._scratch_present.append(self.blackboard.exists("scratch"))
        point = cast(int, self.read_input("point"))
        self._inputs_read.append(point)
        try:
            self.blackboard.set("point", point + 1000, activation=activation)
        except BlackboardReadOnlyError:
            self._input_readonly.append(True)
        else:
            self._input_readonly.append(False)
        self.blackboard.set("scratch", len(self._activations), activation=activation)
        self.write_output("result", point + 10)
        self.blackboard.update_shared(
            "shared_count",
            _increment,
            activation=activation,
        )
        return Status.FAILURE if len(self._activations) == 1 else Status.SUCCESS


def _success_leaf(name: str = "success") -> ScriptedLeaf:
    return ScriptedLeaf(name, (Status.SUCCESS,))


def _increment(current: int) -> int:
    return current + 1


def _failure_leaf(name: str = "failure") -> ScriptedLeaf:
    return ScriptedLeaf(name, (Status.FAILURE,))


def test_control_and_subtree_constructors_reject_invalid_shapes() -> None:
    """All controls validate context, child ownership, properties, and mappings."""
    loop = asyncio.new_event_loop()
    try:
        context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    finally:
        loop.close()

    with pytest.raises(TypeError, match="name"):
        Sequence(cast(Any, 1), execution=context, children=[_success_leaf()])
    with pytest.raises(ValueError, match="name"):
        Sequence(" ", execution=context, children=[_success_leaf()])
    with pytest.raises(TypeError, match="execution"):
        Sequence("bad", execution=cast(Any, object()), children=[_success_leaf()])
    with pytest.raises(ControlConfigError, match="requires"):
        Sequence("empty", execution=context, children=[])
    with pytest.raises(TypeError, match="Behaviours"):
        Sequence("bad-child", execution=context, children=[cast(Any, object())])

    shared_child = _success_leaf()
    with pytest.raises(ControlConfigError, match="more than once"):
        Sequence("duplicate", execution=context, children=[shared_child, shared_child])
    parent = Sequence("parent", execution=context, children=[shared_child])
    with pytest.raises(ControlConfigError, match="already has a parent"):
        Inverter("inverter", execution=context, children=[shared_child])
    parent.stop(Status.INVALID)

    with pytest.raises(ControlConfigError, match="condition"):
        IfThenElse(
            "if",
            execution=context,
            condition=cast(Any, 1),
            then_child=_success_leaf(),
            else_child=_success_leaf(),
        )

    async def async_condition() -> bool:
        return True

    with pytest.raises(ControlConfigError, match="synchronous"):
        IfThenElse(
            "if",
            execution=context,
            condition=async_condition,
            then_child=_success_leaf(),
            else_child=_success_leaf(),
        )

    for invalid_retries in (cast(Any, True), cast(Any, "1"), -1):
        with pytest.raises(ControlConfigError, match="non-negative integer"):
            RecoveryNode(
                "recovery",
                execution=context,
                number_of_retries=invalid_retries,
                primary=_failure_leaf(),
                recovery=_success_leaf(),
            )

    with pytest.raises(SubTreeError, match="synchronous"):
        SubTree(
            "async-subtree",
            execution=context,
            tree_factory=cast(Any, async_condition),
        )

    readonly = context.blackboard.reference("input").with_read_only()
    writable = context.blackboard.reference("output")
    with pytest.raises(SubTreeError, match="duplicates"):
        SubTree(
            "duplicate-mapping",
            execution=context,
            tree_factory=lambda _context, _board: _success_leaf(),
            inputs={"same": readonly},
            outputs={"same": writable},
        )
    with pytest.raises(SubTreeError, match="BlackboardReference"):
        SubTree(
            "bad-input",
            execution=context,
            tree_factory=lambda _context, _board: _success_leaf(),
            inputs={"input": cast(Any, object())},
        )
    with pytest.raises(SubTreeError, match="read-only"):
        SubTree(
            "writable-input",
            execution=context,
            tree_factory=lambda _context, _board: _success_leaf(),
            inputs={"input": context.blackboard.reference("input")},
        )
    with pytest.raises(SubTreeError, match="BlackboardReference"):
        SubTree(
            "bad-output",
            execution=context,
            tree_factory=lambda _context, _board: _success_leaf(),
            outputs={"output": cast(Any, object())},
        )
    with pytest.raises(SubTreeError, match="writable"):
        SubTree(
            "readonly-output",
            execution=context,
            tree_factory=lambda _context, _board: _success_leaf(),
            outputs={"output": readonly},
        )

    def raises_factory(_context: ExecutionContext, _board: Blackboard) -> object:
        raise RuntimeError("factory failed")

    with pytest.raises(SubTreeError, match="factory failed"):
        SubTree("raising", execution=context, tree_factory=raises_factory)

    async def awaitable() -> Behaviour:
        return _success_leaf()

    with pytest.raises(SubTreeError, match="synchronously"):
        SubTree(
            "coroutine",
            execution=context,
            tree_factory=lambda _context, _board: awaitable(),
        )

    class CustomAwaitable:
        def __await__(self) -> Any:
            if False:
                yield None
            return _success_leaf()

    with pytest.raises(SubTreeError, match="synchronously"):
        SubTree(
            "custom-awaitable",
            execution=context,
            tree_factory=lambda _context, _board: CustomAwaitable(),
        )
    with pytest.raises(SubTreeError, match="Behaviour"):
        SubTree(
            "not-behaviour",
            execution=context,
            tree_factory=lambda _context, _board: object(),
        )

    owned = _success_leaf()
    owner = Sequence("owner", execution=context, children=[owned])
    with pytest.raises(ControlConfigError, match="already has a parent"):
        SubTree("owned", execution=context, tree_factory=lambda _context, _board: owned)
    owner.stop(Status.INVALID)

    with pytest.raises(TypeError, match="bool"):
        readonly.with_read_only(cast(Any, 1))
    with pytest.raises(TypeError, match="NodeRegistry"):
        register_control_nodes(cast(Any, object()))


@pytest.mark.asyncio
async def test_sequence_remembers_success_and_ends_on_first_failure() -> None:
    """Sequence advances one branch per round after success and stops at failure."""
    context = _new_context()
    first = ScriptedLeaf("first", ([Status.RUNNING, Status.RUNNING, Status.SUCCESS],))
    second = ScriptedLeaf("second", ([Status.SUCCESS],))
    third = ScriptedLeaf("third", ([Status.FAILURE],))
    sequence = Sequence(
        "sequence",
        execution=context,
        children=[first, second, third],
    )
    engine = context.create_engine(lambda _context, _board: sequence)
    assert sequence.execution is context
    assert sequence.update() is Status.INVALID

    assert engine.tick() is Status.RUNNING
    assert first.initializations == 1
    assert second.initializations == 0
    assert engine.tick() is Status.RUNNING
    assert first.initializations == 1
    assert engine.tick() is Status.RUNNING
    assert second.initializations == 0
    assert engine.tick() is Status.RUNNING
    assert first.ticks == 3
    assert second.ticks == 1
    assert third.initializations == 0
    assert engine.tick() is Status.RUNNING
    assert third.ticks == 1
    assert engine.tick() is Status.FAILURE
    assert third.terminations == [Status.FAILURE]
    engine.stop()


@pytest.mark.asyncio
async def test_sequence_waits_for_cleanup_and_rejects_failed_handoff() -> None:
    """Sequence keeps RUNNING while cleanup is pending and fails on cleanup error."""
    context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("success",),
        cleanup_deferred=True,
        cleanup_fails=True,
    )
    sequence = Sequence("sequence", execution=context, children=[cleanup])
    engine = context.create_engine(lambda _context, _board: sequence)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(cleanup.cleanup_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    engine.stop()

    invalid_context = _new_context()
    invalid_child = ScriptedLeaf("invalid", ([Status.INVALID],))
    invalid = Sequence(
        "invalid-sequence",
        execution=invalid_context,
        children=[invalid_child],
    )
    for _ in range(2):
        for _node in invalid.tick():
            pass
    assert invalid.status is Status.INVALID
    invalid.stop(Status.INVALID)


@pytest.mark.asyncio
async def test_fallback_waits_for_failed_branch_cleanup_before_switch() -> None:
    """A failed branch is not replaced while its required cleanup is pending."""
    context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("failure",),
        cleanup_deferred=True,
    )
    fallback_target = _success_leaf("target")
    fallback = Fallback(
        "fallback",
        execution=context,
        children=[cleanup, fallback_target],
    )
    engine = context.create_engine(lambda _context, _board: fallback)

    assert engine.tick() is Status.RUNNING
    assert fallback_target.initializations == 0
    assert engine.tick() is Status.RUNNING
    assert fallback_target.initializations == 0
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    assert fallback_target.ticks == 1
    assert engine.tick() is Status.SUCCESS
    engine.stop()


@pytest.mark.asyncio
async def test_fallback_running_all_failure_and_invalid_paths() -> None:
    """Fallback preserves memory while running, fails after all attempts, and propagates INVALID."""
    context = _new_context()
    first = ScriptedLeaf("first", ([Status.RUNNING, Status.FAILURE],))
    second = _failure_leaf("second")
    fallback = Fallback(
        "fallback",
        execution=context,
        children=[first, second],
    )
    engine = context.create_engine(lambda _context, _board: fallback)
    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    assert first.ticks == 2
    assert engine.tick() is Status.RUNNING
    assert second.ticks == 1
    assert engine.tick() is Status.FAILURE
    engine.stop()

    invalid_context = _new_context()
    invalid_child = ScriptedLeaf("invalid", ([Status.INVALID],))
    invalid = Fallback(
        "invalid-fallback",
        execution=invalid_context,
        children=[invalid_child],
    )
    for _ in range(2):
        for _node in invalid.tick():
            pass
    assert invalid.status is Status.INVALID
    invalid.stop(Status.INVALID)


@pytest.mark.asyncio
async def test_fallback_cleanup_timeout_fails_without_switching() -> None:
    """Cleanup timeout is a failed handoff even though another branch exists."""
    clock = ManualClock(0.0)
    context = _new_context(clock=clock.now, cleanup_timeout_s=10.0)
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("failure",),
        cleanup_deferred=True,
    )
    target = _success_leaf("target")
    root = Fallback("fallback", execution=context, children=[cleanup, target])
    engine = context.create_engine(lambda _context, _board: root)

    assert engine.tick() is Status.RUNNING
    assert clock.now() == 0.0
    clock.advance(11.0)
    assert engine.tick() is Status.FAILURE
    assert target.initializations == 0
    cleanup.cleanup_release.set()
    await asyncio.sleep(0)
    assert context.scope.pending_task_count == 0
    engine.stop()


@pytest.mark.asyncio
async def test_if_then_else_reads_once_and_never_switches_on_selected_failure() -> None:
    """The selected boolean branch is locked, and its failure is passed through."""
    context = _new_context()
    reads = 0

    def choose() -> bool:
        nonlocal reads
        reads += 1
        return True

    then_child = ScriptedLeaf("then", ([Status.RUNNING, Status.FAILURE],))
    else_child = _success_leaf("else")
    node = IfThenElse(
        "if",
        execution=context,
        condition=choose,
        then_child=then_child,
        else_child=else_child,
    )
    engine = context.create_engine(lambda _context, _board: node)
    assert engine.tick() is Status.RUNNING
    assert reads == 1
    assert engine.tick() is Status.RUNNING
    assert reads == 1
    assert engine.tick() is Status.FAILURE
    assert then_child.ticks == 2
    assert else_child.initializations == 0
    engine.stop()

    false_context = _new_context()
    selected_else = _success_leaf("selected-else")
    skipped_then = _failure_leaf("skipped-then")
    false_node = IfThenElse(
        "if-false",
        execution=false_context,
        condition=False,
        then_child=skipped_then,
        else_child=selected_else,
    )
    false_engine = false_context.create_engine(lambda _context, _board: false_node)
    assert _drive(false_engine) is Status.SUCCESS
    assert skipped_then.initializations == 0
    false_engine.stop()

    for source in (
        lambda: 1,
        lambda: (_ for _ in ()).throw(PortMissingError("condition missing")),
    ):
        error_context = _new_context()
        never_then = _success_leaf("never-then")
        never_else = _success_leaf("never-else")
        failing = IfThenElse(
            "if-error",
            execution=error_context,
            condition=source,
            then_child=never_then,
            else_child=never_else,
        )
        failing_engine = error_context.create_engine(
            lambda _context, _board, failing=failing: failing
        )
        assert failing_engine.tick() is Status.FAILURE
        assert never_then.initializations == 0
        assert never_else.initializations == 0
        failing_engine.stop()


@pytest.mark.asyncio
async def test_if_then_else_waits_for_selected_branch_cleanup() -> None:
    """A selected branch result is held until that branch's cleanup succeeds."""
    context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("success",),
        cleanup_deferred=True,
        cleanup_fails=True,
    )
    never = _success_leaf("never")
    node = IfThenElse(
        "if-cleanup",
        execution=context,
        condition=True,
        then_child=cleanup,
        else_child=never,
    )
    engine = context.create_engine(lambda _context, _board: node)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(cleanup.cleanup_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    assert never.initializations == 0
    engine.stop()


@pytest.mark.asyncio
async def test_parallel_all_success_and_first_failure() -> None:
    """ParallelAll preserves successful branches and stops remaining work on failure."""
    success_context = _new_context()
    slowly_successful = ScriptedLeaf(
        "slow-success",
        ([Status.RUNNING, Status.RUNNING, Status.SUCCESS],),
    )
    immediate_success = _success_leaf("success")
    parallel_success = ParallelAll(
        "all-success",
        execution=success_context,
        children=[slowly_successful, immediate_success],
    )
    success_engine = success_context.create_engine(lambda _context, _board: parallel_success)
    assert success_engine.tick() is Status.RUNNING
    assert slowly_successful.ticks == 1
    assert immediate_success.ticks == 1
    assert success_engine.tick() is Status.RUNNING
    assert slowly_successful.ticks == 2
    assert immediate_success.ticks == 1
    assert success_engine.tick() is Status.RUNNING
    assert slowly_successful.ticks == 3
    assert immediate_success.ticks == 1
    assert success_engine.tick() is Status.SUCCESS
    success_engine.stop()

    failure_context = _new_context()
    running = ScriptedLeaf("running", ([Status.RUNNING],))
    failure = _failure_leaf("failure")
    never = _success_leaf("never")
    parallel_failure = ParallelAll(
        "all-failure",
        execution=failure_context,
        children=[running, failure, never],
    )
    failure_engine = failure_context.create_engine(lambda _context, _board: parallel_failure)
    assert failure_engine.tick() is Status.RUNNING
    assert running.terminations == [Status.INVALID]
    assert never.initializations == 0
    assert failure_engine.tick() is Status.FAILURE
    failure_engine.stop()
    assert running.terminations == [Status.INVALID]


@pytest.mark.asyncio
async def test_parallel_any_first_success_and_all_failure() -> None:
    """ParallelAny stops siblings on success and fails only after all failures."""
    success_context = _new_context()
    running = ScriptedLeaf("running", ([Status.RUNNING],))
    success = _success_leaf("success")
    never = _success_leaf("never")
    root = ParallelAny(
        "any-success",
        execution=success_context,
        children=[running, success, never],
    )
    engine = success_context.create_engine(lambda _context, _board: root)
    assert engine.tick() is Status.RUNNING
    assert running.terminations == [Status.INVALID]
    assert success.ticks == 1
    assert never.initializations == 0
    assert engine.tick() is Status.SUCCESS
    engine.stop()
    assert running.terminations == [Status.INVALID]

    failure_context = _new_context()
    first = _failure_leaf("first")
    second = _failure_leaf("second")
    failed = ParallelAny(
        "any-failure",
        execution=failure_context,
        children=[first, second],
    )
    failed_engine = failure_context.create_engine(lambda _context, _board: failed)
    assert failed_engine.tick() is Status.RUNNING
    assert failed_engine.tick() is Status.FAILURE
    failed_engine.stop()


@pytest.mark.asyncio
async def test_parallel_cleanup_timeout_overrides_candidate_success() -> None:
    """ParallelAny cannot report success after its early decision cleanup times out."""
    clock = ManualClock(0.0)
    context = _new_context(clock=clock.now, cleanup_timeout_s=10.0)
    cleanup = AsyncGateLeaf(
        "success-with-cleanup",
        context=context,
        modes=("success",),
        cleanup_deferred=True,
    )
    root = ParallelAny("any", execution=context, children=[cleanup])
    engine = context.create_engine(lambda _context, _board: root)
    assert engine.tick() is Status.RUNNING
    clock.advance(11.0)
    assert engine.tick() is Status.FAILURE
    cleanup.cleanup_release.set()
    await asyncio.sleep(0)
    engine.stop()


@pytest.mark.asyncio
async def test_r1_parallel_early_decision_closes_scope_before_stopping_leaf() -> None:
    """A queued operation cannot dispatch after the early decision closes its scope."""
    context = _new_context()
    gated = AsyncGateLeaf(
        "gated",
        context=context,
        modes=("queue",),
        cleanup_deferred=True,
    )
    winner = _success_leaf("winner")
    root = ParallelAny("any", execution=context, children=[gated, winner])
    engine = context.create_engine(lambda _context, _board: root)

    assert engine.tick() is Status.RUNNING
    assert gated.stop_count == 1
    assert gated.termination_records == [(Status.INVALID, True)]
    await asyncio.wait_for(gated.prepared.wait(), timeout=1.0)
    await asyncio.wait_for(gated.cleanup_started.wait(), timeout=1.0)
    gated.release.set()
    await asyncio.wait_for(gated.business_done.wait(), timeout=1.0)
    assert gated.sent == 0
    assert gated.rejected == 1
    assert engine.tick() is Status.RUNNING
    gated.cleanup_release.set()
    await asyncio.wait_for(gated.cleanup_done.wait(), timeout=1.0)
    assert engine.tick() is Status.SUCCESS
    engine.stop()
    assert gated.stop_count == 1


@pytest.mark.asyncio
async def test_r1_already_sent_operation_is_preserved_and_cleaned_once() -> None:
    """An operation sent before the decision keeps its send and completes cleanup once."""
    context = _new_context()
    inflight = AsyncGateLeaf(
        "inflight",
        context=context,
        modes=("sent",),
        cleanup_deferred=True,
    )
    winner = _success_leaf("winner")
    root = ParallelAny("any", execution=context, children=[inflight, winner])
    engine = context.create_engine(lambda _context, _board: root)

    assert engine.tick() is Status.RUNNING
    assert inflight.sent == 1
    assert inflight.stop_count == 1
    assert inflight.termination_records == [(Status.INVALID, True)]
    await asyncio.wait_for(inflight.prepared.wait(), timeout=1.0)
    inflight.release.set()
    await asyncio.wait_for(inflight.business_done.wait(), timeout=1.0)
    inflight.cleanup_release.set()
    await asyncio.wait_for(inflight.cleanup_done.wait(), timeout=1.0)
    assert engine.tick() is Status.SUCCESS
    engine.stop()
    assert inflight.sent == 1
    assert inflight.stop_count == 1


@pytest.mark.asyncio
async def test_r1_parallel_all_failure_and_ancestor_stop_use_same_order() -> None:
    """ParallelAll failure and root stop both close dispatch before stopping branches."""
    failure_context = _new_context()
    gated = AsyncGateLeaf(
        "gated",
        context=failure_context,
        modes=("queue",),
        cleanup_deferred=True,
    )
    failure = _failure_leaf("failure")
    failed = ParallelAll(
        "all",
        execution=failure_context,
        children=[gated, failure],
    )
    failure_engine = failure_context.create_engine(lambda _context, _board: failed)
    assert failure_engine.tick() is Status.RUNNING
    assert gated.termination_records == [(Status.INVALID, True)]
    await asyncio.wait_for(gated.prepared.wait(), timeout=1.0)
    gated.release.set()
    await asyncio.wait_for(gated.business_done.wait(), timeout=1.0)
    gated.cleanup_release.set()
    await asyncio.wait_for(gated.cleanup_done.wait(), timeout=1.0)
    assert failure_engine.tick() is Status.FAILURE
    failure_engine.stop()
    assert gated.sent == 0
    assert gated.rejected == 1
    assert gated.stop_count == 1

    stop_context = _new_context()
    queued = AsyncGateLeaf(
        "queued",
        context=stop_context,
        modes=("queue",),
        cleanup_deferred=True,
    )
    forever = ScriptedLeaf("forever", ([Status.RUNNING],))
    waiting = ParallelAny(
        "waiting",
        execution=stop_context,
        children=[queued, forever],
    )
    stop_engine = stop_context.create_engine(lambda _context, _board: waiting)
    assert stop_engine.tick() is Status.RUNNING
    assert queued.stop_count == 0
    stop_context.request_stop(deadline=stop_context.clock() + 10.0)
    stop_engine.stop()
    assert queued.termination_records == [(Status.INVALID, True)]
    assert queued.stop_count == 1
    assert forever.terminations == [Status.INVALID]
    await asyncio.wait_for(queued.prepared.wait(), timeout=1.0)
    queued.release.set()
    await asyncio.wait_for(queued.business_done.wait(), timeout=1.0)
    queued.cleanup_release.set()
    await asyncio.wait_for(queued.cleanup_done.wait(), timeout=1.0)
    assert await stop_context.scope.wait_cleanup(deadline=stop_context.clock() + 10.0)
    assert queued.sent == 0
    assert queued.rejected == 1
    assert queued.stop_count == 1


@pytest.mark.asyncio
async def test_r1_reentry_uses_a_fresh_generation_and_scope() -> None:
    """Recovery reenters the same ParallelAll node with fresh dispatch authority."""
    context = _new_context()
    gated = AsyncGateLeaf(
        "gated",
        context=context,
        modes=("queue", "success"),
        cleanup_deferred=True,
    )
    primary_side = ScriptedLeaf(
        "side",
        (
            (Status.FAILURE,),
            (Status.SUCCESS,),
        ),
    )
    primary = ParallelAll(
        "primary",
        execution=context,
        children=[gated, primary_side],
    )
    recovery = _success_leaf("recovery")
    root = RecoveryNode(
        "recover",
        execution=context,
        number_of_retries=1,
        primary=primary,
        recovery=recovery,
    )
    engine = context.create_engine(lambda _context, _board: root)

    assert engine.tick() is Status.RUNNING
    assert gated.activation_count == 1
    assert gated.termination_records == [(Status.INVALID, True)]
    await asyncio.wait_for(gated.prepared.wait(), timeout=1.0)
    gated.release.set()
    await asyncio.wait_for(gated.business_done.wait(), timeout=1.0)
    gated.cleanup_deferred = False
    gated.cleanup_release.set()
    await asyncio.wait_for(gated.cleanup_done.wait(), timeout=1.0)

    assert _drive(engine) is Status.SUCCESS
    assert gated.activation_count == 2
    assert len(set(gated.activation_scope_ids)) == 2
    assert gated.stop_count == 1
    assert gated.sent == 0
    assert gated.rejected == 1
    assert recovery.initializations == 1
    engine.stop()


@pytest.mark.asyncio
async def test_recovery_budget_and_failure_semantics() -> None:
    """Recovery obeys N+1 primary attempts, resets on reentry, and never tricks failure."""
    zero_context = _new_context()
    zero_primary = _failure_leaf("primary")
    never_recovery = _success_leaf("recovery")
    zero = RecoveryNode(
        "zero",
        execution=zero_context,
        number_of_retries=0,
        primary=zero_primary,
        recovery=never_recovery,
    )
    assert zero.number_of_retries == 0
    zero_engine = zero_context.create_engine(lambda _context, _board: zero)
    assert _drive(zero_engine) is Status.FAILURE
    assert zero_primary.initializations == 1
    assert never_recovery.initializations == 0
    zero_engine.stop()

    one_context = _new_context()
    retrying_primary = ScriptedLeaf(
        "primary",
        (
            (Status.FAILURE,),
            (Status.FAILURE,),
        ),
    )
    recovering = _success_leaf("recovery")
    one = RecoveryNode(
        "one",
        execution=one_context,
        number_of_retries=1,
        primary=retrying_primary,
        recovery=recovering,
    )
    one_engine = one_context.create_engine(lambda _context, _board: one)
    assert _drive(one_engine) is Status.FAILURE
    assert retrying_primary.initializations == 2
    assert recovering.initializations == 1
    one_engine.stop()

    failed_recovery_context = _new_context()
    failed_primary = _failure_leaf("primary")
    failed_recovery = _failure_leaf("recovery")
    failed = RecoveryNode(
        "failed-recovery",
        execution=failed_recovery_context,
        number_of_retries=3,
        primary=failed_primary,
        recovery=failed_recovery,
    )
    failed_engine = failed_recovery_context.create_engine(lambda _context, _board: failed)
    assert _drive(failed_engine) is Status.FAILURE
    assert failed_primary.initializations == 1
    assert failed_recovery.initializations == 1
    failed_engine.stop()

    cancel_context = _new_context()
    waiting_primary = ScriptedLeaf("waiting", ([Status.RUNNING],))
    recovery = _success_leaf("recovery")
    cancellable = RecoveryNode(
        "cancel",
        execution=cancel_context,
        number_of_retries=2,
        primary=waiting_primary,
        recovery=recovery,
    )
    cancel_engine = cancel_context.create_engine(lambda _context, _board: cancellable)
    assert cancel_engine.tick() is Status.RUNNING
    cancel_context.request_stop(deadline=cancel_context.clock() + 1.0)
    cancel_engine.stop()
    assert waiting_primary.terminations == [Status.INVALID]
    assert recovery.initializations == 0


@pytest.mark.asyncio
async def test_recovery_handoff_failure_and_invalid_primary() -> None:
    """Recovery does not enter another branch when cleanup fails or primary is INVALID."""
    context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("success",),
        cleanup_deferred=True,
        cleanup_fails=True,
    )
    recovery = _success_leaf("recovery")
    root = RecoveryNode(
        "recover",
        execution=context,
        number_of_retries=2,
        primary=cleanup,
        recovery=recovery,
    )
    engine = context.create_engine(lambda _context, _board: root)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(cleanup.cleanup_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    assert recovery.initializations == 0
    engine.stop()

    invalid_context = _new_context()
    invalid_primary = ScriptedLeaf("invalid-primary", ([Status.INVALID],))
    never = _success_leaf("never")
    invalid = RecoveryNode(
        "invalid-recovery",
        execution=invalid_context,
        number_of_retries=1,
        primary=invalid_primary,
        recovery=never,
    )
    for _ in range(2):
        for _node in invalid.tick():
            pass
    assert invalid.status is Status.INVALID
    assert never.initializations == 0
    invalid.stop(Status.INVALID)


@pytest.mark.asyncio
async def test_inverter_maps_terminal_statuses_preserves_running_and_stops_once() -> None:
    """Inverter flips success/failure, preserves running/invalid, and halts independently."""
    context = _new_context()
    child = ScriptedLeaf("child", ([Status.RUNNING, Status.SUCCESS],))
    node = Inverter("invert", execution=context, children=[child])
    engine = context.create_engine(lambda _context, _board: node)
    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.RUNNING
    assert engine.tick() is Status.FAILURE
    engine.stop()
    assert child.terminations == [Status.SUCCESS]

    failure_context = _new_context()
    failing = _failure_leaf()
    inverted = Inverter("invert-failure", execution=failure_context, children=[failing])
    failure_engine = failure_context.create_engine(lambda _context, _board: inverted)
    assert _drive(failure_engine) is Status.SUCCESS
    failure_engine.stop()

    invalid_context = _new_context()
    invalid_child = ScriptedLeaf("invalid", ([Status.INVALID],))
    invalid = Inverter(
        "invert-invalid",
        execution=invalid_context,
        children=[invalid_child],
    )
    for _ in range(2):
        for _node in invalid.tick():
            pass
    assert invalid.status is Status.INVALID
    invalid.stop(Status.INVALID)

    stop_context = _new_context()
    running = ScriptedLeaf("running", ([Status.RUNNING],))
    stoppable = Inverter("stop", execution=stop_context, children=[running])
    stop_engine = stop_context.create_engine(lambda _context, _board: stoppable)
    assert stop_engine.tick() is Status.RUNNING
    stop_context.request_stop(deadline=stop_context.clock() + 1.0)
    stop_engine.stop()
    assert running.terminations == [Status.INVALID]
    stoppable.stop(Status.INVALID)
    assert running.terminations == [Status.INVALID]


@pytest.mark.asyncio
async def test_inverter_waits_for_cleanup_and_rejects_cleanup_failure() -> None:
    """Inverter never turns a successful child into success when cleanup fails."""
    context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=context,
        modes=("success",),
        cleanup_deferred=True,
        cleanup_fails=True,
    )
    node = Inverter("invert-cleanup", execution=context, children=[cleanup])
    engine = context.create_engine(lambda _context, _board: node)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(cleanup.cleanup_started.wait(), timeout=1.0)
    assert engine.tick() is Status.RUNNING
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.FAILURE
    engine.stop()


@pytest.mark.asyncio
async def test_subtree_live_mapping_local_reset_shared_retention_and_late_rejection() -> None:
    """Each SubTree activation maps live storage, resets locals, retains shared output."""
    context = _new_context()
    context.blackboard.set_shared("shared_count", 0)
    parent_scope = context.scope.create_child()
    parent_board = context.blackboard.for_scope(parent_scope)
    parent_board.set("point", 1)
    parent_board.set("result", 0)

    activations: list[Any] = []
    scratch_present: list[bool] = []
    inputs_read: list[int] = []
    input_readonly: list[bool] = []
    namespace_boards: list[Blackboard] = []

    def build_probe(
        child_context: ExecutionContext,
        namespace_board: Blackboard,
    ) -> Behaviour:
        namespace_boards.append(namespace_board)
        ports = PortBindings(
            (
                PortSpec("point", int),
                PortSpec(
                    "result",
                    int,
                    direction=PortDirection.OUT,
                    required=True,
                ),
            ),
            namespace_board,
            inputs={"point": "{point}"},
            outputs={"result": "{result}"},
        )
        environment = _PortEnvironment(
            execution=child_context,
            scope=child_context.current_scope,
            blackboard=namespace_board,
            ports=ports,
        )
        return _SubTreeProbe(
            "probe",
            environment,
            activations=activations,
            scratch_present=scratch_present,
            inputs_read=inputs_read,
            input_readonly=input_readonly,
        )

    subtree = SubTree(
        "Step",
        execution=context,
        tree_factory=build_probe,
        inputs={
            "point": parent_board.reference("point").with_read_only(),
        },
        outputs={"result": parent_board.reference("result")},
    )
    assert subtree.namespace_scope.parent is context.scope
    recovery_observations: list[object] = []

    def recover() -> Status:
        recovery_observations.append(parent_board.get("result"))
        parent_board.set("point", 2)
        old_token = activations[0]
        try:
            namespace_boards[0].set("scratch", 99, activation=old_token)
        except ActivationClosedError:
            recovery_observations.append("late-rejected")
        else:
            recovery_observations.append("late-accepted")
        return Status.SUCCESS

    recovery = CallbackLeaf("recover", recover)
    root = RecoveryNode(
        "root",
        execution=context,
        number_of_retries=1,
        primary=subtree,
        recovery=recovery,
    )
    engine = context.create_engine(lambda _context, _board: root)
    assert _drive(engine) is Status.SUCCESS
    engine.stop()

    assert recovery.ticks == 1
    assert activations[0] is not activations[1]
    assert activations[0].scope is not activations[1].scope
    assert not activations[0].is_active
    assert scratch_present == [False, False]
    assert inputs_read == [1, 2]
    assert input_readonly == [True, True]
    assert recovery_observations == [11, "late-rejected"]
    assert parent_board.get("result") == 12
    assert parent_board.get("point") == 2
    assert context.blackboard.get_shared("shared_count") == 2


@pytest.mark.asyncio
async def test_subtree_running_child_and_cleanup_failure_hold_result() -> None:
    """Subtree propagates RUNNING and holds terminal status until scoped cleanup finishes."""
    running_context = _new_context()
    running_child = ScriptedLeaf("running", ([Status.RUNNING],))
    running_tree = SubTree(
        "running-subtree",
        execution=running_context,
        tree_factory=lambda _context, _board: running_child,
    )
    running_engine = running_context.create_engine(lambda _context, _board: running_tree)
    assert running_engine.tick() is Status.RUNNING
    assert running_engine.tick() is Status.RUNNING
    running_context.request_stop(deadline=running_context.clock() + 1.0)
    running_engine.stop()
    assert running_child.terminations == [Status.INVALID]

    cleanup_context = _new_context()
    cleanup = AsyncGateLeaf(
        "cleanup",
        context=cleanup_context,
        modes=("success",),
        cleanup_deferred=True,
        cleanup_fails=True,
    )
    cleanup_tree = SubTree(
        "cleanup-subtree",
        execution=cleanup_context,
        tree_factory=lambda _context, _board: cleanup,
    )
    cleanup_engine = cleanup_context.create_engine(lambda _context, _board: cleanup_tree)
    assert cleanup_engine.tick() is Status.RUNNING
    await asyncio.wait_for(cleanup.cleanup_started.wait(), timeout=1.0)
    assert cleanup_engine.tick() is Status.RUNNING
    cleanup.cleanup_release.set()
    await asyncio.wait_for(cleanup.cleanup_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert cleanup_engine.tick() is Status.FAILURE
    cleanup_engine.stop()


@pytest.mark.asyncio
async def test_registered_control_factories_build_valid_typed_plans() -> None:
    """Built-in control specs register once and enforce typed condition/retry ports."""

    def success_factory(build: NodeBuildContext) -> Behaviour:
        return ScriptedLeaf(build.spec.node_id, (Status.SUCCESS,))

    def failure_factory(build: NodeBuildContext) -> Behaviour:
        return ScriptedLeaf(build.spec.node_id, (Status.FAILURE,))

    registry = NodeRegistry()
    register_control_nodes(registry)
    with pytest.raises(NodeRegistrationError):
        register_control_nodes(registry)
    registry.register(
        NodeSpec("Succeed", NodeCategory.ACTION, success_factory),
    )
    registry.register(
        NodeSpec("Fail", NodeCategory.ACTION, failure_factory),
    )
    registry.freeze()

    success = NodePlan("Succeed")
    failure = NodePlan("Fail")
    cases = (
        (NodePlan("Sequence", children=(success,)), Status.SUCCESS),
        (NodePlan("Fallback", children=(failure, success)), Status.SUCCESS),
        (NodePlan("ParallelAll", children=(success, success)), Status.SUCCESS),
        (NodePlan("ParallelAny", children=(failure, success)), Status.SUCCESS),
        (NodePlan("Inverter", children=(failure,)), Status.SUCCESS),
        (
            NodePlan(
                "IfThenElse",
                inputs={"condition": False},
                children=(success, failure),
            ),
            Status.FAILURE,
        ),
        (
            NodePlan(
                "RecoveryNode",
                inputs={"number_of_retries": "0"},
                children=(failure, success),
            ),
            Status.FAILURE,
        ),
    )
    for plan, expected in cases:
        context = _new_context()
        engine = context.create_engine(registry.make_tree_factory(plan))
        assert _drive(engine) is expected
        engine.stop()

    missing_condition_context = _new_context()
    missing_condition_plan = NodePlan(
        "IfThenElse",
        inputs={"condition": "{missing}"},
        children=(success, failure),
    )
    missing_engine = missing_condition_context.create_engine(
        registry.make_tree_factory(missing_condition_plan)
    )
    assert missing_engine.tick() is Status.FAILURE
    missing_engine.stop()

    negative_context = _new_context()
    negative_plan = NodePlan(
        "RecoveryNode",
        inputs={"number_of_retries": -1},
        children=(failure, success),
    )
    factory = registry.make_tree_factory(negative_plan)
    with pytest.raises(Exception) as exc_info:
        negative_context.create_engine(factory)
    assert isinstance(exc_info.value.__cause__, NodeCreationError)


@pytest.mark.asyncio
async def test_mixed_controls_validate_depth_and_reject_d_plus_one_before_dispatch() -> None:
    """Mixed control/decorator depth 256 is executable; 257 fails before leaf dispatch."""

    def mixed_tree(depth: int, leaf: Behaviour, context: ExecutionContext) -> Behaviour:
        root = leaf
        for index in range(depth - 1):
            if index % 2 == 0:
                root = Inverter(
                    f"inverter-{index}",
                    execution=context,
                    children=[root],
                )
            else:
                root = Sequence(
                    f"sequence-{index}",
                    execution=context,
                    children=[root],
                )
        return root

    allowed_context = _new_context()
    allowed_leaf = AsyncNoopLeaf("leaf", allowed_context)
    allowed_root = mixed_tree(256, allowed_leaf, allowed_context)
    allowed_engine = allowed_context.create_engine(lambda _context, _board: allowed_root)
    assert allowed_leaf.dispatches == 0
    assert allowed_engine.tick() is Status.RUNNING
    assert allowed_leaf.dispatches == 1
    await asyncio.sleep(0)
    for _ in range(400):
        status = allowed_engine.tick()
        await asyncio.sleep(0)
        if status in (Status.SUCCESS, Status.FAILURE):
            break
    else:
        raise AssertionError("depth-256 mixed tree did not terminate")
    assert status is Status.SUCCESS
    allowed_context.request_stop(deadline=allowed_context.clock() + 1.0)
    allowed_engine.stop()
    assert await allowed_context.scope.wait_cleanup(deadline=allowed_context.clock() + 1.0)

    rejected_context = _new_context()
    rejected_leaf = AsyncNoopLeaf("leaf", rejected_context)
    rejected_root = mixed_tree(257, rejected_leaf, rejected_context)
    with pytest.raises(TreeDepthError, match="257"):
        rejected_context.create_engine(lambda _context, _board: rejected_root)
    assert rejected_leaf.dispatches == 0


def test_context_use_scope_rejects_foreign_scopes_and_detects_unbalanced_pop() -> None:
    """The synchronous scope stack accepts only scopes from the same Goal."""

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
        foreign = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
        child = context.scope.create_child()
        with context.use_scope(child):
            assert context.current_scope is child
        assert context.current_scope is context.scope
        with (
            pytest.raises(TypeError, match="Scope"),
            context.use_scope(cast(Any, object())),
        ):
            pass
        with (
            pytest.raises(ValueError, match="execution context"),
            context.use_scope(foreign.scope.create_child()),
        ):
            pass

        entered = context.use_scope(child)
        with pytest.raises(RuntimeError, match="out of order"), entered:
            context._scope_stack.pop()
            context._scope_stack.append(context.scope)

    asyncio.run(exercise())
