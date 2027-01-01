"""Direct validation, feedback, completion, and lifecycle checks for InspectionServer."""

from __future__ import annotations

# These tests exercise protected business mapping hooks without opening a network.
# pyright: reportPrivateUsage=false
import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform_behavior_tree import (
    BehaviorTreeXmlFileError,
    CompletionDisposition,
    ExecutionContext,
    NodeRegistry,
)
from command_platform_sdk import Node
from inspection_server import InspectionServer
from inspection_server.server import _LEG_KEYS, _goal_for_leg, _validate_goal

pytestmark = pytest.mark.unit


@dataclass
class _FakePublisher:
    uid: str
    undeclared: bool = False

    def put(self, payload: bytes) -> None:
        _ = payload

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("publisher already undeclared")
        self.undeclared = True


@dataclass
class _FakeQueryable:
    uid: str
    undeclared: bool = False

    def undeclare(self) -> None:
        if self.undeclared:
            raise RuntimeError("queryable already undeclared")
        self.undeclared = True


class _FakeSession:
    def __init__(self) -> None:
        self.publishers: list[_FakePublisher] = []
        self.queryables: list[_FakeQueryable] = []

    def is_closed(self) -> bool:
        return False

    def declare_publisher(self, uid: object) -> object:
        publisher = _FakePublisher(str(uid))
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(
        self,
        uid: object,
        _handler: object,
        *,
        complete: bool = False,
    ) -> object:
        assert complete
        queryable = _FakeQueryable(str(uid))
        self.queryables.append(queryable)
        return queryable


def _position(
    *,
    frame_id: str = "map2",
    x: float = 1.0,
    y: float = 2.0,
) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id=frame_id,
            x=x,
            y=y,
            z=0.0,
        )
    )


def _goal(
    *,
    with_second: bool = True,
) -> inspection_pb2.InspectionGoal:
    goal = inspection_pb2.InspectionGoal(
        header=task_pb2.TaskHeader(task_id="inspection-unit-task"),
        device_id="UAV-001",
        first=_position(),
    )
    if with_second:
        goal.second.CopyFrom(_position(x=2.0, y=3.0))
    return goal


def _context(*, node_registry: NodeRegistry | None = None) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid4(),
        loop=asyncio.get_running_loop(),
        cleanup_timeout_s=1.0,
        node_registry=node_registry,
    )


def test_goal_validation_rejects_each_missing_or_invalid_field() -> None:
    """Business validation fails locally before any tree or navigation call exists."""
    valid = _goal()
    _validate_goal(valid)
    assert not _goal(with_second=False).HasField("second")

    cases: list[tuple[inspection_pb2.InspectionGoal, str]] = []

    missing_task = _goal()
    missing_task.header.task_id = ""
    cases.append((missing_task, "task_id"))

    missing_device = _goal()
    missing_device.device_id = " "
    cases.append((missing_device, "device_id"))

    missing_first = _goal()
    missing_first.ClearField("first")
    cases.append((missing_first, "goal.first is required"))

    geo_first = _goal()
    geo_first.first.CopyFrom(
        geometry_pb2.Position(
            geo=geometry_pb2.GeoPosition(latitude=1.0, longitude=2.0, altitude=3.0)
        )
    )
    cases.append((geo_first, "local position"))

    blank_frame = _goal()
    blank_frame.first.local.frame_id = ""
    cases.append((blank_frame, "frame_id"))

    non_finite = _goal()
    non_finite.first.local.x = float("nan")
    cases.append((non_finite, "finite"))

    bad_second = _goal()
    bad_second.second.ClearField("local")
    cases.append((bad_second, "goal.second"))

    for goal, expected in cases:
        with pytest.raises(ValueError, match=expected):
            _validate_goal(goal)


@pytest.mark.asyncio
async def test_server_lifecycle_properties_and_invalid_settings() -> None:
    """The example server owns only its composed public BtActionServer lifecycle."""
    node = Node("inspection-unit-node", cast(zenoh.Session, _FakeSession()))
    server: InspectionServer | None = None
    try:
        invalid = cast(Any, object())
        with pytest.raises(TypeError, match="InspectionServerSettings"):
            InspectionServer(node, invalid)
        with pytest.raises(TypeError, match="default_xml"):
            InspectionServer(node, default_xml=cast(Any, "inspection-tree.xml"))

        server = InspectionServer(node)
        assert server.settings.max_concurrent_goals == 4
        assert server.uid == "inspection/execute"
        assert server.unfinished_goal_count == 0
        assert not server.is_closed
        async with server as entered:
            assert entered is server
        assert server.is_closed
        await server.close()
    finally:
        if server is not None:
            await server.close()
        await node.close()


@pytest.mark.asyncio
async def test_explicit_behavior_tree_url_does_not_fall_back_to_default(
    tmp_path: Path,
) -> None:
    """A non-empty Goal path owns selection; a load failure never retries default XML."""
    node = Node("inspection-xml-precedence-unit", cast(zenoh.Session, _FakeSession()))
    server: InspectionServer | None = None
    try:
        default_xml = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "inspection_server"
            / "inspection-tree.xml"
        )
        server = InspectionServer(node, default_xml=default_xml)
        registry = server._build_node_registry()
        registry.freeze()
        explicit_missing = tmp_path / "missing-explicit.xml"
        goal = _goal()
        goal.behavior_tree_url = str(explicit_missing)

        with pytest.raises(BehaviorTreeXmlFileError) as raised:
            await server._prepare_goal(
                _context(node_registry=registry),
                goal,
            )
        assert str(explicit_missing) in str(raised.value)
    finally:
        if server is not None:
            await server.close()
        await node.close()


