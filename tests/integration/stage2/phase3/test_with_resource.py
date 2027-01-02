"""Real SDK, Router, Resource Store, and WithResource lifecycle coverage."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import uuid4

import pytest
import zenoh
from py_trees.behaviours import Success
from py_trees.common import Status

from command_platform.common.v1 import task_pb2
from command_platform.examples.v1 import compute_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    validate_acquire_request,
    validate_acquire_response,
    validate_get_claim_response,
    validate_release_request,
    validate_release_response,
    validate_withdraw_request,
    validate_withdraw_response,
)
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
    NodeCategory,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    NodeSpec,
    Operation,
    PortNode,
    ReferenceBinding,
)
from command_platform_resource_bt_nodes import (
    RESOURCE_SITE_ID_DEPENDENCY,
    create_with_resource_spec,
)
from command_platform_sdk import (
    ActionSpec,
    Node,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from resource_manager import (
    ActiveSnapshot,
    MemoryResourceStore,
    ResourceManagerConfig,
    ResourceManagerRuntime,
)
from tests.support.router import RouterEndpoint
from tests.support.synchronization import ManualClock

pytestmark = pytest.mark.integration

SITE_ID = "site-a"
RESOURCE_ID = "UAV-001"
TASK_ID = "task-1"
OTHER_TASK_ID = "task-other"
RETENTION_S = 60.0

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    COMPUTE_METHOD,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)


def _copy_claim(claim: resource_pb2.Claim) -> resource_pb2.Claim:
    copied = resource_pb2.Claim()
    copied.CopyFrom(claim)
    return copied


def _claim(
    *,
    task_id: str = TASK_ID,
    resource_id: str = RESOURCE_ID,
    claim_id: str | None = None,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(
            site_id=SITE_ID,
            resource_id=resource_id,
        ),
        task_id=task_id,
        claim_id=str(uuid4()) if claim_id is None else claim_id,
    )


class _RecordingStore(MemoryResourceStore):
    """Real store that retains defensive copies of requests for assertions."""

    def __init__(
        self,
        *,
        retention_s: float = RETENTION_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(site_id=SITE_ID, retention_s=retention_s, clock=clock)
        self.acquire_requests: list[resource_pb2.Claim] = []
        self.withdraw_requests: list[resource_pb2.Claim] = []
        self.release_requests: list[resource_pb2.Claim] = []
        self.get_claim_requests: list[resource_pb2.Claim] = []

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        response = super().acquire(claim)
        self.acquire_requests.append(_copy_claim(claim))
        return response

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        response = super().withdraw(claim)
        self.withdraw_requests.append(_copy_claim(claim))
        return response

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        response = super().release(claim)
        self.release_requests.append(_copy_claim(claim))
        return response

    def get_claim(self, claim: resource_pb2.Claim) -> resource_pb2.GetResponse:
        response = super().get_claim(claim)
        self.get_claim_requests.append(_copy_claim(claim))
        return response


def _snapshot_list() -> list[frozenset[ActiveSnapshot]]:
    return []


@dataclass(slots=True)
class _ChildState:
    ticks: int = 0
    snapshots: list[frozenset[ActiveSnapshot]] = field(default_factory=_snapshot_list)


class _SuccessChild(PortNode):
    def __init__(self, build: Any, state: _ChildState, store: _RecordingStore | None) -> None:
        super().__init__(build.spec.node_id, build)
        self._state = state
        self._store = store

    def execute(self) -> Status:
        self._state.ticks += 1
        if self._store is not None:
            self._state.snapshots.append(self._store.active_snapshot())
        return Status.SUCCESS


class _HangingCleanupChild(PortNode):
    def __init__(self, build: Any, started: asyncio.Event) -> None:
        super().__init__(build.spec.node_id, build)
        self._started = started
        self._operation: Operation | None = None

    def on_start(self) -> None:
        self._operation = self.scope.open_operation(label="integration-hanging-child")

    def execute(self) -> Status:
        return Status.SUCCESS

    def on_stop(self, new_status: Status) -> None:
        _ = new_status
        operation = self._operation
        if operation is None:
            return
        operation.spawn_cleanup(self._hang())
        operation.stop()

    async def _hang(self) -> None:
        self._started.set()
        await asyncio.Event().wait()


class _IndependentClaimChild(PortNode):
    def __init__(self, build: Any, claims: list[resource_pb2.Claim]) -> None:
        super().__init__(build.spec.node_id, build)
        runtime = build.dependencies.get(NODE_RUNTIME_DEPENDENCY)
        if not isinstance(runtime, NodeRuntime):
            raise TypeError("child test node requires NodeRuntime")
        self._runtime = runtime
        self._claims = claims
        self._operation: Operation | None = None
        self._claim = _claim(task_id=TASK_ID, resource_id=RESOURCE_ID)
        self._task: asyncio.Task[None] | None = None

    def on_start(self) -> None:
        self._operation = self.scope.open_operation(label="independent-child-claim")
        self._task = self._operation.spawn(self._acquire(self._claim))

    def execute(self) -> Status:
        task = self._task
        if task is None:
            return Status.FAILURE
        if not task.done():
            return Status.RUNNING
        if task.cancelled():
            return Status.FAILURE
        error = task.exception()
        if error is not None:
            raise error
        operation = self._operation
        if operation is not None:
            operation.stop()
        self._claims.append(_copy_claim(self._claim))
        return Status.SUCCESS

    async def _acquire(self, claim: resource_pb2.Claim) -> None:
        binding = RESOURCE_SERVICE_BINDINGS.acquire
        client = self._runtime.service_client(binding.uid, binding.spec)
        response = await client.call(
            resource_pb2.AcquireRequest(claim=claim),
            timeout=2.0,
        )
        validated = validate_acquire_response(response)
        if validated.status != resource_pb2.AcquireResponse.STATUS_GRANTED:
            raise RuntimeError("independent child Claim was not granted")


@asynccontextmanager
async def _sessions(
    endpoint: str,
    count: int,
) -> AsyncGenerator[tuple[zenoh.Session, ...], None]:
    sessions: list[zenoh.Session] = []
    try:
        for _index in range(count):
            sessions.append(await open_session(client_session_config(endpoint)))
        yield tuple(sessions)
    finally:
        for session in reversed(sessions):
            session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 4.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.002)


def _tick(node: Any) -> Status:
    for _item in node.tick():
        pass
    return cast(Status, node.status)


async def _drive_node(node: Any, *, timeout_s: float = 4.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("WithResource node did not reach a terminal status")
        await asyncio.sleep(0.002)


async def _wait_runtime_clients(runtime: NodeRuntime) -> None:
    bindings = RESOURCE_SERVICE_BINDINGS
    clients = (
        runtime.service_client(bindings.acquire.uid, bindings.acquire.spec),
        runtime.service_client(bindings.release.uid, bindings.release.spec),
        runtime.service_client(bindings.withdraw.uid, bindings.withdraw.spec),
        runtime.service_client(bindings.get_claim.uid, bindings.get_claim.spec),
    )
    await _wait_until(lambda: all(client.is_matching for client in clients))


def _build_tree(
    runtime: NodeRuntime,
    child_spec: NodeSpec,
    *,
    rpc_timeout_s: float = 1.0,
    cleanup_timeout_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Any, ExecutionContext]:
    registry = NodeRegistry()
    registry.register(create_with_resource_spec(rpc_timeout_s=rpc_timeout_s))
    registry.register(child_spec)
    registry.freeze()
    context = ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        clock=clock,
        dependencies={
            NODE_RUNTIME_DEPENDENCY: runtime,
            RESOURCE_SITE_ID_DEPENDENCY: SITE_ID,
        },
        cleanup_timeout_s=cleanup_timeout_s,
    )
    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=TASK_ID))
    context.blackboard.set_shared("resource_id", RESOURCE_ID)
    node = registry.make_tree_factory(
        NodePlan(
            "WithResource",
            inputs={
                "header": ReferenceBinding("header", shared=True),
                "resource_id": ReferenceBinding("resource_id", shared=True),
            },
            children=(NodePlan(child_spec.node_id),),
        )
    )(context, context.blackboard)
    return node, context


def _success_child_spec(
    state: _ChildState,
    store: _RecordingStore | None = None,
) -> NodeSpec:
    return NodeSpec(
        "SuccessChild",
        NodeCategory.ACTION,
        lambda build: _SuccessChild(build, state, store),
    )


@pytest.mark.asyncio
async def test_real_resource_manager_busy_then_success_reentry_uses_exact_claims(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-10: authorization gates child ticks and every activation gets a new Claim."""
    clock = ManualClock(100.0)
    store = _RecordingStore(clock=clock.now)
    child_state = _ChildState()
    async with _sessions(isolated_router.endpoint, 2) as (server_session, client_session):
        runtime = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=RETENTION_S,
                router_endpoint=isolated_router.endpoint,
            ),
            session=server_session,
            store=store,
        )
        try:
            async with Node("with-resource-client", client_session) as client_node:
                node_runtime = NodeRuntime(client_node)
                await _wait_runtime_clients(node_runtime)
                node, context = _build_tree(
                    node_runtime,
                    _success_child_spec(child_state, store),
                    clock=clock.now,
                )
                external = _claim(task_id=OTHER_TASK_ID)
                assert store.acquire(external).status == resource_pb2.AcquireResponse.STATUS_GRANTED

                assert await _drive_node(node) is Status.FAILURE
                assert child_state.ticks == 0
                assert not [claim for claim in store.release_requests if claim.task_id == TASK_ID]

                assert (
                    store.release(external).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
                )
                assert await _drive_node(node) is Status.SUCCESS
                assert child_state.ticks == 1
                assert len(child_state.snapshots[-1]) == 1
                assert next(iter(child_state.snapshots[-1])).owner_task_id == TASK_ID
                assert store.active_snapshot() == frozenset()

                assert await _drive_node(node) is Status.SUCCESS
                assert child_state.ticks == 2
                plugin_releases = [
                    claim for claim in store.release_requests if claim.task_id == TASK_ID
                ]
                plugin_acquires = [
                    claim for claim in store.acquire_requests if claim.task_id == TASK_ID
                ]
                assert len(plugin_acquires) == 3
                assert len(plugin_releases) == 2
                assert plugin_releases[0] == plugin_acquires[1]
                assert plugin_releases[1] == plugin_acquires[2]
                assert plugin_acquires[1].claim_id != plugin_acquires[2].claim_id
                assert runtime.handler_entries == {
                    RESOURCE_SERVICE_BINDINGS.acquire.uid: 3,
                    RESOURCE_SERVICE_BINDINGS.release.uid: 2,
                    RESOURCE_SERVICE_BINDINGS.withdraw.uid: 0,
                    RESOURCE_SERVICE_BINDINGS.get.uid: 0,
                    RESOURCE_SERVICE_BINDINGS.get_claim.uid: 0,
                }
                assert context.scope.cleanup_failure_reason is None
        finally:
            await runtime.close()


