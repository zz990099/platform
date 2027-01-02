"""Per-Goal scopes, activation generations, and tracked asynchronous operations."""

from __future__ import annotations

# Pyright: cooperative lifecycle objects in this module intentionally share one Goal lock.
# pyright: reportPrivateUsage=false
import asyncio
import math
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from enum import Enum
from threading import RLock
from typing import Any, cast


class ScopeState(Enum):
    """Dispatch state for one behavior-tree scope."""

    OPEN = "OPEN"
    STOPPED = "STOPPED"


class LifecycleError(RuntimeError):
    """Base error for invalid or expired execution-scope use."""


class ActivationClosedError(LifecycleError):
    """Raised when an expired activation attempts a protected write."""


class ScopeClosedError(LifecycleError):
    """Raised when a stopped scope receives a new dispatch or child scope."""


class DispatchClosedError(LifecycleError):
    """Raised when an operation cannot start new business work."""


@dataclass(slots=True)
class _TaskState:
    required_cleanup: bool
    completed_at: float | None = None


def require_running_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Require execution on one owning running asyncio loop."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError as exc:
        raise RuntimeError(
            "behavior-tree lifecycle operations require a running event loop"
        ) from exc
    if running is not loop:
        raise RuntimeError("behavior-tree lifecycle operations must use the owning event loop")


class Activation:
    """One generation whose protected writes become invalid after stop."""

    __slots__ = ("_active", "_generation", "_label", "_lock", "_scope")

    def __init__(
        self,
        *,
        scope: Scope,
        generation: int,
        label: str,
        lock: Any,
    ) -> None:
        self._scope = scope
        self._generation = generation
        self._label = label
        self._lock = lock
        self._active = True

    @property
    def scope(self) -> Scope:
        """Return the scope that owns this activation."""
        return self._scope

    @property
    def generation(self) -> int:
        """Return the monotonic per-scope activation generation."""
        return self._generation

    @property
    def label(self) -> str:
        """Return the diagnostic activation label."""
        return self._label

    @property
    def is_active(self) -> bool:
        """Return whether this token can still authorize protected writes."""
        with self._lock:
            return self._is_active_locked()

    def _is_active_locked(self) -> bool:
        return self._active and self._scope._is_open_locked()

    def ensure_active(self) -> None:
        """Raise when this activation has been stopped or invalidated."""
        with self._lock:
            self._ensure_active_locked()

    def _ensure_active_locked(self) -> None:
        if not self._is_active_locked():
            raise ActivationClosedError(
                f"activation {self._label!r} generation {self._generation} is closed"
            )

    def invalidate(self) -> None:
        """Permanently invalidate this activation; repeated calls are harmless."""
        with self._lock:
            self._invalidate_locked()

    def _invalidate_locked(self) -> None:
        if not self._active:
            return
        self._active = False
        self._scope._activations.discard(self)


