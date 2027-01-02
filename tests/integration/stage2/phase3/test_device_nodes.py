"""Real Router coverage for official Navigate, GetLimits, and WaitDeviceState nodes."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from py_trees.common import Status

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import (
    DEVICE_STATE_UID,
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
    NAVIGATE_SPEC,
    NAVIGATE_UID,
)
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    BehaviorTreeEngine,
    ConstantBinding,
    ExecutionContext,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    OutputBinding,
    ReferenceBinding,
    assemble_node_registry,
)
from command_platform_sdk import (
    ActionServer,
    GoalContext,
    Node,
    Outcome,
    Publisher,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

type NavigateContext = GoalContext[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
]
type NavigateOutcome = Outcome[navigation_pb2.NavigateResult]


@asynccontextmanager
async def _node(endpoint: str, name: str) -> AsyncGenerator[Node, None]:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node(name, session) as node:
            yield node
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _position(x: float) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(frame_id="map2", x=x, y=5.0, z=0.0)
    )


def _state(device_id: str, connected: bool = True) -> device_pb2.DeviceState:
    return device_pb2.DeviceState(device_id=device_id, connected=connected)


def _device_registry() -> NodeRegistry:
    return assemble_node_registry(bt_plugins=["device"])


def _context(
    node: Node,
    registry: NodeRegistry,
    *,
    runtime: NodeRuntime | None = None,
    cleanup_timeout_s: float = 1.0,
) -> ExecutionContext:
    dependencies: dict[str, object] = {"node": node}
    if runtime is not None:
        dependencies[NODE_RUNTIME_DEPENDENCY] = runtime
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies=dependencies,
        cleanup_timeout_s=cleanup_timeout_s,
        node_registry=registry,
    )


async def _drive_engine(engine: BehaviorTreeEngine, *, timeout_s: float = 5.0) -> Status:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status = engine.tick()
        if status is not Status.RUNNING:
            return status
        if loop.time() >= deadline:
            raise TimeoutError("device node tree did not reach a terminal state")
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_official_navigate_executes_descriptor_goal_and_outputs(
    isolated_router: RouterEndpoint,
) -> None:
    """Navigate builds one exact Goal and writes complete Feedback/Result outputs."""
    registry = _device_registry()
    assert {"Navigate", "GetLimits", "WaitDeviceState"} <= registry.node_ids
    received: list[navigation_pb2.NavigateGoal] = []
    feedback_received = asyncio.Event()
    expected_feedback = navigation_pb2.NavigateFeedback(remaining_distance_m=2.5)

    async def execute(context: NavigateContext) -> NavigateOutcome:
        goal = navigation_pb2.NavigateGoal()
        goal.CopyFrom(context.goal)
        received.append(goal)
        while not feedback_received.is_set():
            await context.publish_feedback(expected_feedback)
            await asyncio.sleep(0.005)
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=goal.target,
                remaining_distance_m=0.0,
            )
        )

    async with (
        _node(isolated_router.endpoint, "device-navigate-server") as server_node,
        _node(isolated_router.endpoint, "device-navigate-upstream") as upstream_node,
    ):
        navigation_server: ActionServer[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
            navigation_pb2.NavigateResult,
        ] = upstream_node.create_action_server(
            NAVIGATE_UID,
            NAVIGATE_SPEC,
            on_submit=lambda _goal: True,
            on_cancel=lambda _context: True,
            on_execute=execute,
            max_goals=4,
            result_timeout=10.0,
        )
        try:
            context = _context(server_node, registry)
            target = _position(12.5)
            context.blackboard.set("header", task_pb2.TaskHeader(task_id="device-task"))
            context.blackboard.set("device_id", "UAV-001")
            context.blackboard.set("target", target)
            context.blackboard.set("speed_mps", 1.25)
            context.blackboard.set_shared("navigation_feedback", None)
            context.blackboard.set_shared("navigation_result", None)
            plan = NodePlan(
                "Navigate",
                inputs={
                    "header": ReferenceBinding("header"),
                    "device_id": ReferenceBinding("device_id"),
                    "target": ReferenceBinding("target"),
                    "speed_mps": ReferenceBinding("speed_mps"),
                },
                outputs={
                    "feedback": OutputBinding("navigation_feedback", shared=True),
                    "result": OutputBinding("navigation_result", shared=True),
                },
            )
            engine = context.create_engine(registry.make_tree_factory(plan))

            async def watch_feedback() -> None:
                while not feedback_received.is_set():
                    if context.blackboard.get_shared("navigation_feedback") == expected_feedback:
                        feedback_received.set()
                        return
                    await asyncio.sleep(0.005)

            watcher = asyncio.create_task(watch_feedback())
            try:
                assert await _drive_engine(engine) is Status.SUCCESS
            finally:
                feedback_received.set()
                await watcher
            assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
            engine.shutdown()

            assert received == [
                navigation_pb2.NavigateGoal(
                    header=task_pb2.TaskHeader(task_id="device-task"),
                    device_id="UAV-001",
                    target=target,
                    speed_mps=1.25,
                )
            ]
            feedback = context.blackboard.get_shared("navigation_feedback")
            result = context.blackboard.get_shared("navigation_result")
            assert feedback == expected_feedback
            assert result == navigation_pb2.NavigateResult(
                final_position=target,
                remaining_distance_m=0.0,
            )
        finally:
            await navigation_server.close()


@pytest.mark.asyncio
async def test_get_limits_and_wait_device_state_real_router(
    isolated_router: RouterEndpoint,
) -> None:
    """GetLimits preserves business-failure responses and WaitDeviceState filters LIVE."""
    registry = _device_registry()
    requests: list[str] = []

    async def get_limits(
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        requests.append(request.device_id)
        if request.device_id == "UAV-001":
            return navigation_pb2.GetLimitsReply(
                limits=navigation_pb2.NavigationLimits(
                    min_speed_mps=0.1,
                    max_speed_mps=2.5,
                )
            )
        return navigation_pb2.GetLimitsReply(
            error=error_pb2.Error(
                code=error_pb2.ERROR_CODE_REJECTED,
                reason="DEVICE_OFFLINE",
                message="device is offline",
            )
        )

    async with _node(isolated_router.endpoint, "device-state-upstream") as upstream_node:
        upstream_node.create_service(GET_LIMITS_UID, GET_LIMITS_SPEC, get_limits)
        publisher: Publisher[device_pb2.DeviceState] = upstream_node.create_publisher(
            DEVICE_STATE_UID,
            device_pb2.DeviceState,
        )
        runtime = NodeRuntime(upstream_node)
        context = _context(upstream_node, registry, runtime=runtime)
        context.blackboard.set_shared("device_id", "UAV-001")
        context.blackboard.set_shared("limits_response", None)
        context.blackboard.set_shared("device_state", None)
        plan = NodePlan(
            "Sequence",
            children=(
                NodePlan(
                    "GetLimits",
                    inputs={"device_id": ReferenceBinding("device_id", shared=True)},
                    outputs={"response": OutputBinding("limits_response", shared=True)},
                ),
                NodePlan(
                    "WaitDeviceState",
                    inputs={
                        "device_id": ReferenceBinding("device_id", shared=True),
                        "wait_timeout_ms": ConstantBinding(1000),
                    },
                    outputs={"message": OutputBinding("device_state", shared=True)},
                ),
            ),
        )
        engine = context.create_engine(registry.make_tree_factory(plan))

        async def publish_states() -> None:
            for _ in range(4):
                publisher.publish(_state("UAV-002"))
                await asyncio.sleep(0.01)
            for _ in range(10):
                publisher.publish(_state("UAV-001"))
                await asyncio.sleep(0.01)

        publisher_task = asyncio.create_task(publish_states())
        try:
            assert await _drive_engine(engine) is Status.SUCCESS
        finally:
            await publisher_task
        assert await context.scope.wait_cleanup(deadline=context.clock() + 1.0)
        engine.shutdown()

        reply = context.blackboard.get_shared("limits_response")
        state = context.blackboard.get_shared("device_state")
        assert isinstance(reply, navigation_pb2.GetLimitsReply)
        assert reply.WhichOneof("outcome") == "limits"
        assert math.isclose(reply.limits.max_speed_mps, 2.5)
        assert isinstance(state, device_pb2.DeviceState)
        assert state.device_id == "UAV-001"
        assert requests == ["UAV-001"]

        failure_context = _context(upstream_node, registry, runtime=runtime)
        failure_context.blackboard.set_shared("device_id", "UAV-404")
        failure_context.blackboard.set_shared("limits_response", None)
        failure_plan = NodePlan(
            "GetLimits",
            inputs={"device_id": ReferenceBinding("device_id", shared=True)},
            outputs={"response": OutputBinding("limits_response", shared=True)},
        )
        failure_engine = failure_context.create_engine(registry.make_tree_factory(failure_plan))
        assert await _drive_engine(failure_engine) is Status.FAILURE
        assert await failure_context.scope.wait_cleanup(deadline=failure_context.clock() + 1.0)
        failure_engine.shutdown()
        failed_reply = failure_context.blackboard.get_shared("limits_response")
        assert isinstance(failed_reply, navigation_pb2.GetLimitsReply)
        assert failed_reply.WhichOneof("outcome") == "error"
        assert failed_reply.error.reason == "DEVICE_OFFLINE"
        assert requests == ["UAV-001", "UAV-404"]

        timeout_context = _context(upstream_node, registry, runtime=runtime)
        timeout_context.blackboard.set_shared("device_id", "UAV-NEVER")
        timeout_context.blackboard.set_shared("device_state", None)
        timeout_plan = NodePlan(
            "WaitDeviceState",
            inputs={
                "device_id": ReferenceBinding("device_id", shared=True),
                "wait_timeout_ms": ConstantBinding(50),
            },
            outputs={"message": OutputBinding("device_state", shared=True)},
        )
        timeout_engine = timeout_context.create_engine(registry.make_tree_factory(timeout_plan))
        assert await _drive_engine(timeout_engine) is Status.FAILURE
        assert await timeout_context.scope.wait_cleanup(deadline=timeout_context.clock() + 1.0)
        timeout_engine.shutdown()
        assert timeout_context.blackboard.get_shared("device_state") is None
