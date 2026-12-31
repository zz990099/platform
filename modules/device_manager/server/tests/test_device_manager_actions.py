"""Unit tests for ActionServer routing and navigation parameter checks."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActionServer, ActionSpec, GoalContext, Node, Outcome, ServiceSpec
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
)
from device_manager import DeviceIndex, parse_device_manager_config
from device_manager.actions import (
    ActionRoute,
    ActionRouteFailure,
    bind_action_servers,
    recheck_action_route,
    route_action,
    validate_action_submission,
)

pytestmark = pytest.mark.unit

NAVIGATE_UID = "navigation/navigate"
GET_LIMITS_UID = "navigation/get_limits"
GENERIC_UID = "test/generic"

_NAVIGATION_SERVICE = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_SERVICE.methods_by_name["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    _NAVIGATION_SERVICE.methods_by_name["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)


class _Resources:
    def get(self, name: str) -> object:
        raise KeyError(name)


@dataclass(slots=True)
class _CapturedCallbacks:
    on_submit: Callable[[Any], bool] | None = None
    on_cancel: Callable[[Any], bool] | None = None
    on_execute: Callable[[Any], Awaitable[Outcome[Any]]] | None = None
    limits: dict[str, tuple[int, float]] = field(default_factory=dict[str, tuple[int, float]])


class _CapturingNode:
    def __init__(self, captured: _CapturedCallbacks) -> None:
        self._captured = captured

    def create_action_server(
        self,
        uid: str,
        spec: ActionSpec[Any, Any, Any],
        *,
        on_submit: Callable[[Any], bool],
        on_cancel: Callable[[Any], bool],
        on_execute: Callable[[Any], Awaitable[Outcome[Any]]],
        max_goals: int,
        result_timeout: float,
    ) -> object:
        del spec
        self._captured.limits[uid] = (max_goals, result_timeout)
        self._captured.on_submit = on_submit
        self._captured.on_cancel = on_cancel
        self._captured.on_execute = on_execute
        return object()


@dataclass(slots=True)
class _GoalView:
    goal: navigation_pb2.NavigateGoal
    cancel_on_read: int
    goal_id: UUID = field(default_factory=lambda: UUID(int=1))
    reads: int = 0

    @property
    def cancel_requested(self) -> bool:
        self.reads += 1
        return self.reads >= self.cancel_on_read


@dataclass(slots=True)
class _RecordingExecutor:
    execute_calls: list[ActionRoute]
    cancel_calls: list[UUID]

    async def execute(
        self,
        route: ActionRoute,
        context: GoalContext[Any, Any],
    ) -> Outcome[Any]:
        del context
        self.execute_calls.append(route)
        return Outcome.succeeded(navigation_pb2.NavigateResult())

    def cancel(self, context: GoalContext[Any, Any]) -> None:
        self.cancel_calls.append(context.goal_id)


@dataclass(slots=True)
class _World:
    index: DeviceIndex
    declarations: DeclarationTable
    online_a: DeviceInstance
    online_b: DeviceInstance
    offline_a: DeviceInstance
    unsupported_a: DeviceInstance
    no_limits_a: DeviceInstance
    no_pose_a: DeviceInstance
    geo_pose_a: DeviceInstance
    generic_a: DeviceInstance
    handler_calls: list[str]
    limit_queries: list[str]
    handlers: dict[str, object]


def _local_target(
    frame_id: str,
    x: float,
    y: float,
    z: float = 0.0,
) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id=frame_id,
            x=x,
            y=y,
            z=z,
        )
    )


def _geo_target() -> geometry_pb2.Position:
    return geometry_pb2.Position(
        geo=geometry_pb2.GeoPosition(
            latitude=31.0,
            longitude=121.0,
            altitude=0.0,
        )
    )


def _local_pose(frame_id: str, x: float, y: float) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(position=_local_target(frame_id, x, y))


def _geo_pose() -> geometry_pb2.Pose:
    return geometry_pb2.Pose(position=_geo_target())


def _state(
    device_id: str,
    *,
    connected: bool,
    pose: geometry_pb2.Pose | None,
) -> device_pb2.DeviceState:
    state = device_pb2.DeviceState(device_id=device_id, connected=connected)
    if pose is not None:
        state.pose.CopyFrom(pose)
    return state


def _goal(
    device_id: str,
    *,
    task_id: str = "task-1",
    target: geometry_pb2.Position | None = None,
    speed_mps: float = 1.0,
) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        target=target if target is not None else _local_target("map2", 1.0, 2.0),
        speed_mps=speed_mps,
    )


def _build_world() -> _World:
    declarations = DeclarationTable()
    handler_calls: list[str] = []
    limit_queries: list[str] = []
    handlers: dict[str, object] = {}

    async def handle_a(
        instance: DeviceInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        handler_calls.append(f"a:{instance.device_id}")
        return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))

    async def handle_b(
        instance: DeviceInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        handler_calls.append(f"b:{instance.device_id}")
        return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))

    async def handle_generic(
        instance: DeviceInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        handler_calls.append(f"generic:{instance.device_id}")
        return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))

    async def limits_a(
        instance: DeviceInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        del request
        limit_queries.append(instance.device_id)
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.1,
                max_speed_mps=2.0,
            )
        )

    async def limits_b(
        instance: DeviceInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        del request
        limit_queries.append(instance.device_id)
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.1,
                max_speed_mps=3.0,
            )
        )

    async def limits_unavailable(
        instance: DeviceInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        del instance, request
        return navigation_pb2.GetLimitsReply(
            error=error_pb2.Error(
                code=error_pb2.ERROR_CODE_UNAVAILABLE,
                reason="LIMITS_UNAVAILABLE",
                message="limits are unavailable",
            )
        )

    handlers.update({"a": handle_a, "b": handle_b, "generic": handle_generic})
    declarations.register_action("fleet_a", NAVIGATE_UID, NAVIGATE_SPEC, handle_a)
    declarations.register_action("fleet_b", NAVIGATE_UID, NAVIGATE_SPEC, handle_b)
    declarations.register_action("fleet_a", GENERIC_UID, NAVIGATE_SPEC, handle_generic)
    declarations.register_action("fleet_error", NAVIGATE_UID, NAVIGATE_SPEC, handle_generic)
    declarations.register_service("fleet_a", GET_LIMITS_UID, GET_LIMITS_SPEC, limits_a)
    declarations.register_service("fleet_b", GET_LIMITS_UID, GET_LIMITS_SPEC, limits_b)
    declarations.register_service(
        "fleet_error",
        GET_LIMITS_UID,
        GET_LIMITS_SPEC,
        limits_unavailable,
    )

    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda _instance, _state: None,
    )

    def adapter_for(config_name: str) -> DeviceAdapter[object]:
        context = AdapterContext(
            config_name=config_name,
            resources=_Resources(),
            declarations=declarations,
            host=index,
        )
        return DeviceAdapter(context, object())

    adapter_a = adapter_for("fleet_a")
    adapter_b = adapter_for("fleet_b")
    adapter_error = adapter_for("fleet_error")
    online_a = DeviceInstance(adapter_a, "UAV-A")
    online_b = DeviceInstance(adapter_b, "UAV-B")
    offline_a = DeviceInstance(adapter_a, "UAV-OFFLINE")
    unsupported_a = DeviceInstance(
        adapter_a,
        "UAV-NO-ACTION",
        supported_actions=(),
        supported_services=(),
    )
    no_limits_a = DeviceInstance(
        adapter_a,
        "UAV-NO-LIMITS",
        supported_actions=(NAVIGATE_UID,),
        supported_services=(),
    )
    no_pose_a = DeviceInstance(
        adapter_a,
        "UAV-NO-POSE",
        supported_actions=(NAVIGATE_UID,),
        supported_services=(),
    )
    geo_pose_a = DeviceInstance(
        adapter_a,
        "UAV-GEO",
        supported_actions=(NAVIGATE_UID,),
        supported_services=(),
    )
    generic_a = DeviceInstance(
        adapter_a,
        "UAV-GENERIC",
        supported_actions=(GENERIC_UID,),
        supported_services=(),
    )
    unavailable_limits_a = DeviceInstance(
        adapter_error,
        "UAV-LIMITS-ERROR",
        supported_actions=(NAVIGATE_UID,),
    )

    for instance in (
        online_a,
        online_b,
        offline_a,
        unsupported_a,
        no_limits_a,
        no_pose_a,
        geo_pose_a,
        generic_a,
        unavailable_limits_a,
    ):

        def factory(value: DeviceInstance = instance) -> DeviceInstance:
            return value

        index.get_or_create_instance(
            adapter=instance.adapter,
            device_id=instance.device_id,
            factory=factory,
        )

    index.update_state(
        instance=online_a,
        state=_state("UAV-A", connected=True, pose=_local_pose("map2", 10.0, 5.0)),
    )
    index.update_state(
        instance=online_b,
        state=_state("UAV-B", connected=True, pose=_local_pose("map1", 10.0, 10.0)),
    )
    index.update_state(
        instance=offline_a,
        state=_state("UAV-OFFLINE", connected=False, pose=_local_pose("map2", 10.0, 5.0)),
    )
    for instance in (unsupported_a, no_limits_a, generic_a, unavailable_limits_a):
        index.update_state(
            instance=instance,
            state=_state(instance.device_id, connected=True, pose=_local_pose("map2", 10.0, 5.0)),
        )
    index.update_state(
        instance=no_pose_a,
        state=_state("UAV-NO-POSE", connected=True, pose=None),
    )
    index.update_state(
        instance=geo_pose_a,
        state=_state("UAV-GEO", connected=True, pose=_geo_pose()),
    )

    return _World(
        index=index,
        declarations=declarations,
        online_a=online_a,
        online_b=online_b,
        offline_a=offline_a,
        unsupported_a=unsupported_a,
        no_limits_a=no_limits_a,
        no_pose_a=no_pose_a,
        geo_pose_a=geo_pose_a,
        generic_a=generic_a,
        handler_calls=handler_calls,
        limit_queries=limit_queries,
        handlers=handlers,
    )


async def _route_failure(
    world: _World,
    uid: str,
    goal: navigation_pb2.NavigateGoal,
) -> str:
    result = await route_action(uid, goal, index=world.index)
    assert isinstance(result, ActionRouteFailure)
    return result.reason


def test_validate_action_submission_rejects_empty_or_blank_identifiers() -> None:
    """Empty task_id or device_id is rejected synchronously before admission."""
    assert validate_action_submission(_goal("UAV-A"))
    assert not validate_action_submission(_goal("UAV-A", task_id=""))
    assert not validate_action_submission(_goal("UAV-A", task_id="   "))
    assert not validate_action_submission(_goal(""))
    assert not validate_action_submission(_goal("   "))


@pytest.mark.asyncio
async def test_reconnect_during_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful limits lookup from a previous session cannot authorize dispatch."""
    world = _build_world()

    async def reconnect(**_kwargs: object) -> None:
        world.online_a.advance_session_generation()

    monkeypatch.setattr("device_manager.actions._validate_action_parameters", reconnect)
    result = await route_action(
        NAVIGATE_UID,
        _goal("UAV-A", target=_local_target("map2", 2.0, 3.0), speed_mps=1.5),
        index=world.index,
    )
    assert result == ActionRouteFailure("DEVICE_OFFLINE")


