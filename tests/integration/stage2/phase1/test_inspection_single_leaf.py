"""Real SDK readiness and submission races for the inspection single-leaf variant."""

from __future__ import annotations

# This acceptance subclass injects an observing real ActionClient through the
# server's protected node hook; production code never supplies a borrowed client.
# pyright: reportPrivateUsage=false
import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import cast

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform.inspection.v1.bindings import (
    INSPECTION_EXECUTE_SPEC,
    INSPECTION_EXECUTE_UID,
)
from command_platform_behavior_tree import ActionNode, ExecutionContext
from command_platform_sdk import (
    ActionClient,
    ActionServer,
    ActionSpec,
    GoalContext,
    GoalHandle,
    Node,
    Outcome,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from inspection_server import InspectionServer, InspectionServerSettings
from inspection_server.server import NAVIGATE_SPEC, NAVIGATION_UID
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

type InspectionClient = ActionClient[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
]
type InspectionHandle = GoalHandle[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
]
type NavigationClient = ActionClient[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type NavigationHandle = GoalHandle[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type NavigationActionNode = ActionNode[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type NavigationServer = ActionServer[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type NavigationContext = GoalContext[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
]
type NavigationOutcome = Outcome[navigation_pb2.NavigateResult]
type NavigationFeedbackCallback = Callable[[navigation_pb2.NavigateFeedback], None]


def _settings(
    *,
    submit_timeout_s: float,
    tick_period_ms: int = 5,
) -> InspectionServerSettings:
    return InspectionServerSettings(
        max_concurrent_goals=1,
        max_goals=4,
        result_timeout_s=10.0,
        tick_period_ms=tick_period_ms,
        cleanup_timeout_s=1.0,
        navigation_submit_timeout_s=submit_timeout_s,
        navigation_result_timeout_s=2.0,
        navigation_speed_mps=1.0,
    )


def _inspection_goal(task_id: str) -> inspection_pb2.InspectionGoal:
    goal = inspection_pb2.InspectionGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id="UAV-001",
        first=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=10.25,
                y=5.0,
                z=0.0,
            )
        ),
    )
    assert not goal.HasField("second")
    return goal


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 5.0,
    label: str = "condition",
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"{label} was not met within {timeout_s}s")
        await asyncio.sleep(0.005)


@asynccontextmanager
async def _node(endpoint: str, name: str) -> AsyncGenerator[Node, None]:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node(name, session) as node:
            yield node
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


@asynccontextmanager
async def _navigation_server(
    node: Node,
) -> AsyncGenerator[tuple[NavigationServer, list[str]], None]:
    submissions: list[str] = []

    async def execute(context: NavigationContext) -> NavigationOutcome:
        submissions.append(str(context.goal_id))
        return Outcome.succeeded(
            navigation_pb2.NavigateResult(
                final_position=context.goal.target,
                remaining_distance_m=0.0,
            )
        )

    server = node.create_action_server(
        NAVIGATION_UID,
        NAVIGATE_SPEC,
        on_submit=lambda _goal: True,
        on_cancel=lambda _context: True,
        on_execute=execute,
        max_goals=8,
        result_timeout=10.0,
    )
    try:
        yield server, submissions
    finally:
        await server.close()


class _ObservedNavigationClient:
    """Real ActionClient wrapper with explicit probe and send barriers."""

    def __init__(
        self,
        real: NavigationClient,
        *,
        send_gate: asyncio.Event | None = None,
    ) -> None:
        self._real = real
        self._send_gate = send_gate
        self.probed = asyncio.Event()
        self.matched = asyncio.Event()
        self.send_entered = asyncio.Event()
        self.probe_calls = 0
        self.send_calls = 0

    @property
    def uid(self) -> str:
        return self._real.uid

    @property
    def spec(
        self,
    ) -> ActionSpec[
        navigation_pb2.NavigateGoal,
        navigation_pb2.NavigateFeedback,
        navigation_pb2.NavigateResult,
    ]:
        return self._real.spec

    @property
    def is_matching(self) -> bool:
        self.probe_calls += 1
        self.probed.set()
        visible = bool(self._real.is_matching)
        if visible:
            self.matched.set()
        return visible

    async def send_goal(
        self,
        goal: navigation_pb2.NavigateGoal,
        *,
        feedback: NavigationFeedbackCallback | None = None,
        timeout: float,
    ) -> NavigationHandle:
        self.send_calls += 1
        self.send_entered.set()
        if self._send_gate is not None:
            await self._send_gate.wait()
        return await self._real.send_goal(
            goal,
            feedback=feedback,
            timeout=timeout,
        )


class _InjectedInspectionServer(InspectionServer):
    """InspectionServer variant that borrows the test wrapper around a real client."""

    def __init__(
        self,
        node: Node,
        settings: InspectionServerSettings,
        client: _ObservedNavigationClient,
    ) -> None:
        self._injected_client = client
        super().__init__(node, settings)

    def _new_navigation_node(
        self,
        *,
        name: str,
        execution: ExecutionContext,
        leg_index: int,
        client: NavigationClient | None = None,
    ) -> NavigationActionNode:
        assert client is None
        return super()._new_navigation_node(
            name=name,
            execution=execution,
            leg_index=leg_index,
            client=cast(NavigationClient, self._injected_client),
        )


@asynccontextmanager
async def _inspection_server(
    node: Node,
    *,
    settings: InspectionServerSettings,
    navigation_client: _ObservedNavigationClient,
) -> AsyncGenerator[InspectionServer, None]:
    server = _InjectedInspectionServer(node, settings, navigation_client)
    try:
        yield server
    finally:
        await server.close()


async def _submit_single_leaf(
    client: InspectionClient,
    *,
    task_id: str,
) -> InspectionHandle:
    handle = await client.send_goal(_inspection_goal(task_id), timeout=2.0)
    assert handle.accepted
    return handle


async def _assert_ready_timeout(endpoint: str) -> None:
    async with (
        _node(endpoint, "r4-timeout-server") as server_node,
        _node(endpoint, "r4-timeout-caller") as caller_node,
    ):
        real_navigation = caller_node.create_action_client(NAVIGATION_UID, NAVIGATE_SPEC)
        observed = _ObservedNavigationClient(real_navigation)
        root = caller_node.create_action_client(
            INSPECTION_EXECUTE_UID,
            INSPECTION_EXECUTE_SPEC,
        )
        async with _inspection_server(
            server_node,
            settings=_settings(submit_timeout_s=0.15),
            navigation_client=observed,
        ):
            await _wait_until(lambda: root.is_matching, label="inspection root readiness")
            handle = await _submit_single_leaf(root, task_id="r4-ready-timeout")
            outcome = await handle.result(timeout=3.0)
            assert outcome.status == action_pb2.GOAL_STATUS_ABORTED
            result = outcome.result
            assert result is not None
            assert result.completed is False
            assert result.completed_legs == 0
            assert result.error_reason == "READY_TIMEOUT"
            assert observed.probed.is_set()
            assert observed.send_calls == 0


async def _assert_waiting_cancel(endpoint: str) -> None:
    async with (
        _node(endpoint, "r4-cancel-server") as server_node,
        _node(endpoint, "r4-cancel-caller") as caller_node,
        _node(endpoint, "r4-cancel-late-upstream") as upstream_node,
    ):
        real_navigation = caller_node.create_action_client(NAVIGATION_UID, NAVIGATE_SPEC)
        observed = _ObservedNavigationClient(real_navigation)
        root = caller_node.create_action_client(
            INSPECTION_EXECUTE_UID,
            INSPECTION_EXECUTE_SPEC,
        )
        async with _inspection_server(
            server_node,
            settings=_settings(submit_timeout_s=3.0),
            navigation_client=observed,
        ):
            await _wait_until(lambda: root.is_matching, label="inspection root readiness")
            handle = await _submit_single_leaf(root, task_id="r4-waiting-cancel")
            await asyncio.wait_for(observed.probed.wait(), timeout=2.0)
            cancel_reply = await handle.cancel(timeout=2.0)
            assert cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED
            outcome = await handle.result(timeout=3.0)
            assert outcome.status == action_pb2.GOAL_STATUS_CANCELED
            result = outcome.result
            assert result is not None
            assert result.completed is False
            assert result.error_reason == "CANCELED"
            assert observed.send_calls == 0

            async with _navigation_server(upstream_node) as (_server, submissions):
                await _wait_until(
                    lambda: real_navigation.is_matching,
                    label="late navigation endpoint visibility",
                )
                await asyncio.sleep(0.05)
                assert submissions == []
                assert observed.send_calls == 0


async def _assert_late_start(endpoint: str) -> None:
    async with (
        _node(endpoint, "r4-late-server") as server_node,
        _node(endpoint, "r4-late-caller") as caller_node,
        _node(endpoint, "r4-late-upstream") as upstream_node,
    ):
        real_navigation = caller_node.create_action_client(NAVIGATION_UID, NAVIGATE_SPEC)
        observed = _ObservedNavigationClient(real_navigation)
        root = caller_node.create_action_client(
            INSPECTION_EXECUTE_UID,
            INSPECTION_EXECUTE_SPEC,
        )
        async with _inspection_server(
            server_node,
            settings=_settings(submit_timeout_s=3.0),
            navigation_client=observed,
        ):
            await _wait_until(lambda: root.is_matching, label="inspection root readiness")
            handle = await _submit_single_leaf(root, task_id="r4-late-start")
            await asyncio.wait_for(observed.probed.wait(), timeout=2.0)
            assert not observed.matched.is_set()
            assert observed.send_calls == 0

            async with _navigation_server(upstream_node) as (_server, submissions):
                outcome = await handle.result(timeout=5.0)
                assert outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                result = outcome.result
                assert result is not None
                assert result.completed is True
                assert result.completed_legs == 1
                assert result.error_reason == ""
                assert len(submissions) == 1
                assert observed.send_calls == 1
                await asyncio.sleep(0.05)
                assert len(submissions) == 1
                assert observed.send_calls == 1


async def _assert_matched_then_lost(endpoint: str) -> None:
    send_gate = asyncio.Event()
    async with (
        _node(endpoint, "r4-lost-server") as server_node,
        _node(endpoint, "r4-lost-caller") as caller_node,
        _node(endpoint, "r4-lost-upstream") as upstream_node,
    ):
        real_navigation = caller_node.create_action_client(NAVIGATION_UID, NAVIGATE_SPEC)
        observed = _ObservedNavigationClient(real_navigation, send_gate=send_gate)
        root = caller_node.create_action_client(
            INSPECTION_EXECUTE_UID,
            INSPECTION_EXECUTE_SPEC,
        )
        async with _navigation_server(upstream_node) as (navigation_server, submissions):
            await _wait_until(
                lambda: real_navigation.is_matching,
                label="initial navigation endpoint visibility",
            )
            async with _inspection_server(
                server_node,
                settings=_settings(submit_timeout_s=3.0),
                navigation_client=observed,
            ):
                await _wait_until(lambda: root.is_matching, label="inspection root readiness")
                handle = await _submit_single_leaf(root, task_id="r4-matched-lost")
                await asyncio.wait_for(observed.send_entered.wait(), timeout=2.0)
                assert observed.matched.is_set()

                await navigation_server.close()
                await _wait_until(
                    lambda: not real_navigation.is_matching,
                    label="navigation endpoint disappearance",
                )
                send_gate.set()
                outcome = await handle.result(timeout=5.0)
                assert outcome.status == action_pb2.GOAL_STATUS_ABORTED
                assert outcome.reason == "EXECUTION_ERROR"
                result = outcome.result
                assert result is not None
                assert result.completed is False
                assert result.completed_legs == 0
                assert result.error_reason.startswith("SUBMISSION_UNKNOWN:")
                assert submissions == []
                assert observed.send_calls == 1
                await asyncio.sleep(0.05)
                assert observed.send_calls == 1


@pytest.mark.asyncio
async def test_single_leaf_readiness_and_lost_match_matrix(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-1-16 R4: late match submits once; timeout/cancel send zero; lost match follows SDK."""
    await _assert_waiting_cancel(isolated_router.endpoint)
    await _assert_ready_timeout(isolated_router.endpoint)
    await _assert_late_start(isolated_router.endpoint)
    await _assert_matched_then_lost(isolated_router.endpoint)
