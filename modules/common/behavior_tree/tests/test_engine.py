"""Context construction and behavior-tree engine validation tests."""

from __future__ import annotations

import asyncio
import math
import uuid
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, cast

import py_trees
import pytest
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree import (
    DEFAULT_MAX_EXECUTION_DEPTH,
    Blackboard,
    DuplicateNodeError,
    EngineAlreadyAttemptedError,
    EngineCreationError,
    EngineExecutionError,
    EngineNotCreatedError,
    EngineStoppedError,
    ExecutionContext,
    InvalidTreeError,
    NodeOwnershipError,
    TreeDepthError,
    TreeInterruptedError,
    TreeSetupError,
)

pytestmark = pytest.mark.unit


class RecordingLeaf(Behaviour):
    """Controllable leaf recording synchronous setup, tick, stop, and shutdown."""

    def __init__(
        self,
        *statuses: Status,
        setup_error: Exception | None = None,
        setup_result: object | None = None,
        tick_error: Exception | None = None,
    ) -> None:
        super().__init__("leaf")
        self._statuses = list(statuses) if statuses else [Status.SUCCESS]
        self._setup_error = setup_error
        self._setup_result = setup_result
        self._tick_error = tick_error
        self.setup_count = 0
        self.tick_count = 0
        self.shutdown_count = 0
        self.terminations: list[Status] = []

    def setup(self, **kwargs: Any) -> None:
        self.setup_count += 1
        if self._setup_error is not None:
            raise self._setup_error
        if self._setup_result is not None:
            return cast(None, self._setup_result)

    def update(self) -> Status:
        self.tick_count += 1
        if self._tick_error is not None:
            raise self._tick_error
        if len(self._statuses) == 1:
            return self._statuses[0]
        return self._statuses.pop(0)

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)

    def shutdown(self) -> None:
        self.shutdown_count += 1


class RecordingSequence(py_trees.composites.Sequence):
    """Sequence recording setup calls in a shared trace."""

    def __init__(
        self,
        name: str,
        children: Sequence[Behaviour],
        trace: list[str],
    ) -> None:
        super().__init__(name=name, memory=False, children=children)
        self._trace = trace

    def setup(self, **kwargs: Any) -> None:
        self._trace.append(self.name)


def make_sequence(*children: Behaviour) -> py_trees.composites.Sequence:
    """Create the minimal Phase 1 memory sequence."""
    return py_trees.composites.Sequence(name="root", memory=False, children=children)


def make_chain(depth: int) -> tuple[Behaviour, RecordingLeaf, list[str]]:
    """Iteratively construct a tree with the requested exact execution depth."""
    leaf = RecordingLeaf()
    trace: list[str] = []
    root: Behaviour = leaf
    for index in range(depth - 1):
        root = RecordingSequence(f"sequence-{index}", [root], trace)
    return root, leaf, trace


@pytest.mark.asyncio
async def test_context_properties_and_stop_signal_wake_waiter() -> None:
    """The context exposes isolated dependencies, immutable mapping, and stop wakeup."""
    loop = asyncio.get_running_loop()
    dependency = object()
    source_dependencies = {"sdk": dependency}
    goal_id = uuid.uuid4()
    context = ExecutionContext(
        goal_id=goal_id,
        loop=loop,
        stop_event=asyncio.Event(),
        clock=loop.time,
        dependencies=source_dependencies,
    )
    source_dependencies["sdk"] = object()
    assert context.loop is loop
    assert context.goal_id == goal_id
    assert context.clock == loop.time
    assert context.dependencies["sdk"] is dependency
    with pytest.raises(TypeError):
        cast(dict[str, object], context.dependencies)["new"] = 1
    assert isinstance(context.blackboard, Blackboard)

    started = asyncio.Event()

    async def waiter() -> bool:
        started.set()
        await context.wait_for_stop()
        return context.stop_requested

    task = asyncio.create_task(waiter())
    await started.wait()
    context.request_stop()
    assert await task is True
    await context.wait_for_stop()
    assert not context.scope.is_open
    context.request_stop()