@pytest.mark.asyncio
async def test_real_inflight_acquire_stop_withdraws_once_from_actual_store(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-11/A2-3-12: an in-flight stop cancels local wait and Withdraws the exact Claim."""
    clock = ManualClock(200.0)
    store = _RecordingStore(clock=clock.now)
    acquired = asyncio.Event()
    withdraw_done = asyncio.Event()
    release_late_acquire = asyncio.Event()
    release_requests: list[resource_pb2.Claim] = []
    get_claim_requests: list[resource_pb2.Claim] = []

    async with (
        _sessions(isolated_router.endpoint, 2) as (server_session, client_session),
        Node("phase3-store-service", server_session) as service_node,
        Node("phase3-with-resource-client", client_session) as client_node,
    ):
        bindings = RESOURCE_SERVICE_BINDINGS

        async def acquire(
            request: resource_pb2.AcquireRequest,
        ) -> resource_pb2.AcquireResponse:
            claim = validate_acquire_request(request, expected_site_id=SITE_ID)
            response = store.acquire(claim)
            acquired.set()
            await release_late_acquire.wait()
            return response

        async def withdraw(
            request: resource_pb2.WithdrawRequest,
        ) -> resource_pb2.WithdrawResponse:
            claim = validate_withdraw_request(request, expected_site_id=SITE_ID)
            response = validate_withdraw_response(store.withdraw(claim))
            withdraw_done.set()
            return response

        async def release(
            request: resource_pb2.ReleaseRequest,
        ) -> resource_pb2.ReleaseResponse:
            claim = validate_release_request(request, expected_site_id=SITE_ID)
            release_requests.append(_copy_claim(claim))
            return validate_release_response(store.release(claim))

        async def get_claim(
            request: resource_pb2.GetRequest,
        ) -> resource_pb2.GetResponse:
            _, two = request.WhichOneof("target"), request.HasField("claim")
            assert two and _ == "claim"
            claim = resource_pb2.Claim()
            claim.CopyFrom(request.claim)
            get_claim_requests.append(claim)
            return validate_get_claim_response(store.get_claim(claim))

        service_node.create_service(bindings.acquire.uid, bindings.acquire.spec, acquire)
        service_node.create_service(bindings.withdraw.uid, bindings.withdraw.spec, withdraw)
        service_node.create_service(bindings.release.uid, bindings.release.spec, release)
        service_node.create_service(bindings.get_claim.uid, bindings.get_claim.spec, get_claim)
        runtime = NodeRuntime(client_node)
        await _wait_runtime_clients(runtime)
        child_state = _ChildState()
        node, context = _build_tree(
            runtime,
            _success_child_spec(child_state),
            rpc_timeout_s=2.0,
            cleanup_timeout_s=1.0,
            clock=clock.now,
        )
        assert _tick(node) is Status.RUNNING
        await acquired.wait()
        node.stop(Status.INVALID)
        await withdraw_done.wait()
        assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
        assert child_state.ticks == 0
        assert release_requests == []
        assert get_claim_requests == []
        assert store.active_snapshot() == frozenset()
        acquired_claim = store.acquire_requests[0]
        assert store.withdraw_requests == [acquired_claim]
        recent = store.recent_snapshot()
        assert len(recent) == 1
        assert recent == frozenset(row for row in recent if row.claim_id == acquired_claim.claim_id)
        assert next(iter(recent)).expires_at == 260.0
        release_late_acquire.set()
        await asyncio.sleep(0.01)
        assert store.active_snapshot() == frozenset()
        assert context.scope.cleanup_failure_reason is None


@pytest.mark.asyncio
async def test_bt_action_server_cancel_during_acquire_finishes_withdraw_and_canceled(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-11/A2-3-12: root cancel waits for one verified Withdraw and reports CANCELED."""
    store = _RecordingStore()
    acquired = asyncio.Event()
    release_acquire = asyncio.Event()
    child_state = _ChildState()
    server_holder: list[Any] = []

    async with (
        _sessions(isolated_router.endpoint, 2) as (service_session, bt_session),
        Node("phase3-cancel-store-service", service_session) as service_node,
        Node("phase3-cancel-bt-client", bt_session) as bt_node,
    ):
        bindings = RESOURCE_SERVICE_BINDINGS

        async def acquire(
            request: resource_pb2.AcquireRequest,
        ) -> resource_pb2.AcquireResponse:
            claim = validate_acquire_request(request, expected_site_id=SITE_ID)
            response = store.acquire(claim)
            acquired.set()
            await release_acquire.wait()
            return response

        async def withdraw(
            request: resource_pb2.WithdrawRequest,
        ) -> resource_pb2.WithdrawResponse:
            claim = validate_withdraw_request(request, expected_site_id=SITE_ID)
            return validate_withdraw_response(store.withdraw(claim))

        async def release(
            request: resource_pb2.ReleaseRequest,
        ) -> resource_pb2.ReleaseResponse:
            claim = validate_release_request(request, expected_site_id=SITE_ID)
            return validate_release_response(store.release(claim))

        async def get_claim(
            request: resource_pb2.GetRequest,
        ) -> resource_pb2.GetResponse:
            assert request.WhichOneof("target") == "claim"
            return validate_get_claim_response(store.get_claim(request.claim))

        service_node.create_service(bindings.acquire.uid, bindings.acquire.spec, acquire)
        service_node.create_service(bindings.withdraw.uid, bindings.withdraw.spec, withdraw)
        service_node.create_service(bindings.release.uid, bindings.release.spec, release)
        service_node.create_service(bindings.get_claim.uid, bindings.get_claim.spec, get_claim)

        local = NodeRegistry()
        local.register(create_with_resource_spec(rpc_timeout_s=1.0))
        local.register(
            NodeSpec(
                "CancelChild",
                NodeCategory.ACTION,
                lambda build: _SuccessChild(build, child_state, None),
            )
        )

        async def on_goal(
            execution: ExecutionContext,
            _goal: compute_pb2.ComputeGoal,
        ) -> None:
            runtime = execution.dependencies[NODE_RUNTIME_DEPENDENCY]
            assert isinstance(runtime, NodeRuntime)
            await _wait_runtime_clients(runtime)
            execution.blackboard.set_shared(
                "header",
                task_pb2.TaskHeader(task_id=TASK_ID),
            )
            execution.blackboard.set_shared("resource_id", RESOURCE_ID)
            server = server_holder[0]
            plan = NodePlan(
                "WithResource",
                inputs={
                    "header": ReferenceBinding("header", shared=True),
                    "resource_id": ReferenceBinding("resource_id", shared=True),
                },
                children=(NodePlan("CancelChild"),),
            )
            execution.create_engine(server.node_registry.make_tree_factory(plan))

        async def on_completion(
            _execution: ExecutionContext,
            _disposition: CompletionDisposition,
        ) -> compute_pb2.ComputeResult | None:
            return compute_pb2.ComputeResult(done=1)

        server = BtActionServer(
            bt_node,
            COMPUTE_SPEC,
            "phase3/cancel-with-resource",
            on_goal,
            on_completion,
            max_goals=4,
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
            node_registry=local,
            bt_plugins=[],
            dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
        )
        server_holder.append(cast(Any, server))
        async with server:
            goal_id = uuid4()
            assert (
                server.submit_goal(
                    goal_id,
                    compute_pb2.ComputeGoal(steps=1),
                ).decision
                == action_pb2.SUBMIT_DECISION_ACCEPTED
            )
            await acquired.wait()
            server.cancel_goal(goal_id)
            result = await asyncio.wait_for(
                server.wait_for_result(goal_id),
                timeout=4.0,
            )
        assert result is not None
        assert result.status == action_pb2.GOAL_STATUS_CANCELED
        assert child_state.ticks == 0
        assert store.active_snapshot() == frozenset()
        assert len(store.withdraw_requests) == 1
        assert store.withdraw_requests[0] == store.acquire_requests[-1]
        assert store.release_requests == []
        release_acquire.set()
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["closed", "retry-granted"])
async def test_real_release_timeout_uses_bounded_get_claim_and_optional_retry(
    isolated_router: RouterEndpoint,
    mode: str,
) -> None:
    """A2-3-13: timeout uses one exact GetClaim and at most one same-Claim Release retry."""
    store = _RecordingStore()
    release_calls: list[resource_pb2.Claim] = []
    get_claim_calls: list[resource_pb2.Claim] = []
    release_gate = asyncio.Event()

    async with (
        _sessions(isolated_router.endpoint, 2) as (server_session, client_session),
        Node("phase3-release-service", server_session) as service_node,
        Node("phase3-release-client", client_session) as client_node,
    ):
        bindings = RESOURCE_SERVICE_BINDINGS

        async def acquire(
            request: resource_pb2.AcquireRequest,
        ) -> resource_pb2.AcquireResponse:
            claim = validate_acquire_request(request, expected_site_id=SITE_ID)
            return store.acquire(claim)

        async def release(
            request: resource_pb2.ReleaseRequest,
        ) -> resource_pb2.ReleaseResponse:
            claim = validate_release_request(request, expected_site_id=SITE_ID)
            release_calls.append(_copy_claim(claim))
            if len(release_calls) == 1:
                if mode == "closed":
                    store.release(claim)
                await release_gate.wait()
            return validate_release_response(store.release(claim))

        async def get_claim(
            request: resource_pb2.GetRequest,
        ) -> resource_pb2.GetResponse:
            assert request.WhichOneof("target") == "claim"
            claim = _copy_claim(request.claim)
            get_claim_calls.append(claim)
            return validate_get_claim_response(store.get_claim(claim))

        async def withdraw(
            request: resource_pb2.WithdrawRequest,
        ) -> resource_pb2.WithdrawResponse:
            claim = validate_withdraw_request(request, expected_site_id=SITE_ID)
            return validate_withdraw_response(store.withdraw(claim))

        service_node.create_service(bindings.acquire.uid, bindings.acquire.spec, acquire)
        service_node.create_service(bindings.release.uid, bindings.release.spec, release)
        service_node.create_service(
            bindings.get_claim.uid,
            bindings.get_claim.spec,
            get_claim,
        )
        service_node.create_service(bindings.withdraw.uid, bindings.withdraw.spec, withdraw)
        runtime = NodeRuntime(client_node)
        await _wait_runtime_clients(runtime)
        child_state = _ChildState()
        node, context = _build_tree(
            runtime,
            _success_child_spec(child_state),
            rpc_timeout_s=0.05,
            cleanup_timeout_s=1.0,
        )
        assert await _drive_node(node) is Status.SUCCESS
        assert child_state.ticks == 1
        assert store.active_snapshot() == frozenset()
        assert len(get_claim_calls) == 1
        assert len(release_calls) == (1 if mode == "closed" else 2)
        assert len({claim.claim_id for claim in release_calls}) == 1
        assert len({claim.task_id for claim in release_calls}) == 1
        assert len({claim.resource.site_id for claim in release_calls}) == 1
        assert context.scope.cleanup_failure_reason is None
        release_gate.set()
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_parent_release_leaves_independent_child_claim_active(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-14: the parent removes only its own Claim after the child completes."""
    store = _RecordingStore()
    child_claims: list[resource_pb2.Claim] = []
    async with _sessions(isolated_router.endpoint, 2) as (server_session, client_session):
        runtime = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=RETENTION_S,
                router_endpoint=isolated_router.endpoint,
            ),
            session=server_session,
            store=store,
        )
        try:
            async with Node("with-resource-parent-client", client_session) as client_node:
                node_runtime = NodeRuntime(client_node)
                await _wait_runtime_clients(node_runtime)
                child_spec = NodeSpec(
                    "OwnClaimChild",
                    NodeCategory.ACTION,
                    lambda build: _IndependentClaimChild(build, child_claims),
                    dependencies=(NODE_RUNTIME_DEPENDENCY,),
                )
                node, context = _build_tree(node_runtime, child_spec)
                assert await _drive_node(node) is Status.SUCCESS
                assert len(child_claims) == 1
                assert len(store.acquire_requests) == 2
                parent_claim = store.acquire_requests[0]
                child_claim = store.acquire_requests[1]
                assert parent_claim.claim_id != child_claim.claim_id
                assert child_claim == child_claims[0]
                assert store.release_requests == [parent_claim]
                active = store.active_snapshot()
                assert len(active) == 1
                assert next(iter(active)).claim_ids == frozenset({child_claim.claim_id})
                parent_state = store.get_claim(parent_claim)
                child_state = store.get_claim(child_claim)
                summary = store.get(parent_claim.resource)
                assert parent_state.status == resource_pb2.GetResponse.STATUS_CLOSED
                assert child_state.status == resource_pb2.GetResponse.STATUS_GRANTED
                assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
                assert summary.owner_task_id == TASK_ID
                assert summary.ref_count == 1
                assert context.scope.cleanup_failure_reason is None
                store.release(child_claim)
        finally:
            await runtime.close()


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_parent_claim_and_root_aborted_despite_success_sibling(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-14: child cleanup failure retains parent Claim and forces root ABORTED."""
    store = _RecordingStore()
    cleanup_started = asyncio.Event()
    server_holder: list[Any] = []

    async with _sessions(isolated_router.endpoint, 2) as (resource_session, bt_session):
        resource_runtime = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=RETENTION_S,
                router_endpoint=isolated_router.endpoint,
            ),
            session=resource_session,
            store=store,
        )
        try:
            async with Node("phase3-bt-resource", bt_session) as bt_node:
                local = NodeRegistry()
                local.register(create_with_resource_spec(rpc_timeout_s=1.0))
                local.register(
                    NodeSpec(
                        "HangingCleanupChild",
                        NodeCategory.ACTION,
                        lambda build: _HangingCleanupChild(build, cleanup_started),
                    )
                )
                local.register(
                    NodeSpec(
                        "AlwaysSuccess",
                        NodeCategory.ACTION,
                        lambda build: Success(name=build.spec.node_id),
                    )
                )

                async def on_goal(
                    execution: ExecutionContext,
                    _goal: compute_pb2.ComputeGoal,
                ) -> None:
                    runtime = execution.dependencies[NODE_RUNTIME_DEPENDENCY]
                    assert isinstance(runtime, NodeRuntime)
                    await _wait_runtime_clients(runtime)
                    execution.blackboard.set_shared(
                        "header",
                        task_pb2.TaskHeader(task_id=TASK_ID),
                    )
                    execution.blackboard.set_shared("resource_id", RESOURCE_ID)
                    server = server_holder[0]
                    plan = NodePlan(
                        "ParallelAll",
                        children=(
                            NodePlan(
                                "WithResource",
                                inputs={
                                    "header": ReferenceBinding("header", shared=True),
                                    "resource_id": ReferenceBinding(
                                        "resource_id",
                                        shared=True,
                                    ),
                                },
                                children=(NodePlan("HangingCleanupChild"),),
                            ),
                            NodePlan("AlwaysSuccess"),
                        ),
                    )
                    execution.create_engine(server.node_registry.make_tree_factory(plan))

                async def on_completion(
                    _execution: ExecutionContext,
                    disposition: CompletionDisposition,
                ) -> compute_pb2.ComputeResult | None:
                    if disposition is not CompletionDisposition.SUCCEEDED:
                        return compute_pb2.ComputeResult(done=0)
                    return compute_pb2.ComputeResult(done=1)

                server = BtActionServer(
                    bt_node,
                    COMPUTE_SPEC,
                    "phase3/with-resource-root",
                    on_goal,
                    on_completion,
                    max_goals=4,
                    tick_period_ms=5,
                    cleanup_timeout_s=0.2,
                    node_registry=local,
                    bt_plugins=[],
                    dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
                )
                server_holder.append(cast(Any, server))
                async with server:
                    goal_id = uuid4()
                    assert (
                        server.submit_goal(
                            goal_id,
                            compute_pb2.ComputeGoal(steps=1),
                        ).decision
                        == action_pb2.SUBMIT_DECISION_ACCEPTED
                    )
                    result = await asyncio.wait_for(
                        server.wait_for_result(goal_id),
                        timeout=4.0,
                    )
                assert result is not None
                assert result.status == action_pb2.GOAL_STATUS_ABORTED
                assert "RESOURCE_CLEANUP_UNRESOLVED" in result.reason
                assert cleanup_started.is_set()
                plugin_claims = [
                    claim for claim in store.acquire_requests if claim.task_id == TASK_ID
                ]
                assert len(plugin_claims) == 1
                assert plugin_claims[0].claim_id in result.reason
                assert store.release_requests == []
                active = store.active_snapshot()
                assert len(active) == 1
                assert next(iter(active)).owner_task_id == TASK_ID
                assert next(iter(active)).claim_ids == frozenset({plugin_claims[0].claim_id})
                store.release(plugin_claims[0])
        finally:
            await resource_runtime.close()


