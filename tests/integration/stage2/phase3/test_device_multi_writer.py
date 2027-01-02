"""A2-3-15 real Resource Manager, Device Manager, Mock, and orchestrator integration."""

from __future__ import annotations

# The acceptance checks Device Manager's existing explicit pending-claim path.
# pyright: reportPrivateUsage=false
import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.examples.v1 import compute_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_behavior_tree import (
    BtActionServer,
    CompletionDisposition,
    ConstantBinding,
    NodePlan,
    OutputBinding,
    ReferenceBinding,
)
from command_platform_resource_bt_nodes import RESOURCE_SITE_ID_DEPENDENCY
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    Node,
    Outcome,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_manager import DeviceManagerRuntime, load_device_manager_config
from device_manager.execution import ClaimIdentity, ReleaseResolution
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
DEVICE_MANAGER_CONFIG = ROOT / "examples" / "phase2" / "device-manager.yaml"
SITE_ID = "site-a"
RESOURCE_ID = "UAV-001"
TASK_ID = "phase3-shared-task"
ORCHESTRATOR_UID = "phase3/device-multi-writer-orchestrator"
_COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    _COMPUTE_METHOD,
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
    resource_id: str,
    task_id: str,
    claim_id: str | None = None,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id=resource_id),
        task_id=task_id,
        claim_id=str(uuid4()) if claim_id is None else claim_id,
    )


class _ObservedStore(MemoryResourceStore):
    """Real store that records calls and can leave one Release unapplied."""

    def __init__(self) -> None:
        super().__init__(site_id=SITE_ID, retention_s=60.0)
        self.acquire_requests: list[resource_pb2.Claim] = []
        self.release_requests: list[resource_pb2.Claim] = []
        self.withdraw_requests: list[resource_pb2.Claim] = []
        self.get_claim_requests: list[resource_pb2.Claim] = []
        self.drop_next_release = False

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        copied = _copy_claim(claim)
        self.acquire_requests.append(copied)
        return super().acquire(copied)

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        copied = _copy_claim(claim)
        self.release_requests.append(copied)
        if self.drop_next_release:
            self.drop_next_release = False
            return resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_MISMATCH)
        return super().release(copied)

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        copied = _copy_claim(claim)
        self.withdraw_requests.append(copied)
        return super().withdraw(copied)

    def get_claim(self, claim: resource_pb2.Claim) -> resource_pb2.GetResponse:
        copied = _copy_claim(claim)
        self.get_claim_requests.append(copied)
        return super().get_claim(copied)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


def _position() -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map2", x=1.0, y=0.0, z=0.0)
    )