def test_context_validates_constructor_argument_types() -> None:
    """Runtime guards preserve explicit public argument errors despite static types."""
    loop = asyncio.new_event_loop()
    try:
        valid_goal_id = uuid.uuid4()
        with pytest.raises(TypeError, match="goal_id"):
            ExecutionContext(goal_id=cast(Any, "not-a-uuid"), loop=loop)
        with pytest.raises(TypeError, match="loop"):
            ExecutionContext(goal_id=valid_goal_id, loop=cast(Any, object()))
        with pytest.raises(TypeError, match="stop_event"):
            ExecutionContext(
                goal_id=valid_goal_id,
                loop=loop,
                stop_event=cast(Any, object()),
            )
        with pytest.raises(TypeError, match="clock"):
            ExecutionContext(
                goal_id=valid_goal_id,
                loop=loop,
                clock=cast(Any, object()),
            )
        with pytest.raises(TypeError, match="dependencies"):
            ExecutionContext(
                goal_id=valid_goal_id,
                loop=loop,
                dependencies=cast(Any, object()),
            )
    finally:
        loop.close()


def test_context_and_engine_require_owning_running_loop() -> None:
    """Construction and tick fail without the exact owning running event loop."""
    loop = asyncio.new_event_loop()
    try:
        context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
        factory_calls = 0

        def factory(_context: ExecutionContext, _blackboard: Blackboard) -> Behaviour:
            nonlocal factory_calls
            factory_calls += 1
            return make_sequence(RecordingLeaf())

        with pytest.raises(RuntimeError, match="running event loop"):
            context.create_engine(factory)
        assert factory_calls == 0
        with pytest.raises(EngineNotCreatedError):
            _ = context.engine

        ready_loop = asyncio.new_event_loop()
        try:

            async def create() -> Any:
                ready_context = ExecutionContext(
                    goal_id=uuid.uuid4(),
                    loop=asyncio.get_running_loop(),
                )
                return ready_context.create_engine(
                    lambda _context, _blackboard: make_sequence(RecordingLeaf())
                )

            engine = ready_loop.run_until_complete(create())

            async def wrong_loop_tick() -> None:
                with pytest.raises(RuntimeError, match="owning event loop"):
                    engine.tick()
                with pytest.raises(RuntimeError, match="owning event loop"):
                    engine.stop()

            asyncio.run(wrong_loop_tick())
        finally:
            ready_loop.close()
    finally:
        loop.close()


def test_context_cleanup_and_external_stop_validation() -> None:
    """New cleanup and stop-probe hooks reject invalid values and fail closed on errors."""
    loop = asyncio.new_event_loop()
    try:
        goal_id = uuid.uuid4()
        with pytest.raises(TypeError, match="cleanup_timeout_s"):
            ExecutionContext(
                goal_id=goal_id,
                loop=loop,
                cleanup_timeout_s=cast(Any, "slow"),
            )
        with pytest.raises(TypeError, match="cleanup_timeout_s"):
            ExecutionContext(
                goal_id=goal_id,
                loop=loop,
                cleanup_timeout_s=cast(Any, True),
            )
        for invalid_timeout in (0.0, -1.0, math.inf, math.nan):
            with pytest.raises(ValueError, match="cleanup_timeout_s"):
                ExecutionContext(
                    goal_id=goal_id,
                    loop=loop,
                    cleanup_timeout_s=invalid_timeout,
                )
        with pytest.raises(TypeError, match="external_stop_requested"):
            ExecutionContext(
                goal_id=goal_id,
                loop=loop,
                external_stop_requested=cast(Any, object()),
            )

        async def async_probe() -> bool:
            return False

        with pytest.raises(TypeError, match="external_stop_requested"):
            ExecutionContext(
                goal_id=goal_id,
                loop=loop,
                external_stop_requested=cast(Any, async_probe),
            )

        stopped = False

        def probe() -> bool:
            return stopped

        context = ExecutionContext(
            goal_id=goal_id,
            loop=loop,
            cleanup_timeout_s=2.0,
            external_stop_requested=probe,
        )
        assert context.cleanup_timeout_s == 2.0
        assert not context.stop_requested
        stopped = True
        assert context.stop_requested

        def broken_probe() -> bool:
            raise RuntimeError("root probe failed")

        broken = ExecutionContext(
            goal_id=goal_id,
            loop=loop,
            external_stop_requested=broken_probe,
        )
        assert broken.stop_requested
        context.set_cleanup_deadline(25.0)
        assert context.scope.cleanup_deadline == 25.0
    finally:
        loop.close()


