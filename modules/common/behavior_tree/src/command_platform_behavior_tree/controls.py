"""Deterministic behavior-tree controls with bounded branch cleanup."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator, Mapping
from collections.abc import Sequence as SequenceCollection
from typing import cast

from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree.blackboard import Blackboard, BlackboardReference
from command_platform_behavior_tree.context import ExecutionContext
from command_platform_behavior_tree.lifecycle import (
    Activation,
    Scope,
    ScopeClosedError,
)
from command_platform_behavior_tree.ports import (
    NO_PORT_VALUE,
    PortBindingError,
    PortSpec,
)
from command_platform_behavior_tree.registry import (
    NodeBuildContext,
    NodeCategory,
    NodeRegistrationError,
    NodeRegistry,
    NodeSpec,
)

type ConditionSource = bool | Callable[[], object]
type SubTreeFactory = Callable[[ExecutionContext, Blackboard], object]


class ControlError(RuntimeError):
    """Base error for invalid control configuration."""


class ControlConfigError(ControlError):
    """Raised when a control receives invalid children or properties."""


class SubTreeError(ControlError):
    """Raised for invalid subtree mappings or construction."""


def _validate_children(
    node_name: str,
    children: SequenceCollection[Behaviour],
    *,
    minimum: int,
    maximum: int | None,
) -> tuple[Behaviour, ...]:
    validated = tuple(children)
    if len(validated) < minimum or (maximum is not None and len(validated) > maximum):
        upper = "unbounded" if maximum is None else str(maximum)
        raise ControlConfigError(
            f"{node_name} requires {minimum}..{upper} children, got {len(validated)}"
        )
    seen: set[int] = set()
    for child in validated:
        if not isinstance(child, Behaviour):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"{node_name} children must be py_trees Behaviours")
        marker = id(child)
        if marker in seen:
            raise ControlConfigError(f"{node_name} contains one child instance more than once")
        seen.add(marker)
        if child.parent is not None:
            raise ControlConfigError(f"{node_name} child {child.name!r} already has a parent")
    return validated


def _validate_nonnegative_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ControlConfigError(f"{label} must be a non-negative integer")
    if value < 0:
        raise ControlConfigError(f"{label} must be a non-negative integer")
    return value


class _ControlBehaviour(Behaviour):
    """Owner-loop control lifecycle with scoped dispatch and idempotent stops."""

    _MIN_CHILDREN = 1
    _MAX_CHILDREN: int | None = None

    def __init__(
        self,
        name: str,
        execution: ExecutionContext,
        children: SequenceCollection[Behaviour],
    ) -> None:
        if not isinstance(name, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("name must be a string")
        if not name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(execution, ExecutionContext):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("execution must be an ExecutionContext")
        validated = _validate_children(
            type(self).__name__,
            children,
            minimum=self._MIN_CHILDREN,
            maximum=self._MAX_CHILDREN,
        )
        super().__init__(name)
        self.children.extend(validated)
        for child in validated:
            child.parent = self
        self._execution = execution
        self._activation_scope: Scope | None = None
        self._activation: Activation | None = None
        self._stopped_children: set[int] = set()
        self._scope_for_child: dict[int, Scope] = {}

    @property
    def execution(self) -> ExecutionContext:
        """Return the Goal execution context supplied to this control."""
        return self._execution

    def update(self) -> Status:
        """Controls manage their lifecycle through tick."""
        return Status.INVALID

    def initialise(self) -> None:
        """Reset one activation and open its isolated scope under the current branch."""
        super().initialise()
        self._stopped_children.clear()
        self._scope_for_child.clear()
        activation_scope = self._execution.current_scope.create_child()
        activation = activation_scope.new_activation(label=f"control:{self.name}")
        self._activation_scope = activation_scope
        self._activation = activation
        self._on_initialise()

    def terminate(self, new_status: Status) -> None:
        """Close dispatch before stopping children and invalidating this generation."""
        self._on_terminate(new_status)
        scope = self._activation_scope
        activation = self._activation
        try:
            if scope is not None:
                deadline = self._cleanup_deadline(scope)
                self._close_scope_and_stop_running(scope, deadline=deadline)
                scope._release_from_parent_if_idle()  # pyright: ignore[reportPrivateUsage]
        finally:
            self._activation_scope = None
            self._scope_for_child.clear()
            self._activation = None
            if activation is not None:
                activation.invalidate()

    def _ensure_started(self) -> None:
        if self.status is not Status.RUNNING:
            self.initialise()

    def _cleanup_deadline(self, scope: Scope) -> float:
        existing = scope.cleanup_deadline
        if existing is not None:
            return existing
        return self._execution.clock() + self._execution.cleanup_timeout_s

    def _branch_scope_for(self, index: int) -> Scope:
        existing = self._scope_for_child.get(index)
        if existing is not None:
            return existing
        parent = self._activation_scope
        if parent is None:
            raise ControlError(f"{self.name} has no active control scope")
        try:
            branch = parent.create_child()
        except ScopeClosedError:
            self.status = Status.FAILURE
            raise
        self._scope_for_child[index] = branch
        return branch

    def _release_branch_scope(self, index: int, scope: Scope) -> None:
        if self._scope_for_child.get(index) is scope:
            del self._scope_for_child[index]
        scope._release_from_parent_if_idle()  # pyright: ignore[reportPrivateUsage]

    def _tick_child(
        self,
        child: Behaviour,
        scope: Scope,
    ) -> Iterator[Behaviour]:
        with self._execution.use_scope(scope):
            yield from child.tick()

    def _close_scope_and_stop_running(
        self,
        scope: Scope,
        *,
        deadline: float,
    ) -> None:
        scope.stop(deadline=deadline)
        failures: list[tuple[str, Exception]] = []
        for index, child in enumerate(self.children):
            marker = id(child)
            if child.status is not Status.RUNNING or marker in self._stopped_children:
                continue
            self._stopped_children.add(marker)
            child_scope = self._scope_for_child.get(index, scope)
            try:
                with self._execution.use_scope(child_scope):
                    child.stop(Status.INVALID)
            except Exception as exc:
                failures.append((child.name, exc))
        if failures:
            scope.mark_cleanup_incomplete("CLEANUP_FAILED")
            details = "; ".join(
                f"{name!r} ({type(error).__name__}: {error})" for name, error in failures
            )
            raise ControlError(
                f"{self.name} failed to stop running children: {details}"
            ) from failures[0][1]

    @staticmethod
    def _poll_scope(scope: Scope) -> bool | None:
        return scope.poll_cleanup()

    def _yield_running(self) -> Iterator[Behaviour]:
        self.status = Status.RUNNING
        yield self

    def _yield_terminal(self, status: Status) -> Iterator[Behaviour]:
        self.stop(status)
        yield self

    def _on_initialise(self) -> None:
        """Reset subclass-local state for a new activation."""

    def _on_terminate(self, new_status: Status) -> None:
        """Handle subclass-local teardown before the scope is closed."""
        del new_status


class Sequence(_ControlBehaviour):
    """Memory sequence: continue after success, end at the first failure."""

    def _on_initialise(self) -> None:
        self._cursor = 0
        self._handoff_scope: Scope | None = None
        self._handoff_index: int | None = None
        self._handoff_status: Status | None = None

    def tick(self) -> Iterator[Behaviour]:
        """Tick the current child and hand off only after its cleanup completes."""
        self._ensure_started()
        if self._handoff_scope is not None:
            clean = self._poll_scope(self._handoff_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            observed = self._handoff_status
            index = self._handoff_index
            assert index is not None
            self._release_branch_scope(index, self._handoff_scope)
            self._handoff_scope = None
            self._handoff_index = None
            self._handoff_status = None
            if observed is Status.SUCCESS:
                if self._cursor + 1 >= len(self.children):
                    yield from self._yield_terminal(Status.SUCCESS)
                    return
                self._cursor += 1
            elif observed is Status.FAILURE:
                yield from self._yield_terminal(Status.FAILURE)
                return
            else:
                yield from self._yield_terminal(Status.INVALID)
                return

        child = self.children[self._cursor]
        branch_scope = self._branch_scope_for(self._cursor)
        yield from self._tick_child(child, branch_scope)
        observed = child.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
        self._handoff_scope = branch_scope
        self._handoff_index = self._cursor
        self._handoff_status = observed
        yield from self._yield_running()


class Fallback(_ControlBehaviour):
    """Try children in order, switching only after failed-branch cleanup."""

    def _on_initialise(self) -> None:
        self._cursor = 0
        self._handoff_scope: Scope | None = None
        self._handoff_index: int | None = None
        self._handoff_status: Status | None = None

    def tick(self) -> Iterator[Behaviour]:
        """Advance the current branch or complete on success."""
        self._ensure_started()
        if self._handoff_scope is not None:
            clean = self._poll_scope(self._handoff_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            observed = self._handoff_status
            index = self._handoff_index
            assert index is not None
            self._release_branch_scope(index, self._handoff_scope)
            self._handoff_scope = None
            self._handoff_index = None
            self._handoff_status = None
            if observed is Status.SUCCESS:
                yield from self._yield_terminal(Status.SUCCESS)
                return
            if observed is Status.FAILURE:
                if self._cursor + 1 >= len(self.children):
                    yield from self._yield_terminal(Status.FAILURE)
                    return
                self._cursor += 1
            else:
                yield from self._yield_terminal(Status.INVALID)
                return

        child = self.children[self._cursor]
        branch_scope = self._branch_scope_for(self._cursor)
        yield from self._tick_child(child, branch_scope)
        observed = child.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
        self._handoff_scope = branch_scope
        self._handoff_index = self._cursor
        self._handoff_status = observed
        yield from self._yield_running()


class IfThenElse(_ControlBehaviour):
    """Lock one boolean-selected branch per activation and pass its result through."""

    _MIN_CHILDREN = 2
    _MAX_CHILDREN = 2

    def __init__(
        self,
        name: str,
        *,
        execution: ExecutionContext,
        condition: ConditionSource,
        then_child: Behaviour,
        else_child: Behaviour,
    ) -> None:
        if not callable(condition) and not isinstance(condition, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ControlConfigError("condition must be a bool or synchronous callable")
        if callable(condition) and inspect.iscoroutinefunction(condition):
            raise ControlConfigError("condition callable must be synchronous")
        self._condition_source = condition
        super().__init__(name, execution, (then_child, else_child))

    def _on_initialise(self) -> None:
        self._selected = 1
        self._condition_error: str | None = None
        self._handoff_scope: Scope | None = None
        self._handoff_status: Status | None = None
        try:
            raw = (
                self._condition_source()
                if callable(self._condition_source)
                else self._condition_source
            )
            if not isinstance(raw, bool):
                raise TypeError("condition must resolve to a strict bool")
            self._selected = 0 if raw else 1
        except (PortBindingError, TypeError) as exc:
            self._condition_error = str(exc)

    def tick(self) -> Iterator[Behaviour]:
        """Read the condition once, lock one child, and propagate only that result."""
        self._ensure_started()
        if self._condition_error is not None:
            yield from self._yield_terminal(Status.FAILURE)
            return
        if self._handoff_scope is not None:
            clean = self._poll_scope(self._handoff_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            observed = self._handoff_status or Status.FAILURE
            self._release_branch_scope(self._selected, self._handoff_scope)
            self._handoff_scope = None
            self._handoff_status = None
            yield from self._yield_terminal(observed)
            return

        selected = self._selected
        child = self.children[selected]
        branch_scope = self._branch_scope_for(selected)
        yield from self._tick_child(child, branch_scope)
        observed = child.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
        self._handoff_scope = branch_scope
        self._handoff_status = observed
        yield from self._yield_running()


class _Parallel(_ControlBehaviour):
    """Shared deterministic parallel dispatcher with early-decision cleanup."""

    _SUCCESS_ON_ANY = False

    def _on_initialise(self) -> None:
        self._observed: list[Status | None] = [None for _ in self.children]
        self._decision: Status | None = None
        self._cleanup_scope: Scope | None = None

    def _decision_for_status(self, status: Status) -> Status | None:
        observed = self._observed
        if self._SUCCESS_ON_ANY:
            if status is Status.SUCCESS:
                return Status.SUCCESS
            if all(item in (Status.FAILURE, Status.INVALID) for item in observed):
                return Status.FAILURE
            return None
        if status in (Status.FAILURE, Status.INVALID):
            return Status.FAILURE
        if all(item is Status.SUCCESS for item in observed):
            return Status.SUCCESS
        return None

    def tick(self) -> Iterator[Behaviour]:
        """Tick active branches in order and stop remaining branches on a decision."""
        self._ensure_started()
        if self._decision is not None:
            cleanup_scope = self._cleanup_scope
            assert cleanup_scope is not None
            clean = self._poll_scope(cleanup_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            yield from self._yield_terminal(self._decision)
            return

        for index, child in enumerate(self.children):
            if self._observed[index] in (
                Status.SUCCESS,
                Status.FAILURE,
                Status.INVALID,
            ):
                continue
            branch_scope = self._branch_scope_for(index)
            yield from self._tick_child(child, branch_scope)
            status = child.status
            self._observed[index] = status
            if status is Status.RUNNING:
                continue
            branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
            decision = self._decision_for_status(status)
            if decision is None:
                continue
            assert self._activation_scope is not None
            self._close_scope_and_stop_running(
                self._activation_scope,
                deadline=self._cleanup_deadline(self._activation_scope),
            )
            self._decision = decision
            self._cleanup_scope = self._activation_scope
            yield from self._yield_running()
            return

        yield from self._yield_running()


class ParallelAll(_Parallel):
    """Succeed when every branch succeeds; fail early on the first failure."""


class ParallelAny(_Parallel):
    """Succeed on the first success; fail only after every branch fails."""

    _SUCCESS_ON_ANY = True


class RecoveryNode(_ControlBehaviour):
    """Run recovery only after primary failure and only within the local retry budget."""

    _MIN_CHILDREN = 2
    _MAX_CHILDREN = 2

    def __init__(
        self,
        name: str,
        *,
        execution: ExecutionContext,
        number_of_retries: int,
        primary: Behaviour,
        recovery: Behaviour,
    ) -> None:
        self._number_of_retries = _validate_nonnegative_int(
            number_of_retries,
            label="number_of_retries",
        )
        super().__init__(name, execution, (primary, recovery))

    @property
    def number_of_retries(self) -> int:
        """Return the fixed non-negative recovery budget."""
        return self._number_of_retries

    def _on_initialise(self) -> None:
        self._retries_left = self._number_of_retries
        self._phase = "primary"
        self._handoff_scope: Scope | None = None
        self._handoff_index: int | None = None
        self._handoff_status: Status | None = None
        self._handoff_phase: str | None = None

    def tick(self) -> Iterator[Behaviour]:
        """Alternate primary and recovery only after bounded cleanup and success."""
        self._ensure_started()
        while True:
            if self._handoff_scope is not None:
                clean = self._poll_scope(self._handoff_scope)
                if clean is None:
                    yield from self._yield_running()
                    return
                if clean is False:
                    yield from self._yield_terminal(Status.FAILURE)
                    return
                observed = self._handoff_status or Status.FAILURE
                phase = self._handoff_phase
                index = self._handoff_index
                assert index is not None
                self._release_branch_scope(index, self._handoff_scope)
                self._handoff_scope = None
                self._handoff_index = None
                self._handoff_status = None
                self._handoff_phase = None
                if phase == "primary":
                    if observed is Status.SUCCESS:
                        yield from self._yield_terminal(Status.SUCCESS)
                        return
                    if observed is not Status.FAILURE:
                        yield from self._yield_terminal(observed)
                        return
                    if self._retries_left <= 0:
                        yield from self._yield_terminal(Status.FAILURE)
                        return
                    self._phase = "recovery"
                else:
                    if observed is not Status.SUCCESS:
                        yield from self._yield_terminal(observed)
                        return
                    self._retries_left -= 1
                    self._phase = "primary"

            index = 0 if self._phase == "primary" else 1
            child = self.children[index]
            branch_scope = self._branch_scope_for(index)
            yield from self._tick_child(child, branch_scope)
            observed = child.status
            if observed is Status.RUNNING:
                yield from self._yield_running()
                return
            branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
            self._handoff_scope = branch_scope
            self._handoff_index = index
            self._handoff_status = observed
            self._handoff_phase = self._phase
            yield from self._yield_running()
            return


class Inverter(_ControlBehaviour):
    """Swap SUCCESS and FAILURE while preserving RUNNING and INVALID."""

    _MIN_CHILDREN = 1
    _MAX_CHILDREN = 1

    def _on_initialise(self) -> None:
        self._handoff_scope: Scope | None = None
        self._handoff_status: Status | None = None

    @staticmethod
    def _invert(status: Status) -> Status:
        if status is Status.SUCCESS:
            return Status.FAILURE
        if status is Status.FAILURE:
            return Status.SUCCESS
        return status

    def tick(self) -> Iterator[Behaviour]:
        """Tick the decorated child and invert only terminal success/failure."""
        self._ensure_started()
        if self._handoff_scope is not None:
            clean = self._poll_scope(self._handoff_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            observed = self._handoff_status or Status.FAILURE
            self._release_branch_scope(0, self._handoff_scope)
            self._handoff_scope = None
            self._handoff_status = None
            yield from self._yield_terminal(self._invert(observed))
            return

        child = self.children[0]
        branch_scope = self._branch_scope_for(0)
        yield from self._tick_child(child, branch_scope)
        observed = child.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        branch_scope.stop(deadline=self._cleanup_deadline(branch_scope))
        self._handoff_scope = branch_scope
        self._handoff_status = observed
        yield from self._yield_running()


class SubTree(_ControlBehaviour):
    """One independently instantiated tree with live mapped Blackboard locations."""

    _MIN_CHILDREN = 1
    _MAX_CHILDREN = 1

    def __init__(
        self,
        name: str,
        *,
        execution: ExecutionContext,
        tree_factory: SubTreeFactory,
        inputs: Mapping[str, BlackboardReference] | None = None,
        outputs: Mapping[str, BlackboardReference] | None = None,
    ) -> None:
        if not callable(tree_factory) or inspect.iscoroutinefunction(tree_factory):
            raise SubTreeError("tree_factory must be a synchronous callable")
        input_map = {} if inputs is None else dict(inputs)
        output_map = {} if outputs is None else dict(outputs)
        duplicate = set(input_map).intersection(output_map)
        if duplicate:
            raise SubTreeError(f"subtree mapping duplicates child key {next(iter(duplicate))!r}")
        namespace_scope = execution.scope.create_child()
        namespace_board = execution.blackboard.for_scope(namespace_scope)
        try:
            for key, reference in input_map.items():
                if not isinstance(reference, BlackboardReference):  # pyright: ignore[reportUnnecessaryIsInstance]
                    raise SubTreeError("subtree input mappings must be BlackboardReference values")
                if not reference.read_only:
                    raise SubTreeError("subtree input mappings must be read-only")
                namespace_board.bind_alias(key, reference)
            for key, reference in output_map.items():
                if not isinstance(reference, BlackboardReference):  # pyright: ignore[reportUnnecessaryIsInstance]
                    raise SubTreeError("subtree output mappings must be BlackboardReference values")
                if reference.read_only:
                    raise SubTreeError("subtree output mappings must be writable")
                namespace_board.bind_alias(key, reference)
            try:
                with execution._temporary_scope(namespace_scope):  # pyright: ignore[reportPrivateUsage]
                    raw_child = tree_factory(execution, namespace_board)
            except Exception as exc:
                raise SubTreeError("subtree factory failed") from exc
            if inspect.iscoroutine(raw_child):
                raw_child.close()
                raise SubTreeError("subtree factory must return synchronously")
            if inspect.isawaitable(raw_child):
                raise SubTreeError("subtree factory must return synchronously")
            if not isinstance(raw_child, Behaviour):
                raise SubTreeError("subtree factory must return a Behaviour")
            super().__init__(name, execution, (raw_child,))
        except BaseException:
            namespace_scope.stop()
            raise
        self._namespace_scope = namespace_scope
        self._namespace_board = namespace_board
        self._activated_once = False
        self._pending_status: Status | None = None
        self._handoff_scope: Scope | None = None

    @property
    def namespace_scope(self) -> Scope:
        """Return the independent scope used by this reference's local mappings."""
        return self._namespace_scope

    def _on_initialise(self) -> None:
        if self._activated_once:
            self._namespace_board.clear_local()
        self._activated_once = True
        self._pending_status = None
        self._handoff_scope = None

    def tick(self) -> Iterator[Behaviour]:
        """Execute one fresh subtree activation and propagate its result after cleanup."""
        self._ensure_started()
        activation_scope = self._activation_scope
        assert activation_scope is not None
        if self._pending_status is not None:
            clean = self._poll_scope(activation_scope)
            if clean is None:
                yield from self._yield_running()
                return
            if clean is False:
                yield from self._yield_terminal(Status.FAILURE)
                return
            yield from self._yield_terminal(self._pending_status)
            return

        child = self.children[0]
        yield from self._tick_child(child, activation_scope)
        observed = child.status
        if observed is Status.RUNNING:
            yield from self._yield_running()
            return
        activation_scope.stop(deadline=self._cleanup_deadline(activation_scope))
        self._pending_status = observed
        self._handoff_scope = activation_scope
        yield from self._yield_running()