@pytest.mark.asyncio
async def test_route_action_routes_each_adapter_config_to_its_handler() -> None:
    """One merged Action UID routes each device to its configured handler and limits."""
    world = _build_world()
    route_a = await route_action(
        NAVIGATE_UID,
        _goal("UAV-A", target=_local_target("map2", 2.0, 3.0), speed_mps=1.5),
        index=world.index,
    )
    assert isinstance(route_a, ActionRoute)
    assert route_a.uid == NAVIGATE_UID
    assert route_a.spec == NAVIGATE_SPEC
    assert route_a.instance is world.online_a
    assert route_a.handler is world.handlers["a"]

    route_b = await route_action(
        NAVIGATE_UID,
        _goal("UAV-B", target=_local_target("map1", 2.0, 3.0), speed_mps=2.5),
        index=world.index,
    )
    assert isinstance(route_b, ActionRoute)
    assert route_b.instance is world.online_b
    assert route_b.handler is world.handlers["b"]

    too_fast = await route_action(
        NAVIGATE_UID,
        _goal("UAV-A", target=_local_target("map2", 2.0, 3.0), speed_mps=2.5),
        index=world.index,
    )
    assert too_fast == ActionRouteFailure("INVALID_SPEED")

    generic = await route_action(
        GENERIC_UID,
        _goal(
            "UAV-GENERIC",
            target=_geo_target(),
            speed_mps=0.0,
        ),
        index=world.index,
    )
    assert isinstance(generic, ActionRoute)
    assert generic.instance is world.generic_a
    assert generic.handler is world.handlers["generic"]
    assert world.handler_calls == []
    assert world.limit_queries == ["UAV-A", "UAV-B", "UAV-A"]