def test_context_request_stop_handles_closed_and_unrelated_loops() -> None:
    """request_stop still closes dispatch safely from outside a running owner loop."""
    goal_id = uuid.uuid4()
    target_loop = asyncio.new_event_loop()
    try:
        context = ExecutionContext(
            goal_id=goal_id,
            loop=target_loop,
            cleanup_timeout_s=1.0,
        )
        context.request_stop(deadline=123.0)
        assert context.scope.cleanup_deadline == 123.0
        assert context.stop_requested
        target_loop.run_until_complete(asyncio.sleep(0))
    finally:
        target_loop.close()

    closed_loop = asyncio.new_event_loop()
    closed_context = ExecutionContext(goal_id=goal_id, loop=closed_loop)
    closed_loop.close()
    closed_context.request_stop()
    assert closed_context.stop_requested


@pytest.mark.asyncio
async def test_create_engine_rejects_noncallable_and_custom_awaitable_factories() -> None:
    """Factory shape errors consume the one allowed construction attempt."""
    loop = asyncio.get_running_loop()
    noncallable_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(TypeError, match="callable"):
        noncallable_context.create_engine(cast(Any, None))

    class CustomAwaitable:
        def __await__(self) -> Any:
            if False:
                yield None
            return make_sequence(RecordingLeaf())

    awaiting_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(EngineCreationError, match="synchronously"):
        awaiting_context.create_engine(lambda _context, _blackboard: cast(Any, CustomAwaitable()))


@pytest.mark.asyncio
async def test_engine_constructs_once_ticks_to_terminal_and_stops_idempotently() -> None:
    """One factory result is set up before tick, terminal status latches, and stop is safe."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    leaf = RecordingLeaf(Status.RUNNING, Status.SUCCESS)
    root = make_sequence(leaf)
    captured: list[tuple[ExecutionContext, Blackboard]] = []

    def factory(
        current: ExecutionContext,
        blackboard: Blackboard,
    ) -> Behaviour:
        captured.append((current, blackboard))
        return root

    with pytest.raises(EngineNotCreatedError):
        _ = context.engine
    engine = context.create_engine(factory)
    assert captured == [(context, context.blackboard)]
    assert context.engine is engine
    assert leaf.setup_count == 1
    assert leaf.tick_count == 0
    assert engine.tick() is Status.RUNNING
    assert leaf.tick_count == 1
    assert engine.tick() is Status.SUCCESS
    assert leaf.tick_count == 2
    assert engine.tick() is Status.SUCCESS
    assert leaf.tick_count == 2
    engine.stop()
    engine.stop()
    with pytest.raises(EngineStoppedError):
        engine.tick()
    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(factory)
    with pytest.raises(EngineNotCreatedError):
        _ = context.engine


@pytest.mark.asyncio
async def test_duplicate_construction_attempt_poisons_ready_engine() -> None:
    """A second construction attempt invalidates the first engine even if swallowed."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    leaf = RecordingLeaf()
    first_root = make_sequence(leaf)
    engine = context.create_engine(lambda _context, _blackboard: first_root)
    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(lambda _context, _blackboard: make_sequence(RecordingLeaf()))
    with pytest.raises(EngineNotCreatedError):
        _ = context.engine
    with pytest.raises(EngineExecutionError, match="no longer owns"):
        engine.tick()
    assert leaf.tick_count == 0