def _sequence_factory(build: NodeBuildContext) -> Behaviour:
    return Sequence(
        build.spec.node_id,
        execution=build.execution,
        children=build.children,
    )


def _fallback_factory(build: NodeBuildContext) -> Behaviour:
    return Fallback(
        build.spec.node_id,
        execution=build.execution,
        children=build.children,
    )


def _if_then_else_factory(build: NodeBuildContext) -> Behaviour:
    ports = build.ports

    def read_condition() -> object:
        return ports.read_input("condition")

    return IfThenElse(
        build.spec.node_id,
        execution=build.execution,
        condition=read_condition,
        then_child=build.children[0],
        else_child=build.children[1],
    )


def _parallel_all_factory(build: NodeBuildContext) -> Behaviour:
    return ParallelAll(
        build.spec.node_id,
        execution=build.execution,
        children=build.children,
    )


def _parallel_any_factory(build: NodeBuildContext) -> Behaviour:
    return ParallelAny(
        build.spec.node_id,
        execution=build.execution,
        children=build.children,
    )


def _recovery_factory(build: NodeBuildContext) -> Behaviour:
    raw = build.ports.read_input("number_of_retries")
    retries = 0 if raw is NO_PORT_VALUE else cast(int, raw)
    return RecoveryNode(
        build.spec.node_id,
        execution=build.execution,
        number_of_retries=retries,
        primary=build.children[0],
        recovery=build.children[1],
    )


