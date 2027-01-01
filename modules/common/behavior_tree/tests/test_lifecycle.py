"""Activation, operation, and scope lifecycle tests."""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

import pytest

from command_platform_behavior_tree import (
    ActivationClosedError,
    DispatchClosedError,
    Scope,
    ScopeClosedError,
    ScopeState,
)

pytestmark = pytest.mark.unit


def test_scope_validates_constructor_arguments() -> None:
    """Invalid loops and clocks are rejected immediately."""
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(TypeError, match="loop"):
            Scope(cast(Any, object()))
        with pytest.raises(TypeError, match="clock"):
            Scope(loop, clock=cast(Any, object()))
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_scope_hierarchy_stops_only_the_selected_subtree() -> None:
    """Child stop is isolated while root stop propagates through every child."""
    scope = Scope(asyncio.get_running_loop())
    left = scope.create_child()
    right = scope.create_child()
    root_token = scope.new_activation(label="root")
    left_token = left.new_activation(label="left")
    right_token = right.new_activation(label="right")

    assert scope.state is ScopeState.OPEN
    assert root_token.scope is scope
    assert root_token.label == "root"
    assert root_token.generation == 1
    assert left_token.generation == 1
    assert root_token.is_active

    left.stop()
    left.stop()
    assert left.state is ScopeState.STOPPED
    assert not left.is_open
    assert not left_token.is_active
    assert root_token.is_active
    assert right_token.is_active
    for action in (left.create_child, left.new_activation, left.open_operation):
        with pytest.raises(ScopeClosedError):
            action()

    scope.stop()
    scope.stop()
    assert scope.state is ScopeState.STOPPED
    assert not root_token.is_active
    assert not right_token.is_active
    with pytest.raises(ScopeClosedError):
        scope.create_child()


@pytest.mark.asyncio
async def test_activation_invalidation_and_scope_stop_are_idempotent() -> None:
    """Explicit invalidation and scope stop permanently close activations."""
    scope = Scope(asyncio.get_running_loop())
    token = scope.new_activation(label="explicit")
    token.ensure_active()
    token.invalidate()
    token.invalidate()
    assert not token.is_active
    with pytest.raises(ActivationClosedError):
        token.ensure_active()

    stopped = scope.new_activation(label="scope-stop")
    scope.stop()
    assert not stopped.is_active
    with pytest.raises(ActivationClosedError):
        stopped.ensure_active()


@pytest.mark.asyncio
async def test_operation_tracks_business_and_cleanup_tasks() -> None:
    """Tasks stay strongly referenced until completion and cleanup remains possible."""
    scope = Scope(asyncio.get_running_loop())
    operation = scope.open_operation(label="business")
    assert operation.scope is scope
    assert operation.label == "business"
    assert not operation.is_stopped

    async def value() -> int:
        return 7

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    task = operation.spawn(value())
    assert operation.pending_task_count == 1
    assert scope.pending_task_count == 1
    assert scope.pending_tasks() == (task,)
    assert await task == 7
    assert operation.pending_task_count == 0
    assert scope.pending_task_count == 0
    assert scope.pending_tasks() == ()

    operation.stop()
    operation.stop()
    assert operation.is_stopped
    with pytest.raises(DispatchClosedError):
        operation.spawn(wait_forever())

    cleanup = operation.spawn_cleanup(value())
    assert await cleanup == 7
    assert scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_scope_stop_closes_operations_but_tracks_inflight_cleanup() -> None:
    """Root stop closes new dispatch while retaining unfinished cleanup tasks."""
    scope = Scope(asyncio.get_running_loop())
    operation = scope.open_operation(label="inflight")
    started = asyncio.Event()
    release = asyncio.Event()

    async def work() -> str:
        started.set()
        await release.wait()
        return "done"

    async def noop() -> None:
        return None

    task = operation.spawn(work())
    await started.wait()
    scope.stop()
    scope.stop()
    assert operation.is_stopped
    with pytest.raises(DispatchClosedError):
        operation.spawn(noop())
    assert scope.pending_task_count == 1

    cleanup = operation.spawn_cleanup(noop())
    release.set()
    assert await task == "done"
    assert await cleanup is None
    assert operation.pending_task_count == 0
    assert scope.pending_task_count == 0


