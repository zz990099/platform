"""Real SDK/Router coverage for Descriptor-bound standard Action nodes."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import zenoh
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.devices.v1.bindings import NAVIGATE_SPEC, NAVIGATE_UID
from command_platform_behavior_tree import (
    ExecutionContext,
    NodePlan,
    NodeRegistry,
    OutputBinding,
    PortSpec,
    ReferenceBinding,
    bind_action,
)
from command_platform_sdk import (
    ActionServer,
    GoalContext,
    Node,
    Outcome,
    client_session_config,
    open_session,
)
from tests.support.observability import RunRecorder
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

type NavigateContext = GoalContext[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
]
type NavigateOutcome = Outcome[navigation_pb2.NavigateResult]


def _position(x: float) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id="map2",
            x=x,
            y=5.0,
            z=0.0,
        )
    )


def _navigation_registry(
    *,
    result_timeout_s: float = 2.0,
) -> NodeRegistry:
    registry = NodeRegistry()
    registry.register(
        bind_action(
            name="Navigate",
            uid=NAVIGATE_UID,
            spec=NAVIGATE_SPEC,
            inputs={
                "header": "header",
                "device_id": "device_id",
                "target": "target",
                "speed_mps": PortSpec("speed_mps", float, default=1.25),
            },
            outputs={"feedback": "progress", "result": "navigation_result"},
            submit_timeout_s=1.0,
            result_timeout_s=result_timeout_s,
            readiness_poll_s=0.005,
        )
    )
    registry.freeze()
    return registry


def _plan_inputs() -> dict[str, object]:
    return {
        "header": ReferenceBinding("header", shared=True),
        "device_id": ReferenceBinding("device_id", shared=True),
        "target": ReferenceBinding("target", shared=True),
    }


def _plan_outputs() -> dict[str, object]:
    return {
        "progress": OutputBinding("progress", shared=True),
        "navigation_result": OutputBinding("navigation_result", shared=True),
    }


def _context(
    registry: NodeRegistry,
    client_node: Node,
    *,
    cleanup_timeout_s: float = 1.0,
) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies={"node": client_node},
        cleanup_timeout_s=cleanup_timeout_s,
        node_registry=registry,
    )


def _seed_inputs(
    context: ExecutionContext,
    *,
    task_id: str = "phase3-task",
    device_id: str = "UAV-001",
    x: float = 10.25,
) -> None:
    context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id=task_id))
    context.blackboard.set_shared("device_id", device_id)
    context.blackboard.set_shared("target", _position(x))


def _tick(node: Behaviour) -> Status:
    for _ in node.tick():
        pass
    return node.status


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 3.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.005)


async def _drive_engine(
    engine: Any,
    *,
    timeout_s: float = 3.0,
) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = engine.tick()
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("behavior-tree engine did not reach a terminal status")
        await asyncio.sleep(0.005)


async def _drive_node(
    node: Behaviour,
    *,
    timeout_s: float = 3.0,
) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = _tick(node)
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("behavior-tree node did not reach a terminal status")
        await asyncio.sleep(0.005)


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


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
@pytest.mark.asyncio
async def test_bound_navigate_xml_matches_handwritten_wire_and_preserves_snapshot(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """Reflection-bound XML node reaches the fixed UID with a copied wire snapshot."""
    entered = asyncio.Event()
    feedback_received = asyncio.Event()
    release = asyncio.Event()
    received: list[tuple[UUID, navigation_pb2.NavigateGoal, bytes]] = []

    async def execute(goal_context: NavigateContext) -> NavigateOutcome:
        captured = navigation_pb2.NavigateGoal()
        captured.CopyFrom(goal_context.goal)
        received.append(
            (
                goal_context.goal_id,
                captured,
                goal_context.goal.SerializeToString(deterministic=True),
            )
        )
        entered.set()
        while not feedback_received.is_set():
            await goal_context.publish_feedback(
                navigation_pb2.NavigateFeedback(remaining_distance_m=3.5)
            )
            await asyncio.sleep(0.005)
        await release.wait()
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=goal_context.goal.target,
                remaining_distance_m=0.0,
            )
        )

    registry = _navigation_registry()
    xml_path = tmp_path / "bound-navigate.xml"
    xml_path.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main">'
        '<Navigate header="{@header}" device_id="{@device_id}" target="{@target}" '
        'progress="{@progress}" navigation_result="{@navigation_result}"/>'
        "</BehaviorTree></BehaviorTrees>",
        encoding="utf-8",
    )

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-upstream", upstream_session) as upstream_node,
        Node("phase3-client", client_session) as client_node,
    ):
        upstream: ActionServer[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
            navigation_pb2.NavigateResult,
        ] = upstream_node.create_action_server(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: False,
            on_execute=execute,
            max_goals=8,
            result_timeout=30.0,
        )
        context = _context(registry, client_node)
        _seed_inputs(context)
        source_target = _position(99.0)
        context.blackboard.set_shared("target", source_target)
        expected = navigation_pb2.NavigateGoal(
            header=task_pb2.TaskHeader(task_id="phase3-task"),
            device_id="UAV-001",
            target=_position(99.0),
            speed_mps=1.25,
        )

        engine = await context.load_behavior_tree(xml_path)
        try:
            assert engine.tick() is Status.RUNNING
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            await _wait_until(
                lambda: (
                    context.blackboard.get_shared("progress", None)
                    == navigation_pb2.NavigateFeedback(remaining_distance_m=3.5)
                )
            )
            feedback_received.set()

            source_target.local.x = -123.0
            context.blackboard.set_shared("header", task_pb2.TaskHeader(task_id="mutated-task"))
            context.blackboard.set_shared("device_id", "UAV-MUTATED")
            context.blackboard.set_shared("target", _position(123.0))
            assert engine.tick() is Status.RUNNING
            assert len(received) == 1

            release.set()
            assert await _drive_engine(engine) is Status.SUCCESS
            result = context.blackboard.get_shared("navigation_result", None)
            assert result == navigation_pb2.NavigateResult(
                final_position=_position(99.0),
                remaining_distance_m=0.0,
            )
            assert len(received) == 1
            assert received[0][1] == expected
            assert received[0][2] == expected.SerializeToString(deterministic=True)
            assert upstream.unfinished_goal_count == 0
            await _wait_until(lambda: context.scope.pending_task_count == 0)
            assert not client_node.is_closed
        finally:
            feedback_received.set()
            release.set()
            engine.stop()
            await context.scope.wait_cleanup(deadline=context.clock() + 2.0)
            engine.shutdown()

    run_recorder = RunRecorder()
    run_recorder.record(
        uid=NAVIGATE_UID,
        call_id=str(received[0][0]),
        operation="bound-navigate-xml",
        elapsed_s=0.0,
        peak=1,
    )
    record_property("run_record_json", run_recorder.to_json())


@pytest.mark.asyncio
async def test_bound_navigate_plan_maps_failure_result_and_reentry_to_unique_child_goals(
    isolated_router: RouterEndpoint,
) -> None:
    """A failed Action still writes its Result; explicit re-entry uses a new SDK Goal ID."""
    received: list[tuple[UUID, navigation_pb2.NavigateGoal]] = []

    async def execute(goal_context: NavigateContext) -> NavigateOutcome:
        captured = navigation_pb2.NavigateGoal()
        captured.CopyFrom(goal_context.goal)
        received.append((goal_context.goal_id, captured))
        if len(received) == 1:
            return Outcome.aborted(
                "BUSINESS_ABORT",
                result=navigation_pb2.NavigateResult(
                    final_position=goal_context.goal.target,
                    remaining_distance_m=4.5,
                ),
            )
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=goal_context.goal.target,
                remaining_distance_m=0.0,
            )
        )

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-plan-upstream", upstream_session) as upstream_node,
        Node("phase3-plan-client", client_session) as client_node,
    ):
        upstream: ActionServer[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
            navigation_pb2.NavigateResult,
        ] = upstream_node.create_action_server(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: False,
            on_execute=execute,
            max_goals=8,
            result_timeout=30.0,
        )
        registry = _navigation_registry()
        context = _context(registry, client_node)
        _seed_inputs(context, device_id="UAV-PLAN")
        sentinel = navigation_pb2.NavigateFeedback(remaining_distance_m=77.0)
        context.blackboard.set_shared("progress", sentinel)
        plan = NodePlan(
            "Navigate",
            inputs=_plan_inputs(),
            outputs=_plan_outputs(),
        )
        base_factory = registry.make_tree_factory(plan)
        built_nodes: list[Behaviour] = []

        def capture_node(
            execution: ExecutionContext,
            blackboard: object,
        ) -> Behaviour:
            raw_blackboard = cast(Any, blackboard)
            node = base_factory(execution, raw_blackboard)
            built_nodes.append(node)
            return node

        engine = context.create_engine(capture_node)
        try:
            assert await _drive_engine(engine) is Status.FAILURE
            assert len(built_nodes) == 1
            node = built_nodes[0]
            assert cast(Any, node).last_failure_reason == "ACTION_ABORTED"
            assert context.blackboard.get_shared("progress") == sentinel
            assert context.blackboard.get_shared("navigation_result") == (
                navigation_pb2.NavigateResult(
                    final_position=_position(10.25),
                    remaining_distance_m=4.5,
                )
            )

            assert _tick(node) is Status.RUNNING
            assert await _drive_node(node) is Status.SUCCESS
            assert len(received) == 2
            assert received[0][0] != received[1][0]
            assert received[0][1].header.task_id == received[1][1].header.task_id == "phase3-task"
            assert received[0][1].device_id == received[1][1].device_id == "UAV-PLAN"
            assert context.blackboard.get_shared("progress") == sentinel
            assert context.blackboard.get_shared("navigation_result") == (
                navigation_pb2.NavigateResult(
                    final_position=_position(10.25),
                    remaining_distance_m=0.0,
                )
            )
            assert upstream.unfinished_goal_count == 0
            await _wait_until(lambda: context.scope.pending_task_count == 0)
        finally:
            engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason", "expected_cancel_calls"),
    (
        ("stop", None, 1),
        ("result-timeout", "RESULT_TIMEOUT", 1),
    ),
)
async def test_bound_navigate_stop_and_result_timeout_cancel_known_handle_once(
    mode: str,
    expected_reason: str | None,
    expected_cancel_calls: int,
    isolated_router: RouterEndpoint,
) -> None:
    """Stopping or timing out an accepted bound Action cancels the original handle once."""
    entered = asyncio.Event()
    cancel_seen = asyncio.Event()
    cancel_calls = 0

    async def execute(goal_context: NavigateContext) -> NavigateOutcome:
        _ = goal_context
        entered.set()
        await cancel_seen.wait()
        return Outcome.canceled("USER_CANCEL")

    def on_cancel(goal_context: NavigateContext) -> bool:
        nonlocal cancel_calls
        _ = goal_context
        cancel_calls += 1
        cancel_seen.set()
        return True

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-cancel-upstream", upstream_session) as upstream_node,
        Node("phase3-cancel-client", client_session) as client_node,
    ):
        upstream: ActionServer[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
            navigation_pb2.NavigateResult,
        ] = upstream_node.create_action_server(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=on_cancel,
            on_execute=execute,
            max_goals=8,
            result_timeout=30.0,
        )
        registry = _navigation_registry(
            result_timeout_s=0.05 if mode == "result-timeout" else 2.0,
        )
        context = _context(registry, client_node)
        _seed_inputs(context)
        plan = NodePlan("Navigate", inputs=_plan_inputs(), outputs=_plan_outputs())
        base_factory = registry.make_tree_factory(plan)
        built_nodes: list[Behaviour] = []

        def capture_node(
            execution: ExecutionContext,
            blackboard: object,
        ) -> Behaviour:
            node = base_factory(execution, cast(Any, blackboard))
            built_nodes.append(node)
            return node

        engine = context.create_engine(capture_node)
        try:
            assert engine.tick() is Status.RUNNING
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            if mode == "stop":
                engine.stop()
                await asyncio.wait_for(cancel_seen.wait(), timeout=2.0)
                assert await context.scope.wait_cleanup(
                    deadline=context.clock() + 2.0,
                )
            else:
                assert await _drive_engine(engine) is Status.FAILURE
                assert cast(Any, built_nodes[0]).last_failure_reason == expected_reason
                await asyncio.wait_for(cancel_seen.wait(), timeout=2.0)
                await _wait_until(lambda: context.scope.pending_task_count == 0)

            assert cancel_calls == expected_cancel_calls
            assert context.blackboard.get_shared("navigation_result", None) is None
            await _wait_until(lambda: upstream.unfinished_goal_count == 0)
            assert not client_node.is_closed
        finally:
            engine.shutdown()


@pytest.mark.asyncio
async def test_bound_navigate_bad_dynamic_inputs_make_zero_downstream_calls(
    isolated_router: RouterEndpoint,
) -> None:
    """Missing, mistyped, or non-finite inputs fail before ActionClient acquisition."""
    entries = 0

    async def execute(_goal_context: NavigateContext) -> NavigateOutcome:
        nonlocal entries
        entries += 1
        return Outcome.succeeded(navigation_pb2.NavigateResult())

    async with (
        _sessions(isolated_router.endpoint, 2) as (upstream_session, client_session),
        Node("phase3-invalid-upstream", upstream_session) as upstream_node,
        Node("phase3-invalid-client", client_session) as client_node,
    ):
        upstream_node.create_action_server(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: False,
            on_execute=execute,
            max_goals=8,
            result_timeout=30.0,
        )
        registry = _navigation_registry()
        plan = NodePlan(
            "Navigate",
            inputs={
                **_plan_inputs(),
                "speed_mps": ReferenceBinding("speed_mps", shared=True),
            },
        )
        base_factory = registry.make_tree_factory(plan)

        for case in ("missing", "wrong-target", "non-finite-speed"):
            context = _context(registry, client_node)
            _seed_inputs(context)
            context.blackboard.set_shared("speed_mps", 1.0)
            if case == "missing":
                context.blackboard.delete_shared("device_id")
            elif case == "wrong-target":
                context.blackboard.set_shared("target", "not-a-position")
            else:
                context.blackboard.set_shared("speed_mps", math.nan)
            built_nodes: list[Behaviour] = []

            def capture_node(
                execution: ExecutionContext,
                blackboard: object,
                *,
                factory: Any = base_factory,
                nodes: list[Behaviour] = built_nodes,
            ) -> Behaviour:
                node = factory(execution, cast(Any, blackboard))
                nodes.append(node)
                return node

            engine = context.create_engine(capture_node)
            assert engine.tick() is Status.FAILURE
            assert cast(Any, built_nodes[0]).last_failure_reason.startswith("INPUT_ERROR:")
            assert context.scope.pending_task_count == 0
            engine.shutdown()

        assert entries == 0