@pytest.mark.asyncio
async def test_node_cannot_swallow_duplicate_construction_during_tick() -> None:
    """A swallowed duplicate error still invalidates the currently executing engine."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )

    class DuplicateAttemptLeaf(RecordingLeaf):
        def update(self) -> Status:
            with suppress(EngineAlreadyAttemptedError):
                context.create_engine(lambda _context, _blackboard: self)
            return super().update()

    leaf = DuplicateAttemptLeaf()
    engine = context.create_engine(lambda _context, _blackboard: make_sequence(leaf))
    with pytest.raises(EngineExecutionError, match="invalidated"):
        engine.tick()
    assert leaf.tick_count == 1


@pytest.mark.asyncio
async def test_factory_failure_and_invalid_results_poison_only_this_context() -> None:
    """Factory exceptions and awaitable results retain one failed attempt per Goal."""
    loop = asyncio.get_running_loop()
    failed_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)

    def bad_factory(
        _context: ExecutionContext,
        _blackboard: Blackboard,
    ) -> Behaviour:
        raise LookupError("factory failed")

    with pytest.raises(EngineCreationError) as factory_error:
        failed_context.create_engine(bad_factory)
    assert isinstance(factory_error.value.__cause__, LookupError)
    second_calls = 0

    def second_factory(
        _context: ExecutionContext,
        _blackboard: Blackboard,
    ) -> Behaviour:
        nonlocal second_calls
        second_calls += 1
        return make_sequence(RecordingLeaf())

    with pytest.raises(EngineAlreadyAttemptedError):
        failed_context.create_engine(second_factory)
    assert second_calls == 0

    async_factory_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    created: list[Any] = []

    async def invalid_root() -> Behaviour:
        return make_sequence(RecordingLeaf())

    def returning_coroutine(
        _context: ExecutionContext,
        _blackboard: Blackboard,
    ) -> Behaviour:
        coroutine = invalid_root()
        created.append(coroutine)
        return cast(Any, coroutine)

    with pytest.raises(EngineCreationError, match="synchronously"):
        async_factory_context.create_engine(returning_coroutine)
    assert created[0].cr_frame is None

    healthy = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    engine = healthy.create_engine(lambda _context, _blackboard: make_sequence(RecordingLeaf()))
    assert engine.tick() is Status.SUCCESS


@pytest.mark.asyncio
async def test_invalid_tree_structure_is_rejected_before_any_setup_or_tick() -> None:
    """Wrong roots, children, owners, duplicates, and cycles never run business code."""
    loop = asyncio.get_running_loop()

    wrong_root_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(InvalidTreeError):
        wrong_root_context.create_engine(lambda _context, _blackboard: cast(Any, object()))

    invalid_child_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    invalid_root = make_sequence()
    cast(list[Any], invalid_root.children).append(object())
    with pytest.raises(InvalidTreeError, match="children"):
        invalid_child_context.create_engine(lambda _context, _blackboard: invalid_root)

    parent_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    parent_leaf = RecordingLeaf()
    parent_root = make_sequence(parent_leaf)
    parent_leaf.parent = None
    with pytest.raises(InvalidTreeError, match="parent"):
        parent_context.create_engine(lambda _context, _blackboard: parent_root)

    duplicate_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    shared_leaf = RecordingLeaf()
    duplicate_root = make_sequence()
    duplicate_root.children = [shared_leaf, shared_leaf]
    shared_leaf.parent = duplicate_root
    with pytest.raises(DuplicateNodeError):
        duplicate_context.create_engine(lambda _context, _blackboard: duplicate_root)
    assert shared_leaf.setup_count == 0
    assert shared_leaf.tick_count == 0

    cycle_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    first = RecordingSequence("first", [], [])
    second = RecordingSequence("second", [first], [])
    first.children.append(second)
    first.parent = second
    second.parent = None
    cycle_root = make_sequence(second)
    second.parent = cycle_root
    with pytest.raises(InvalidTreeError):
        cycle_context.create_engine(lambda _context, _blackboard: cycle_root)
    assert first.status is Status.INVALID
    assert second.status is Status.INVALID


@pytest.mark.asyncio
async def test_execution_depth_boundary_is_256_and_too_deep_trees_never_setup() -> None:
    """The measured 256-node boundary succeeds while depth 257 is rejected first."""
    assert DEFAULT_MAX_EXECUTION_DEPTH == 256
    loop = asyncio.get_running_loop()

    allowed_root, allowed_leaf, allowed_trace = make_chain(DEFAULT_MAX_EXECUTION_DEPTH)
    allowed_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    allowed_engine = allowed_context.create_engine(lambda _context, _blackboard: allowed_root)
    assert len(allowed_trace) == DEFAULT_MAX_EXECUTION_DEPTH - 1
    assert allowed_leaf.setup_count == 1
    assert allowed_engine.tick() is Status.SUCCESS
    allowed_engine.stop()

    deep_root, deep_leaf, deep_trace = make_chain(DEFAULT_MAX_EXECUTION_DEPTH + 1)
    deep_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(TreeDepthError, match="257"):
        deep_context.create_engine(lambda _context, _blackboard: deep_root)
    assert deep_trace == []
    assert deep_leaf.setup_count == 0
    assert deep_leaf.tick_count == 0


@pytest.mark.asyncio
async def test_node_reuse_across_engines_is_rejected() -> None:
    """A node already claimed by one Goal cannot enter another Goal's tree."""
    loop = asyncio.get_running_loop()
    leaf = RecordingLeaf()
    first = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    first.create_engine(lambda _context, _blackboard: leaf)
    assert leaf.setup_count == 1
    second = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(NodeOwnershipError):
        second.create_engine(lambda _context, _blackboard: leaf)
    assert leaf.setup_count == 1
    assert leaf.tick_count == 0