@pytest.mark.asyncio
async def test_prepare_goal_records_validation_and_completion_reports_it() -> None:
    """A rejected Goal carries a typed explicit failure result."""
    node = Node("inspection-prepare-unit", cast(zenoh.Session, _FakeSession()))
    server: InspectionServer | None = None
    try:
        server = InspectionServer(node)
        context = _context()
        invalid = _goal()
        invalid.ClearField("first")
        with pytest.raises(ValueError, match=r"goal\.first is required"):
            await server._prepare_goal(context, invalid)
        result = await server._complete_goal(context, CompletionDisposition.FAILED)
        assert result.completed is False
        assert result.completed_legs == 0
        assert result.error_reason == "goal.first is required"
    finally:
        if server is not None:
            await server.close()
        await node.close()


@pytest.mark.asyncio
async def test_feedback_and_completion_mapping_cover_all_business_branches() -> None:
    """Feedback is emitted only for visible active movement and failure is explicit."""
    node = Node("inspection-mapping-unit", cast(zenoh.Session, _FakeSession()))
    server: InspectionServer | None = None
    try:
        server = InspectionServer(node)

        empty = _context()
        assert await server._map_feedback(empty) is None
        empty.blackboard.set(_LEG_KEYS[0][1], navigation_pb2.NavigateResult())
        assert await server._map_feedback(empty) is None
        empty_result = await server._complete_goal(
            empty,
            CompletionDisposition.SUCCEEDED,
        )
        assert empty_result.completed is False
        assert empty_result.error_reason == "NAVIGATION_FAILED"
        with pytest.raises(RuntimeError, match="Goal data is missing"):
            _goal_for_leg(empty, 0, speed_mps=1.0)

        two_leg = _context()
        goal = _goal()
        two_leg.blackboard.set_shared("goal", goal)
        assert await server._map_feedback(two_leg) is None
        two_leg.blackboard.set(
            _LEG_KEYS[0][0],
            navigation_pb2.NavigateFeedback(remaining_distance_m=0.5),
        )
        feedback = await server._map_feedback(two_leg)
        assert feedback is not None
        assert feedback.completed_legs == 0
        assert feedback.remaining_distance_m == 0.5
        assert feedback.active_target == goal.first
        assert await server._map_feedback(two_leg) is None

        two_leg.blackboard.set(
            _LEG_KEYS[0][1],
            navigation_pb2.NavigateResult(final_position=goal.first),
        )
        two_leg.blackboard.set(
            _LEG_KEYS[1][0],
            navigation_pb2.NavigateFeedback(remaining_distance_m=0.25),
        )
        second_feedback = await server._map_feedback(two_leg)
        assert second_feedback is not None
        assert second_feedback.completed_legs == 1
        assert second_feedback.remaining_distance_m == 0.25
        assert second_feedback.active_target == goal.second
        assert await server._map_feedback(two_leg) is None
        two_leg.blackboard.set(
            _LEG_KEYS[1][1],
            navigation_pb2.NavigateResult(final_position=goal.second),
        )
        assert await server._map_feedback(two_leg) is None
        completed = await server._complete_goal(
            two_leg,
            CompletionDisposition.SUCCEEDED,
        )
        assert completed.completed is True
        assert completed.completed_legs == 2
        assert completed.final_position == goal.second
        assert completed.error_reason == ""

        canceled = _context()
        canceled.blackboard.set_shared("goal", goal)
        canceled_result = await server._complete_goal(
            canceled,
            CompletionDisposition.CANCELED,
        )
        assert canceled_result.completed is False
        assert canceled_result.error_reason == "CANCELED"

        failures = _context()
        failures.blackboard.set_shared("goal", _goal(with_second=False))
        failures.blackboard.set(_LEG_KEYS[0][1], navigation_pb2.NavigateResult())
        failures.blackboard.set_shared(_LEG_KEYS[0][2], "FIRST_FAILED")
        failures.blackboard.set_shared(_LEG_KEYS[1][2], "SECOND_FAILED")
        failed_result = await server._complete_goal(
            failures,
            CompletionDisposition.FAILED,
        )
        assert failed_result.completed is False
        assert failed_result.final_position.WhichOneof("value") is None
        assert failed_result.error_reason == "FIRST_FAILED; SECOND_FAILED"

        incomplete = _context()
        incomplete.blackboard.set_shared("goal", _goal())
        incomplete.blackboard.set(
            _LEG_KEYS[0][1],
            navigation_pb2.NavigateResult(),
        )
        incomplete_result = await server._complete_goal(
            incomplete,
            CompletionDisposition.SUCCEEDED,
        )
        assert incomplete_result.completed is False
        assert incomplete_result.completed_legs == 1
        assert incomplete_result.error_reason == "NAVIGATION_FAILED"
    finally:
        if server is not None:
            await server.close()
        await node.close()