class Operation:
    """One tracked activation that owns asynchronous business and cleanup work."""

    __slots__ = (
        "_activation",
        "_dispatch_open",
        "_label",
        "_lock",
        "_scope",
        "_task_states",
        "_tasks",
    )

    def __init__(
        self,
        *,
        scope: Scope,
        activation: Activation,
        label: str,
        lock: Any,
    ) -> None:
        self._scope = scope
        self._activation = activation
        self._label = label
        self._lock = lock
        self._dispatch_open = True
        self._task_states: dict[asyncio.Task[Any], _TaskState] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def scope(self) -> Scope:
        """Return the owning scope."""
        return self._scope

    @property
    def activation(self) -> Activation:
        """Return the activation generation for this operation."""
        return self._activation

    @property
    def label(self) -> str:
        """Return the diagnostic operation label."""
        return self._label

    @property
    def is_stopped(self) -> bool:
        """Return whether new business dispatch is closed."""
        with self._lock:
            return not self._dispatch_open or not self._scope._is_open_locked()

    @property
    def pending_task_count(self) -> int:
        """Return the number of unfinished tasks retained by this operation."""
        with self._lock:
            return sum(not task.done() for task in self._tasks)

    def spawn[ResultT](
        self,
        coroutine: Coroutine[Any, Any, ResultT],
    ) -> asyncio.Task[ResultT]:
        """Start one business task while this activation still authorizes dispatch."""
        try:
            require_running_loop(self._scope._loop)
        except BaseException:
            coroutine.close()
            raise
        with self._lock:
            if not self._dispatch_open or not self._activation._is_active_locked():
                coroutine.close()
                raise DispatchClosedError(f"operation {self._label!r} is not open for dispatch")
            return self._create_task_locked(coroutine, required_cleanup=False)

    def spawn_cleanup[ResultT](
        self,
        coroutine: Coroutine[Any, Any, ResultT],
    ) -> asyncio.Task[ResultT]:
        """Start one cleanup task even after business dispatch has closed."""
        try:
            require_running_loop(self._scope._loop)
        except BaseException:
            coroutine.close()
            raise
        with self._lock:
            return self._create_task_locked(coroutine, required_cleanup=True)

    def _spawn_business_after_stop[ResultT](
        self,
        coroutine: Coroutine[Any, Any, ResultT],
    ) -> asyncio.Task[ResultT]:
        """Track a post-stop hook whose exception its caller adjudicates."""
        try:
            require_running_loop(self._scope._loop)
        except BaseException:
            coroutine.close()
            raise
        with self._lock:
            return self._create_task_locked(coroutine, required_cleanup=False)

    def _create_task_locked[ResultT](
        self,
        coroutine: Coroutine[Any, Any, ResultT],
        *,
        required_cleanup: bool,
    ) -> asyncio.Task[ResultT]:
        if self._scope._released:
            coroutine.close()
            raise DispatchClosedError(
                f"operation {self._label!r} cannot create tasks after its scope was released"
            )
        state = _TaskState(required_cleanup=required_cleanup)

        async def run_tracked() -> ResultT:
            try:
                return await coroutine
            finally:
                with self._lock:
                    state.completed_at = self._scope._clock()

        task = self._scope._loop.create_task(run_tracked())
        task_any = cast(asyncio.Task[Any], task)
        self._tasks.add(task_any)
        self._task_states[task_any] = state
        self._scope._operations.add(self)

        def close_untracked(task: asyncio.Task[Any]) -> None:
            _ = task
            if state.completed_at is None:
                coroutine.close()

        task.add_done_callback(close_untracked)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._finalize_task_locked(task)

    def _finalize_completed_tasks_locked(self) -> None:
        for task in tuple(self._tasks):
            if task.done():
                self._finalize_task_locked(task)

    def _finalize_task_locked(self, task: asyncio.Task[Any]) -> None:
        state = self._task_states.pop(task, None)
        if state is None:
            return
        self._tasks.discard(task)
        cancelled = task.cancelled()
        failed = (task.cancelling() == 0 and cancelled) or (
            not cancelled and task.exception() is not None
        )
        completed_at = (
            state.completed_at if state.completed_at is not None else self._scope._clock()
        )
        self._scope._record_task_completion_locked(
            required_cleanup=state.required_cleanup,
            failed=failed,
            completed_at=completed_at,
        )
        if not self._dispatch_open and not self._tasks:
            self._scope._operations.discard(self)

    def stop(self) -> None:
        """Close dispatch and invalidate this activation without blocking."""
        with self._lock:
            if not self._dispatch_open:
                return
            self._dispatch_open = False
            self._activation._invalidate_locked()
            if not self._tasks:
                self._scope._operations.discard(self)


