"""Mock navigation motion, validation, cancellation, and session tests."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import pytest
from google.protobuf import message

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import GoalContext, Outcome
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
)
from mock_adapter import (
    DiscoveryAnnouncement,
    MockAdapter,
    MockDeviceSession,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.motion import MockNavigationOperation, MockNavigationSessionError

pytestmark = pytest.mark.unit


class _Resources:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get(self, name: str) -> object:
        return self.values[name]


class _TestHost:
    def __init__(self) -> None:
        self.states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = []
        self.metrics: list[tuple[str, dict[str, str]]] = []

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        del adapter, device_id
        return factory()

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        del instance, uid, payload

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        self.states.append((instance, state))

    def record_metric(
        self,
        name: str,
        labels: dict[str, str] | None = None,
    ) -> None:
        self.metrics.append((name, {} if labels is None else dict(labels)))


class _SimulationClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _AutoAdvanceSleep:
    def __init__(
        self,
        clock: _SimulationClock,
        *,
        prep_gate: asyncio.Event | None = None,
        on_step: Callable[[int], None] | None = None,
    ) -> None:
        self.clock = clock
        self.prep_gate = prep_gate
        self.prep_entered = asyncio.Event()
        self.on_step = on_step
        self.steps = 0
        self.calls = 0
        self.stall_calls: set[int] = set()

    async def __call__(self, delay: float) -> None:
        if delay == 0.0:
            self.prep_entered.set()
            if self.prep_gate is not None:
                await self.prep_gate.wait()
            return
        self.calls += 1
        if self.calls in self.stall_calls:
            await asyncio.sleep(0.0)
            return
        self.clock.advance(delay)
        self.steps += 1
        if self.on_step is not None:
            self.on_step(self.steps)


@dataclass(slots=True)
class _NavigationContext:
    goal: navigation_pb2.NavigateGoal
    feedback: list[navigation_pb2.NavigateFeedback] = field(
        default_factory=list[navigation_pb2.NavigateFeedback]
    )
    cancel_requested: bool = False

    async def publish_feedback(self, feedback: navigation_pb2.NavigateFeedback) -> None:
        self.feedback.append(feedback)


@dataclass(slots=True)
class _Harness:
    instance: MockInstance
    adapter: MockAdapter
    session: MockDeviceSession | None
    transport: MockTransport
    discovery: MockDiscovery
    host: _TestHost
    clock: _SimulationClock
    sleep: _AutoAdvanceSleep

    def close(self) -> None:
        self.discovery.close()
        self.transport.close()


def _local_position(
    frame_id: str = "map1",
    x: float = 0.0,
    y: float = 0.0,
    *,
    z: float = 0.0,
) -> geometry_pb2.Position:
    return geometry_pb2.Position(local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=z))


def _local_pose(
    frame_id: str = "map1",
    x: float = 0.0,
    y: float = 0.0,
    *,
    z: float = 0.0,
    orientation: geometry_pb2.Quaternion | None = None,
) -> geometry_pb2.Pose:
    pose = geometry_pb2.Pose(position=_local_position(frame_id, x, y, z=z))
    if orientation is not None:
        pose.orientation.CopyFrom(orientation)
    return pose


def _geo_pose() -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            geo=geometry_pb2.GeoPosition(
                latitude=31.0,
                longitude=121.0,
                altitude=0.0,
            )
        )
    )


def _goal(
    *,
    task_id: str = "task-1",
    device_id: str = "UAV-001",
    frame_id: str = "map1",
    x: float = 3.0,
    y: float = 4.0,
    z: float = 0.0,
    speed_mps: float = 1.0,
) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        target=_local_position(frame_id, x, y, z=z),
        speed_mps=speed_mps,
    )


def _make_instance(
    *,
    pose: geometry_pb2.Pose | None = None,
    connected: bool = True,
    open_session: bool = True,
    clock: _SimulationClock | None = None,
    sleep: _AutoAdvanceSleep | None = None,
) -> _Harness:
    transport = MockTransport(SimpleNamespace(), _Resources({}))
    resources = _Resources({"bus": transport})
    discovery = MockDiscovery(SimpleNamespace(transport="bus"), resources)
    resources.values["discovery"] = discovery
    host = _TestHost()
    adapter = MockAdapter(
        AdapterContext(
            config_name="fleet_a",
            resources=resources,
            declarations=DeclarationTable(),
            host=host,
        ),
        SimpleNamespace(discovery="discovery", transport="bus", group="a"),
    )
    session = transport.open_session("UAV-001") if open_session else None
    resolved_clock = _SimulationClock() if clock is None else clock
    resolved_sleep = _AutoAdvanceSleep(resolved_clock) if sleep is None else sleep
    instance = MockInstance(
        adapter,
        DiscoveryAnnouncement(
            group="a",
            device_id="UAV-001",
            name="mock-uav",
            device_type="uav",
            connected=connected,
            observed_at=10.0,
            pose=pose,
            battery_percent=80.0 if connected else None,
        ),
        session,
        clock=resolved_clock,
        sleep=resolved_sleep,
    )
    return _Harness(
        instance=instance,
        adapter=adapter,
        session=session,
        transport=transport,
        discovery=discovery,
        host=host,
        clock=resolved_clock,
        sleep=resolved_sleep,
    )


def _context(goal: navigation_pb2.NavigateGoal, *, canceled: bool = False) -> _NavigationContext:
    return _NavigationContext(goal=goal, cancel_requested=canceled)


def _close(actual: float, expected: float, *, tolerance: float = 1e-9) -> bool:
    return math.isclose(actual, expected, rel_tol=0.0, abs_tol=tolerance)


@pytest.mark.asyncio
async def test_mock_navigation_moves_in_original_frame_with_feedback_and_orientation() -> None:
    """Normal navigation advances XY/z=0, updates yaw, and reports decreasing distance."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        context = _context(_goal(x=3.0, y=4.0, speed_mps=1.0))
        result = await harness.instance.navigate(cast(GoalContext[Any, Any], context))

        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert result.result is not None
        assert _close(result.result.final_position.local.x, 3.0)
        assert _close(result.result.final_position.local.y, 4.0)
        assert result.result.remaining_distance_m == 0.0
        assert harness.sleep.steps == 50
        assert len(context.feedback) == 50
        remaining = [feedback.remaining_distance_m for feedback in context.feedback]
        assert remaining == sorted(remaining, reverse=True)
        assert _close(remaining[0], 4.9)
        assert remaining[-1] == 0.0

        pose = harness.instance.pose
        assert pose is not None
        local = pose.position.local
        assert local.frame_id == "map1"
        assert _close(local.x, 3.0)
        assert _close(local.y, 4.0)
        assert local.z == 0.0
        yaw = math.atan2(4.0, 3.0)
        assert pose.orientation.x == 0.0
        assert pose.orientation.y == 0.0
        assert _close(pose.orientation.z, math.sin(yaw / 2.0))
        assert _close(pose.orientation.w, math.cos(yaw / 2.0))
        assert _close(pose.orientation.z**2 + pose.orientation.w**2, 1.0)
        assert _close(harness.instance.observed_at, 15.0)

        assert harness.host.states
        observed_times = [
            state.observed_at.seconds + state.observed_at.nanos / 1_000_000_000
            for _instance, state in harness.host.states
        ]
        assert observed_times == sorted(set(observed_times))
        for _instance, state in harness.host.states:
            assert state.pose.position.local.frame_id == "map1"
            assert state.pose.position.local.z == 0.0
        assert harness.session is not None
        assert harness.session.active_operation_count == 0
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_advances_observation_time_and_resets_on_discovery() -> None:
    """Movement timestamps advance with the injected clock and restart from new observations."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        harness.clock.advance(2.0)
        first = await harness.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal(x=0.0, y=0.0, speed_mps=1.0)))
        )
        assert first.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert _close(harness.instance.observed_at, 12.0)

        harness.instance.update_discovery(
            DiscoveryAnnouncement(
                group="a",
                device_id="UAV-001",
                name="mock-uav",
                device_type="uav",
                connected=True,
                observed_at=50.0,
                pose=_local_pose("map1", 0.0, 0.0),
                battery_percent=75.0,
            )
        )
        harness.clock.advance(3.0)
        second = await harness.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal(x=0.0, y=0.0, speed_mps=1.0)))
        )
        assert second.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert _close(harness.instance.observed_at, 53.0)
        assert harness.host.states[-1][1].observed_at.seconds == 53
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_cancel_and_completion_priority() -> None:
    """Cancellation stops only its operation; natural completion wins at the boundary."""
    cancel_harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        cancel_context = _context(_goal(x=3.0, y=4.0, speed_mps=1.0))

        def cancel_on_step(step: int) -> None:
            if step == 4:
                cancel_context.cancel_requested = True

        cancel_harness.sleep.on_step = cancel_on_step
        canceled = await cancel_harness.instance.navigate(
            cast(GoalContext[Any, Any], cancel_context)
        )
        assert canceled == Outcome.canceled("USER_CANCEL")
        assert len(cancel_context.feedback) == 3
        pose_after_cancel = cancel_harness.instance.pose
        assert pose_after_cancel is not None
        assert _close(pose_after_cancel.position.local.x, 0.18)
        assert _close(pose_after_cancel.position.local.y, 0.24)
        cancel_harness.clock.advance(100.0)
        assert cancel_harness.instance.pose == pose_after_cancel
        assert cancel_harness.session is not None
        assert cancel_harness.session.active_operation_count == 0

        cancel_harness.sleep.on_step = None
        retry_context = _context(_goal(x=1.18, y=0.24, speed_mps=2.0))
        retried = await cancel_harness.instance.navigate(cast(GoalContext[Any, Any], retry_context))
        assert retried.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert retry_context.feedback[-1].remaining_distance_m == 0.0
    finally:
        cancel_harness.close()

    completion_harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        completion_context = _context(_goal(x=0.5, y=0.0, speed_mps=2.0))

        def complete_priority_on_step(step: int) -> None:
            if step == 3:
                completion_context.cancel_requested = True

        completion_harness.sleep.on_step = complete_priority_on_step
        completed = await completion_harness.instance.navigate(
            cast(GoalContext[Any, Any], completion_context)
        )
        assert completed.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert completion_context.cancel_requested is True
        assert completion_harness.instance.pose is not None
        assert _close(completion_harness.instance.pose.position.local.x, 0.5)
    finally:
        completion_harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_operations_are_independent() -> None:
    """Direct per-operation cancellation leaves a sibling operation running to completion."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        assert harness.session is not None
        first_clock = _SimulationClock()
        second_clock = _SimulationClock()
        operation_holder: list[MockNavigationOperation] = []

        def cancel_first_on_step(step: int) -> None:
            if step == 2:
                operation_holder[0].request_cancel()

        first_sleep = _AutoAdvanceSleep(
            first_clock,
            on_step=cancel_first_on_step,
        )
        second_sleep = _AutoAdvanceSleep(second_clock)

        def ignore_pose(_pose: geometry_pb2.Pose) -> None:
            return None

        first = MockNavigationOperation(
            goal=_goal(x=1.0, y=0.0, speed_mps=1.0),
            target=_local_position(x=1.0, y=0.0).local,
            session=harness.session,
            start_pose=_local_pose("map1", 0.0, 0.0),
            clock=first_clock,
            sleep=first_sleep,
            publish_pose=ignore_pose,
            current_session=lambda: harness.session,
            connected=lambda: True,
            operation_id="operation-one",
        )
        operation_holder.append(first)
        second = MockNavigationOperation(
            goal=_goal(x=0.0, y=1.0, speed_mps=1.0),
            target=_local_position(x=0.0, y=1.0).local,
            session=harness.session,
            start_pose=_local_pose("map1", 0.0, 0.0),
            clock=second_clock,
            sleep=second_sleep,
            publish_pose=ignore_pose,
            current_session=lambda: harness.session,
            connected=lambda: True,
            operation_id="operation-two",
        )
        harness.session.enqueue_operation(first)
        harness.session.enqueue_operation(second)
        assert harness.session.active_operation_count == 2
        first_result, second_result = await asyncio.gather(
            first.wait_result(cast(GoalContext[Any, Any], _context(_goal(x=1.0, y=0.0)))),
            second.wait_result(cast(GoalContext[Any, Any], _context(_goal(x=0.0, y=1.0)))),
        )
        assert first_result == Outcome.canceled("USER_CANCEL")
        assert second_result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert first.done and first.stop_confirmed
        assert second.done and second.stop_confirmed
        assert not first.request_cancel()
        assert harness.session.active_operation_count == 0
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_preparation_cancel_disconnect_replace_and_frame_change() -> None:
    """Paused preparation rechecks cancel, session identity, and frame before enqueue."""
    cases = ("cancel", "disconnect", "replace", "frame")
    for case in cases:
        harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
        try:
            gate = asyncio.Event()
            sleep = _AutoAdvanceSleep(harness.clock, prep_gate=gate)
            harness.instance.sleep = sleep
            context = _context(_goal(x=1.0, y=0.0, speed_mps=1.0))
            task = asyncio.create_task(
                harness.instance.navigate(cast(GoalContext[Any, Any], context))
            )
            await sleep.prep_entered.wait()
            if case == "cancel":
                context.cancel_requested = True
            elif case == "disconnect":
                assert harness.session is not None
                harness.session.close()
            elif case == "replace":
                assert harness.session is not None
                replacement = harness.transport.open_session("UAV-001")
                harness.session.close()
                harness.instance.bind_session(replacement)
            else:
                harness.instance.update_discovery(
                    DiscoveryAnnouncement(
                        group="a",
                        device_id="UAV-001",
                        name="mock-uav",
                        device_type="uav",
                        connected=True,
                        observed_at=11.0,
                        pose=_local_pose("map2", 2.0, 2.0),
                        battery_percent=80.0,
                    )
                )
                harness.instance.update_state(harness.instance.to_device_state())
            gate.set()
            result = await task
            if case == "cancel":
                assert result == Outcome.canceled("USER_CANCEL")
            elif case == "frame":
                assert result == Outcome.aborted("UNSUPPORTED_FRAME")
            else:
                assert result == Outcome.aborted("DEVICE_OFFLINE")
            assert sleep.steps == 0
            assert harness.session is None or harness.session.active_operation_count == 0
        finally:
            harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_validation_matrix() -> None:
    """Invalid goals, poses, targets, and sessions fail before any enqueue."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:

        async def invalid(goal: object, *, canceled: bool = False) -> Outcome[Any]:
            context = _context(_goal())
            context.goal = cast(navigation_pb2.NavigateGoal, goal)
            context.cancel_requested = canceled
            return await harness.instance.navigate(cast(GoalContext[Any, Any], context))

        with pytest.raises(TypeError, match="NavigateGoal"):
            await invalid(object())
        assert (await invalid(_goal(task_id=""))).reason == "INVALID_TASK_ID"
        assert (await invalid(_goal(device_id="UAV-002"))).reason == "DEVICE_NOT_FOUND"
        geo_goal = _goal()
        geo_goal.target.CopyFrom(
            geometry_pb2.Position(geo=geometry_pb2.GeoPosition(latitude=31.0, longitude=121.0))
        )
        assert (await invalid(geo_goal)).reason == "UNSUPPORTED_FRAME"
        empty_target = _goal()
        empty_target.target.CopyFrom(geometry_pb2.Position())
        assert (await invalid(empty_target)).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(z=0.1))).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(x=math.nan))).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(speed_mps=math.nan))).reason == "INVALID_SPEED"
        assert (await invalid(_goal(speed_mps=0.0))).reason == "INVALID_SPEED"
        assert (await invalid(_goal(speed_mps=2.1))).reason == "INVALID_SPEED"
        assert (await invalid(_goal(frame_id=""))).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(frame_id=" map1"))).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(frame_id="map2"))).reason == "UNSUPPORTED_FRAME"
        assert (await invalid(_goal(), canceled=True)).reason == "USER_CANCEL"
        assert harness.session is not None
        assert harness.session.active_operation_count == 0
    finally:
        harness.close()

    no_pose = _make_instance(pose=None)
    try:
        result = await no_pose.instance.navigate(cast(GoalContext[Any, Any], _context(_goal())))
        assert result == Outcome.aborted("UNSUPPORTED_FRAME")
    finally:
        no_pose.close()

    geo_pose = _make_instance(pose=_geo_pose())
    try:
        geo_result = await geo_pose.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal()))
        )
        assert geo_result == Outcome.aborted("UNSUPPORTED_FRAME")
    finally:
        geo_pose.close()

    blank_current_frame = _make_instance(pose=_local_pose("", 0.0, 0.0))
    try:
        blank_result = await blank_current_frame.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal(frame_id="")))
        )
        assert blank_result == Outcome.aborted("UNSUPPORTED_FRAME")
    finally:
        blank_current_frame.close()

    no_session = _make_instance(pose=_local_pose("map1", 0.0, 0.0), open_session=False)
    try:
        offline_result = await no_session.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal()))
        )
        assert offline_result == Outcome.aborted("DEVICE_OFFLINE")
    finally:
        no_session.close()

    offline = _make_instance(pose=_local_pose("map1", 0.0, 0.0), connected=False)
    try:
        offline_result = await offline.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal()))
        )
        assert offline_result == Outcome.aborted("DEVICE_OFFLINE")
    finally:
        offline.close()


@pytest.mark.asyncio
async def test_mock_navigation_session_loss_mid_operation_is_stop_unconfirmed() -> None:
    """Closing the original session after enqueue raises and retains the operation."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        assert harness.session is not None
        original_session_id = harness.session.session_id

        def close_session_on_step(step: int) -> None:
            if step == 2:
                assert harness.session is not None
                harness.session.close()

        harness.sleep.on_step = close_session_on_step
        context = _context(_goal(x=3.0, y=4.0, speed_mps=1.0))
        with pytest.raises(MockNavigationSessionError) as error:
            await harness.instance.navigate(cast(GoalContext[Any, Any], context))
        assert error.value.session_id == original_session_id
        assert error.value.operation_id
        assert harness.session.active_operation_count == 1
        assert len(context.feedback) == 1
        assert harness.instance.pose is not None
        assert _close(harness.instance.pose.position.local.x, 0.06)
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_zero_distance_preserves_orientation() -> None:
    """Zero-distance movement keeps the latest orientation and reports zero remaining."""
    orientation = geometry_pb2.Quaternion(
        x=0.0,
        y=0.0,
        z=math.sin(0.5),
        w=math.cos(0.5),
    )
    with_orientation = _make_instance(pose=_local_pose("map1", 1.0, 2.0, orientation=orientation))
    try:
        context = _context(_goal(x=1.0, y=2.0, speed_mps=1.0))
        result = await with_orientation.instance.navigate(cast(GoalContext[Any, Any], context))
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert with_orientation.sleep.steps == 0
        assert len(context.feedback) == 1
        assert context.feedback[0].remaining_distance_m == 0.0
        pose = with_orientation.instance.pose
        assert pose is not None
        assert _close(pose.orientation.z, math.sin(0.5))
        assert _close(pose.orientation.w, math.cos(0.5))
    finally:
        with_orientation.close()

    without_orientation = _make_instance(pose=_local_pose("map1", 1.0, 2.0))
    try:
        result = await without_orientation.instance.navigate(
            cast(GoalContext[Any, Any], _context(_goal(x=1.0, y=2.0, speed_mps=1.0)))
        )
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        pose = without_orientation.instance.pose
        assert pose is not None
        assert not pose.HasField("orientation")
    finally:
        without_orientation.close()