@pytest.mark.asyncio
async def test_real_parent_child_claims_pending_release_and_role_ordering(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-15: exact parent/child claims, BUSY isolation, and pending device release."""
    store = _ObservedStore()
    resource_session = await open_session(client_session_config(isolated_router.endpoint))
    device_session = await open_session(client_session_config(isolated_router.endpoint))
    orchestrator_session = await open_session(client_session_config(isolated_router.endpoint))
    client_session = await open_session(client_session_config(isolated_router.endpoint))
    resource_runtime: ResourceManagerRuntime | None = None
    device_runtime: DeviceManagerRuntime | None = None
    orchestrator: (
        BtActionServer[
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        ]
        | None
    ) = None
    try:
        resource_runtime = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=60.0,
                router_endpoint=isolated_router.endpoint,
            ),
            session=resource_session,
            store=store,
        )
        device_runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(DEVICE_MANAGER_CONFIG),
            session=device_session,
            site_id=SITE_ID,
        )
        discovery = cast(MockDiscovery, device_runtime.manager.resources.get("discovery"))
        discovery.publish(
            DiscoveryAnnouncement(
                group="a",
                device_id=RESOURCE_ID,
                name="shared resource device",
                device_type="uav",
                connected=True,
                observed_at=100.0,
                pose=geometry_pb2.Pose(
                    position=geometry_pb2.Position(
                        local=geometry_pb2.LocalPosition(
                            frame_id="map2",
                            x=0.0,
                            y=0.0,
                            z=0.0,
                        )
                    )
                ),
                battery_percent=90.0,
            )
        )
        await _wait_until(
            lambda: (
                (state := device_runtime.index.get_state(RESOURCE_ID)) is not None
                and state.connected
            )
        )

        async def immediate_navigate(
            _instance: MockInstance,
            context: Any,
        ) -> Outcome[navigation_pb2.NavigateResult]:
            return Outcome.succeeded(
                navigation_pb2.NavigateResult(
                    final_position=context.goal.target,
                    remaining_distance_m=0.0,
                )
            )

        monkeypatch.setattr(MockInstance, "navigate", immediate_navigate)

        async with Node("phase3-orchestrator", orchestrator_session) as orchestrator_node:

            async def on_goal(execution: Any, _goal: compute_pb2.ComputeGoal) -> None:
                execution.blackboard.set_shared(
                    "header",
                    task_pb2.TaskHeader(task_id=TASK_ID),
                )
                execution.blackboard.set_shared("resource_id", RESOURCE_ID)
                execution.blackboard.set_shared("target", _position())
                plan = NodePlan(
                    "WithResource",
                    inputs={
                        "header": ReferenceBinding("header", shared=True),
                        "resource_id": ReferenceBinding("resource_id", shared=True),
                    },
                    children=(
                        NodePlan(
                            "Navigate",
                            inputs={
                                "header": ReferenceBinding("header", shared=True),
                                "device_id": ReferenceBinding("resource_id", shared=True),
                                "target": ReferenceBinding("target", shared=True),
                                "speed_mps": ConstantBinding(1.0),
                            },
                            outputs={
                                "feedback": OutputBinding("feedback", shared=True),
                                "result": OutputBinding("result", shared=True),
                            },
                        ),
                    ),
                )
                if execution.node_registry is None:
                    raise RuntimeError("orchestrator requires its assembled node registry")
                execution.create_engine(execution.node_registry.make_tree_factory(plan))

            async def on_completion(
                _execution: Any,
                disposition: CompletionDisposition,
            ) -> compute_pb2.ComputeResult:
                return compute_pb2.ComputeResult(
                    done=1 if disposition is CompletionDisposition.SUCCEEDED else 0
                )

            orchestrator = BtActionServer(
                orchestrator_node,
                COMPUTE_SPEC,
                ORCHESTRATOR_UID,
                on_goal,
                on_completion,
                max_goals=8,
                tick_period_ms=5,
                cleanup_timeout_s=2.0,
                dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
            )
            assert {"WithResource", "Navigate", "GetLimits", "WaitDeviceState"} <= (
                orchestrator.node_registry.node_ids
            )
            bindings = RESOURCE_SERVICE_BINDINGS
            orchestrator_probes = (
                orchestrator_node.create_client(bindings.acquire.uid, bindings.acquire.spec),
                orchestrator_node.create_client(bindings.release.uid, bindings.release.spec),
                orchestrator_node.create_client(bindings.withdraw.uid, bindings.withdraw.spec),
                orchestrator_node.create_client(bindings.get_claim.uid, bindings.get_claim.spec),
            )
            await _wait_until(lambda: all(client.is_matching for client in orchestrator_probes))
            async with Node("phase3-multiwriter-client", client_session) as client_node:
                root_client: ActionClient[
                    compute_pb2.ComputeGoal,
                    compute_pb2.ComputeFeedback,
                    compute_pb2.ComputeResult,
                ] = client_node.create_action_client(ORCHESTRATOR_UID, COMPUTE_SPEC)
                acquire_client = client_node.create_client(
                    bindings.acquire.uid,
                    bindings.acquire.spec,
                )
                release_client = client_node.create_client(
                    bindings.release.uid,
                    bindings.release.spec,
                )
                withdraw_client = client_node.create_client(
                    bindings.withdraw.uid,
                    bindings.withdraw.spec,
                )
                get_claim_client = client_node.create_client(
                    bindings.get_claim.uid,
                    bindings.get_claim.spec,
                )
                summary_client = client_node.create_client(bindings.get.uid, bindings.get.spec)
                await _wait_until(
                    lambda: (
                        root_client.is_matching
                        and acquire_client.is_matching
                        and release_client.is_matching
                        and withdraw_client.is_matching
                        and get_claim_client.is_matching
                        and summary_client.is_matching
                    )
                )

                async with orchestrator:
                    store.drop_next_release = True
                    root_handle = await root_client.send_goal(
                        compute_pb2.ComputeGoal(steps=1),
                        timeout=3.0,
                    )
                    assert root_handle.accepted
                    root_outcome = await root_handle.result(timeout=15.0)
                    assert root_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert root_outcome.result == compute_pb2.ComputeResult(done=1)

                    assert len(store.acquire_requests) == 2
                    parent_claim, device_claim = store.acquire_requests
                    assert parent_claim.task_id == device_claim.task_id == TASK_ID
                    assert parent_claim.claim_id != device_claim.claim_id
                    assert (
                        await get_claim_client.call(
                            resource_pb2.GetRequest(claim=parent_claim),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.GetResponse.STATUS_CLOSED
                    assert (
                        await get_claim_client.call(
                            resource_pb2.GetRequest(claim=device_claim),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.GetResponse.STATUS_GRANTED
                    occupied = await summary_client.call(
                        resource_pb2.GetRequest(resource=parent_claim.resource),
                        timeout=2.0,
                    )
                    assert occupied.status == resource_pb2.GetResponse.STATUS_OCCUPIED
                    assert occupied.owner_task_id == TASK_ID
                    assert occupied.ref_count == 1
                    assert device_runtime.pending_claim_count == 1

                    competing = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-competing-task",
                    )
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=competing),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_BUSY

                    executor = device_runtime._action_executor
                    assert executor is not None
                    resolution = await executor.release_pending(
                        ClaimIdentity(
                            site_id=SITE_ID,
                            resource_id=RESOURCE_ID,
                            task_id=device_claim.task_id,
                            claim_id=device_claim.claim_id,
                        )
                    )
                    assert resolution is ReleaseResolution.RELEASED
                    assert device_runtime.pending_claim_count == 0
                    assert store.active_snapshot() == frozenset()
                    assert (
                        await summary_client.call(
                            resource_pb2.GetRequest(resource=parent_claim.resource),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.GetResponse.STATUS_FREE

                    # Parent-before-child release remains occupied until the last claim closes.
                    order_parent = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-order-task",
                    )
                    order_child = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-order-task",
                    )
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=order_parent),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=order_child),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=order_parent),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
                    still_occupied = await summary_client.call(
                        resource_pb2.GetRequest(resource=order_child.resource),
                        timeout=2.0,
                    )
                    assert still_occupied.status == resource_pb2.GetResponse.STATUS_OCCUPIED
                    assert still_occupied.ref_count == 1
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=order_child),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
                    assert store.active_snapshot() == frozenset()

                    # Wrong complete identities are rejected without changing active claims.
                    active_claim = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-identity-task",
                    )
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=active_claim),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
                    wrong_claim_id = resource_pb2.Claim()
                    wrong_claim_id.CopyFrom(active_claim)
                    wrong_claim_id.claim_id = str(uuid4())
                    wrong_task = resource_pb2.Claim()
                    wrong_task.CopyFrom(active_claim)
                    wrong_task.task_id = "phase3-wrong-task"
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=wrong_claim_id),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_MISMATCH
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=wrong_task),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_MISMATCH
                    active_snapshot = store.active_snapshot()
                    assert any(
                        snapshot.claim_ids == frozenset({active_claim.claim_id})
                        for snapshot in active_snapshot
                    )

                    # An old release remains idempotent and cannot remove a successor owner.
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=active_claim),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
                    successor = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-successor-task",
                    )
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=successor),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=active_claim),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
                    active_after_old_release = store.active_snapshot()
                    assert len(active_after_old_release) == 1
                    successor_occupancy = next(iter(active_after_old_release))
                    assert successor_occupancy.owner_task_id == successor.task_id
                    assert successor_occupancy.claim_ids == frozenset({successor.claim_id})
                    assert (
                        await release_client.call(
                            resource_pb2.ReleaseRequest(claim=successor),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED

                    # Acquire→Withdraw and Withdraw→late Acquire both close the exact claim.
                    withdrawn_after_acquire = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-withdraw-order",
                    )
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=withdrawn_after_acquire),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
                    assert (
                        await withdraw_client.call(
                            resource_pb2.WithdrawRequest(claim=withdrawn_after_acquire),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=withdrawn_after_acquire),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_CLOSED
                    withdrawn_before_acquire = _claim(
                        resource_id=RESOURCE_ID,
                        task_id="phase3-late-acquire",
                    )
                    assert (
                        await withdraw_client.call(
                            resource_pb2.WithdrawRequest(claim=withdrawn_before_acquire),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
                    assert (
                        await acquire_client.call(
                            resource_pb2.AcquireRequest(claim=withdrawn_before_acquire),
                            timeout=2.0,
                        )
                    ).status == resource_pb2.AcquireResponse.STATUS_CLOSED
                    assert store.active_snapshot() == frozenset()
    finally:
        if orchestrator is not None:
            await orchestrator.close()
        if device_runtime is not None:
            await device_runtime.close()
        if resource_runtime is not None:
            await resource_runtime.close()
        for session in (client_session, orchestrator_session, device_session, resource_session):
            if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                session.close()  # pyright: ignore[reportUnknownMemberType]
