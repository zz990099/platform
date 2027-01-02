"""WithResource decorator with one exact, bounded resource Claim lifecycle."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import cast
from uuid import uuid4

from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.common.v1 import task_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    ResourceValidationError,
    validate_acquire_response,
    validate_claim,
    validate_get_claim_response,
    validate_release_response,
    validate_withdraw_response,
)
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    Activation,
    ActivationClosedError,
    DispatchClosedError,
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeRuntime,
    NodeSpec,
    Operation,
    PortBindingError,
    PortSpec,
    Scope,
    ScopeClosedError,
)
from command_platform_sdk import (
    ServiceClient,
    ServiceRejectedError,
    ServiceUnavailableError,
)

WITH_RESOURCE_NODE_ID = "WithResource"
RESOURCE_SITE_ID_DEPENDENCY = "resource_site_id"
DEFAULT_RESOURCE_RPC_TIMEOUT_S = 5.0


class _Phase(StrEnum):
    IDLE = "IDLE"
    ACQUIRING = "ACQUIRING"
    HELD = "HELD"
    CHILD = "CHILD"
    CLEANUP_CHILD = "CLEANUP_CHILD"
    WITHDRAWING = "WITHDRAWING"
    RELEASING = "RELEASING"
    DONE = "DONE"


class _AcquireOutcome(StrEnum):
    BEFORE_SEND = "BEFORE_SEND"
    NO_HOLD = "NO_HOLD"
    GRANTED = "GRANTED"
    UNKNOWN = "UNKNOWN"


class _ReleaseOutcome(StrEnum):
    RELEASED = "RELEASED"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"


class _ClaimStatus(StrEnum):
    GRANTED = "GRANTED"
    BUSY = "BUSY"
    CLOSED = "CLOSED"
    NOT_FOUND = "NOT_FOUND"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class ResourceCleanupDiagnostic:
    """Immutable unresolved-cleanup facts retained for one resource activation."""

    site_id: str
    resource_id: str
    task_id: str
    claim_id: str
    phase: str
    observed_status: str
    reason: str
    deadline_exhausted: bool

    def render_scope_reason(self) -> str:
        """Encode the diagnostic into the existing Scope cleanup reason channel."""
        return (
            "RESOURCE_CLEANUP_UNRESOLVED:"
            f"site_id={self.site_id};"
            f"resource_id={self.resource_id};"
            f"task_id={self.task_id};"
            f"claim_id={self.claim_id};"
            f"phase={self.phase};"
            f"observed={self.observed_status};"
            f"reason={self.reason};"
            f"deadline_exhausted={str(self.deadline_exhausted).lower()}"
        )


@dataclass(frozen=True, slots=True)
class _AcquireResult:
    outcome: _AcquireOutcome
    reason: str


@dataclass(slots=True)
class _ActivationState:
    activation: Activation
    operation: Operation
    claim: resource_pb2.Claim
    work_scope: Scope
    child_scope: Scope
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    phase: _Phase = _Phase.IDLE
    stopping: bool = False
    child_status: Status | None = None
    cleanup_deadline: float | None = None
    result: Status | None = None
    failure_reason: str | None = None
    cleanup_diagnostic: ResourceCleanupDiagnostic | None = None
    task: asyncio.Task[None] | None = None


def _require_rpc_timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("rpc_timeout_s must be a positive finite number")
    converted = float(value)
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError("rpc_timeout_s must be a positive finite number")
    return converted


class _WithResourceNode(Behaviour):
    """Acquire one exact Claim, tick one child, then release or abandon it."""

    def __init__(
        self,
        build: NodeBuildContext,
        *,
        runtime: NodeRuntime,
        site_id: str,
        rpc_timeout_s: float,
    ) -> None:
        if len(build.children) != 1:
            raise TypeError("WithResource requires exactly one child")
        child = build.children[0]
        if not isinstance(child, Behaviour):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("WithResource child must be a py_trees Behaviour")
        if child.parent is not None:
            raise ValueError("WithResource child already has a parent")
        super().__init__(build.spec.node_id)
        self._execution = build.execution
        self._ports = build.ports
        self._runtime = runtime
        self._site_id = site_id
        self._rpc_timeout_s = rpc_timeout_s
        self._scope: Scope | None = None
        self._activation: Activation | None = None
        self._state: _ActivationState | None = None
        self._last_failure_reason: str | None = None
        self._last_cleanup_diagnostic: ResourceCleanupDiagnostic | None = None
        self.children.append(child)
        child.parent = self

    @property
    def last_failure_reason(self) -> str | None:
        """Return the current or most recent bounded failure diagnostic."""
        start = self._state.failure_reason if self._state is not None else None
        return start or self._last_failure_reason

    @property
    def last_cleanup_diagnostic(self) -> ResourceCleanupDiagnostic | None:
        """Return the first unresolved cleanup record retained for this execution."""
        if self._state is not None and self._state.cleanup_diagnostic is not None:
            return self._state.cleanup_diagnostic
        return self._last_cleanup_diagnostic

    def initialise(self) -> None:
        """Create an isolated activation scope under the current branch."""
        super().initialise()
        parent_scope = self._execution.current_scope
        activation_scope = parent_scope.create_child()
        self._scope = activation_scope
        self._activation = activation_scope.new_activation(label=f"with_resource:{self.name}")
        self._state = None
        self._last_failure_reason = None

    def terminate(self, new_status: Status) -> None:
        """Close dispatch and wake any owned lifecycle task before invalidation."""
        state = self._state
        if state is not None:
            state.stopping = True
            state.stop_event.set()
            state.wake.set()
            deadline = self._ensure_cleanup_deadline(state)
            state.work_scope.stop(deadline=deadline)
        elif self._scope is not None:
            self._scope.stop(deadline=self._execution.clock() + self._execution.cleanup_timeout_s)
        activation = self._activation
        self._activation = None
        if activation is not None:
            activation.invalidate()
        super().terminate(new_status)

    def tick(self) -> Iterator[Behaviour]:
        """Start one activation, tick the authorized child, or deliver the result."""
        if self.status is not Status.RUNNING:
            self.initialise()
        state = self._state
        if state is None:
            initial = self._start_activation()
            if initial is not None:
                yield from self._yield_terminal(initial)
                return
            yield from self._yield_running()
            return
        if state.result is not None:
            if state.failure_reason is not None:
                self._last_failure_reason = state.failure_reason
            yield from self._yield_terminal(state.result)
            return
        if state.phase is _Phase.HELD:
            state.phase = _Phase.CHILD
        if state.phase is _Phase.CHILD:
            child = self.children[0]
            with self._execution.use_scope(state.child_scope):
                yield from child.tick()
            observed = child.status
            if observed is Status.RUNNING:
                yield from self._yield_running()
                return
            state.child_status = observed
            state.phase = _Phase.CLEANUP_CHILD
            deadline = self._ensure_cleanup_deadline(state)
            state.child_scope.stop(deadline=deadline)
            state.wake.set()
        yield from self._yield_running()

    def update(self) -> Status:
        """Lifecycle work is advanced through this decorator's tick generator."""
        return Status.INVALID

    def _start_activation(self) -> Status | None:
        try:
            header = cast(task_pb2.TaskHeader, self._ports.read_input("header"))
            resource_id = cast(str, self._ports.read_input("resource_id"))
        except PortBindingError as exc:
            self._last_failure_reason = f"INPUT_ERROR:{type(exc).__name__}"
            return Status.FAILURE
        activation = self._activation
        activation_scope = self._scope
        if (
            activation is None
            or activation_scope is None
            or self._execution.stop_requested
            or not activation_scope.is_open
            or not activation.is_active
        ):
            self._last_failure_reason = "DISPATCH_CLOSED"
            return Status.FAILURE
        claim = resource_pb2.Claim(
            resource=resource_pb2.ResourceKey(
                site_id=self._site_id,
                resource_id=resource_id,
            ),
            task_id=header.task_id,
            claim_id=str(uuid4()),
        )
        try:
            validate_claim(claim, expected_site_id=self._site_id)
        except (ResourceValidationError, TypeError) as exc:
            self._last_failure_reason = f"INPUT_ERROR:{type(exc).__name__}"
            return Status.FAILURE

        operation: Operation | None = None
        child_scope = None
        try:
            operation = activation_scope.open_operation(
                label=f"with_resource:{self.name}:{claim.claim_id}"
            )
            child_scope = activation_scope.create_child()
            state = _ActivationState(
                activation=activation,
                operation=operation,
                claim=claim,
                work_scope=activation_scope,
                child_scope=child_scope,
                phase=_Phase.ACQUIRING,
            )
            self._state = state
            state.task = operation.spawn(self._run_lifecycle(state))
        except (ActivationClosedError, DispatchClosedError, ScopeClosedError):
            if operation is not None:
                operation.stop()
            if child_scope is not None:
                child_scope.stop(
                    deadline=self._execution.clock() + self._execution.cleanup_timeout_s
                )
            self._state = None
            self._last_failure_reason = "DISPATCH_CLOSED"
            return Status.FAILURE
        return None

    async def _run_lifecycle(self, state: _ActivationState) -> None:
        try:
            acquisition = await self._acquire(state)
            if acquisition.outcome in {
                _AcquireOutcome.BEFORE_SEND,
                _AcquireOutcome.NO_HOLD,
            }:
                state.failure_reason = acquisition.reason
                state.result = Status.FAILURE
                return
            if acquisition.outcome is _AcquireOutcome.UNKNOWN:
                state.failure_reason = acquisition.reason
                state.phase = _Phase.WITHDRAWING
                await self._abandon(state)
                return

            if self._dispatch_closed(state):
                state.phase = _Phase.RELEASING
                await self._release_and_finish(state, candidate=None)
                return
            state.phase = _Phase.HELD
            state.wake.set()
            await self._wait_for_child_or_stop(state)

            deadline = self._ensure_cleanup_deadline(state)
            state.child_scope.stop(deadline=deadline)
            if state.child_status is None:
                self._stop_child(state)
            if not await self._wait_scope_cleanup(state.child_scope, deadline):
                self._fail_unresolved(
                    state,
                    "CHILD_CLEANUP_UNRESOLVED",
                    state.child_scope.cleanup_failure_reason or "CLEANUP_FAILED",
                )
                return
            candidate = None if self._dispatch_closed(state) else state.child_status
            state.phase = _Phase.RELEASING
            await self._release_and_finish(state, candidate=candidate)
        except asyncio.CancelledError:
            state.failure_reason = "CANCELED"
            state.result = Status.FAILURE
            raise
        except Exception as exc:
            self._fail_unresolved(state, f"RESOURCE_INTERNAL_ERROR:{type(exc).__name__}", "ERROR")
        finally:
            state.phase = _Phase.DONE
            state.wake.set()

    async def _acquire(self, state: _ActivationState) -> _AcquireResult:
        if self._dispatch_closed(state):
            return _AcquireResult(_AcquireOutcome.BEFORE_SEND, "DISPATCH_CLOSED")
        binding = RESOURCE_SERVICE_BINDINGS.acquire
        try:
            client = self._runtime.service_client(binding.uid, binding.spec)
        except Exception as exc:
            return _AcquireResult(
                _AcquireOutcome.BEFORE_SEND,
                f"ACQUIRE_RUNTIME_ERROR:{type(exc).__name__}",
            )
        if self._dispatch_closed(state):
            return _AcquireResult(_AcquireOutcome.BEFORE_SEND, "DISPATCH_CLOSED")
        call_task = asyncio.create_task(
            client.call(
                resource_pb2.AcquireRequest(claim=state.claim),
                timeout=self._rpc_timeout_s,
            )
        )
        stop_task = asyncio.create_task(self._wait_for_stop(state))
        try:
            done, _pending = await asyncio.wait(
                (call_task, stop_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if call_task not in done:
                return _AcquireResult(_AcquireOutcome.UNKNOWN, "ACQUIRE_STOPPED_IN_FLIGHT")
            return self._classify_acquire(call_task)
        finally:
            for task in (call_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(call_task, stop_task, return_exceptions=True)

    def _classify_acquire(
        self,
        task: asyncio.Task[resource_pb2.AcquireResponse],
    ) -> _AcquireResult:
        if task.cancelled():
            return _AcquireResult(_AcquireOutcome.UNKNOWN, "ACQUIRE_CANCELLED")
        try:
            response = task.result()
        except ServiceUnavailableError:
            return _AcquireResult(_AcquireOutcome.NO_HOLD, "ACQUIRE_UNAVAILABLE")
        except ServiceRejectedError:
            return _AcquireResult(_AcquireOutcome.NO_HOLD, "ACQUIRE_REJECTED")
        except Exception as exc:
            return _AcquireResult(
                _AcquireOutcome.UNKNOWN,
                f"ACQUIRE_ERROR:{type(exc).__name__}",
            )
        try:
            validated = validate_acquire_response(response)
        except (ResourceValidationError, TypeError) as exc:
            return _AcquireResult(
                _AcquireOutcome.UNKNOWN,
                f"ACQUIRE_INVALID_RESPONSE:{type(exc).__name__}",
            )
        if validated.status == resource_pb2.AcquireResponse.STATUS_GRANTED:
            return _AcquireResult(_AcquireOutcome.GRANTED, "ACQUIRE_GRANTED")
        if validated.status == resource_pb2.AcquireResponse.STATUS_BUSY:
            return _AcquireResult(_AcquireOutcome.NO_HOLD, "ACQUIRE_BUSY")
        return _AcquireResult(_AcquireOutcome.NO_HOLD, "ACQUIRE_CLOSED")

    async def _wait_for_stop(self, state: _ActivationState) -> None:
        if self._dispatch_closed(state):
            return
        event_task = asyncio.create_task(state.stop_event.wait())
        root_task = asyncio.create_task(self._execution.wait_for_stop())
        try:
            await asyncio.wait(
                (event_task, root_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (event_task, root_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(event_task, root_task, return_exceptions=True)

    async def _wait_for_child_or_stop(self, state: _ActivationState) -> None:
        while state.child_status is None and not self._dispatch_closed(state):
            state.wake.clear()
            wake_task = asyncio.create_task(state.wake.wait())
            stop_task = asyncio.create_task(self._execution.wait_for_stop())
            try:
                await asyncio.wait(
                    (wake_task, stop_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (wake_task, stop_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(wake_task, stop_task, return_exceptions=True)

    async def _abandon(self, state: _ActivationState) -> None:
        deadline = self._ensure_cleanup_deadline(state)
        state.child_scope.stop(deadline=deadline)
        withdraw_binding = RESOURCE_SERVICE_BINDINGS.withdraw
        try:
            withdraw_client = self._runtime.service_client(
                withdraw_binding.uid,
                withdraw_binding.spec,
            )
        except Exception as exc:
            self._fail_unresolved(
                state,
                f"WITHDRAW_RUNTIME_ERROR:{type(exc).__name__}",
                "RUNTIME_ERROR",
            )
            return
        timeout = self._remaining_rpc_timeout(deadline)
        if timeout is None:
            self._fail_unresolved(state, "WITHDRAW_NO_BUDGET", "NO_BUDGET")
            return
        try:
            withdraw_response = await withdraw_client.call(
                resource_pb2.WithdrawRequest(claim=state.claim),
                timeout=timeout,
            )
            validate_withdraw_response(withdraw_response)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            observed = self._exception_status(exc, "WITHDRAW_INVALID_RESPONSE")
        else:
            state.result = Status.FAILURE
            return

        status, observed = await self._get_claim_status(state, deadline)
        if status in {_ClaimStatus.CLOSED, _ClaimStatus.BUSY}:
            state.failure_reason = (
                f"{state.failure_reason or 'ACQUIRE_UNKNOWN'};"
                f"WITHDRAW_UNKNOWN_GET_CLAIM_{status.value}"
            )
            state.result = Status.FAILURE
            return
        self._fail_unresolved(state, "WITHDRAW_UNRESOLVED", observed)

    async def _release_and_finish(
        self,
        state: _ActivationState,
        *,
        candidate: Status | None,
    ) -> None:
        deadline = self._ensure_cleanup_deadline(state)
        state.child_scope.stop(deadline=deadline)
        release_binding = RESOURCE_SERVICE_BINDINGS.release
        try:
            release_client = self._runtime.service_client(
                release_binding.uid,
                release_binding.spec,
            )
        except Exception as exc:
            self._fail_unresolved(
                state,
                f"RELEASE_RUNTIME_ERROR:{type(exc).__name__}",
                "RUNTIME_ERROR",
            )
            return

        first, first_observed = await self._release_once(
            release_client,
            state,
            deadline,
        )
        if first is _ReleaseOutcome.RELEASED:
            self._finish_released(state, candidate)
            return
        if first is _ReleaseOutcome.MISMATCH:
            self._fail_unresolved(state, "RELEASE_MISMATCH", first_observed)
            return

        query_status, query_observed = await self._get_claim_status(state, deadline)
        if query_status is _ClaimStatus.CLOSED:
            self._finish_released(state, candidate)
            return
        if query_status is not _ClaimStatus.GRANTED:
            self._fail_unresolved(state, "RELEASE_UNCONFIRMED", query_observed)
            return

        second, second_observed = await self._release_once(
            release_client,
            state,
            deadline,
        )
        if second is _ReleaseOutcome.RELEASED:
            self._finish_released(state, candidate)
            return
        if second is _ReleaseOutcome.MISMATCH:
            self._fail_unresolved(state, "RELEASE_MISMATCH", second_observed)
            return
        final_status, final_observed = await self._get_claim_status(state, deadline)
        if final_status is _ClaimStatus.CLOSED:
            self._finish_released(state, candidate)
            return
        self._fail_unresolved(state, "RELEASE_UNCONFIRMED", final_observed)

    async def _release_once(
        self,
        client: ServiceClient[resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse],
        state: _ActivationState,
        deadline: float,
    ) -> tuple[_ReleaseOutcome, str]:
        timeout = self._remaining_rpc_timeout(deadline)
        if timeout is None:
            return _ReleaseOutcome.UNKNOWN, "NO_BUDGET"
        try:
            response = await client.call(
                resource_pb2.ReleaseRequest(claim=state.claim),
                timeout=timeout,
            )
            validated = validate_release_response(response)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _ReleaseOutcome.UNKNOWN, self._exception_status(
                exc,
                "RELEASE_INVALID_RESPONSE",
            )
        if validated.status == resource_pb2.ReleaseResponse.STATUS_RELEASED:
            return _ReleaseOutcome.RELEASED, "RELEASED"
        return _ReleaseOutcome.MISMATCH, "MISMATCH"

    async def _get_claim_status(
        self,
        state: _ActivationState,
        deadline: float,
    ) -> tuple[_ClaimStatus, str]:
        binding = RESOURCE_SERVICE_BINDINGS.get_claim
        try:
            client = self._runtime.service_client(binding.uid, binding.spec)
        except Exception as exc:
            return _ClaimStatus.UNAVAILABLE, f"RUNTIME_ERROR:{type(exc).__name__}"
        timeout = self._remaining_rpc_timeout(deadline)
        if timeout is None:
            return _ClaimStatus.UNAVAILABLE, "NO_BUDGET"
        try:
            response = await client.call(
                resource_pb2.GetRequest(claim=state.claim),
                timeout=timeout,
            )
            validated = validate_get_claim_response(response)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _ClaimStatus.UNAVAILABLE, self._exception_status(
                exc,
                "GET_CLAIM_INVALID_RESPONSE",
            )
        if validated.status == resource_pb2.GetResponse.STATUS_CLOSED:
            return _ClaimStatus.CLOSED, "CLOSED"
        if validated.status == resource_pb2.GetResponse.STATUS_GRANTED:
            return _ClaimStatus.GRANTED, "GRANTED"
        if validated.status == resource_pb2.GetResponse.STATUS_BUSY:
            return _ClaimStatus.BUSY, "BUSY"
        return _ClaimStatus.NOT_FOUND, "NOT_FOUND"

    def _stop_child(self, state: _ActivationState) -> None:
        child = self.children[0]
        if child.status is not Status.RUNNING:
            return
        try:
            with self._execution.use_scope(state.child_scope):
                child.stop(Status.INVALID)
        except Exception:
            state.child_scope.mark_cleanup_incomplete("CLEANUP_FAILED")

    async def _wait_scope_cleanup(self, scope: Scope, deadline: float) -> bool:
        while True:
            result = scope.poll_cleanup(deadline=deadline)
            if result is not None:
                return result
            await asyncio.sleep(0.001)

    def _finish_released(
        self,
        state: _ActivationState,
        candidate: Status | None,
    ) -> None:
        if self._dispatch_closed(state):
            state.failure_reason = "DISPATCH_CLOSED"
            state.result = Status.FAILURE
            return
        if candidate is Status.SUCCESS:
            state.failure_reason = None
            state.result = Status.SUCCESS
            return
        if candidate is Status.FAILURE:
            state.failure_reason = "CHILD_FAILURE"
            state.result = Status.FAILURE
            return
        state.failure_reason = "INVALID_CHILD_STATUS"
        state.result = Status.FAILURE

    def _fail_unresolved(
        self,
        state: _ActivationState,
        reason: str,
        observed: str,
    ) -> None:
        deadline = self._ensure_cleanup_deadline(state)
        diagnostic = ResourceCleanupDiagnostic(
            site_id=state.claim.resource.site_id,
            resource_id=state.claim.resource.resource_id,
            task_id=state.claim.task_id,
            claim_id=state.claim.claim_id,
            phase=state.phase.value,
            observed_status=observed,
            reason=reason,
            deadline_exhausted=self._execution.clock() >= deadline,
        )
        state.cleanup_diagnostic = diagnostic
        state.failure_reason = reason
        state.result = Status.FAILURE
        self._last_cleanup_diagnostic = diagnostic
        rendered = diagnostic.render_scope_reason()
        state.work_scope.record_cleanup_diagnostic(rendered)
        state.work_scope.mark_cleanup_incomplete(rendered)

    def _ensure_cleanup_deadline(self, state: _ActivationState) -> float:
        if state.cleanup_deadline is None:
            existing = state.work_scope.cleanup_deadline
            state.cleanup_deadline = (
                existing
                if existing is not None
                else self._execution.clock() + self._execution.cleanup_timeout_s
            )
        state.work_scope.set_cleanup_deadline(state.cleanup_deadline)
        return state.cleanup_deadline

    def _remaining_rpc_timeout(self, deadline: float) -> float | None:
        remaining = deadline - self._execution.clock()
        if remaining <= 0:
            return None
        return min(self._rpc_timeout_s, remaining)

    @staticmethod
    def _exception_status(exc: Exception, invalid_label: str) -> str:
        if isinstance(exc, (ResourceValidationError, TypeError)):
            return f"{invalid_label}:{type(exc).__name__}"
        return type(exc).__name__

    def _dispatch_closed(self, state: _ActivationState) -> bool:
        return (
            state.stopping
            or self._execution.stop_requested
            or not state.work_scope.is_open
            or not state.activation.is_active
            or state.operation.is_stopped
        )

    def _yield_running(self) -> Iterator[Behaviour]:
        self.status = Status.RUNNING
        yield self

    def _yield_terminal(self, status: Status) -> Iterator[Behaviour]:
        self.stop(status)
        yield self


def create_with_resource_spec(
    *,
    rpc_timeout_s: float = DEFAULT_RESOURCE_RPC_TIMEOUT_S,
) -> NodeSpec:
    """Create the WithResource decorator spec with one configured RPC timeout."""
    validated_timeout = _require_rpc_timeout(rpc_timeout_s)

    def factory(build: NodeBuildContext) -> Behaviour:
        raw_runtime = build.dependencies.get(NODE_RUNTIME_DEPENDENCY)
        if raw_runtime is None or not callable(getattr(raw_runtime, "service_client", None)):
            raise TypeError("WithResource requires a server-scoped node_runtime dependency")
        raw_site_id = build.dependencies.get(RESOURCE_SITE_ID_DEPENDENCY)
        if not isinstance(raw_site_id, str) or not raw_site_id.strip():
            raise ValueError("resource_site_id dependency must be a non-empty string")
        return _WithResourceNode(
            build,
            runtime=cast(NodeRuntime, raw_runtime),
            site_id=raw_site_id,
            rpc_timeout_s=validated_timeout,
        )

    return NodeSpec(
        node_id=WITH_RESOURCE_NODE_ID,
        category=NodeCategory.DECORATOR,
        factory=factory,
        ports=(
            PortSpec("header", task_pb2.TaskHeader),
            PortSpec("resource_id", str),
        ),
        min_children=1,
        max_children=1,
        dependencies=(
            NODE_RUNTIME_DEPENDENCY,
            RESOURCE_SITE_ID_DEPENDENCY,
        ),
    )


def register_nodes(registry: NodeRegistry) -> None:
    """Register the installed resource-domain behavior-tree node."""
    registry.register(create_with_resource_spec())


__all__ = [
    "DEFAULT_RESOURCE_RPC_TIMEOUT_S",
    "RESOURCE_SITE_ID_DEPENDENCY",
    "WITH_RESOURCE_NODE_ID",
    "ResourceCleanupDiagnostic",
    "create_with_resource_spec",
    "register_nodes",
]