@pytest.mark.asyncio
async def test_route_action_rejects_device_and_support_failures() -> None:
    """Unknown, blank, offline, and unsupported targets fail before handler or limits calls."""
    world = _build_world()
    unobserved = DeviceInstance(world.online_a.adapter, "UAV-UNOBSERVED")
    world.index.get_or_create_instance(
        adapter=unobserved.adapter,
        device_id=unobserved.device_id,
        factory=lambda: unobserved,
    )
    assert await _route_failure(world, NAVIGATE_UID, _goal("missing")) == "DEVICE_NOT_FOUND"
    assert await _route_failure(world, NAVIGATE_UID, _goal("")) == "DEVICE_NOT_FOUND"
    assert await _route_failure(world, NAVIGATE_UID, _goal("UAV-OFFLINE")) == "DEVICE_OFFLINE"
    assert await _route_failure(world, NAVIGATE_UID, _goal("UAV-UNOBSERVED")) == "DEVICE_OFFLINE"
    assert await _route_failure(world, NAVIGATE_UID, _goal("UAV-NO-ACTION")) == "UNSUPPORTED_ACTION"
    assert await route_action(
        NAVIGATE_UID,
        navigation_pb2.GetLimitsRequest(device_id="UAV-A"),
        index=world.index,
    ) == ActionRouteFailure("UNSUPPORTED_ACTION")
    assert world.handler_calls == []
    assert world.limit_queries == []


