"""Q14 submission-unknown counts through ordinary and explicit-recovery XML trees."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import py_trees
import pytest

from command_platform.examples.v1 import compute_pb2
from command_platform_behavior_tree import (
    ActionNode,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
)
from command_platform_sdk import (
    ActionSpec,
    Node,
    SubmissionUnknown,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ComputeGoal = compute_pb2.ComputeGoal
ComputeFeedback = compute_pb2.ComputeFeedback
ComputeResult = compute_pb2.ComputeResult
COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[ComputeGoal, ComputeFeedback, ComputeResult] = ActionSpec(
    COMPUTE_METHOD,
    ComputeGoal,
    ComputeFeedback,
    ComputeResult,
)
ROOT_UID = "bt/q14/xml-root"


class _HiddenSubmissionClient:
    """Side-effect-free child client whose every submission answer is unknown."""

    def __init__(self) -> None:
        self.send_calls = 0

    @property
    def is_matching(self) -> bool:
        return True

    async def send_goal(
        self,
        goal: ComputeGoal,
        *,
        feedback: Callable[[ComputeFeedback], None] | None = None,
        timeout: float,
    ) -> Any:
        _ = goal, feedback, timeout
        self.send_calls += 1
        raise SubmissionUnknown(reason="NO_RESPONSE")


@asynccontextmanager
async def _node(endpoint: str, name: str) -> AsyncGenerator[Node, None]:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node(name, session) as node:
            yield node
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_q14_xml_ordinary_once_and_explicit_single_recovery_twice(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """SubmissionUnknown stays an ordinary failure; only explicit XML recovery resends."""
    hidden_client = _HiddenSubmissionClient()
    ordinary = tmp_path / "ordinary.xml"
    ordinary.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main"><UnknownSubmit/></BehaviorTree>'
        "</BehaviorTrees>",
        encoding="utf-8",
    )
    recovery = tmp_path / "recovery.xml"
    recovery.write_text(
        '<BehaviorTrees version="1" main="Main"><BehaviorTree id="Main">'
        '<RecoveryNode number_of_retries="1">'
        "<UnknownSubmit/><RecoverSucceed/>"
        "</RecoveryNode></BehaviorTree></BehaviorTrees>",
        encoding="utf-8",
    )

    def unknown_submit_factory(build: NodeBuildContext) -> py_trees.behaviour.Behaviour:
        return ActionNode(
            build.spec.node_id,
            context=build.execution,
            spec=COMPUTE_SPEC,
            action_uid="bt/q14/xml-child",
            goal=ComputeGoal(steps=1),
            client=cast(Any, hidden_client),
            submit_timeout_s=1.0,
            readiness_poll_s=0.005,
        )

    def recover_succeed_factory(build: NodeBuildContext) -> py_trees.behaviour.Behaviour:
        return py_trees.behaviours.Success(name=build.spec.node_id)

    registry = NodeRegistry()
    registry.register(NodeSpec("UnknownSubmit", NodeCategory.ACTION, unknown_submit_factory))
    registry.register(NodeSpec("RecoverSucceed", NodeCategory.ACTION, recover_succeed_factory))

    async def on_goal(
        execution: ExecutionContext,
        goal: ComputeGoal,
    ) -> None:
        await execution.load_behavior_tree(ordinary if goal.steps == 1 else recovery)

    async def on_completion(
        _execution: ExecutionContext,
        _disposition: CompletionDisposition,
    ) -> ComputeResult:
        return ComputeResult(done=1)

    async with (
        _node(isolated_router.endpoint, "q14-xml-server") as server_node,
        _node(isolated_router.endpoint, "q14-xml-caller") as caller_node,
        BtActionServer(
            server_node,
            COMPUTE_SPEC,
            ROOT_UID,
            on_goal,
            on_completion,
            node_registry=registry,
            bt_plugins=[],
            tick_period_ms=5,
            cleanup_timeout_s=1.0,
            result_timeout=30.0,
        ) as server,
    ):
        client = caller_node.create_action_client(ROOT_UID, COMPUTE_SPEC)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while not client.is_matching:
            if loop.time() >= deadline:
                raise TimeoutError("Q14 XML root Action did not become visible")
            await asyncio.sleep(0.01)

        ordinary_handle = await client.send_goal(ComputeGoal(steps=1), timeout=2.0)
        ordinary_outcome = await ordinary_handle.result(timeout=3.0)
        assert ordinary_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert ordinary_outcome.reason == "EXECUTION_ERROR"
        assert ordinary_outcome.result == ComputeResult(done=1)
        assert hidden_client.send_calls == 1
        await asyncio.sleep(0.05)
        assert hidden_client.send_calls == 1

        recovery_handle = await client.send_goal(ComputeGoal(steps=2), timeout=2.0)
        recovery_outcome = await recovery_handle.result(timeout=3.0)
        assert recovery_outcome.status == action_pb2.GOAL_STATUS_ABORTED
        assert recovery_outcome.reason == "EXECUTION_ERROR"
        assert recovery_outcome.result == ComputeResult(done=1)
        assert hidden_client.send_calls == 3
        await asyncio.sleep(0.05)
        assert hidden_client.send_calls == 3
        assert server.unfinished_goal_count == 0
        assert server.result_waiter_count == 0
