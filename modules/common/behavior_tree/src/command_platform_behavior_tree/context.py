"""Per-Goal execution context and its one-shot engine construction entry."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from enum import Enum
from os import PathLike
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from py_trees.behaviour import Behaviour

from command_platform_behavior_tree.blackboard import Blackboard
from command_platform_behavior_tree.engine import (
    DEFAULT_MAX_EXECUTION_DEPTH,
    BehaviorTreeEngine,
    EngineStoppedError,
    prepare_tree,
)
from command_platform_behavior_tree.lifecycle import Scope, require_running_loop

if TYPE_CHECKING:
    from command_platform_behavior_tree.registry import NodeRegistry

DEFAULT_CLEANUP_TIMEOUT_S = 5.0


class ExecutionContextError(RuntimeError):
    """Base error for one Goal's execution context."""


class EngineStateError(ExecutionContextError):
    """Raised when engine construction violates one-shot context ownership."""


class EngineNotCreatedError(EngineStateError):
    """Raised when execution is accessed before an engine has been constructed."""


class EngineAlreadyAttemptedError(EngineStateError):
    """Raised on any second construction attempt, including after an error."""


class EngineCreationError(ExecutionContextError):
    """Raised when the tree factory fails or violates the synchronous contract."""


class _EngineState(Enum):
    UNCONSTRUCTED = "UNCONSTRUCTED"
    LOADING = "LOADING"
    CONSTRUCTING = "CONSTRUCTING"
    READY = "READY"
    FAILED = "FAILED"