class Scope:
    """Hierarchical lifetime boundary for one Goal or branch."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(loop, asyncio.AbstractEventLoop):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("loop must be an asyncio event loop")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._loop = loop
        self._clock = clock
        self._lock = RLock()
        self._parent: Scope | None = None
        self._open = True
        self._children: set[Scope] = set()
        self._activations: set[Activation] = set()
        self._operations: set[Operation] = set()
        self._next_generation = 0
        self._cleanup_deadline: float | None = None
        self._cleanup_failure: str | None = None
        self._cleanup_diagnostic: str | None = None
        self._released = False

    @property
    def state(self) -> ScopeState:
        """Return the current scope dispatch state."""
        with self._lock:
            return ScopeState.OPEN if self._open else ScopeState.STOPPED

    @property
    def parent(self) -> Scope | None:
        """Return this scope's enclosing Goal or branch scope."""
        return self._parent

    @property
    def is_open(self) -> bool:
        """Return whether this scope still permits new dispatch."""
        with self._lock:
            return self._open

    def _is_open_locked(self) -> bool:
        return self._open

    @property
    def pending_task_count(self) -> int:
        """Return unfinished tasks across this scope and its descendants."""
        with self._lock:
            return sum(
                not task.done()
                for current in self._subtree_locked()
                for operation in current._operations
                for task in operation._tasks
            )

    @property
    def cleanup_deadline(self) -> float | None:
        """Return this scope's absolute monotonic cleanup deadline, if fixed."""
        with self._lock:
            return self._cleanup_deadline

    @property
    def cleanup_failure_reason(self) -> str | None:
        """Return the first unresolved-cleanup reason in this scope subtree."""
        with self._lock:
            return self._cleanup_failure_reason_locked()

    def _cleanup_failure_reason_locked(self) -> str | None:
        for current in self._subtree_locked():
            if current._cleanup_failure is not None:
                return current._cleanup_failure
        return None

    @property
    def cleanup_diagnostic(self) -> str | None:
        """Return the first detailed diagnostic retained for unresolved cleanup."""
        with self._lock:
            return self._cleanup_diagnostic_locked()

    def _cleanup_diagnostic_locked(self) -> str | None:
        for current in self._subtree_locked():
            if current._cleanup_diagnostic is not None:
                return current._cleanup_diagnostic
        return None

    def _release_from_parent_if_idle(self) -> bool:
        """Detach one closed, quiescent dynamic scope and seal its operations."""
        with self._lock:
            if self._released or self._open or self._parent is None:
                return False
            self._finalize_completed_tasks_locked()
            if self._pending_tasks_locked():
                return False
            subtree = self._subtree_locked()
            if any(current._open or current._operations for current in subtree):
                return False
            for current in subtree:
                current._released = True
            self._parent._children.discard(self)
            return True

    def _release_closed_children_if_idle(self) -> int:
        """Detach direct closed children that cannot schedule more cleanup work."""
        released = 0
        with self._lock:
            for child in tuple(self._children):
                if child._release_from_parent_if_idle():
                    released += 1
        return released

    def set_cleanup_deadline(self, deadline: float) -> None:
        """Fix one absolute cleanup deadline and never extend an existing one."""
        raw_deadline: object = deadline
        if isinstance(raw_deadline, bool) or not isinstance(
            raw_deadline,
            (int, float),  # pyright: ignore[reportUnnecessaryIsInstance]
        ):
            raise TypeError("cleanup deadline must be a finite number")
        converted = float(raw_deadline)
        if not math.isfinite(converted):
            raise ValueError("cleanup deadline must be a finite number")
        with self._lock:
            for current in self._subtree_locked():
                if current._cleanup_deadline is None:
                    current._cleanup_deadline = converted
                else:
                    current._cleanup_deadline = min(current._cleanup_deadline, converted)

    def mark_cleanup_incomplete(self, reason: str) -> None:
        """Record that necessary cleanup did not complete within its budget."""
        raw_reason: object = reason
        if (
            not isinstance(raw_reason, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not raw_reason.strip()
        ):
            raise ValueError("cleanup failure reason must be a non-empty string")
        with self._lock:
            current: Scope | None = self
            while current is not None:
                if current._cleanup_failure is None:
                    current._cleanup_failure = raw_reason
                current = current._parent

    def record_cleanup_diagnostic(self, diagnostic: str) -> None:
        """Retain detailed cleanup facts without changing the first failure reason."""
        raw_diagnostic: object = diagnostic
        if (
            not isinstance(raw_diagnostic, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or not raw_diagnostic.strip()
        ):
            raise ValueError("cleanup diagnostic must be a non-empty string")
        with self._lock:
            current: Scope | None = self
            while current is not None:
                if current._cleanup_diagnostic is None:
                    current._cleanup_diagnostic = raw_diagnostic
                current = current._parent

    def create_child(self) -> Scope:
        """Create a nested scope that shares this Goal's protection lock."""
        with self._lock:
            if not self._open:
                raise ScopeClosedError("cannot create a child under a stopped scope")
            child = Scope.__new__(Scope)
            child._loop = self._loop
            child._clock = self._clock
            child._lock = self._lock
            child._parent = self
            child._open = True
            child._children = set()
            child._activations = set()
            child._operations = set()
            child._next_generation = 0
            child._cleanup_deadline = self._cleanup_deadline
            child._cleanup_failure = None
            child._cleanup_diagnostic = None
            child._released = False
            self._children.add(child)
            return child

    def new_activation(self, *, label: str = "") -> Activation:
        """Create a new activation generation in this scope."""
        with self._lock:
            if not self._open:
                raise ScopeClosedError("cannot activate a stopped scope")
            return self._new_activation_locked(label)

    def _new_activation_locked(self, label: str) -> Activation:
        self._next_generation += 1
        activation = Activation(
            scope=self,
            generation=self._next_generation,
            label=label,
            lock=self._lock,
        )
        self._activations.add(activation)
        return activation

    def open_operation(self, *, label: str = "") -> Operation:
        """Create and register one operation with an independent activation."""
        with self._lock:
            if not self._open:
                raise ScopeClosedError("cannot open an operation on a stopped scope")
            activation = self._new_activation_locked(label)
            operation = Operation(
                scope=self,
                activation=activation,
                label=label,
                lock=self._lock,
            )
            self._operations.add(operation)
            return operation

    def stop(self, *, deadline: float | None = None) -> None:
        """Close business dispatch and apply an optional shared cleanup deadline."""
        with self._lock:
            if self._released:
                return
            if deadline is not None:
                self.set_cleanup_deadline(deadline)
            if not self._open:
                return
            scopes = self._subtree_locked()
            for current in scopes:
                current._open = False
            for current in scopes:
                for activation in tuple(current._activations):
                    activation._active = False
                current._activations.clear()
                for operation in current._operations:
                    operation._dispatch_open = False
                    operation._activation._active = False
                current._operations = {
                    operation for operation in current._operations if operation._tasks
                }

    def _subtree_locked(self) -> list[Scope]:
        scopes: list[Scope] = []
        stack: list[Scope] = [cast(Scope, self)]
        while stack:
            current = stack.pop()
            scopes.append(current)
            for child in current._children:
                stack.append(child)
        return scopes

    def _pending_tasks_locked(self) -> set[asyncio.Task[Any]]:
        return {
            task
            for current in self._subtree_locked()
            for operation in current._operations
            for task in operation._tasks
            if not task.done()
        }

    def _finalize_completed_tasks_locked(self) -> None:
        for current in self._subtree_locked():
            for operation in tuple(current._operations):
                operation._finalize_completed_tasks_locked()

    def _record_task_completion_locked(
        self,
        *,
        required_cleanup: bool,
        failed: bool,
        completed_at: float,
    ) -> None:
        if self._cleanup_deadline is not None and completed_at > self._cleanup_deadline:
            self.mark_cleanup_incomplete("CLEANUP_TIMEOUT")
        elif required_cleanup and failed:
            self.mark_cleanup_incomplete("CLEANUP_FAILED")

    def pending_tasks(self) -> tuple[asyncio.Task[Any], ...]:
        """Return an immutable snapshot of unfinished tracked tasks for cleanup handling."""
        with self._lock:
            return tuple(self._pending_tasks_locked())

    def _cancel_pending_tasks_locked(self) -> None:
        for task in self._pending_tasks_locked():
            task.cancel()

    def poll_cleanup(self, *, deadline: float | None = None) -> bool | None:
        """Return True clean, None pending, or False failed/expired without blocking."""
        if deadline is not None:
            self.set_cleanup_deadline(deadline)
        with self._lock:
            self._finalize_completed_tasks_locked()
            failure_reason = self._cleanup_failure_reason_locked()
            tasks = self._pending_tasks_locked()
            effective_deadline = self._cleanup_deadline
            expired = effective_deadline is not None and self._clock() >= effective_deadline
            if tasks and expired:
                self.mark_cleanup_incomplete("CLEANUP_TIMEOUT")
                self._cancel_pending_tasks_locked()
                return False
            if tasks:
                return None
            return failure_reason is None

    async def wait_cleanup(self, *, deadline: float | None = None) -> bool:
        """Wait for tracked tasks; on an absolute deadline, cancel and return False."""
        require_running_loop(self._loop)
        if deadline is not None:
            self.set_cleanup_deadline(deadline)
        while True:
            with self._lock:
                self._finalize_completed_tasks_locked()
                cleanup_failed = self._cleanup_failure_reason_locked() is not None
                tasks = self._pending_tasks_locked()
                effective_deadline = self._cleanup_deadline
            if not tasks:
                return not cleanup_failed

            timeout: float | None = None
            if effective_deadline is not None:
                remaining = effective_deadline - self._clock()
                if remaining <= 0:
                    with self._lock:
                        self._finalize_completed_tasks_locked()
                        still_pending = self._pending_tasks_locked()
                        if still_pending:
                            self.mark_cleanup_incomplete("CLEANUP_TIMEOUT")
                            self._cancel_pending_tasks_locked()
                    if not still_pending:
                        continue
                    await asyncio.sleep(0)
                    return False
                timeout = remaining

            _, pending = await asyncio.wait(tasks, timeout=timeout)
            if pending and effective_deadline is not None:
                with self._lock:
                    self._finalize_completed_tasks_locked()
                    still_pending = self._pending_tasks_locked()
                    if still_pending:
                        self.mark_cleanup_incomplete("CLEANUP_TIMEOUT")
                        self._cancel_pending_tasks_locked()
                if not still_pending:
                    continue
                await asyncio.sleep(0)
                return False
