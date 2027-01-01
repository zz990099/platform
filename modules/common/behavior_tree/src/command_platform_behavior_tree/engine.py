"""Validated synchronous py_trees engine bound to one Goal execution context."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from threading import Lock
from typing import TYPE_CHECKING, cast

from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree.lifecycle import require_running_loop

if TYPE_CHECKING:
    from command_platform_behavior_tree.context import ExecutionContext

DEFAULT_MAX_EXECUTION_DEPTH = 256
_OWNER_ATTRIBUTE = "_command_platform_behavior_tree_owner"
_OWNERSHIP_LOCK = Lock()
_UNOWNED = object()


class BehaviorTreeEngineError(RuntimeError):
    """Base error for tree construction and execution."""


class InvalidTreeError(BehaviorTreeEngineError):
    """Raised when a factory result is not a structurally valid py_trees tree."""


class TreeDepthError(InvalidTreeError):
    """Raised when a validated tree exceeds the configured execution depth."""


class DuplicateNodeError(InvalidTreeError):
    """Raised when one node instance is attached more than once."""


class NodeOwnershipError(InvalidTreeError):
    """Raised when a node previously claimed by another engine is reused."""


class TreePreparationError(BehaviorTreeEngineError):
    """Raised when validation succeeds but synchronous setup cannot complete."""


class TreeSetupError(TreePreparationError):
    """Raised when a node setup fails or is not synchronous."""


class TreeInterruptedError(TreePreparationError):
    """Raised when stop closes creation before the engine is ready."""


class EngineExecutionError(BehaviorTreeEngineError):
    """Raised when an engine cannot continue and must not tick again."""


class EngineStoppedError(BehaviorTreeEngineError):
    """Raised when an already stopped or failed engine receives a tick."""


def _validate_tree(root: object, max_depth: int) -> tuple[Behaviour, ...]:
    if not isinstance(root, Behaviour):
        raise InvalidTreeError("tree factory must return a py_trees Behaviour")
    if root.parent is not None:
        raise InvalidTreeError("tree root must not already have a parent")

    seen: set[int] = set()
    order: list[Behaviour] = []
    stack: list[tuple[Behaviour, int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise TreeDepthError(f"execution depth {depth} exceeds the maximum of {max_depth}")
        identity = id(node)
        if identity in seen:
            raise DuplicateNodeError("a node instance is attached more than once")
        seen.add(identity)
        raw_children = getattr(node, "children", None)
        if not isinstance(raw_children, Sequence) or isinstance(
            raw_children, (str, bytes, bytearray)
        ):
            raise InvalidTreeError("node children must be an ordered sequence")
        children = cast(Sequence[object], raw_children)
        order.append(node)
        for child in reversed(children):
            if not isinstance(child, Behaviour):
                raise InvalidTreeError("node children must contain only py_trees Behaviours")
            if child.parent is not node:
                raise InvalidTreeError("child parent does not match its enclosing node")
            stack.append((child, depth + 1))
    return tuple(order)


def _postorder_nodes(root: Behaviour) -> tuple[Behaviour, ...]:
    order: list[Behaviour] = []
    stack: list[tuple[Behaviour, bool]] = [(root, False)]
    while stack:
        node, expanded = stack.pop()
        if expanded:
            order.append(node)
            continue
        stack.append((node, True))
        children = cast(Sequence[Behaviour], node.children)
        for child in reversed(children):
            stack.append((child, False))
    return tuple(order)


def _claim_nodes(nodes: tuple[Behaviour, ...], owner_token: object) -> None:
    with _OWNERSHIP_LOCK:
        for node in nodes:
            if getattr(node, _OWNER_ATTRIBUTE, _UNOWNED) is not _UNOWNED:
                raise NodeOwnershipError("tree contains a node already owned by another engine")
        for node in nodes:
            setattr(node, _OWNER_ATTRIBUTE, owner_token)


def _shutdown_nodes(nodes: Sequence[Behaviour]) -> tuple[BaseException, ...]:
    errors: list[BaseException] = []
    for node in reversed(nodes):
        try:
            node.shutdown()
        except BaseException as exc:
            errors.append(exc)
    return tuple(errors)


def prepare_tree(
    root: object,
    *,
    owner_token: object,
    max_depth: int,
    allow_start: Callable[[], bool],
) -> Behaviour:
    """Validate, claim, synchronously set up, and revalidate one tree."""
    if not allow_start():
        raise TreeInterruptedError("execution stopped before tree validation")
    validated = _validate_tree(root, max_depth)
    validated_root = cast(Behaviour, root)
    _claim_nodes(validated, owner_token)
    completed: list[Behaviour] = []
    try:
        for node in _postorder_nodes(validated_root):
            if not allow_start():
                raise TreeInterruptedError("execution stopped during tree setup")
            try:
                raw_setup: object = node.setup()
            except BaseException as exc:
                raise TreeSetupError(f"node {node.name!r} setup failed") from exc
            if inspect.isawaitable(raw_setup):
                if inspect.iscoroutine(raw_setup):
                    raw_setup.close()
                raise TreeSetupError(f"node {node.name!r} setup must be synchronous")
            completed.append(node)
        if not allow_start():
            raise TreeInterruptedError("execution stopped after tree setup")
        _validate_tree(validated_root, max_depth)
    except BaseException:
        _shutdown_nodes(completed)
        raise
    return validated_root


class BehaviorTreeEngine:
    """One constructed tree whose synchronous tick and stop are owner-loop driven."""

    def __init__(
        self,
        *,
        root: Behaviour,
        context: ExecutionContext,
    ) -> None:
        self._root = root
        self._context = context
        self._terminal_status: Status | None = None
        self._failure: BaseException | None = None
        self._stopped = False
        self._shutdown_complete = False

    def tick(self) -> Status:
        """Advance one cycle and latch natural terminal status without re-entry."""
        require_running_loop(self._context.loop)
        if self._stopped:
            raise EngineStoppedError("behavior-tree engine is stopped")
        if self._failure is not None:
            raise EngineExecutionError("behavior-tree engine has failed") from self._failure
        if not self._context._engine_is_current(self):  # pyright: ignore[reportPrivateUsage]
            error = EngineExecutionError("execution context no longer owns this engine")
            self._failure = error
            self._terminal_status = Status.INVALID
            raise error
        if self._terminal_status is not None:
            return self._terminal_status
        if not self._context.scope.is_open:
            raise EngineStoppedError("behavior-tree scope is stopped")
        try:
            for _node in self._root.tick():
                pass
        except BaseException as exc:
            self._failure = exc
            self._terminal_status = Status.INVALID
            raise
        if not self._context._engine_is_current(self):  # pyright: ignore[reportPrivateUsage]
            error = EngineExecutionError("execution context invalidated this engine during tick")
            self._failure = error
            self._terminal_status = Status.INVALID
            raise error
        status = self._root.status
        if status in (Status.SUCCESS, Status.FAILURE):
            self._terminal_status = status
            self._context.scope._release_closed_children_if_idle()  # pyright: ignore[reportPrivateUsage]
            return status
        if status is not Status.RUNNING:
            error = EngineExecutionError(f"tree root returned non-executable status {status.value}")
            self._failure = error
            self._terminal_status = Status.INVALID
            raise error
        return status

    def stop(self) -> None:
        """Synchronously stop the tree once; asynchronous cleanup remains scoped."""
        require_running_loop(self._context.loop)
        if self._stopped:
            return
        self._stopped = True
        self._root.stop(Status.INVALID)

    def shutdown(self) -> None:
        """Release setup-owned node resources once after stop and scoped cleanup."""
        require_running_loop(self._context.loop)
        if self._shutdown_complete:
            return
        self._shutdown_complete = True
        errors = _shutdown_nodes(_postorder_nodes(self._root))
        if errors:
            self._context.scope.mark_cleanup_incomplete("CLEANUP_FAILED")
        self._context.scope._release_closed_children_if_idle()  # pyright: ignore[reportPrivateUsage]