class ExecutionContext:
    """One Goal's isolated blackboard, dependencies, stop signal, and root scope."""

    def __init__(
        self,
        *,
        goal_id: UUID,
        loop: asyncio.AbstractEventLoop,
        stop_event: asyncio.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
        dependencies: Mapping[str, object] | None = None,
        cleanup_timeout_s: float = DEFAULT_CLEANUP_TIMEOUT_S,
        external_stop_requested: Callable[[], bool] | None = None,
        node_registry: NodeRegistry | None = None,
    ) -> None:
        if not isinstance(goal_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("goal_id must be a UUID")
        if not isinstance(loop, asyncio.AbstractEventLoop):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("loop must be an asyncio event loop")
        if stop_event is not None and not isinstance(stop_event, asyncio.Event):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("stop_event must be an asyncio.Event")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if dependencies is not None and not isinstance(dependencies, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("dependencies must be a mapping")
        raw_cleanup_timeout: object = cleanup_timeout_s
        if isinstance(raw_cleanup_timeout, bool) or not isinstance(
            raw_cleanup_timeout,
            (int, float),  # pyright: ignore[reportUnnecessaryIsInstance]
        ):
            raise TypeError("cleanup_timeout_s must be a positive finite number")
        validated_cleanup_timeout = float(raw_cleanup_timeout)
        if not math.isfinite(validated_cleanup_timeout) or validated_cleanup_timeout <= 0:
            raise ValueError("cleanup_timeout_s must be a positive finite number")
        if external_stop_requested is not None and (
            not callable(external_stop_requested)
            or inspect.iscoroutinefunction(external_stop_requested)
        ):
            raise TypeError("external_stop_requested must be a synchronous callable")
        if node_registry is not None:
            from command_platform_behavior_tree.registry import NodeRegistry

            if not isinstance(node_registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise TypeError("node_registry must be a NodeRegistry")
        self._goal_id = goal_id
        self._loop = loop
        self._scope = Scope(loop, clock=clock)
        self._scope_stack: list[Scope] = [self._scope]
        self._blackboard = Blackboard(scope=self._scope)
        self._stop_event = asyncio.Event() if stop_event is None else stop_event
        self._clock = clock
        self._cleanup_timeout_s = validated_cleanup_timeout
        self._external_stop_requested = external_stop_requested
        self._node_registry = node_registry
        self._dependencies: Mapping[str, object] = MappingProxyType(
            {} if dependencies is None else dict(dependencies)
        )
        self._engine_lock = RLock()
        self._engine_state = _EngineState.UNCONSTRUCTED
        self._engine: BehaviorTreeEngine | None = None
        self._invalidated_engine: BehaviorTreeEngine | None = None
        self._owner_token = object()

    @property
    def goal_id(self) -> UUID:
        """Return the immutable Goal identifier."""
        return self._goal_id

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Return the owning event loop."""
        return self._loop

    @property
    def scope(self) -> Scope:
        """Return the root lifetime scope for this Goal."""
        return self._scope

    @property
    def current_scope(self) -> Scope:
        """Return the innermost scope active for the current synchronous tick."""
        return self._scope_stack[-1]

    @contextmanager
    def use_scope(self, scope: Scope) -> Generator[None, None, None]:
        """Push one branch or subtree scope for the duration of a synchronous tick."""
        require_running_loop(self._loop)
        with self._temporary_scope(scope):
            yield

    @contextmanager
    def _temporary_scope(self, scope: Scope) -> Generator[None, None, None]:
        """Push a validated scope during synchronous construction or one owner-loop tick."""
        if not isinstance(scope, Scope):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("scope must be a behavior-tree Scope")
        current: Scope | None = scope
        while current is not None and current is not self._scope:
            current = current._parent  # pyright: ignore[reportPrivateUsage]
        if current is not self._scope or scope._lock is not self._scope._lock:  # pyright: ignore[reportPrivateUsage]
            raise ValueError("scope must belong to this execution context")
        self._scope_stack.append(scope)
        try:
            yield
        finally:
            popped = self._scope_stack.pop()
            if popped is not scope:
                raise RuntimeError("execution scope stack was modified out of order")

    @property
    def blackboard(self) -> Blackboard:
        """Return the isolated shared Blackboard for this Goal."""
        return self._blackboard

    @property
    def clock(self) -> Callable[[], float]:
        """Return the monotonic clock used for deadlines."""
        return self._clock

    @property
    def dependencies(self) -> Mapping[str, object]:
        """Return the read-only mapping of shared execution dependencies."""
        return self._dependencies

    @property
    def node_registry(self) -> NodeRegistry | None:
        """Return the server-supplied frozen node registry for XML loading, if any."""
        return self._node_registry

    @property
    def cleanup_timeout_s(self) -> float:
        """Return this Goal's cleanup budget in seconds."""
        return self._cleanup_timeout_s

    @property
    def engine(self) -> BehaviorTreeEngine:
        """Return the constructed engine, never creating one lazily."""
        with self._engine_lock:
            if self._engine is None:
                raise EngineNotCreatedError("no behavior-tree engine has been constructed")
            return self._engine

    @property
    def stop_requested(self) -> bool:
        """Return whether this execution's stop signal has closed dispatch."""
        if self._stop_event.is_set() or not self._scope.is_open:
            return True
        if self._external_stop_requested is None:
            return False
        try:
            return bool(self._external_stop_requested())
        except Exception:
            return True

    def set_cleanup_deadline(self, deadline: float) -> None:
        """Apply one absolute cleanup deadline to the Goal and its descendant scopes."""
        self._scope.set_cleanup_deadline(deadline)

    def request_stop(self, *, deadline: float | None = None) -> None:
        """Close root dispatch and wake any coroutine waiting on this stop signal."""
        self._scope.stop(deadline=deadline)
        if self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._stop_event.set()
        else:
            self._loop.call_soon_threadsafe(self._stop_event.set)

    async def wait_for_stop(self) -> None:
        """Return immediately after closure or when the owning loop wakes this signal."""
        require_running_loop(self._loop)
        if self.stop_requested:
            return
        await self._stop_event.wait()

    def _allow_engine_creation(self) -> bool:
        with self._engine_lock:
            return self._engine_state is _EngineState.CONSTRUCTING and self._scope.is_open

    def _engine_is_current(self, engine: BehaviorTreeEngine) -> bool:
        with self._engine_lock:
            return self._engine_state is _EngineState.READY and self._engine is engine

    def _take_invalidated_engine(self) -> BehaviorTreeEngine | None:
        with self._engine_lock:
            engine = self._invalidated_engine
            self._invalidated_engine = None
            return engine

    def _take_engine_for_cleanup(self) -> BehaviorTreeEngine | None:
        with self._engine_lock:
            engine = self._engine
            if engine is None:
                engine = self._invalidated_engine
            self._engine = None
            self._invalidated_engine = None
            if engine is not None:
                self._engine_state = _EngineState.FAILED
            return engine

    def _reserve_engine_attempt(self, state: _EngineState) -> None:
        with self._engine_lock:
            if self._engine_state is not _EngineState.UNCONSTRUCTED:
                if self._engine is not None:
                    self._invalidated_engine = self._engine
                self._engine = None
                self._engine_state = _EngineState.FAILED
                raise EngineAlreadyAttemptedError(
                    "each Goal execution may attempt to construct only one engine"
                )
            self._engine_state = state
            self._engine = None

    def _construct_engine(self, tree_factory: TreeFactory) -> BehaviorTreeEngine:
        """Instantiate and validate one tree under an already reserved construction state."""
        try:
            require_running_loop(self._loop)
            if not callable(tree_factory):
                raise TypeError("tree_factory must be callable")
            if not self._scope.is_open:
                raise EngineStoppedError("execution stopped before engine construction")
            try:
                raw_root: object = tree_factory(self, self._blackboard)
            except BaseException as exc:
                raise EngineCreationError("behavior-tree factory failed") from exc
            if inspect.iscoroutine(raw_root):
                raw_root.close()
                raise EngineCreationError("behavior-tree factory must return synchronously")
            if inspect.isawaitable(raw_root):
                raise EngineCreationError("behavior-tree factory must return synchronously")
            root = prepare_tree(
                raw_root,
                owner_token=self._owner_token,
                max_depth=DEFAULT_MAX_EXECUTION_DEPTH,
                allow_start=self._allow_engine_creation,
            )
            engine = BehaviorTreeEngine(root=root, context=self)
            with self._engine_lock:
                state_is_current = self._engine_state is _EngineState.CONSTRUCTING
                if state_is_current:
                    self._engine = engine
                    self._engine_state = _EngineState.READY
            if not state_is_current:
                engine.shutdown()
                raise EngineCreationError("engine construction was invalidated")
            return engine
        except BaseException:
            with self._engine_lock:
                self._engine = None
                self._engine_state = _EngineState.FAILED
            raise

    def create_engine(self, tree_factory: TreeFactory) -> BehaviorTreeEngine:
        """Construct and synchronously validate one fresh engine for this Goal."""
        self._reserve_engine_attempt(_EngineState.CONSTRUCTING)
        return self._construct_engine(tree_factory)

    async def load_behavior_tree(
        self,
        path: str | PathLike[str],
    ) -> BehaviorTreeEngine:
        """Read and validate one local XML root in the background, then bind its engine."""
        self._reserve_engine_attempt(_EngineState.LOADING)
        try:
            require_running_loop(self._loop)
            registry = self._node_registry
            if registry is None:
                raise EngineCreationError("behavior-tree XML loading requires a NodeRegistry")
            if not registry.frozen:
                raise EngineCreationError(
                    "behavior-tree XML loading requires a frozen NodeRegistry"
                )
            if self.stop_requested:
                raise EngineStoppedError("execution stopped before XML loading")
            from command_platform_behavior_tree.xml import (
                load_behavior_tree_plan,
                make_behavior_tree_factory,
            )

            plan = await asyncio.to_thread(
                load_behavior_tree_plan,
                path,
                registry,
            )
            with self._engine_lock:
                if self._engine_state is not _EngineState.LOADING:
                    raise EngineCreationError("behavior-tree XML loading was invalidated")
                if not self._scope.is_open:
                    raise EngineStoppedError("execution stopped before XML engine construction")
                self._engine_state = _EngineState.CONSTRUCTING
            return self._construct_engine(make_behavior_tree_factory(plan, registry))
        except BaseException:
            with self._engine_lock:
                self._engine = None
                self._engine_state = _EngineState.FAILED
            raise


class TreeFactory(Protocol):
    """Synchronous factory receiving the Goal context and isolated Blackboard."""

    def __call__(
        self,
        context: ExecutionContext,
        blackboard: Blackboard,
        /,
    ) -> Behaviour: ...