def test_mock_device_session_operation_registry() -> None:
    """Session enqueue is synchronous, exact, and refuses closed or disconnected sessions."""
    transport = MockTransport(SimpleNamespace(), _Resources({}))
    session = transport.open_session("UAV-001")
    first = object()
    second = object()
    try:
        assert session.enqueue_operation(first) is first
        assert session.enqueue_operation(second) is second
        assert session.active_operation_count == 2
        session.finish_operation(first)
        assert session.active_operation_count == 1
        session.finish_operation(object())
        assert session.active_operation_count == 1
        session.connected = False
        with pytest.raises(RuntimeError, match="closed mock session"):
            session.enqueue_operation(object())
        session.connected = True
        session.close()
        with pytest.raises(RuntimeError, match="closed mock session"):
            session.enqueue_operation(object())
        assert session.active_operation_count == 1
    finally:
        transport.close()


@pytest.mark.asyncio
async def test_mock_navigation_operation_guards_and_stalled_progress() -> None:
    """Internal guards reject invalid speed/reuse; unchanged progress avoids duplicate feedback."""
    harness = _make_instance(pose=_local_pose("map1", 0.0, 0.0))
    try:
        assert harness.session is not None
        harness.sleep.stall_calls.add(2)
        context = _context(_goal(x=0.4, y=0.0, speed_mps=2.0))
        result = await harness.instance.navigate(cast(GoalContext[Any, Any], context))
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert harness.sleep.calls == 3
        assert harness.sleep.steps == 2
        remaining_values = [item.remaining_distance_m for item in context.feedback]
        assert len(remaining_values) == 2
        assert _close(remaining_values[0], 0.2)
        assert remaining_values[1] == 0.0

        def ignore_pose(_pose: geometry_pb2.Pose) -> None:
            return None

        clock = _SimulationClock()
        sleep = _AutoAdvanceSleep(clock)
        with pytest.raises(ValueError, match="positive and finite"):
            MockNavigationOperation(
                goal=_goal(speed_mps=0.0),
                target=_local_position(x=1.0, y=0.0).local,
                session=harness.session,
                start_pose=_local_pose("map1", 0.0, 0.0),
                clock=clock,
                sleep=sleep,
                publish_pose=ignore_pose,
                current_session=lambda: harness.session,
                connected=lambda: True,
            )

        finished = MockNavigationOperation(
            goal=_goal(x=0.0, y=0.0, speed_mps=1.0),
            target=_local_position(x=0.0, y=0.0).local,
            session=harness.session,
            start_pose=_local_pose("map1", 0.0, 0.0),
            clock=clock,
            sleep=sleep,
            publish_pose=ignore_pose,
            current_session=lambda: harness.session,
            connected=lambda: True,
            operation_id="finished-operation",
        )
        harness.session.enqueue_operation(finished)
        zero_context = _context(_goal(x=0.0, y=0.0, speed_mps=1.0))
        assert (
            await finished.wait_result(cast(GoalContext[Any, Any], zero_context))
        ).status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert harness.session.active_operation_count == 0
        with pytest.raises(RuntimeError, match="already finished"):
            await finished.wait_result(cast(GoalContext[Any, Any], zero_context))
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_mock_navigation_records_actual_enqueue_and_stop_confirmation_metrics() -> None:
    """Metrics change at the synchronous enqueue and confirmed stop points only."""
    harness = _make_instance(pose=_local_pose("map1", 1.0, 2.0))
    try:
        context = _context(_goal(x=1.0, y=2.0, speed_mps=1.0))
        result = await harness.instance.navigate(cast(GoalContext[Any, Any], context))
        assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert harness.host.metrics == [
            ("mock_enqueue", {}),
            ("mock_stop", {"outcome": "succeeded"}),
        ]
    finally:
        harness.close()