@pytest.mark.asyncio
async def test_bound_action_callbacks_validate_and_stop_before_execution() -> None:
    """Submission checks and both cancellation gates run before the explicit executor."""
    world = _build_world()
    captured = _CapturedCallbacks()
    executor = _RecordingExecutor(execute_calls=[], cancel_calls=[])

    servers = bind_action_servers(
        node=cast(Node, _CapturingNode(captured)),
        index=world.index,
        declarations=world.declarations,
        executor=executor,
        max_goals=128,
        result_timeout=12.0,
    )
    assert captured.limits == {NAVIGATE_UID: (128, 12.0), GENERIC_UID: (128, 12.0)}
    assert set(servers) == {NAVIGATE_UID, GENERIC_UID}
    assert captured.on_submit is not None
    assert captured.on_submit(_goal("UAV-A"))
    assert not captured.on_submit(_goal(""))
    assert captured.on_cancel is not None
    cancel_view = _GoalView(_goal("UAV-A"), cancel_on_read=1)
    assert captured.on_cancel(cast(GoalContext[Any, Any], cancel_view))
    assert executor.cancel_calls == [cancel_view.goal_id]

    assert captured.on_execute is not None
    pre_route = await captured.on_execute(
        cast(
            GoalContext[Any, Any],
            _GoalView(_goal("UAV-A"), cancel_on_read=1),
        )
    )
    assert pre_route == Outcome.canceled("USER_CANCEL")

    post_route = await captured.on_execute(
        cast(
            GoalContext[Any, Any],
            _GoalView(_goal("UAV-A"), cancel_on_read=2),
        )
    )
    assert post_route == Outcome.canceled("USER_CANCEL")
    assert executor.execute_calls == []

    accepted = await captured.on_execute(
        cast(
            GoalContext[Any, Any],
            _GoalView(_goal("UAV-A"), cancel_on_read=99),
        )
    )
    assert accepted == Outcome.succeeded(navigation_pb2.NavigateResult())
    assert len(executor.execute_calls) == 1