@pytest.mark.asyncio
async def test_task_exception_and_cancellation_are_removed_from_tracking() -> None:
    """Task completion consumes retrievable errors and releases tracking references."""
    scope = Scope(asyncio.get_running_loop())
    operation = scope.open_operation()

    async def fail() -> None:
        raise ValueError("boom")

    failed = operation.spawn(fail())
    with pytest.raises(ValueError, match="boom"):
        await failed
    assert operation.pending_task_count == 0

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    cancelled = operation.spawn(wait_forever())
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert operation.pending_task_count == 0


def test_spawn_requires_a_running_loop() -> None:
    """Tasks cannot be created without a running owner loop."""
    loop = asyncio.new_event_loop()
    try:
        scope = Scope(loop)
        operation = scope.open_operation()

        async def work() -> None:
            return None

        with pytest.raises(RuntimeError, match="require a running event loop"):
            operation.spawn(work())
        with pytest.raises(RuntimeError, match="require a running event loop"):
            operation.spawn_cleanup(work())
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_scope_cleanup_deadline_and_incomplete_marker_fail_wait() -> None:
    """One shared deadline bounds descendants and unresolved cleanup returns False."""
    scope = Scope(asyncio.get_running_loop())
    child = scope.create_child()
    scope.stop(deadline=50.0)
    assert scope.cleanup_deadline == 50.0
    assert child.cleanup_deadline == 50.0
    child.mark_cleanup_incomplete("CLEANUP_FAILED")
    assert scope.cleanup_failure_reason == "CLEANUP_FAILED"
    assert await scope.wait_cleanup(deadline=100.0) is False


@pytest.mark.asyncio
async def test_spawn_and_wait_reject_a_different_running_loop() -> None:
    """The owning event loop is enforced for task creation and cleanup waiting."""
    other_loop = asyncio.new_event_loop()
    try:
        scope = Scope(other_loop)
        operation = scope.open_operation()

        async def work() -> None:
            return None

        with pytest.raises(RuntimeError, match="owning event loop"):
            operation.spawn(work())
        with pytest.raises(RuntimeError, match="owning event loop"):
            await scope.wait_cleanup()
    finally:
        other_loop.close()


@pytest.mark.asyncio
async def test_wait_cleanup_supports_unbounded_success_and_bounded_cancellation() -> None:
    """Cleanup waits for normal completion and cancels remaining tasks at deadline."""
    loop = asyncio.get_running_loop()
    scope = Scope(loop)
    operation = scope.open_operation()
    assert await scope.wait_cleanup()

    started = asyncio.Event()
    release = asyncio.Event()

    async def work() -> None:
        started.set()
        await release.wait()

    task = operation.spawn(work())
    await started.wait()
    operation.stop()
    waiter = asyncio.create_task(scope.wait_cleanup())
    await asyncio.sleep(0)
    assert not waiter.done()
    release.set()
    assert await waiter is True
    await task

    immediate = scope.open_operation()

    async def forever() -> None:
        await asyncio.Event().wait()

    immediate_task = immediate.spawn(forever())
    await asyncio.sleep(0)
    assert await scope.wait_cleanup(deadline=time.monotonic() - 1.0) is False
    with pytest.raises(asyncio.CancelledError):
        await immediate_task

    stubborn_operation = scope.open_operation()
    stubborn_started = asyncio.Event()
    stubborn_release = asyncio.Event()

    async def stubborn() -> None:
        stubborn_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await stubborn_release.wait()

    stubborn_task = stubborn_operation.spawn_cleanup(stubborn())
    await stubborn_started.wait()
    assert await scope.wait_cleanup(deadline=loop.time() + 0.001) is False
    assert stubborn_operation.pending_task_count == 1
    stubborn_release.set()
    await stubborn_task
    assert scope.pending_task_count == 0