@pytest.mark.asyncio
async def test_setup_failure_and_coroutine_setup_clean_completed_nodes() -> None:
    """Synchronous setup failures reject the engine and shut down completed siblings."""
    loop = asyncio.get_running_loop()
    good = RecordingLeaf()
    bad = RecordingLeaf(setup_error=RuntimeError("setup failed"))
    failing_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(TreeSetupError) as setup_error:
        failing_context.create_engine(lambda _context, _blackboard: make_sequence(good, bad))
    assert isinstance(setup_error.value.__cause__, RuntimeError)
    assert good.setup_count == 1
    assert good.shutdown_count == 1
    assert bad.tick_count == 0

    async def invalid_setup() -> None:
        return None

    coroutine = invalid_setup()
    async_leaf = RecordingLeaf(setup_result=coroutine)
    async_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(TreeSetupError, match="synchronous"):
        async_context.create_engine(lambda _context, _blackboard: make_sequence(async_leaf))
    assert coroutine.cr_frame is None


@pytest.mark.asyncio
async def test_stop_during_factory_rejects_tree_with_zero_setup() -> None:
    """A stop observed during factory execution discards the late root."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    leaf = RecordingLeaf()

    def stopping_factory(
        current: ExecutionContext,
        _blackboard: Blackboard,
    ) -> Behaviour:
        current.request_stop()
        return make_sequence(leaf)

    with pytest.raises(TreeInterruptedError):
        context.create_engine(stopping_factory)
    assert leaf.setup_count == 0
    assert leaf.tick_count == 0


@pytest.mark.asyncio
async def test_stop_during_setup_cleans_completed_nodes() -> None:
    """A stop observed while setting up nodes aborts before any tick."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )

    class StoppingLeaf(RecordingLeaf):
        def setup(self, **kwargs: Any) -> None:
            super().setup(**kwargs)
            context.request_stop()

    first = StoppingLeaf()
    second = RecordingLeaf()

    with pytest.raises(TreeInterruptedError):
        context.create_engine(lambda _context, _blackboard: make_sequence(first, second))
    assert first.setup_count == 1
    assert first.shutdown_count == 1
    assert second.setup_count == 0
    assert second.tick_count == 0


@pytest.mark.asyncio
async def test_tick_exception_and_invalid_status_are_latched() -> None:
    """Execution faults propagate once and prevent any later business dispatch."""
    loop = asyncio.get_running_loop()
    failing_leaf = RecordingLeaf(tick_error=RuntimeError("tick failed"))
    failing_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    failing_engine = failing_context.create_engine(
        lambda _context, _blackboard: make_sequence(failing_leaf)
    )
    with pytest.raises(RuntimeError, match="tick failed"):
        failing_engine.tick()
    assert failing_leaf.tick_count == 1
    with pytest.raises(EngineExecutionError) as latched:
        failing_engine.tick()
    assert isinstance(latched.value.__cause__, RuntimeError)
    assert failing_leaf.tick_count == 1
    failing_engine.stop()

    invalid_leaf = RecordingLeaf(Status.INVALID)
    invalid_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    invalid_engine = invalid_context.create_engine(
        lambda _context, _blackboard: make_sequence(invalid_leaf)
    )
    with pytest.raises(EngineExecutionError, match="INVALID"):
        invalid_engine.tick()
    assert invalid_leaf.tick_count == 1
    with pytest.raises(EngineExecutionError):
        invalid_engine.tick()
    assert invalid_leaf.tick_count == 1

    stopped_leaf = RecordingLeaf()
    stopped_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    stopped_engine = stopped_context.create_engine(
        lambda _context, _blackboard: make_sequence(stopped_leaf)
    )
    stopped_context.request_stop()
    with pytest.raises(EngineStoppedError):
        stopped_engine.tick()
    assert stopped_leaf.tick_count == 0
