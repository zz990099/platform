"""A4-03, A4-04, and A4-05 claim lifecycle integration tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    validate_acquire_response,
    validate_get_claim_response,
    validate_release_response,
)
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceTimeoutError,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import DeclarationTable, DeviceAdapter
from device_manager import DeviceIndex, DeviceManager, load_device_manager_config
from device_manager.actions import bind_action_servers
from device_manager.execution import (
    ClaimedActionExecutor,
    ClaimIdentity,
    PendingClaimReason,
    ReleaseResolution,
    ZenohResourceClaimService,
)
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance
from mock_adapter.adapter import NAVIGATE_UID
from resource_manager import (
    ActiveSnapshot,
    MemoryResourceStore,
    RecentDecision,
    ResourceManagerConfig,
    ResourceManagerRuntime,
)
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "examples" / "phase2" / "device-manager.yaml"
SITE_ID = "site-a"
DEVICE_ID = "UAV-001"
_NAVIGATE_METHOD = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name[
    "Navigate"
]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATE_METHOD,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


@asynccontextmanager
async def _sessions(
    endpoint: str,
) -> AsyncGenerator[tuple[zenoh.Session, zenoh.Session]]:
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        yield server_session, client_session
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


def _copy_claim(claim: resource_pb2.Claim) -> resource_pb2.Claim:
    copied = resource_pb2.Claim()
    copied.CopyFrom(claim)
    return copied


def _claim_identity(task_id: str, claim_id: UUID | str) -> ClaimIdentity:
    return ClaimIdentity(
        site_id=SITE_ID,
        resource_id=DEVICE_ID,
        task_id=task_id,
        claim_id=str(claim_id),
    )


def _local_pose(frame_id: str, x: float, y: float) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=0.0)
        )
    )


def _announcement(connected: bool, pose: geometry_pb2.Pose | None) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group="a",
        device_id=DEVICE_ID,
        name=f"device-{DEVICE_ID}",
        device_type="uav",
        connected=connected,
        observed_at=100.0,
        pose=pose,
        battery_percent=90.0 if connected else None,
    )


def _navigate_goal(task_id: str) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=DEVICE_ID,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=2.0,
                y=3.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


class _FaultInjectingResourceService:
    """Test-only wrapper around the real Resource Service client."""

    def __init__(self, inner: ZenohResourceClaimService) -> None:
        self.inner = inner
        self.acquire_mode = "normal"
        self.release_mode = "normal"
        self.hold_event: asyncio.Event | None = None
        self.entered_event = asyncio.Event()
        self.held_claim: resource_pb2.Claim | None = None
        self.acquire_calls: list[resource_pb2.Claim] = []
        self.withdraw_calls: list[resource_pb2.Claim] = []
        self.release_calls: list[resource_pb2.Claim] = []
        self.get_claim_calls: list[resource_pb2.Claim] = []

    async def acquire(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.AcquireResponse:
        self.acquire_calls.append(_copy_claim(claim))
        if self.acquire_mode == "drop_reply":
            await self.inner.acquire(claim, timeout=timeout)
            raise ServiceTimeoutError(visible_replies=0)
        if self.acquire_mode == "hold":
            self.held_claim = _copy_claim(claim)
            self.entered_event.set()
            if self.hold_event is None:
                raise AssertionError("hold_event must be configured")
            await self.hold_event.wait()
        return await self.inner.acquire(claim, timeout=timeout)

    async def withdraw(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.WithdrawResponse:
        self.withdraw_calls.append(_copy_claim(claim))
        return await self.inner.withdraw(claim, timeout=timeout)

    async def release(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.ReleaseResponse:
        self.release_calls.append(_copy_claim(claim))
        if self.release_mode == "drop_request":
            self.release_mode = "normal"
            raise ServiceTimeoutError(visible_replies=0)
        if self.release_mode == "drop_reply":
            self.release_mode = "normal"
            await self.inner.release(claim, timeout=timeout)
            raise ServiceTimeoutError(visible_replies=0)
        return await self.inner.release(claim, timeout=timeout)

    async def get_claim(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        self.get_claim_calls.append(_copy_claim(claim))
        return await self.inner.get_claim(claim, timeout=timeout)


async def _wait_components_ready(
    resource_service: ZenohResourceClaimService,
    control_service: ZenohResourceClaimService,
    action_client: Any,
) -> None:
    await _wait_until(
        lambda: (
            resource_service.is_matching
            and control_service.is_matching
            and action_client.is_matching
        )
    )


async def _publish_online(manager: DeviceManager, index: DeviceIndex) -> None:
    discovery = cast(MockDiscovery, manager.resources.get("discovery"))
    discovery.publish(_announcement(True, _local_pose("map2", 10.0, 5.0)))

    def online() -> bool:
        state = index.get_state(DEVICE_ID)
        return state is not None and state.connected

    await _wait_until(online)


def _active_claim_ids(store: MemoryResourceStore, task_id: str) -> frozenset[str]:
    for snapshot in store.active_snapshot():
        if (
            snapshot.site_id == SITE_ID
            and snapshot.resource_id == DEVICE_ID
            and snapshot.owner_task_id == task_id
        ):
            return snapshot.claim_ids
    return frozenset()


@pytest.mark.asyncio
async def test_a403_a404_acquire_timeout_cancel_and_withdraw_with_real_manager(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-03/A4-04: timeout and in-flight cancel withdraw once and preserve parent claims."""
    handler_calls: list[str] = []

    async def counted_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        handler_calls.append(instance.device_id)
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=context.goal.target,
                remaining_distance_m=0.0,
            )
        )

    monkeypatch.setattr(MockInstance, "navigate", counted_navigate)

    async with _sessions(isolated_router.endpoint) as (server_session, client_session):
        store = MemoryResourceStore(site_id=SITE_ID, retention_s=60.0)
        resource_manager = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=60.0,
                router_endpoint=isolated_router.endpoint,
            ),
            session=server_session,
            store=store,
        )
        server_node = Node("device-actions", server_session)
        control_node = Node("claim-controls", client_session)
        index = DeviceIndex(
            event_publisher=lambda _instance, _uid, _payload: None,
            state_publisher=lambda _instance, _state: None,
        )
        resource_service = ZenohResourceClaimService.from_node(server_node)
        faulty = _FaultInjectingResourceService(resource_service)
        executor = ClaimedActionExecutor(
            site_id=SITE_ID,
            index=index,
            resources=faulty,
            resource_timeout_s=2.0,
        )
        control_service = ZenohResourceClaimService.from_node(control_node)
        action_client = control_node.create_action_client(NAVIGATE_UID, NAVIGATE_SPEC)
        manager: DeviceManager | None = None

        async def startup_hook(
            declarations: DeclarationTable,
            _adapters: tuple[DeviceAdapter[Any], ...],
        ) -> None:
            bind_action_servers(
                node=server_node,
                index=index,
                declarations=declarations,
                executor=executor,
                max_goals=64,
                result_timeout=3600.0,
            )

        try:
            manager = await DeviceManager.start(
                load_device_manager_config(CONFIG_PATH),
                host=index,
                startup_hook=startup_hook,
            )
            await _wait_components_ready(resource_service, control_service, action_client)
            await _publish_online(manager, index)

            parent = _claim_identity("task-1", "11111111-1111-4111-8111-111111111111")
            assert (
                validate_acquire_response(
                    await control_service.acquire(parent.to_proto(), timeout=2.0)
                ).status
                == resource_pb2.AcquireResponse.STATUS_GRANTED
            )

            faulty.acquire_mode = "drop_reply"
            handle_timeout = await action_client.send_goal(
                _navigate_goal("task-1"),
                timeout=2.0,
            )
            assert handle_timeout.accepted
            timeout_result = await handle_timeout.result(timeout=2.0)
            assert timeout_result.status == action_pb2.GOAL_STATUS_ABORTED
            assert timeout_result.reason == "CLAIM_UNKNOWN"
            timed_out_claim = _claim_identity("task-1", handle_timeout.goal_id)
            assert faulty.acquire_calls[0] == timed_out_claim.to_proto()
            assert faulty.withdraw_calls[0] == timed_out_claim.to_proto()
            assert _active_claim_ids(store, "task-1") == frozenset({parent.claim_id})
            assert store.active_snapshot() == frozenset(
                {
                    ActiveSnapshot(
                        site_id=SITE_ID,
                        resource_id=DEVICE_ID,
                        owner_task_id="task-1",
                        claim_ids=frozenset({parent.claim_id}),
                    )
                }
            )

            faulty.acquire_mode = "hold"
            faulty.hold_event = asyncio.Event()
            faulty.entered_event = asyncio.Event()
            handle_cancel = await action_client.send_goal(
                _navigate_goal("task-cancel"),
                timeout=2.0,
            )
            assert handle_cancel.accepted
            await asyncio.wait_for(faulty.entered_event.wait(), timeout=2.0)
            cancel_reply = await handle_cancel.cancel(timeout=2.0)
            assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
            cancel_result = await handle_cancel.result(timeout=2.0)
            assert cancel_result.status == action_pb2.GOAL_STATUS_CANCELED
            assert cancel_result.reason == "USER_CANCEL"
            canceled_claim = _claim_identity("task-cancel", handle_cancel.goal_id)
            assert faulty.withdraw_calls[1] == canceled_claim.to_proto()
            assert faulty.held_claim == canceled_claim.to_proto()
            late_acquire = validate_acquire_response(
                await resource_service.acquire(canceled_claim.to_proto(), timeout=2.0)
            )
            assert late_acquire.status == resource_pb2.AcquireResponse.STATUS_CLOSED
            assert _active_claim_ids(store, "task-cancel") == frozenset()
            assert _active_claim_ids(store, "task-1") == frozenset({parent.claim_id})
            recent = {
                (snapshot.task_id, snapshot.claim_id): snapshot.decision
                for snapshot in store.recent_snapshot()
            }
            assert recent[(timed_out_claim.task_id, timed_out_claim.claim_id)] is (
                RecentDecision.WITHDRAWN
            )
            assert recent[(canceled_claim.task_id, canceled_claim.claim_id)] is (
                RecentDecision.WITHDRAWN
            )
            assert handler_calls == []

            release_parent = validate_release_response(
                await control_service.release(parent.to_proto(), timeout=2.0)
            )
            assert release_parent.status == resource_pb2.ReleaseResponse.STATUS_RELEASED
            assert store.active_snapshot() == frozenset()
        finally:
            if manager is not None:
                await manager.stop_adapters()
            await control_node.close()
            await server_node.close()
            if manager is not None:
                await manager.close_resources()
            await resource_manager.close()