def _inverter_factory(build: NodeBuildContext) -> Behaviour:
    return Inverter(
        build.spec.node_id,
        execution=build.execution,
        children=build.children,
    )


_BUILTIN_CONTROL_SOURCE = "built-in-controls"
_BUILTIN_CONTROL_SPECS: tuple[NodeSpec, ...] = (
    NodeSpec(
        "Sequence",
        NodeCategory.CONTROL,
        _sequence_factory,
        min_children=1,
        max_children=None,
    ),
    NodeSpec(
        "Fallback",
        NodeCategory.CONTROL,
        _fallback_factory,
        min_children=1,
        max_children=None,
    ),
    NodeSpec(
        "IfThenElse",
        NodeCategory.CONTROL,
        _if_then_else_factory,
        ports=(PortSpec("condition", bool),),
        min_children=2,
        max_children=2,
    ),
    NodeSpec(
        "ParallelAll",
        NodeCategory.CONTROL,
        _parallel_all_factory,
        min_children=1,
        max_children=None,
    ),
    NodeSpec(
        "ParallelAny",
        NodeCategory.CONTROL,
        _parallel_any_factory,
        min_children=1,
        max_children=None,
    ),
    NodeSpec(
        "RecoveryNode",
        NodeCategory.CONTROL,
        _recovery_factory,
        ports=(PortSpec("number_of_retries", int, default=0),),
        min_children=2,
        max_children=2,
    ),
    NodeSpec(
        "Inverter",
        NodeCategory.DECORATOR,
        _inverter_factory,
        min_children=1,
        max_children=1,
    ),
)


def register_control_nodes(registry: NodeRegistry) -> None:
    """Register the frozen Phase 2 XML control nodes into one mutable registry."""
    if not isinstance(registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("registry must be a NodeRegistry")
    for spec in _BUILTIN_CONTROL_SPECS:
        registry.register(spec, source=_BUILTIN_CONTROL_SOURCE)


def ensure_control_nodes(registry: NodeRegistry) -> None:
    """Ensure the immutable built-in controls are present without masking conflicts."""
    if not isinstance(registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("registry must be a NodeRegistry")
    for spec in _BUILTIN_CONTROL_SPECS:
        existing_source = registry.node_source(spec.node_id)
        if existing_source is None:
            registry.register(spec, source=_BUILTIN_CONTROL_SOURCE)
            continue
        if (
            existing_source != _BUILTIN_CONTROL_SOURCE
            or registry.get_node_spec(spec.node_id) is not spec
        ):
            raise NodeRegistrationError(
                f"built-in control {spec.node_id!r} conflicts with existing "
                f"registration from {existing_source!r}"
            )