def test_bound_action_submission_uses_synchronous_goal_acceptance_gate() -> None:
    """Device Manager can stop admitting new Goals without touching accepted work."""
    world = _build_world()
    captured = _CapturedCallbacks()
    accepting = [True]
    bind_action_servers(
        node=cast(Node, _CapturingNode(captured)),
        index=world.index,
        declarations=world.declarations,
        executor=_RecordingExecutor(execute_calls=[], cancel_calls=[]),
        max_goals=4,
        result_timeout=60.0,
        accepting=lambda: accepting[0],
    )
    assert captured.on_submit is not None
    assert captured.on_submit(_goal("UAV-A"))
    accepting[0] = False
    assert not captured.on_submit(_goal("UAV-A"))


def test_recheck_action_route_rejects_identity_state_and_support_changes() -> None:
    """Post-acquisition recheck shares the exact route failure contract."""
    world = _build_world()
    route = ActionRoute(
        uid=NAVIGATE_UID,
        spec=NAVIGATE_SPEC,
        instance=world.online_a,
        session_generation=world.online_a.session_generation,
        handler=world.online_a.action_handler(NAVIGATE_UID),
    )
    assert recheck_action_route(route, index=world.index) is None

    unregistered = DeviceInstance(world.online_a.adapter, "UAV-UNREGISTERED")
    assert recheck_action_route(
        ActionRoute(
            uid=NAVIGATE_UID,
            spec=NAVIGATE_SPEC,
            instance=unregistered,
            session_generation=unregistered.session_generation,
            handler=world.online_a.action_handler(NAVIGATE_UID),
        ),
        index=world.index,
    ) == ActionRouteFailure("DEVICE_NOT_FOUND")

    unobserved = DeviceInstance(world.online_a.adapter, "UAV-UNOBSERVED")
    world.index.get_or_create_instance(
        adapter=unobserved.adapter,
        device_id=unobserved.device_id,
        factory=lambda: unobserved,
    )
    assert recheck_action_route(
        ActionRoute(
            uid=NAVIGATE_UID,
            spec=NAVIGATE_SPEC,
            instance=unobserved,
            session_generation=unobserved.session_generation,
            handler=world.online_a.action_handler(NAVIGATE_UID),
        ),
        index=world.index,
    ) == ActionRouteFailure("DEVICE_OFFLINE")

    world.index.update_state(
        instance=world.online_a,
        state=_state(
            "UAV-A",
            connected=False,
            pose=_local_pose("map2", 10.0, 5.0),
        ),
    )
    assert recheck_action_route(route, index=world.index) == ActionRouteFailure("DEVICE_OFFLINE")

    world.index.update_state(
        instance=world.online_a,
        state=_state(
            "UAV-A",
            connected=True,
            pose=_local_pose("map2", 10.0, 5.0),
        ),
    )
    assert recheck_action_route(
        ActionRoute(
            uid=NAVIGATE_UID,
            spec=NAVIGATE_SPEC,
            instance=world.unsupported_a,
            session_generation=world.unsupported_a.session_generation,
            handler=world.online_a.action_handler(NAVIGATE_UID),
        ),
        index=world.index,
    ) == ActionRouteFailure("UNSUPPORTED_ACTION")


