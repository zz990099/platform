"""A4-06 to A4-08 mock navigation, session boundary, and stop-confirmation tests."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    validate_acquire_response,
    validate_release_response,
)
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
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
from mock_adapter import (
    DiscoveryAnnouncement,
    MockAdapter,
    MockDeviceSession,
    MockDiscovery,
    MockInstance,
)
from mock_adapter.adapter import NAVIGATE_UID
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "examples" / "phase2" / "device-manager.yaml"
SITE_ID = "site-a"
DEVICE_ID = "UAV-001"
_TEST_TIMEOUT_S = 10.0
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
type _NavigateClient = ActionClient[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]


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


def _close(actual: float, expected: float, *, tolerance: float = 1e-9) -> bool:
    return math.isclose(actual, expected, rel_tol=0.0, abs_tol=tolerance)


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
        name="mock-uav",
        device_type="uav",
        connected=connected,
        observed_at=100.0,
        pose=pose,
        battery_percent=90.0 if connected else None,
    )


def _goal(
    task_id: str,
    *,
    frame_id: str = "map2",
    x: float = 10.4,
    y: float = 5.0,
    speed_mps: float = 2.0,
) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=DEVICE_ID,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id=frame_id,
                x=x,
                y=y,
                z=0.0,
            )
        ),
        speed_mps=speed_mps,
    )


def _claim(task_id: str, claim_id: str) -> ClaimIdentity:
    return ClaimIdentity(
        site_id=SITE_ID,
        resource_id=DEVICE_ID,
        task_id=task_id,
        claim_id=claim_id,
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


class _SimulationClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _IntegrationSleep:
    def __init__(
        self,
        clock: _SimulationClock,
        *,
        prep_gate: asyncio.Event | None = None,
        gate_step: int | None = None,
        on_step: Callable[[int], None] | None = None,
        step_delay_s: float = 0.0,
    ) -> None:
        self.clock = clock
        self.prep_gate = prep_gate
        self.gate_step = gate_step
        self.on_step = on_step
        self.step_delay_s = step_delay_s
        self.prep_entered = asyncio.Event()
        self.step_reached = asyncio.Event()
        self.step_release = asyncio.Event()
        self.steps = 0

    async def __call__(self, delay: float) -> None:
        if delay == 0.0:
            self.prep_entered.set()
            if self.prep_gate is not None:
                await self.prep_gate.wait()
            return
        if self.gate_step is not None and self.steps + 1 == self.gate_step:
            self.step_reached.set()
            await self.step_release.wait()
        self.clock.advance(delay)
        self.steps += 1
        if self.on_step is not None:
            self.on_step(self.steps)
        await asyncio.sleep(self.step_delay_s)


@dataclass(slots=True)
class _OperationInjection:
    next_result: Outcome[navigation_pb2.NavigateResult] | BaseException | None = None


@dataclass(slots=True)
class _InstantOperation:
    result: Outcome[navigation_pb2.NavigateResult] | BaseException

    async def wait_result(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@dataclass(slots=True)
class _World:
    store: MemoryResourceStore
    resource_manager: ResourceManagerRuntime
    control_service: ZenohResourceClaimService
    action_client: _NavigateClient
    index: DeviceIndex
    manager: DeviceManager
    executor: ClaimedActionExecutor
    discovery: MockDiscovery
    instance: MockInstance
    adapter: MockAdapter
    enqueue_calls: list[object]
    injection: _OperationInjection

    async def reset_online(self, pose: geometry_pb2.Pose) -> None:
        self.adapter.on_discovered(_announcement(False, None))
        self.adapter.on_discovered(_announcement(True, pose))

        def ready() -> bool:
            state = self.index.get_state(DEVICE_ID)
            session = self.instance.session
            return (
                state is not None and state.connected and session is not None and not session.closed
            )

        await _wait_until(ready)

    def configure_motion(
        self,
        clock: _SimulationClock,
        sleep: _IntegrationSleep,
    ) -> None:
        self.instance.clock = clock
        self.instance.sleep = sleep

    def active_claim_ids(self, task_id: str) -> frozenset[str]:
        for snapshot in self.store.active_snapshot():
            if (
                snapshot.site_id == SITE_ID
                and snapshot.resource_id == DEVICE_ID
                and snapshot.owner_task_id == task_id
            ):
                return snapshot.claim_ids
        return frozenset()

    async def acquire_control(self, claim: ClaimIdentity) -> int:
        response = validate_acquire_response(
            await self.control_service.acquire(claim.to_proto(), timeout=_TEST_TIMEOUT_S)
        )
        return response.status

    async def release_control(self, claim: ClaimIdentity) -> int:
        response = validate_release_response(
            await self.control_service.release(claim.to_proto(), timeout=_TEST_TIMEOUT_S)
        )
        return response.status


async def _wait_components_ready(
    resource_service: ZenohResourceClaimService,
    control_service: ZenohResourceClaimService,
    action_client: _NavigateClient,
) -> None:
    await _wait_until(
        lambda: (
            resource_service.is_matching
            and control_service.is_matching
            and action_client.is_matching
        )
    )


@asynccontextmanager
async def _running_stack(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[_World, None]:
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
        executor = ClaimedActionExecutor(
            site_id=SITE_ID,
            index=index,
            resources=resource_service,
            resource_timeout_s=_TEST_TIMEOUT_S,
        )
        control_service = ZenohResourceClaimService.from_node(control_node)
        action_client: _NavigateClient = control_node.create_action_client(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
        )
        enqueue_calls: list[object] = []
        injection = _OperationInjection()
        original_enqueue = cast(Any, MockDeviceSession.enqueue_operation)

        def counted_enqueue(session: MockDeviceSession, operation: object) -> object:
            enqueue_calls.append(operation)
            injected = injection.next_result
            if injected is not None:
                injection.next_result = None
                return _InstantOperation(injected)
            enqueued: object = original_enqueue(session, operation)
            return enqueued

        monkeypatch.setattr(MockDeviceSession, "enqueue_operation", counted_enqueue)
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
            discovery = cast(MockDiscovery, manager.resources.get("discovery"))
            discovery.publish(_announcement(True, _local_pose("map2", 10.0, 5.0)))

            def discovered_online() -> bool:
                state = index.get_state(DEVICE_ID)
                return state is not None and state.connected

            await _wait_until(discovered_online)
            instance = cast(MockInstance, index.get(DEVICE_ID))
            adapter = cast(MockAdapter, manager.adapters[0])
            yield _World(
                store=store,
                resource_manager=resource_manager,
                control_service=control_service,
                action_client=action_client,
                index=index,
                manager=manager,
                executor=executor,
                discovery=discovery,
                instance=instance,
                adapter=adapter,
                enqueue_calls=enqueue_calls,
                injection=injection,
            )
        finally:
            if manager is not None:
                await manager.stop_adapters()
            await control_node.close()
            await server_node.close()
            if manager is not None:
                await manager.close_resources()
            await resource_manager.close()


@pytest.mark.asyncio
async def test_a406_navigation_feedback_cancel_and_frame_checks(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-06: navigation reaches target, reports feedback, cancels, and rechecks frame."""
    async with _running_stack(isolated_router, monkeypatch) as world:
        acquire_uid = RESOURCE_SERVICE_BINDINGS.acquire.uid
        release_uid = RESOURCE_SERVICE_BINDINGS.release.uid

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        acquire_before = world.resource_manager.handler_entries[acquire_uid]
        enqueue_before = len(world.enqueue_calls)
        rejected = await world.action_client.send_goal(
            _goal("task-frame-before", frame_id="map1", x=1.0, y=1.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert rejected.accepted
        rejected_result = await rejected.result(timeout=_TEST_TIMEOUT_S)
        assert rejected_result == Outcome.aborted("UNSUPPORTED_FRAME")
        assert world.resource_manager.handler_entries[acquire_uid] == acquire_before
        assert len(world.enqueue_calls) == enqueue_before
        assert world.store.active_snapshot() == frozenset()

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        clock = _SimulationClock()
        feedback_seen = asyncio.Event()
        feedbacks: list[navigation_pb2.NavigateFeedback] = []
        sleep = _IntegrationSleep(clock, step_delay_s=0.01)
        world.configure_motion(clock, sleep)

        def on_feedback(feedback: navigation_pb2.NavigateFeedback) -> None:
            feedbacks.append(feedback)
            feedback_seen.set()

        acquire_before = world.resource_manager.handler_entries[acquire_uid]
        release_before = world.resource_manager.handler_entries[release_uid]
        enqueue_before = len(world.enqueue_calls)
        normal = await world.action_client.send_goal(
            _goal("task-normal", x=11.0, y=5.0, speed_mps=1.0),
            feedback=on_feedback,
            timeout=_TEST_TIMEOUT_S,
        )
        assert normal.accepted
        normal_result = await normal.result(timeout=_TEST_TIMEOUT_S)
        assert normal_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert normal_result.result is not None
        assert _close(normal_result.result.final_position.local.x, 11.0)
        assert _close(normal_result.result.final_position.local.y, 5.0)
        await asyncio.wait_for(feedback_seen.wait(), timeout=_TEST_TIMEOUT_S)
        assert feedbacks
        remaining = [feedback.remaining_distance_m for feedback in feedbacks]
        assert remaining == sorted(remaining, reverse=True)
        pose = world.instance.pose
        assert pose is not None
        assert pose.position.local.frame_id == "map2"
        assert _close(pose.position.local.x, 11.0)
        assert _close(pose.position.local.y, 5.0)
        assert pose.position.local.z == 0.0
        assert world.store.active_snapshot() == frozenset()
        assert world.resource_manager.handler_entries[acquire_uid] == acquire_before + 1
        assert world.resource_manager.handler_entries[release_uid] == release_before + 1
        assert len(world.enqueue_calls) == enqueue_before + 1

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        clock = _SimulationClock()
        sleep = _IntegrationSleep(clock, gate_step=2)
        world.configure_motion(clock, sleep)
        acquire_before = world.resource_manager.handler_entries[acquire_uid]
        release_before = world.resource_manager.handler_entries[release_uid]
        enqueue_before = len(world.enqueue_calls)
        cancel_handle = await world.action_client.send_goal(
            _goal("task-cancel", x=12.0, y=5.0, speed_mps=1.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert cancel_handle.accepted
        cancel_result_task = asyncio.create_task(cancel_handle.result(timeout=_TEST_TIMEOUT_S))
        await asyncio.wait_for(sleep.step_reached.wait(), timeout=_TEST_TIMEOUT_S)
        cancel_reply = await cancel_handle.cancel(timeout=_TEST_TIMEOUT_S)
        assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
        sleep.step_release.set()
        canceled = await cancel_result_task
        assert canceled.status == action_pb2.GOAL_STATUS_CANCELED
        assert canceled.reason == "USER_CANCEL"
        pose_after_cancel = world.instance.pose
        assert pose_after_cancel is not None
        assert 10.0 < pose_after_cancel.position.local.x < 12.0
        assert pose_after_cancel.position.local.y == 5.0
        assert pose_after_cancel.position.local.z == 0.0
        clock.advance(10.0)
        await asyncio.sleep(0.0)
        assert world.instance.pose == pose_after_cancel
        assert world.store.active_snapshot() == frozenset()
        assert world.resource_manager.handler_entries[acquire_uid] == acquire_before + 1
        assert world.resource_manager.handler_entries[release_uid] == release_before + 1
        assert len(world.enqueue_calls) == enqueue_before + 1

        world.instance.sleep = _IntegrationSleep(clock)
        retry_handle = await world.action_client.send_goal(
            _goal(
                "task-cancel-retry",
                x=pose_after_cancel.position.local.x + 0.2,
                y=5.0,
                speed_mps=2.0,
            ),
            timeout=_TEST_TIMEOUT_S,
        )
        assert retry_handle.accepted
        assert (
            await retry_handle.result(timeout=_TEST_TIMEOUT_S)
        ).status == action_pb2.GOAL_STATUS_SUCCEEDED

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        clock = _SimulationClock()
        prep_gate = asyncio.Event()
        sleep = _IntegrationSleep(clock, prep_gate=prep_gate)
        world.configure_motion(clock, sleep)
        acquire_before = world.resource_manager.handler_entries[acquire_uid]
        release_before = world.resource_manager.handler_entries[release_uid]
        enqueue_before = len(world.enqueue_calls)
        frame_handle = await world.action_client.send_goal(
            _goal("task-frame-after", x=10.4, y=5.0, speed_mps=2.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert frame_handle.accepted
        await asyncio.wait_for(sleep.prep_entered.wait(), timeout=_TEST_TIMEOUT_S)
        assert len(world.store.active_snapshot()) == 1
        world.instance.update_discovery(_announcement(True, _local_pose("map1", 10.0, 5.0)))
        world.instance.update_state(world.instance.to_device_state())
        prep_gate.set()
        frame_result = await frame_handle.result(timeout=_TEST_TIMEOUT_S)
        assert frame_result == Outcome.aborted("UNSUPPORTED_FRAME")
        assert world.store.active_snapshot() == frozenset()
        assert world.resource_manager.handler_entries[acquire_uid] == acquire_before + 1
        assert world.resource_manager.handler_entries[release_uid] == release_before + 1
        assert len(world.enqueue_calls) == enqueue_before


@pytest.mark.asyncio
async def test_a407_preparation_cancel_disconnect_replace_and_normal_control(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-07: paused preparation never enqueues and always releases the original claim."""
    async with _running_stack(isolated_router, monkeypatch) as world:
        for case in ("cancel", "disconnect", "replace", "frame"):
            await world.reset_online(_local_pose("map2", 10.0, 5.0))
            clock = _SimulationClock()
            prep_gate = asyncio.Event()
            sleep = _IntegrationSleep(clock, prep_gate=prep_gate)
            world.configure_motion(clock, sleep)
            enqueue_before = len(world.enqueue_calls)
            handle = await world.action_client.send_goal(
                _goal(f"task-{case}", x=10.4, y=5.0, speed_mps=2.0),
                timeout=_TEST_TIMEOUT_S,
            )
            assert handle.accepted
            await asyncio.wait_for(sleep.prep_entered.wait(), timeout=_TEST_TIMEOUT_S)
            assert len(world.store.active_snapshot()) == 1
            if case == "cancel":
                cancel_reply = await handle.cancel(timeout=_TEST_TIMEOUT_S)
                assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
            elif case == "disconnect":
                world.adapter.on_discovered(_announcement(False, None))
            elif case == "replace":
                world.adapter.on_discovered(_announcement(False, None))
                world.adapter.on_discovered(_announcement(True, _local_pose("map2", 20.0, 20.0)))
            else:
                world.instance.update_discovery(_announcement(True, _local_pose("map1", 10.0, 5.0)))
                world.instance.update_state(world.instance.to_device_state())
            prep_gate.set()
            result = await handle.result(timeout=_TEST_TIMEOUT_S)
            if case == "cancel":
                assert result.status == action_pb2.GOAL_STATUS_CANCELED
                assert result.reason == "USER_CANCEL"
            elif case == "frame":
                assert result == Outcome.aborted("UNSUPPORTED_FRAME")
            else:
                assert result == Outcome.aborted("DEVICE_OFFLINE")
            assert world.store.active_snapshot() == frozenset()
            assert len(world.enqueue_calls) == enqueue_before

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        clock = _SimulationClock()
        world.configure_motion(clock, _IntegrationSleep(clock))
        enqueue_before = len(world.enqueue_calls)
        normal = await world.action_client.send_goal(
            _goal("task-control", x=10.4, y=5.0, speed_mps=2.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert normal.accepted
        assert (
            await normal.result(timeout=_TEST_TIMEOUT_S)
        ).status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert world.store.active_snapshot() == frozenset()
        assert len(world.enqueue_calls) == enqueue_before + 1


@pytest.mark.asyncio
async def test_a408_stopped_failure_session_loss_reconnect_and_manual_confirmation(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-08: stopped failure releases; unknown stops survive reconnect until confirmation."""
    async with _running_stack(isolated_router, monkeypatch) as world:
        release_uid = RESOURCE_SERVICE_BINDINGS.release.uid

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        world.injection.next_result = Outcome.aborted("SIMULATED_STOPPED_FAILURE")
        enqueue_before = len(world.enqueue_calls)
        failed = await world.action_client.send_goal(
            _goal("task-business-failure", x=10.4, y=5.0, speed_mps=2.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert failed.accepted
        failed_result = await failed.result(timeout=_TEST_TIMEOUT_S)
        assert failed_result == Outcome.aborted("SIMULATED_STOPPED_FAILURE")
        assert world.store.active_snapshot() == frozenset()
        assert len(world.enqueue_calls) == enqueue_before + 1

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        sibling = _claim("task-shared", "11111111-1111-4111-8111-111111111111")
        assert await world.acquire_control(sibling) == resource_pb2.AcquireResponse.STATUS_GRANTED
        old_session = world.instance.session
        assert old_session is not None
        old_session_id = old_session.session_id
        clock = _SimulationClock()

        def close_original(_step: int) -> None:
            old_session.close()

        world.configure_motion(clock, _IntegrationSleep(clock, on_step=close_original))
        enqueue_before = len(world.enqueue_calls)
        shared = await world.action_client.send_goal(
            _goal("task-shared", x=10.4, y=5.0, speed_mps=2.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert shared.accepted
        shared_result = await shared.result(timeout=_TEST_TIMEOUT_S)
        assert shared_result == Outcome.aborted("EXECUTION_ERROR")
        goal_claim = _claim("task-shared", str(shared.goal_id))
        assert world.active_claim_ids("task-shared") == frozenset(
            {sibling.claim_id, goal_claim.claim_id}
        )
        assert len(world.enqueue_calls) == enqueue_before + 1
        assert old_session.active_operation_count == 1
        assert world.executor.pending_claim_reasons == {
            goal_claim: PendingClaimReason.STOP_UNCONFIRMED
        }
        detail = world.executor.pending_claim_details[goal_claim]
        assert detail.startswith(f"fleet_a:MockNavigationSessionError(session_id={old_session_id},")
        assert "operation_id=" in detail

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        assert world.active_claim_ids("task-shared") == frozenset(
            {sibling.claim_id, goal_claim.claim_id}
        )
        assert old_session.active_operation_count == 1
        other_busy = _claim("task-other", "22222222-2222-4222-8222-222222222222")
        assert await world.acquire_control(other_busy) == resource_pb2.AcquireResponse.STATUS_BUSY

        assert await world.executor.confirm_stopped(goal_claim) is ReleaseResolution.RELEASED
        assert world.executor.pending_claims == frozenset()
        assert world.executor.pending_claim_details == {}
        assert world.active_claim_ids("task-shared") == frozenset({sibling.claim_id})
        assert (await shared.result(timeout=_TEST_TIMEOUT_S)) == Outcome.aborted("EXECUTION_ERROR")

        still_busy = _claim("task-other", "33333333-3333-4333-8333-333333333333")
        assert await world.acquire_control(still_busy) == resource_pb2.AcquireResponse.STATUS_BUSY
        release_before = world.resource_manager.handler_entries[release_uid]
        assert await world.executor.confirm_stopped(goal_claim) is ReleaseResolution.NOT_TRACKED
        assert world.resource_manager.handler_entries[release_uid] == release_before
        assert await world.release_control(sibling) == resource_pb2.ReleaseResponse.STATUS_RELEASED
        assert world.store.active_snapshot() == frozenset()
        allowed = _claim("task-other", "44444444-4444-4444-8444-444444444444")
        assert await world.acquire_control(allowed) == resource_pb2.AcquireResponse.STATUS_GRANTED
        await world.release_control(allowed)

        await world.reset_online(_local_pose("map2", 10.0, 5.0))
        world.injection.next_result = RuntimeError("injected execution error")
        solo = await world.action_client.send_goal(
            _goal("task-solo", x=10.4, y=5.0, speed_mps=2.0),
            timeout=_TEST_TIMEOUT_S,
        )
        assert solo.accepted
        assert (await solo.result(timeout=_TEST_TIMEOUT_S)) == Outcome.aborted("EXECUTION_ERROR")
        solo_claim = _claim("task-solo", str(solo.goal_id))
        assert world.active_claim_ids("task-solo") == frozenset({solo_claim.claim_id})
        assert world.executor.pending_claim_reasons == {
            solo_claim: PendingClaimReason.STOP_UNCONFIRMED
        }
        assert world.executor.pending_claim_details[solo_claim] == ("fleet_a:RuntimeError")
        solo_busy = _claim("task-other", "55555555-5555-4555-8555-555555555555")
        assert await world.acquire_control(solo_busy) == resource_pb2.AcquireResponse.STATUS_BUSY
        assert await world.executor.confirm_stopped(solo_claim) is ReleaseResolution.RELEASED
        assert world.store.active_snapshot() == frozenset()
        solo_allowed = _claim("task-other", "66666666-6666-4666-8666-666666666666")
        assert (
            await world.acquire_control(solo_allowed) == resource_pb2.AcquireResponse.STATUS_GRANTED
        )
        await world.release_control(solo_allowed)
        assert world.store.active_snapshot() == frozenset()


@pytest.mark.asyncio
async def test_a407_reconnect_before_acquire_reply(
    isolated_router: RouterEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held grant cannot carry the old command across a same-frame reconnect."""
    async with _running_stack(isolated_router, monkeypatch) as world:
        original = ZenohResourceClaimService.acquire
        previous = world.instance.session
        assert previous is not None
        entries = world.resource_manager.handler_entries
        release = RESOURCE_SERVICE_BINDINGS.release.uid
        withdraw = RESOURCE_SERVICE_BINDINGS.withdraw.uid
        before = entries[release], entries[withdraw]

        async def reconnect(
            service: ZenohResourceClaimService, claim: resource_pb2.Claim, *, timeout: float
        ) -> resource_pb2.AcquireResponse:
            reply = await original(service, claim, timeout=timeout)
            await world.reset_online(_local_pose("map2", 10.0, 5.0))
            await _wait_until(lambda: world.instance.session is not previous)
            return reply

        monkeypatch.setattr(ZenohResourceClaimService, "acquire", reconnect)
        handle = await world.action_client.send_goal(_goal("reconnect"), timeout=_TEST_TIMEOUT_S)
        assert handle.accepted
        assert await handle.result(timeout=_TEST_TIMEOUT_S) == Outcome.aborted("DEVICE_OFFLINE")
        assert world.instance.session is not None and previous.closed
        assert world.enqueue_calls == []
        assert world.store.active_snapshot() == frozenset()
        entries = world.resource_manager.handler_entries
        assert (entries[release], entries[withdraw]) == (before[0] + 1, before[1])
