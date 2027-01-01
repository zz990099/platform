"""Public behavior-tree lifecycle primitives needed by Phase 3 decorators."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator

import pytest
from py_trees.behaviour import Behaviour
from py_trees.common import Status
from py_trees.decorators import Decorator

from command_platform_behavior_tree import ExecutionContext, Operation, Scope

pytestmark = pytest.mark.unit


class _CountingLeaf(Behaviour):
    def __init__(
        self,
        name: str,
        *,
        status: Status = Status.SUCCESS,
        error: Exception | None = None,
    ) -> None:
        super().__init__(name)
        self._status = status
        self._error = error
        self.updates = 0
        self.stop_calls = 0
        self.terminations: list[Status] = []

    def update(self) -> Status:
        self.updates += 1
        if self._error is not None:
            raise self._error
        return self._status

    def terminate(self, new_status: Status) -> None:
        self.terminations.append(new_status)
        if new_status is Status.INVALID:
            self.stop_calls += 1


class _SimulatedClaimDecorator(Decorator):
    """Test-only resource decorator built solely on public lifecycle primitives."""

    def __init__(
        self,
        name: str,
        *,
        child: Behaviour,
        execution: ExecutionContext,
        grant: asyncio.Event,
        cleanup_gate: asyncio.Event,
        cleanup_error: Exception | None = None,
    ) -> None:
        super().__init__(name, child)
        self._execution = execution
        self._grant = grant
        self._cleanup_gate = cleanup_gate
        self._cleanup_error = cleanup_error
        self.authorization_started = asyncio.Event()
        self.authorization_done = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.cleanup_done = asyncio.Event()
        self.cleanup_count = 0
        self._claim_scope: Scope | None = None
        self._child_scope: Scope | None = None
        self._operation: Operation | None = None
        self._authorization_task: asyncio.Task[bool] | None = None
        self._pending_status: Status | None = None
        self._cleanup_scheduled = False

    @property
    def resource_scope(self) -> Scope:
        if self._claim_scope is None:
            raise RuntimeError("decorator has not been initialized")
        return self._claim_scope

    def poll_cleanup(self) -> bool | None:
        """Query the public Scope cleanup state without blocking."""
        return self.resource_scope.poll_cleanup()

    def initialise(self) -> None:
        super().initialise()
        claim_scope = self._execution.current_scope.create_child()
        self._claim_scope = claim_scope
        self._child_scope = None
        self._operation = claim_scope.open_operation(label="simulated-claim")
        self._authorization_task = None
        self._pending_status = None
        self._cleanup_scheduled = False

    async def _wait_for_grant(self) -> bool:
        self.authorization_started.set()
        try:
            await self._grant.wait()
            return True
        finally:
            self.authorization_done.set()

    async def _cleanup(self) -> None:
        self.cleanup_count += 1
        self.cleanup_started.set()
        if self._cleanup_error is not None:
            raise self._cleanup_error
        await self._cleanup_gate.wait()
        self.cleanup_done.set()

    def _deadline(self) -> float:
        scope = self.resource_scope
        existing = scope.cleanup_deadline
        if existing is not None:
            return existing
        return self._execution.clock() + self._execution.cleanup_timeout_s

    def _stop_child_scope(self, *, stop_child: bool = True) -> None:
        child_scope = self._child_scope
        if child_scope is None:
            return
        deadline = self._deadline()
        child_scope.stop(deadline=deadline)
        if stop_child and self.decorated.status is Status.RUNNING:
            with self._execution.use_scope(child_scope):
                self.decorated.stop(Status.INVALID)

    def _schedule_cleanup(self) -> None:
        scope = self.resource_scope
        scope.stop(deadline=self._deadline())
        if self._cleanup_scheduled:
            return
        operation = self._operation
        if operation is None:
            raise RuntimeError("decorator has no operation")
        self._cleanup_scheduled = True
        operation.spawn_cleanup(self._cleanup())

    def _yield_running(self) -> Iterator[Behaviour]:
        self.status = Status.RUNNING
        yield self

    def _yield_terminal(self, status: Status) -> Iterator[Behaviour]:
        self.stop(status)
        yield self

    def _poll_pending(self) -> Iterator[Behaviour]:
        clean = self.poll_cleanup()
        if clean is None:
            yield from self._yield_running()
            return
        if clean is False:
            yield from self._yield_terminal(Status.FAILURE)
            return
        yield from self._yield_terminal(self._pending_status or Status.FAILURE)

    def tick(self) -> Iterator[Behaviour]:
        if self.status is not Status.RUNNING:
            self.initialise()
        if self._pending_status is not None:
            yield from self._poll_pending()
            return

        if self._authorization_task is None:
            operation = self._operation
            if operation is None:
                raise RuntimeError("decorator has no operation")
            self._authorization_task = operation.spawn(self._wait_for_grant())
            yield from self._yield_running()
            return
        if not self._authorization_task.done():
            yield from self._yield_running()
            return

        if self._child_scope is None:
            self._child_scope = self.resource_scope.create_child()
        try:
            with self._execution.use_scope(self._child_scope):
                yield from self.decorated.tick()
        except Exception:
            self._stop_child_scope()
            self._schedule_cleanup()
            self._pending_status = Status.FAILURE
            yield from self._poll_pending()
            return

        observed = self.decorated.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        self._stop_child_scope()
        self._schedule_cleanup()
        self._pending_status = observed
        yield from self._poll_pending()

    def update(self) -> Status:
        """Return the current status; tick performs all decorator transitions."""
        return self.status

    def stop(self, new_status: Status) -> None:
        """Keep repeated terminal stops idempotent for the decorated child."""
        if self.status is new_status:
            return
        super().stop(new_status)

    def terminate(self, new_status: Status) -> None:
        _ = new_status
        operation = self._operation
        if operation is not None:
            operation.stop()
        task = self._authorization_task
        if task is not None and not task.done():
            task.cancel()
        # py_trees Decorator.stop(INVALID) stops the decorated child immediately
        # after terminate(); close this scope here without duplicating that stop.
        self._stop_child_scope(stop_child=new_status is not Status.INVALID)
        self._schedule_cleanup()


def _context() -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        cleanup_timeout_s=1.0,
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    (
        (None, Status.SUCCESS),
        (RuntimeError("child failed"), Status.FAILURE),
    ),
)
async def test_decorator_gates_child_and_cleans_exactly_once(
    error: Exception | None,
    expected: Status,
) -> None:
    """Authorization precedes every child tick; normal/error exits clean once."""
    context = _context()
    grant = asyncio.Event()
    cleanup_gate = asyncio.Event()
    child = _CountingLeaf(
        "child",
        status=Status.SUCCESS,
        error=error,
    )
    decorator = _SimulatedClaimDecorator(
        "authorized",
        child=child,
        execution=context,
        grant=grant,
        cleanup_gate=cleanup_gate,
    )
    engine = context.create_engine(lambda _context, _blackboard: decorator)

    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(decorator.authorization_started.wait(), timeout=1.0)
    assert decorator.resource_scope.parent is context.scope
    assert context.scope.pending_task_count == 1
    assert child.updates == 0
    assert decorator.cleanup_count == 0

    grant.set()
    await asyncio.wait_for(decorator.authorization_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.RUNNING
    assert child.updates == 1
    await asyncio.wait_for(decorator.cleanup_started.wait(), timeout=1.0)
    assert decorator.cleanup_count == 1
    assert decorator.poll_cleanup() is None

    cleanup_gate.set()
    await asyncio.wait_for(decorator.cleanup_done.wait(), timeout=1.0)
    await _wait_until(lambda: decorator.poll_cleanup() is True)
    assert context.scope.pending_task_count == 0
    assert engine.tick() is expected
    assert decorator.cleanup_count == 1
    engine.stop()
    assert decorator.cleanup_count == 1


@pytest.mark.asyncio
async def test_decorator_cleanup_failure_is_reported_once() -> None:
    """A failed cleanup task becomes a failed state query and one terminal failure."""
    context = _context()
    grant = asyncio.Event()
    grant.set()
    cleanup_gate = asyncio.Event()
    child = _CountingLeaf("successful", status=Status.SUCCESS)
    decorator = _SimulatedClaimDecorator(
        "cleanup-fails",
        child=child,
        execution=context,
        grant=grant,
        cleanup_gate=cleanup_gate,
        cleanup_error=RuntimeError("cleanup exploded"),
    )
    engine = context.create_engine(lambda _context, _blackboard: decorator)

    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(decorator.authorization_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(decorator.cleanup_started.wait(), timeout=1.0)
    await _wait_until(lambda: decorator.poll_cleanup() is False)
    assert context.scope.cleanup_failure_reason == "CLEANUP_FAILED"
    assert engine.tick() is Status.FAILURE
    assert decorator.cleanup_count == 1
    engine.stop()
    assert decorator.cleanup_count == 1
    assert context.scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_decorator_stop_is_independent_and_cleans_once() -> None:
    """Stopping one decorator closes its claim scope without stopping a sibling scope."""
    context = _context()
    grant = asyncio.Event()
    grant.set()
    cleanup_gate = asyncio.Event()
    child = _CountingLeaf("running", status=Status.RUNNING)
    decorator = _SimulatedClaimDecorator(
        "independent",
        child=child,
        execution=context,
        grant=grant,
        cleanup_gate=cleanup_gate,
    )
    sibling_scope = context.scope.create_child()
    sibling_operation = sibling_scope.open_operation(label="sibling")
    sibling_done = asyncio.Event()

    async def sibling_work() -> None:
        sibling_done.set()

    engine = context.create_engine(lambda _context, _blackboard: decorator)
    assert engine.tick() is Status.RUNNING
    await asyncio.wait_for(decorator.authorization_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert engine.tick() is Status.RUNNING
    assert decorator.resource_scope.parent is context.scope
    assert child.updates == 1

    decorator.stop(Status.INVALID)
    assert child.stop_calls == 1
    await asyncio.wait_for(decorator.cleanup_started.wait(), timeout=1.0)
    assert decorator.cleanup_count == 1
    assert decorator.poll_cleanup() is None
    assert sibling_scope.is_open
    await asyncio.wait_for(sibling_operation.spawn(sibling_work()), timeout=1.0)
    assert sibling_done.is_set()

    cleanup_gate.set()
    await asyncio.wait_for(decorator.cleanup_done.wait(), timeout=1.0)
    await _wait_until(lambda: decorator.poll_cleanup() is True)
    decorator.stop(Status.INVALID)
    assert child.stop_calls == 1
    assert decorator.cleanup_count == 1
    engine.stop()