@pytest.mark.asyncio
async def test_route_action_validates_navigation_parameters() -> None:
    """Navigation frame, coordinate, z-plane, and speed checks reject before acquisition."""
    world = _build_world()
    valid = await route_action(
        NAVIGATE_UID,
        _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=1.0),
        index=world.index,
    )
    assert isinstance(valid, ActionRoute)

    invalid_goals = (
        (_goal("UAV-A", target=_geo_target()), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=geometry_pb2.Position()), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=_local_target("", 1.0, 2.0)), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=_local_target(" map2", 1.0, 2.0)), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=_local_target("map1", 1.0, 2.0)), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=_local_target("map2", math.nan, 2.0)), "UNSUPPORTED_FRAME"),
        (_goal("UAV-A", target=_local_target("map2", 1.0, math.inf)), "UNSUPPORTED_FRAME"),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0, z=math.nan)),
            "UNSUPPORTED_FRAME",
        ),
        (_goal("UAV-A", target=_local_target("map2", 1.0, 2.0, z=0.1)), "UNSUPPORTED_FRAME"),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=0.0),
            "INVALID_SPEED",
        ),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=-1.0),
            "INVALID_SPEED",
        ),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=math.nan),
            "INVALID_SPEED",
        ),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=math.inf),
            "INVALID_SPEED",
        ),
        (
            _goal("UAV-A", target=_local_target("map2", 1.0, 2.0), speed_mps=0.05),
            "INVALID_SPEED",
        ),
    )
    for goal, expected in invalid_goals:
        assert await _route_failure(world, NAVIGATE_UID, goal) == expected

    no_limits = await route_action(
        NAVIGATE_UID,
        _goal(
            "UAV-NO-LIMITS",
            target=_local_target("map2", 1.0, 2.0),
            speed_mps=100.0,
        ),
        index=world.index,
    )
    assert isinstance(no_limits, ActionRoute)

    limit_error = await route_action(
        NAVIGATE_UID,
        _goal(
            "UAV-LIMITS-ERROR",
            target=_local_target("map2", 1.0, 2.0),
            speed_mps=1.0,
        ),
        index=world.index,
    )
    assert isinstance(limit_error, ActionRoute)
    assert world.handler_calls == []


@pytest.mark.asyncio
async def test_route_action_requires_current_local_pose_frame() -> None:
    """A missing or non-local device pose cannot authorize navigation."""
    world = _build_world()
    assert await _route_failure(world, NAVIGATE_UID, _goal("UAV-NO-POSE")) == "UNSUPPORTED_FRAME"
    assert await _route_failure(world, NAVIGATE_UID, _goal("UAV-GEO")) == "UNSUPPORTED_FRAME"
    assert world.handler_calls == []


@pytest.mark.asyncio
async def test_default_bound_capacity_retains_results_beyond_original_limit() -> None:
    """One UID keeps more than 64 completed records and does not replay a duplicate."""
    world = _build_world()
    config = parse_device_manager_config({})
    executor = _RecordingExecutor(execute_calls=[], cancel_calls=[])

    class LocalActionNode:
        def create_action_server(
            self,
            uid: str,
            spec: ActionSpec[Any, Any, Any],
            **kwargs: Any,
        ) -> ActionServer[Any, Any, Any]:
            return ActionServer(
                uid=uid,
                spec=spec,
                loop=asyncio.get_running_loop(),
                on_close=lambda: None,
                **kwargs,
            )

    servers = bind_action_servers(
        node=cast(Node, LocalActionNode()),
        index=world.index,
        declarations=world.declarations,
        executor=executor,
        max_goals=config.action_max_goals,
        result_timeout=config.action_result_timeout_s,
    )
    server = servers[NAVIGATE_UID]
    assert server.max_goals == 4096
    assert server.result_timeout == 3600.0
    ids = [uuid4() for _ in range(65)]
    goals = [
        _goal("UAV-A") if index % 2 == 0 else _goal("UAV-B", target=_local_target("map1", 1.0, 2.0))
        for index in range(65)
    ]
    try:
        for goal_id, goal in zip(ids, goals, strict=True):
            reply = server.submit_goal(goal_id, goal)
            assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
            result = await asyncio.wait_for(server.wait_for_result(goal_id), timeout=2.0)
            assert result is not None
            assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
        assert server.goal_count == 65
        duplicate = server.submit_goal(ids[0], goals[0])
        assert duplicate.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
        assert duplicate.reason == "DUPLICATE"
        assert server.goal_result(ids[0]) is not None
        assert len(executor.execute_calls) == 65
    finally:
        for bound_server in servers.values():
            await bound_server.close()
