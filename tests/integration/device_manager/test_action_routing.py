"""A4-01 and A4-02 ActionServer binding, routing, and validation integration tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import DeclarationTable, DeviceAdapter, DeviceInstance
from device_manager import DeviceIndex, DeviceManager, load_device_manager_config
from device_manager.actions import ActionRoute, bind_action_servers
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance
from mock_adapter.adapter import NAVIGATE_UID
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = ROOT / "examples" / "phase2" / "device-manager.yaml"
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


def _local_pose(frame_id: str, x: float, y: float, z: float = 0.0) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z)
        )
    )


def _announcement(
    *,
    group: str,
    device_id: str,
    connected: bool,
    pose: geometry_pb2.Pose | None,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name=f"device-{device_id}",
        device_type="uav",
        connected=connected,
        observed_at=100.0,
        pose=pose,
        battery_percent=90.0 if connected else None,
    )


def _navigate_goal(
    device_id: str,
    *,
    task_id: str,
    frame_id: str,
    speed_mps: float = 1.0,
) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id=frame_id,
                x=2.0,
                y=3.0,
                z=0.0,
            )
        ),
        speed_mps=speed_mps,
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a401_a402_action_routing_validation_and_single_client_switch(
    isolated_router: RouterEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4-01/A4-02: one ActionClient routes by device; invalid targets abort with zero execution."""
    handler_calls: list[str] = []
    servers: dict[str, object] = {}
    cancel_task_id = "task-cancel"
    entered = asyncio.Event()
    release = asyncio.Event()
    observed_cancel_requested = False

    original_navigate = MockInstance.navigate

    async def counted_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        handler_calls.append(instance.device_id)
        return await original_navigate(instance, context)

    monkeypatch.setattr(MockInstance, "navigate", counted_navigate)

    class _ControlledExecutor:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []
            self.cancel_calls = 0

        async def execute(
            self,
            route: ActionRoute,
            context: GoalContext[Any, Any],
        ) -> Outcome[Any]:
            nonlocal observed_cancel_requested
            goal = cast(navigation_pb2.NavigateGoal, context.goal)
            self.calls.append(
                (
                    route.uid,
                    route.instance.adapter.config_name,
                    route.instance.device_id,
                )
            )
            if goal.header.task_id == cancel_task_id:
                entered.set()
                await release.wait()
                observed_cancel_requested = context.cancel_requested
                return Outcome.canceled("USER_CANCEL")
            return Outcome.succeeded(
                navigation_pb2.NavigateResult(
                    final_position=goal.target,
                    remaining_distance_m=0.0,
                )
            )

        def cancel(self, context: GoalContext[Any, Any]) -> None:
            del context
            self.cancel_calls += 1

    executor = _ControlledExecutor()

    async with _sessions(isolated_router.endpoint) as (server_session, client_session):
        node = Node("device-actions", server_session)
        index = DeviceIndex(
            event_publisher=lambda _instance, _uid, _payload: None,
            state_publisher=lambda _instance, _state: None,
        )
        manager: DeviceManager | None = None

        async def startup_hook(
            declarations: DeclarationTable,
            _adapters: tuple[DeviceAdapter[Any], ...],
        ) -> None:
            servers.update(
                bind_action_servers(
                    node=node,
                    index=index,
                    declarations=declarations,
                    executor=executor,
                    max_goals=64,
                    result_timeout=3600.0,
                )
            )

        try:
            manager = await DeviceManager.start(
                load_device_manager_config(CONFIG_PATH),
                host=index,
                startup_hook=startup_hook,
            )
            assert list(servers) == [NAVIGATE_UID]
            discovery = cast(MockDiscovery, manager.resources.get("discovery"))
            discovery.publish(
                _announcement(
                    group="a",
                    device_id="UAV-001",
                    connected=True,
                    pose=_local_pose("map2", 10.0, 5.0),
                )
            )
            discovery.publish(
                _announcement(
                    group="b",
                    device_id="UAV-002",
                    connected=True,
                    pose=_local_pose("map1", 10.0, 10.0),
                )
            )
            await _wait_until(
                lambda: (
                    len(index.devices) == 2
                    and index.get_state("UAV-001") is not None
                    and index.get_state("UAV-002") is not None
                )
            )

            unsupported = DeviceInstance(
                manager.adapters[0],
                "UAV-NO-ACTION",
                supported_actions=(),
                supported_services=(),
                supported_events=(),
            )
            index.get_or_create_instance(
                adapter=unsupported.adapter,
                device_id=unsupported.device_id,
                factory=lambda: unsupported,
            )
            index.update_state(
                instance=unsupported,
                state=device_pb2.DeviceState(
                    device_id=unsupported.device_id,
                    connected=True,
                    pose=_local_pose("map2", 1.0, 1.0),
                ),
            )

            async with Node("device-actions-client", client_session) as client_node:
                action_client = client_node.create_action_client(NAVIGATE_UID, NAVIGATE_SPEC)
                await _wait_until(lambda: action_client.is_matching)

                # A4-02: the same client and UID switch between two adapter configs.
                handle_a = await action_client.send_goal(
                    _navigate_goal("UAV-001", task_id="task-a", frame_id="map2"),
                    timeout=2.0,
                )
                assert handle_a.accepted
                result_a = await handle_a.result(timeout=2.0)
                assert result_a.status == action_pb2.GOAL_STATUS_SUCCEEDED

                handle_b = await action_client.send_goal(
                    _navigate_goal(
                        "UAV-002",
                        task_id="task-b",
                        frame_id="map1",
                        speed_mps=1.5,
                    ),
                    timeout=2.0,
                )
                assert handle_b.accepted
                result_b = await handle_b.result(timeout=2.0)
                assert result_b.status == action_pb2.GOAL_STATUS_SUCCEEDED
                assert executor.calls == [
                    (NAVIGATE_UID, "fleet_a", "UAV-001"),
                    (NAVIGATE_UID, "fleet_b", "UAV-002"),
                ]

                # A4-01: empty identifiers are rejected before acceptance.
                for invalid_goal in (
                    _navigate_goal("UAV-001", task_id="", frame_id="map2"),
                    _navigate_goal("", task_id="task-empty-device", frame_id="map2"),
                ):
                    rejected = await action_client.send_goal(invalid_goal, timeout=2.0)
                    assert not rejected.accepted
                    assert rejected.decision == action_pb2.SUBMIT_DECISION_REJECTED
                    assert rejected.reason == "REJECTED"

                aborted_cases = (
                    (
                        _navigate_goal("missing", task_id="task-missing", frame_id="map2"),
                        "DEVICE_NOT_FOUND",
                    ),
                    (
                        _navigate_goal(
                            "UAV-NO-ACTION",
                            task_id="task-unsupported",
                            frame_id="map2",
                        ),
                        "UNSUPPORTED_ACTION",
                    ),
                    (
                        _navigate_goal(
                            "UAV-001",
                            task_id="task-frame",
                            frame_id="map1",
                        ),
                        "UNSUPPORTED_FRAME",
                    ),
                )
                for goal, expected_reason in aborted_cases:
                    handle = await action_client.send_goal(goal, timeout=2.0)
                    assert handle.accepted
                    outcome = await handle.result(timeout=2.0)
                    assert outcome.status == action_pb2.GOAL_STATUS_ABORTED
                    assert outcome.reason == expected_reason
                assert len(executor.calls) == 2

                # Offline devices are accepted, then aborted without execution.
                discovery.publish(
                    _announcement(
                        group="b",
                        device_id="UAV-002",
                        connected=False,
                        pose=None,
                    )
                )

                def offline_ready() -> bool:
                    state = index.get_state("UAV-002")
                    return state is not None and not state.connected

                await _wait_until(offline_ready)
                offline_handle = await action_client.send_goal(
                    _navigate_goal("UAV-002", task_id="task-offline", frame_id="map1"),
                    timeout=2.0,
                )
                assert offline_handle.accepted
                offline_outcome = await offline_handle.result(timeout=2.0)
                assert offline_outcome.status == action_pb2.GOAL_STATUS_ABORTED
                assert offline_outcome.reason == "DEVICE_OFFLINE"
                assert len(executor.calls) == 2

                # Cooperative cancellation is accepted synchronously and passed to execute.
                cancel_handle = await action_client.send_goal(
                    _navigate_goal(
                        "UAV-001",
                        task_id=cancel_task_id,
                        frame_id="map2",
                    ),
                    timeout=2.0,
                )
                assert cancel_handle.accepted
                result_task = asyncio.create_task(cancel_handle.result(timeout=2.0))
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                cancel_reply = await cancel_handle.cancel(timeout=2.0)
                assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
                assert executor.cancel_calls == 1
                release.set()
                canceled = await result_task
                assert canceled.status == action_pb2.GOAL_STATUS_CANCELED
                assert canceled.reason == "USER_CANCEL"
                assert observed_cancel_requested is True
                assert handler_calls == []
        finally:
            if manager is not None:
                await manager.stop_adapters()
            await node.close()
            if manager is not None:
                await manager.close_resources()