@pytest.mark.asyncio
async def test_withdraw_retention_boundaries_do_not_revive_old_tree(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-12/R6: retained Withdraw blocks at T-epsilon and expires at T/T+epsilon."""
    clock = ManualClock(100.0)
    store = _RecordingStore(clock=clock.now)
    acquire_hold = asyncio.Event()
    withdraw_done = asyncio.Event()

    async with (
        _sessions(isolated_router.endpoint, 2) as (server_session, client_session),
        Node("phase3-retention-service", server_session) as service_node,
        Node("phase3-retention-client", client_session) as client_node,
    ):
        bindings = RESOURCE_SERVICE_BINDINGS

        async def acquire(
            request: resource_pb2.AcquireRequest,
        ) -> resource_pb2.AcquireResponse:
            claim = validate_acquire_request(request, expected_site_id=SITE_ID)
            response = store.acquire(claim)
            await acquire_hold.wait()
            return response

        async def withdraw(
            request: resource_pb2.WithdrawRequest,
        ) -> resource_pb2.WithdrawResponse:
            claim = validate_withdraw_request(request, expected_site_id=SITE_ID)
            response = validate_withdraw_response(store.withdraw(claim))
            withdraw_done.set()
            return response

        async def release(
            request: resource_pb2.ReleaseRequest,
        ) -> resource_pb2.ReleaseResponse:
            claim = validate_release_request(request, expected_site_id=SITE_ID)
            return validate_release_response(store.release(claim))

        async def get_claim(
            request: resource_pb2.GetRequest,
        ) -> resource_pb2.GetResponse:
            assert request.WhichOneof("target") == "claim"
            return validate_get_claim_response(store.get_claim(request.claim))

        service_node.create_service(bindings.acquire.uid, bindings.acquire.spec, acquire)
        service_node.create_service(bindings.withdraw.uid, bindings.withdraw.spec, withdraw)
        service_node.create_service(bindings.release.uid, bindings.release.spec, release)
        service_node.create_service(bindings.get_claim.uid, bindings.get_claim.spec, get_claim)
        runtime = NodeRuntime(client_node)
        await _wait_runtime_clients(runtime)

        second = _claim(resource_id="UAV-002", task_id="retention-2")
        third = _claim(resource_id="UAV-003", task_id="retention-3")
        assert store.acquire(second).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        assert store.acquire(third).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        store.withdraw(second)
        store.withdraw(third)

        node, context = _build_tree(
            runtime,
            _success_child_spec(_ChildState()),
            rpc_timeout_s=0.05,
            cleanup_timeout_s=1.0,
            clock=clock.now,
        )
        assert await _drive_node(node) is Status.FAILURE
        await withdraw_done.wait()
        plugin_claim = store.withdraw_requests[-1]
        assert plugin_claim.task_id == TASK_ID
        assert store.active_snapshot() == frozenset()

        clock.advance(59.9)
        assert (
            store.acquire(_copy_claim(plugin_claim)).status
            == resource_pb2.AcquireResponse.STATUS_CLOSED
        )
        clock.advance(0.1)
        assert (
            store.acquire(_copy_claim(second)).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        )
        clock.advance(0.1)
        assert (
            store.acquire(_copy_claim(third)).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        )
        assert node.status is Status.FAILURE
        assert context.scope.cleanup_failure_reason is None
        acquire_hold.set()
        await asyncio.sleep(0.01)
        store.release(second)
        store.release(third)