@pytest.mark.asyncio
async def test_a405_release_loss_claim_verification_and_explicit_resend(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-05: lost Release uses GetClaim, resends exact claims, and ignores late old releases."""
    handler_calls: list[str] = []

    async def counted_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        handler_calls.append(instance.device_id)
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=context.goal.target,
                remaining_distance_m=0.0,
            )
        )

    monkeypatch.setattr(MockInstance, "navigate", counted_navigate)

    async with _sessions(isolated_router.endpoint) as (server_session, client_session):
        store = MemoryResourceStore(site_id=SITE_ID, retention_s=60.0)
        resource_manager = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=60.0,
                router_endpoint=isolated_router.endpoint,
            ),
            session=server_session,
            store=store,
        )
        server_node = Node("device-actions", server_session)
        control_node = Node("claim-controls", client_session)
        index = DeviceIndex(
            event_publisher=lambda _instance, _uid, _payload: None,
            state_publisher=lambda _instance, _state: None,
        )
        resource_service = ZenohResourceClaimService.from_node(server_node)
        faulty = _FaultInjectingResourceService(resource_service)
        executor = ClaimedActionExecutor(
            site_id=SITE_ID,
            index=index,
            resources=faulty,
            resource_timeout_s=2.0,
        )
        control_service = ZenohResourceClaimService.from_node(control_node)
        action_client = control_node.create_action_client(NAVIGATE_UID, NAVIGATE_SPEC)
        manager: DeviceManager | None = None

        async def startup_hook(
            declarations: DeclarationTable,
            _adapters: tuple[DeviceAdapter[Any], ...],
        ) -> None:
            bind_action_servers(
                node=server_node,
                index=index,
                declarations=declarations,
                executor=executor,
                max_goals=64,
                result_timeout=3600.0,
            )

        try:
            manager = await DeviceManager.start(
                load_device_manager_config(CONFIG_PATH),
                host=index,
                startup_hook=startup_hook,
            )
            await _wait_components_ready(resource_service, control_service, action_client)
            await _publish_online(manager, index)

            faulty.release_mode = "drop_request"
            handle_lost_request = await action_client.send_goal(
                _navigate_goal("task-1"),
                timeout=2.0,
            )
            assert handle_lost_request.accepted
            lost_request_result = await handle_lost_request.result(timeout=2.0)
            assert lost_request_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
            lost_request_claim = _claim_identity("task-1", handle_lost_request.goal_id)
            assert executor.pending_claim_reasons == {
                lost_request_claim: PendingClaimReason.RELEASE_UNCONFIRMED
            }
            assert faulty.release_calls == [lost_request_claim.to_proto()]
            assert faulty.get_claim_calls == [lost_request_claim.to_proto()]
            assert _active_claim_ids(store, "task-1") == frozenset({lost_request_claim.claim_id})

            resolution = await executor.release_pending(lost_request_claim)
            assert resolution is ReleaseResolution.RELEASED
            assert executor.pending_claims == frozenset()
            assert store.active_snapshot() == frozenset()
            assert faulty.release_calls == [
                lost_request_claim.to_proto(),
                lost_request_claim.to_proto(),
            ]

            new_owner_claim = _claim_identity(
                "task-2",
                "22222222-2222-4222-8222-222222222222",
            )
            assert (
                validate_acquire_response(
                    await control_service.acquire(new_owner_claim.to_proto(), timeout=2.0)
                ).status
                == resource_pb2.AcquireResponse.STATUS_GRANTED
            )
            assert _active_claim_ids(store, "task-2") == frozenset({new_owner_claim.claim_id})
            await control_service.release(new_owner_claim.to_proto(), timeout=2.0)

            faulty.release_mode = "drop_reply"
            handle_lost_reply = await action_client.send_goal(
                _navigate_goal("task-3"),
                timeout=2.0,
            )
            assert handle_lost_reply.accepted
            lost_reply_result = await handle_lost_reply.result(timeout=2.0)
            assert lost_reply_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
            lost_reply_claim = _claim_identity("task-3", handle_lost_reply.goal_id)
            assert executor.pending_claims == frozenset()
            assert faulty.release_calls[-1] == lost_reply_claim.to_proto()
            assert faulty.get_claim_calls[-1] == lost_reply_claim.to_proto()
            assert _active_claim_ids(store, "task-3") == frozenset()

            delayed_owner = _claim_identity(
                "task-4",
                "33333333-3333-4333-8333-333333333333",
            )
            assert (
                validate_acquire_response(
                    await control_service.acquire(delayed_owner.to_proto(), timeout=2.0)
                ).status
                == resource_pb2.AcquireResponse.STATUS_GRANTED
            )
            old_release = validate_release_response(
                await control_service.release(lost_reply_claim.to_proto(), timeout=2.0)
            )
            assert old_release.status == resource_pb2.ReleaseResponse.STATUS_RELEASED
            assert _active_claim_ids(store, "task-4") == frozenset({delayed_owner.claim_id})
            delayed_claim = validate_get_claim_response(
                await control_service.get_claim(delayed_owner.to_proto(), timeout=2.0)
            )
            assert delayed_claim.status == resource_pb2.GetResponse.STATUS_GRANTED
            await control_service.release(delayed_owner.to_proto(), timeout=2.0)
            assert store.active_snapshot() == frozenset()
            recent = {
                (snapshot.task_id, snapshot.claim_id): snapshot.decision
                for snapshot in store.recent_snapshot()
            }
            assert recent[(lost_request_claim.task_id, lost_request_claim.claim_id)] is (
                RecentDecision.RELEASED
            )
            assert recent[(lost_reply_claim.task_id, lost_reply_claim.claim_id)] is (
                RecentDecision.RELEASED
            )
            assert handler_calls == [DEVICE_ID, DEVICE_ID]
        finally:
            if manager is not None:
                await manager.stop_adapters()
            await control_node.close()
            await server_node.close()
            if manager is not None:
                await manager.close_resources()
            await resource_manager.close()
