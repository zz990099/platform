"""Phase 3 joint Mock, concurrency, cleanup, and result-waiter acceptance."""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success
from py_trees.common import Status

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import GET_LIMITS_SPEC, GET_LIMITS_UID
from command_platform.examples.v1 import compute_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_behavior_tree import (
    NODE_RUNTIME_DEPENDENCY,
    BtActionServer,
    CompletionDisposition,
    ConstantBinding,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodePlan,
    NodeRegistry,
    NodeRuntime,
    NodeSpec,
    Operation,
    OutputBinding,
    PortNode,
    ReferenceBinding,
    bind_publish_event,
)
from command_platform_resource_bt_nodes import RESOURCE_SITE_ID_DEPENDENCY
from command_platform_sdk import (
    ActionClient,
    ActionServerError,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from device_manager import DeviceManagerRuntime, load_device_manager_config
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance
from resource_manager import (
    ActiveSnapshot,
    MemoryResourceStore,
    ResourceManagerConfig,
    ResourceManagerRuntime,
)
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
DEVICE_MANAGER_CONFIG = ROOT / "examples" / "phase2" / "device-manager.yaml"
SITE_ID = "site-a"
TASK_ID = "phase3-joint-task"
JOINT_EVENT_UID = "test/stage2/phase3/joint_event"
JOINT_ROOT_UID = "stage2/phase3/joint-root"
R3_ROOT_UID = "stage2/phase3/result-waiters"
SPEED_MPS = 0.5

type ComputeClient = ActionClient[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
]
type NavigateContext = GoalContext[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
]
type EventPair = tuple[asyncio.Event, asyncio.Event]
type DeviceSpec = tuple[str, str, float]

_COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
COMPUTE_SPEC: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    _COMPUTE_METHOD,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)


@dataclass(frozen=True, slots=True)
class _Scenario:
    mode: str
    steps: int
    group: str
    device_id: str
    target_x: tuple[float, float]
    event_steps: int


@dataclass(frozen=True, slots=True)
class _NavigateRecord:
    goal_id: str
    goal: navigation_pb2.NavigateGoal


@dataclass(slots=True)
class _MockRecorder:
    navigations: list[_NavigateRecord]
    get_limits_devices: list[str]


@dataclass(frozen=True, slots=True)
class _CompletionSnapshot:
    disposition: CompletionDisposition
    device_state: device_pb2.DeviceState | None
    limits: navigation_pb2.GetLimitsReply | None
    first_result: navigation_pb2.NavigateResult | None
    second_result: navigation_pb2.NavigateResult | None


@dataclass(slots=True)
class _RunningServices:
    resources: ResourceManagerRuntime
    devices: DeviceManagerRuntime
    store: _RecordingStore
    discovery: MockDiscovery


class _RecordingStore(MemoryResourceStore):
    """Real memory store that records exact Claim operations."""

    def __init__(self) -> None:
        super().__init__(site_id=SITE_ID, retention_s=60.0)
        self.acquire_requests: list[resource_pb2.Claim] = []
        self.withdraw_requests: list[resource_pb2.Claim] = []
        self.release_requests: list[resource_pb2.Claim] = []

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        self.acquire_requests.append(_copy_claim(claim))
        return super().acquire(claim)

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        self.withdraw_requests.append(_copy_claim(claim))
        return super().withdraw(claim)

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        self.release_requests.append(_copy_claim(claim))
        return super().release(claim)


class _HoldAfterWait(Behaviour):
    """Signal that WaitDeviceState matched, then wait for an explicit release."""

    def __init__(self, build: NodeBuildContext, gates: Mapping[str, EventPair]) -> None:
        super().__init__(build.spec.node_id)
        self._execution = build.execution
        self._gates = gates

    def update(self) -> Status:
        raw_mode = self._execution.blackboard.get_shared("scenario", None)
        if not isinstance(raw_mode, str):
            return Status.FAILURE
        pair = self._gates.get(raw_mode)
        if pair is None:
            return Status.FAILURE
        reached, release = pair
        reached.set()
        return Status.SUCCESS if release.is_set() else Status.RUNNING


class _HangingCleanup(PortNode):
    """Return SUCCESS while retaining one controllable, unfinished cleanup task."""

    def __init__(
        self,
        build: NodeBuildContext,
        *,
        started: asyncio.Event,
    ) -> None:
        super().__init__(build.spec.node_id, build)
        self._started = started
        self._operation: Operation | None = None
        self._cleanup_spawned = False

    def on_start(self) -> None:
        self._operation = self.scope.open_operation(label="phase3-hanging-cleanup")

    def execute(self) -> Status:
        return Status.SUCCESS

    def on_stop(self, new_status: Status) -> None:
        del new_status
        operation = self._operation
        if operation is None or self._cleanup_spawned:
            return
        self._cleanup_spawned = True
        operation.spawn_cleanup(self._finish_cleanup())
        operation.stop()

    async def _finish_cleanup(self) -> None:
        self._started.set()
        await asyncio.Event().wait()


class _HoldForResultWaiters(Behaviour):
    """Keep one root Goal running until the waiter-boundary test releases it."""

    def __init__(
        self,
        build: NodeBuildContext,
        *,
        entered: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(build.spec.node_id)
        self._entered = entered
        self._release = release

    def update(self) -> Status:
        self._entered.set()
        return Status.SUCCESS if self._release.is_set() else Status.RUNNING


def _copy_claim(claim: resource_pb2.Claim) -> resource_pb2.Claim:
    copied = resource_pb2.Claim()
    copied.CopyFrom(claim)
    return copied


def _copy_navigate_goal(
    goal: navigation_pb2.NavigateGoal,
) -> navigation_pb2.NavigateGoal:
    copied = navigation_pb2.NavigateGoal()
    copied.CopyFrom(goal)
    return copied


def _position(x: float) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id="map2",
            x=x,
            y=0.0,
            z=0.0,
        )
    )


def _announcement(
    group: str,
    device_id: str,
    *,
    x: float = 0.0,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name=f"device-{device_id}",
        device_type="uav",
        connected=True,
        observed_at=100.0,
        pose=geometry_pb2.Pose(position=_position(x)),
        battery_percent=90.0,
    )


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
async def _running_services(endpoint: str) -> AsyncGenerator[_RunningServices, None]:
    resource_session = await open_session(client_session_config(endpoint))
    device_session = await open_session(client_session_config(endpoint))
    resources: ResourceManagerRuntime | None = None
    devices: DeviceManagerRuntime | None = None
    store = _RecordingStore()
    try:
        resources = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=60.0,
                router_endpoint=endpoint,
            ),
            session=resource_session,
            store=store,
        )
        devices = await DeviceManagerRuntime.start(
            load_device_manager_config(DEVICE_MANAGER_CONFIG),
            session=device_session,
            site_id=SITE_ID,
        )
        discovery = cast(
            MockDiscovery,
            devices.manager.resources.get("discovery"),
        )
        yield _RunningServices(
            resources=resources,
            devices=devices,
            store=store,
            discovery=discovery,
        )
    finally:
        if devices is not None:
            await devices.close()
        if resources is not None:
            await resources.close()
        if not device_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            device_session.close()  # pyright: ignore[reportUnknownMemberType]
        if not resource_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            resource_session.close()  # pyright: ignore[reportUnknownMemberType]


async def _announce_and_wait(
    services: _RunningServices,
    scenarios: tuple[_Scenario, ...],
) -> None:
    for scenario in scenarios:
        services.discovery.publish(
            _announcement(
                scenario.group,
                scenario.device_id,
                x=0.0,
            )
        )
    await _wait_until(
        lambda: all(
            (state := services.devices.index.get_state(scenario.device_id)) is not None
            and state.connected
            for scenario in scenarios
        ),
        label="Mock device discovery",
    )


async def _emit_states_until_reached(
    services: _RunningServices,
    scenarios: Mapping[str, _Scenario],
    gates: Mapping[str, EventPair],
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 8.0
    while not all(gates[mode][0].is_set() for mode in scenarios):
        if loop.time() >= deadline:
            raise AssertionError("WaitDeviceState did not reach the controlled barrier")
        for _mode, scenario in scenarios.items():
            services.discovery.publish(
                _announcement(
                    scenario.group,
                    scenario.device_id,
                    x=0.0,
                )
            )
        await asyncio.sleep(0.005)


def _install_mock_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> _MockRecorder:
    recorder = _MockRecorder(navigations=[], get_limits_devices=[])
    original_navigate = MockInstance.navigate
    original_get_limits = MockInstance.get_limits

    async def recorded_navigate(
        instance: MockInstance,
        context: NavigateContext,
    ) -> Outcome[navigation_pb2.NavigateResult]:
        recorder.navigations.append(
            _NavigateRecord(
                goal_id=str(context.goal_id),
                goal=_copy_navigate_goal(context.goal),
            )
        )
        return await original_navigate(instance, context)

    async def recorded_get_limits(
        instance: MockInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        recorder.get_limits_devices.append(instance.device_id)
        return await original_get_limits(instance, request)

    monkeypatch.setattr(MockInstance, "navigate", recorded_navigate)
    monkeypatch.setattr(MockInstance, "get_limits", recorded_get_limits)
    return recorder


def _register_joint_nodes(gates: Mapping[str, EventPair]) -> NodeRegistry:
    registry = NodeRegistry()
    registry.register(
        bind_publish_event(
            name="PublishJointEvent",
            uid=JOINT_EVENT_UID,
            message_type=compute_pb2.ComputeGoal,
            inputs=("steps",),
        )
    )
    registry.register(
        NodeSpec(
            "HoldAfterWait",
            NodeCategory.ACTION,
            lambda build: _HoldAfterWait(build, gates),
        )
    )
    registry.register(
        NodeSpec(
            "AlwaysSuccess",
            NodeCategory.ACTION,
            lambda build: Success(name=build.spec.node_id),
        )
    )
    return registry


def _joint_plan() -> NodePlan:
    return NodePlan(
        "Sequence",
        children=(
            NodePlan(
                "WaitDeviceState",
                inputs={
                    "device_id": ReferenceBinding("device_id", shared=True),
                    "wait_timeout_ms": ConstantBinding(5000),
                },
                outputs={"message": OutputBinding("device_state")},
            ),
            NodePlan("HoldAfterWait"),
            NodePlan(
                "GetLimits",
                inputs={"device_id": ReferenceBinding("device_id", shared=True)},
                outputs={"response": OutputBinding("limits")},
            ),
            NodePlan(
                "PublishJointEvent",
                inputs={"steps": ReferenceBinding("event_steps", shared=True)},
            ),
            NodePlan(
                "WithResource",
                inputs={
                    "header": ReferenceBinding("header", shared=True),
                    "resource_id": ReferenceBinding("device_id", shared=True),
                },
                children=(
                    NodePlan(
                        "Sequence",
                        children=(
                            _navigate_plan(
                                target_key="first_target",
                                feedback_key="first_feedback",
                                result_key="first_result",
                            ),
                            _navigate_plan(
                                target_key="second_target",
                                feedback_key="second_feedback",
                                result_key="second_result",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )


def _navigate_plan(
    *,
    target_key: str,
    feedback_key: str,
    result_key: str,
) -> NodePlan:
    return NodePlan(
        "Navigate",
        inputs={
            "header": ReferenceBinding("header", shared=True),
            "device_id": ReferenceBinding("device_id", shared=True),
            "target": ReferenceBinding(target_key, shared=True),
            "speed_mps": ConstantBinding(SPEED_MPS),
        },
        outputs={
            "feedback": OutputBinding(feedback_key),
            "result": OutputBinding(result_key),
        },
    )


def _write_joint_xml(path: Path) -> None:
    path.write_text(
        '<BehaviorTrees version="1" main="Joint">'
        '<BehaviorTree id="Joint"><Sequence>'
        '<WaitDeviceState device_id="{@device_id}" wait_timeout_ms="5000" '
        'message="{device_state}"/>'
        "<HoldAfterWait/>"
        '<GetLimits device_id="{@device_id}" response="{limits}"/>'
        '<PublishJointEvent steps="{@event_steps}"/>'
        '<WithResource header="{@header}" resource_id="{@device_id}">'
        "<Sequence>"
        '<Navigate header="{@header}" device_id="{@device_id}" '
        'target="{@first_target}" speed_mps="0.5" '
        'feedback="{first_feedback}" result="{first_result}"/>'
        '<Navigate header="{@header}" device_id="{@device_id}" '
        'target="{@second_target}" speed_mps="0.5" '
        'feedback="{second_feedback}" result="{second_result}"/>'
        "</Sequence>"
        "</WithResource>"
        "</Sequence></BehaviorTree></BehaviorTrees>",
        encoding="utf-8",
    )


def _completion_snapshot(
    execution: ExecutionContext,
    disposition: CompletionDisposition,
) -> _CompletionSnapshot:
    raw_state = execution.blackboard.get("device_state", None)
    raw_limits = execution.blackboard.get("limits", None)
    raw_first = execution.blackboard.get("first_result", None)
    raw_second = execution.blackboard.get("second_result", None)
    return _CompletionSnapshot(
        disposition=disposition,
        device_state=(raw_state if isinstance(raw_state, device_pb2.DeviceState) else None),
        limits=(raw_limits if isinstance(raw_limits, navigation_pb2.GetLimitsReply) else None),
        first_result=(raw_first if isinstance(raw_first, navigation_pb2.NavigateResult) else None),
        second_result=(
            raw_second if isinstance(raw_second, navigation_pb2.NavigateResult) else None
        ),
    )


async def _map_feedback(
    execution: ExecutionContext,
) -> compute_pb2.ComputeFeedback | None:
    first = execution.blackboard.get("first_result", None)
    second = execution.blackboard.get("second_result", None)
    done = int(isinstance(first, navigation_pb2.NavigateResult)) + int(
        isinstance(second, navigation_pb2.NavigateResult)
    )
    if done >= 2:
        return None
    raw_base = execution.blackboard.get_shared("feedback_base", 0)
    base = raw_base if isinstance(raw_base, int) else 0
    value = done + base
    previous = execution.blackboard.get_shared("feedback_done", -1)
    if previous == value:
        return None
    execution.blackboard.set_shared("feedback_done", value)
    return compute_pb2.ComputeFeedback(done=value)


async def _wait_runtime_endpoints(execution: ExecutionContext) -> None:
    raw_runtime = execution.dependencies[NODE_RUNTIME_DEPENDENCY]
    if not isinstance(raw_runtime, NodeRuntime):
        raise AssertionError("server did not inject NodeRuntime")
    get_limits = raw_runtime.service_client(GET_LIMITS_UID, GET_LIMITS_SPEC)
    bindings = RESOURCE_SERVICE_BINDINGS
    acquire = raw_runtime.service_client(
        bindings.acquire.uid,
        bindings.acquire.spec,
    )
    release = raw_runtime.service_client(
        bindings.release.uid,
        bindings.release.spec,
    )
    withdraw = raw_runtime.service_client(
        bindings.withdraw.uid,
        bindings.withdraw.spec,
    )
    get_claim = raw_runtime.service_client(
        bindings.get_claim.uid,
        bindings.get_claim.spec,
    )
    await _wait_until(
        lambda: (
            get_limits.is_matching
            and acquire.is_matching
            and release.is_matching
            and withdraw.is_matching
            and get_claim.is_matching
        ),
        label="shared runtime Service readiness",
    )


async def _map_completion(
    execution: ExecutionContext,
    disposition: CompletionDisposition,
    snapshots: dict[UUID, _CompletionSnapshot],
) -> compute_pb2.ComputeResult:
    snapshots[execution.goal_id] = _completion_snapshot(execution, disposition)
    raw_expected = execution.blackboard.get_shared("expected_legs", 0)
    expected = raw_expected if isinstance(raw_expected, int) else 0
    return compute_pb2.ComputeResult(
        done=expected if disposition is CompletionDisposition.SUCCEEDED else 0
    )


@asynccontextmanager
async def _joint_observer(
    endpoint: str,
    events: list[compute_pb2.ComputeGoal],
) -> AsyncGenerator[None, None]:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node("phase3-event-observer", session) as node:
            warmup_seen = asyncio.Event()

            def on_event(message: compute_pb2.ComputeGoal) -> None:
                if message.steps == 0:
                    warmup_seen.set()
                    return
                copied = compute_pb2.ComputeGoal()
                copied.CopyFrom(message)
                events.append(copied)

            node.create_subscription(
                JOINT_EVENT_UID,
                compute_pb2.ComputeGoal,
                on_event,
            )
            publisher = node.create_publisher(JOINT_EVENT_UID, compute_pb2.ComputeGoal)
            try:
                deadline = asyncio.get_running_loop().time() + 5.0
                while not warmup_seen.is_set():
                    if asyncio.get_running_loop().time() >= deadline:
                        raise AssertionError("isolated Event observer did not become ready")
                    publisher.publish(compute_pb2.ComputeGoal(steps=0))
                    await asyncio.sleep(0.005)
            finally:
                publisher.close()
            events.clear()
            yield
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _device_pose_x(services: _RunningServices, device_id: str) -> float | None:
    state = services.devices.index.get_state(device_id)
    if (
        state is None
        or not state.HasField("pose")
        or state.pose.position.WhichOneof("value") != "local"
    ):
        return None
    return state.pose.position.local.x


def _claim_projection(
    claim: resource_pb2.Claim,
) -> tuple[str, str, str, str]:
    return (
        claim.resource.site_id,
        claim.resource.resource_id,
        claim.task_id,
        claim.claim_id,
    )


def _navigation_projection(
    record: _NavigateRecord,
) -> tuple[str, str, bytes, float]:
    return (
        record.goal.header.task_id,
        record.goal.device_id,
        record.goal.target.SerializeToString(deterministic=True),
        record.goal.speed_mps,
    )


def _assert_claims_closed(
    store: _RecordingStore,
    navigation_records: list[_NavigateRecord],
) -> None:
    child_goal_ids = {record.goal_id for record in navigation_records}
    acquired = [_claim_projection(claim) for claim in store.acquire_requests]
    released = [_claim_projection(claim) for claim in store.release_requests]
    assert len(acquired) == len(set(acquired))
    assert Counter(acquired) == Counter(released)
    assert store.active_snapshot() == frozenset()
    assert {claim[3] for claim in acquired if claim[3] in child_goal_ids} == child_goal_ids


@pytest.mark.asyncio
async def test_code_and_xml_joint_mock_flow_match_on_same_inputs(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-19: code and XML use the same standard nodes and exact downstream path."""
    recorder = _install_mock_recorder(monkeypatch)
    gates = {
        "code": (asyncio.Event(), asyncio.Event()),
        "xml": (asyncio.Event(), asyncio.Event()),
    }
    xml_path = tmp_path / "joint.xml"
    _write_joint_xml(xml_path)
    scenarios = {
        "code": _Scenario("code", 1, "a", "UAV-JOINT-1", (0.1, 0.2), 7),
        "xml": _Scenario("xml", 2, "a", "UAV-JOINT-1", (0.1, 0.2), 7),
    }
    events: list[compute_pb2.ComputeGoal] = []
    snapshots: dict[UUID, _CompletionSnapshot] = {}
    feedback: dict[str, list[int]] = {"code": [], "xml": []}
    outcomes: dict[str, Outcome[compute_pb2.ComputeResult]] = {}
    run_snapshots: dict[str, _CompletionSnapshot] = {}
    run_navigations: dict[str, list[_NavigateRecord]] = {}
    run_events: dict[str, list[int]] = {}

    async with _running_services(isolated_router.endpoint) as services:
        await _announce_and_wait(services, tuple(scenarios.values()))
        server_session = await open_session(client_session_config(isolated_router.endpoint))
        client_session = await open_session(client_session_config(isolated_router.endpoint))
        try:
            async with (
                _joint_observer(isolated_router.endpoint, events),
                Node("phase3-joint-server", server_session) as server_node,
            ):
                local = _register_joint_nodes(gates)

                async def on_goal(
                    execution: ExecutionContext,
                    goal: compute_pb2.ComputeGoal,
                ) -> None:
                    scenario = next(item for item in scenarios.values() if item.steps == goal.steps)
                    execution.blackboard.set_shared("scenario", scenario.mode)
                    execution.blackboard.set_shared(
                        "header",
                        task_pb2.TaskHeader(task_id=TASK_ID),
                    )
                    execution.blackboard.set_shared("device_id", scenario.device_id)
                    execution.blackboard.set_shared(
                        "first_target",
                        _position(scenario.target_x[0]),
                    )
                    execution.blackboard.set_shared(
                        "second_target",
                        _position(scenario.target_x[1]),
                    )
                    execution.blackboard.set_shared("event_steps", scenario.event_steps)
                    execution.blackboard.set_shared("expected_legs", 2)
                    execution.blackboard.set_shared("feedback_base", 0)
                    execution.blackboard.set_shared("feedback_done", -1)
                    await _wait_runtime_endpoints(execution)
                    if scenario.mode == "xml":
                        await execution.load_behavior_tree(xml_path)
                    else:
                        execution.create_engine(
                            server.node_registry.make_tree_factory(_joint_plan())
                        )

                async def on_completion(
                    execution: ExecutionContext,
                    disposition: CompletionDisposition,
                ) -> compute_pb2.ComputeResult:
                    return await _map_completion(execution, disposition, snapshots)

                server = BtActionServer(
                    server_node,
                    COMPUTE_SPEC,
                    JOINT_ROOT_UID,
                    on_goal,
                    on_completion,
                    on_loop=_map_feedback,
                    max_concurrent_goals=4,
                    max_goals=16,
                    tick_period_ms=5,
                    cleanup_timeout_s=1.0,
                    result_timeout=30.0,
                    node_registry=local,
                    bt_plugins=["device", "resource"],
                    dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
                )
                async with server, Node("phase3-joint-client", client_session) as client_node:
                    client: ComputeClient = client_node.create_action_client(
                        JOINT_ROOT_UID,
                        COMPUTE_SPEC,
                    )
                    await _wait_until(lambda: client.is_matching, label="joint root readiness")

                    for mode in ("code", "xml"):
                        if mode == "xml":
                            device_id = scenarios[mode].device_id
                            services.discovery.publish(
                                _announcement(
                                    scenarios[mode].group,
                                    device_id,
                                    x=0.0,
                                )
                            )
                            await _wait_until(
                                lambda device=device_id: (
                                    (x := _device_pose_x(services, device)) is not None
                                    and math.isclose(x, 0.0)
                                ),
                                label="Mock pose reset",
                            )
                        before_navigation = len(recorder.navigations)
                        before_events = len(events)
                        before_acquires = len(services.store.acquire_requests)
                        reached, release = gates[mode]
                        reached.clear()
                        release.clear()
                        handle = await client.send_goal(
                            compute_pb2.ComputeGoal(steps=scenarios[mode].steps),
                            feedback=lambda value, name=mode: feedback[name].append(value.done),
                            timeout=2.0,
                        )
                        assert handle.accepted
                        state_task = asyncio.create_task(
                            _emit_states_until_reached(
                                services,
                                {mode: scenarios[mode]},
                                gates,
                            )
                        )
                        await asyncio.wait_for(state_task, timeout=8.0)
                        assert len(services.store.acquire_requests) == before_acquires
                        assert len(recorder.navigations) == before_navigation
                        release.set()
                        outcome = await handle.result(timeout=15.0)
                        assert outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                        await _wait_until(
                            lambda floor=before_events: len(events) > floor,
                            label="joint Event delivery",
                        )
                        outcomes[mode] = outcome
                        run_snapshots[mode] = snapshots[handle.goal_id]
                        run_navigations[mode] = list(recorder.navigations[before_navigation:])
                        run_events[mode] = [event.steps for event in events[before_events:]]

            assert outcomes["code"].result == compute_pb2.ComputeResult(done=2)
            assert outcomes["code"].result == outcomes["xml"].result
            assert feedback["code"] == feedback["xml"]
            assert 1 in feedback["code"]
            assert run_events == {"code": [7], "xml": [7]}
            assert len(run_navigations["code"]) == 2
            assert [_navigation_projection(item) for item in run_navigations["code"]] == [
                _navigation_projection(item) for item in run_navigations["xml"]
            ]
            assert all(
                item.goal.header.task_id == TASK_ID
                for items in run_navigations.values()
                for item in items
            )
            assert all(
                item.goal.device_id == "UAV-JOINT-1"
                for items in run_navigations.values()
                for item in items
            )
            assert [item.goal.target.local.x for item in run_navigations["code"]] == [0.1, 0.2]
            all_navigation = list(recorder.navigations)
            assert len({item.goal_id for item in all_navigation}) == 4
            # Each run calls GetLimits directly and Device Manager validates speed twice.
            assert recorder.get_limits_devices.count("UAV-JOINT-1") == 6
            _assert_claims_closed(services.store, all_navigation)
            assert len(services.store.withdraw_requests) == 0
            assert run_snapshots["code"] == run_snapshots["xml"]
        finally:
            if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                client_session.close()  # pyright: ignore[reportUnknownMemberType]
            if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                server_session.close()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_two_concurrent_roots_isolate_same_keys_resources_and_events(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-19: concurrent code/XML roots isolate keys, callbacks, resources, and events."""
    recorder = _install_mock_recorder(monkeypatch)
    gates = {
        "code": (asyncio.Event(), asyncio.Event()),
        "xml": (asyncio.Event(), asyncio.Event()),
    }
    xml_path = tmp_path / "joint-concurrent.xml"
    _write_joint_xml(xml_path)
    scenarios = {
        "code": _Scenario("code", 1, "a", "UAV-JOINT-A", (0.1, 0.2), 11),
        "xml": _Scenario("xml", 2, "b", "UAV-JOINT-B", (0.3, 0.4), 22),
    }
    events: list[compute_pb2.ComputeGoal] = []
    snapshots: dict[UUID, _CompletionSnapshot] = {}
    feedback: dict[str, list[int]] = {"code": [], "xml": []}

    async with _running_services(isolated_router.endpoint) as services:
        await _announce_and_wait(services, tuple(scenarios.values()))
        server_session = await open_session(client_session_config(isolated_router.endpoint))
        client_session = await open_session(client_session_config(isolated_router.endpoint))
        try:
            async with (
                _joint_observer(isolated_router.endpoint, events),
                Node("phase3-concurrent-server", server_session) as server_node,
            ):
                local = _register_joint_nodes(gates)

                async def on_goal(
                    execution: ExecutionContext,
                    goal: compute_pb2.ComputeGoal,
                ) -> None:
                    scenario = next(item for item in scenarios.values() if item.steps == goal.steps)
                    execution.blackboard.set_shared("scenario", scenario.mode)
                    execution.blackboard.set_shared(
                        "header",
                        task_pb2.TaskHeader(task_id=TASK_ID),
                    )
                    execution.blackboard.set_shared("device_id", scenario.device_id)
                    execution.blackboard.set_shared(
                        "first_target",
                        _position(scenario.target_x[0]),
                    )
                    execution.blackboard.set_shared(
                        "second_target",
                        _position(scenario.target_x[1]),
                    )
                    execution.blackboard.set_shared("event_steps", scenario.event_steps)
                    execution.blackboard.set_shared("expected_legs", 2)
                    execution.blackboard.set_shared(
                        "feedback_base",
                        0 if scenario.mode == "code" else 100,
                    )
                    execution.blackboard.set_shared("feedback_done", -1)
                    await _wait_runtime_endpoints(execution)
                    if scenario.mode == "xml":
                        await execution.load_behavior_tree(xml_path)
                    else:
                        execution.create_engine(
                            server.node_registry.make_tree_factory(_joint_plan())
                        )

                async def on_completion(
                    execution: ExecutionContext,
                    disposition: CompletionDisposition,
                ) -> compute_pb2.ComputeResult:
                    return await _map_completion(execution, disposition, snapshots)

                server = BtActionServer(
                    server_node,
                    COMPUTE_SPEC,
                    JOINT_ROOT_UID,
                    on_goal,
                    on_completion,
                    on_loop=_map_feedback,
                    max_concurrent_goals=2,
                    max_goals=8,
                    tick_period_ms=5,
                    cleanup_timeout_s=1.0,
                    result_timeout=30.0,
                    node_registry=local,
                    bt_plugins=["device", "resource"],
                    dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
                )
                async with server, Node("phase3-concurrent-client", client_session) as client_node:
                    client: ComputeClient = client_node.create_action_client(
                        JOINT_ROOT_UID,
                        COMPUTE_SPEC,
                    )
                    await _wait_until(lambda: client.is_matching, label="joint root readiness")
                    code_handle = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=1),
                        feedback=lambda value: feedback["code"].append(value.done),
                        timeout=2.0,
                    )
                    xml_handle = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=2),
                        feedback=lambda value: feedback["xml"].append(value.done),
                        timeout=2.0,
                    )
                    assert code_handle.accepted and xml_handle.accepted
                    state_task = asyncio.create_task(
                        _emit_states_until_reached(services, scenarios, gates)
                    )
                    await asyncio.wait_for(state_task, timeout=8.0)
                    assert services.store.acquire_requests == []
                    assert recorder.navigations == []
                    assert events == []
                    gates["code"][1].set()
                    gates["xml"][1].set()
                    code_outcome, xml_outcome = await asyncio.gather(
                        code_handle.result(timeout=15.0),
                        xml_handle.result(timeout=15.0),
                    )
                    assert code_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert xml_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert (
                        code_outcome.result
                        == xml_outcome.result
                        == compute_pb2.ComputeResult(done=2)
                    )
                    assert feedback == {
                        "code": [0, 1],
                        "xml": [100, 101],
                    }
                    assert server.unfinished_goal_count == 0
                    assert server.result_waiter_count == 0
                    assert client.active_call_count == 0
                    assert client.active_route_count == 0

            await _wait_until(lambda: len(events) == 2, label="two isolated Event publishes")
            assert sorted(event.steps for event in events) == [11, 22]
            code_snapshot = snapshots[code_handle.goal_id]
            xml_snapshot = snapshots[xml_handle.goal_id]
            assert code_snapshot.device_state is not None
            assert xml_snapshot.device_state is not None
            assert code_snapshot.device_state.device_id == "UAV-JOINT-A"
            assert xml_snapshot.device_state.device_id == "UAV-JOINT-B"
            assert code_snapshot.limits == xml_snapshot.limits
            assert code_snapshot.limits is not None
            assert code_snapshot.first_result is not None
            assert code_snapshot.second_result is not None
            assert math.isclose(
                code_snapshot.first_result.final_position.local.x,
                0.1,
            )
            assert xml_snapshot.first_result is not None
            assert math.isclose(
                xml_snapshot.first_result.final_position.local.x,
                0.3,
            )
            assert len(recorder.navigations) == 4
            assert len({item.goal_id for item in recorder.navigations}) == 4
            code_calls = [
                item for item in recorder.navigations if item.goal.device_id == "UAV-JOINT-A"
            ]
            xml_calls = [
                item for item in recorder.navigations if item.goal.device_id == "UAV-JOINT-B"
            ]
            assert [item.goal.target.local.x for item in code_calls] == [0.1, 0.2]
            assert [item.goal.target.local.x for item in xml_calls] == [0.3, 0.4]
            assert all(item.goal.header.task_id == TASK_ID for item in recorder.navigations)
            assert recorder.get_limits_devices.count("UAV-JOINT-A") == 3
            assert recorder.get_limits_devices.count("UAV-JOINT-B") == 3
            _assert_claims_closed(services.store, recorder.navigations)
            assert len(services.store.acquire_requests) == 6
            child_goal_ids = {item.goal_id for item in recorder.navigations}
            parent_claims = [
                claim
                for claim in services.store.acquire_requests
                if claim.claim_id not in child_goal_ids
            ]
            assert {claim.resource.resource_id for claim in parent_claims} == {
                "UAV-JOINT-A",
                "UAV-JOINT-B",
            }
            assert all(claim.task_id == TASK_ID for claim in parent_claims)
        finally:
            if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                client_session.close()  # pyright: ignore[reportUnknownMemberType]
            if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                server_session.close()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_unfinished_nested_cleanup_aborts_only_its_root_and_retains_parent_claim(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-3-19: success elsewhere cannot mask unresolved nested cleanup."""
    recorder = _install_mock_recorder(monkeypatch)
    cleanup_started = asyncio.Event()
    snapshots: dict[UUID, _CompletionSnapshot] = {}
    ok_xml = tmp_path / "cleanup-ok.xml"
    ok_xml.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main"><Sequence>'
        '<GetLimits device_id="{@device_id}" response="{limits}"/>'
        '<WithResource header="{@header}" resource_id="{@device_id}">'
        '<Navigate header="{@header}" device_id="{@device_id}" '
        'target="{@target}" speed_mps="0.5" '
        'feedback="{feedback}" result="{result}"/>'
        "</WithResource>"
        "</Sequence></BehaviorTree></BehaviorTrees>",
        encoding="utf-8",
    )

    async with _running_services(isolated_router.endpoint) as services:
        scenarios = {
            "fail": _Scenario("fail", 1, "a", "UAV-CLEANUP-A", (0.1, 0.2), 0),
            "ok": _Scenario("ok", 2, "b", "UAV-CLEANUP-B", (0.01, 0.02), 0),
        }
        await _announce_and_wait(services, tuple(scenarios.values()))
        server_session = await open_session(client_session_config(isolated_router.endpoint))
        client_session = await open_session(client_session_config(isolated_router.endpoint))
        try:
            async with Node("phase3-cleanup-server", server_session) as server_node:
                local = _register_joint_nodes({})
                local.register(
                    NodeSpec(
                        "HangingCleanup",
                        NodeCategory.ACTION,
                        lambda build: _HangingCleanup(
                            build,
                            started=cleanup_started,
                        ),
                    )
                )

                async def on_goal(
                    execution: ExecutionContext,
                    goal: compute_pb2.ComputeGoal,
                ) -> None:
                    scenario = next(item for item in scenarios.values() if item.steps == goal.steps)
                    execution.blackboard.set_shared("scenario", scenario.mode)
                    execution.blackboard.set_shared(
                        "header",
                        task_pb2.TaskHeader(task_id=TASK_ID),
                    )
                    execution.blackboard.set_shared("device_id", scenario.device_id)
                    execution.blackboard.set_shared(
                        "target",
                        _position(scenario.target_x[0]),
                    )
                    execution.blackboard.set_shared("expected_legs", 1)
                    execution.blackboard.set_shared("feedback_done", -1)
                    await _wait_runtime_endpoints(execution)
                    if scenario.mode == "ok":
                        await execution.load_behavior_tree(ok_xml)
                        return
                    plan = NodePlan(
                        "Sequence",
                        children=(
                            NodePlan(
                                "GetLimits",
                                inputs={
                                    "device_id": ReferenceBinding(
                                        "device_id",
                                        shared=True,
                                    )
                                },
                                outputs={"response": OutputBinding("limits")},
                            ),
                            NodePlan(
                                "ParallelAll",
                                children=(
                                    NodePlan(
                                        "WithResource",
                                        inputs={
                                            "header": ReferenceBinding(
                                                "header",
                                                shared=True,
                                            ),
                                            "resource_id": ReferenceBinding(
                                                "device_id",
                                                shared=True,
                                            ),
                                        },
                                        children=(NodePlan("HangingCleanup"),),
                                    ),
                                    NodePlan("AlwaysSuccess"),
                                ),
                            ),
                        ),
                    )
                    execution.create_engine(server.node_registry.make_tree_factory(plan))

                async def on_completion(
                    execution: ExecutionContext,
                    disposition: CompletionDisposition,
                ) -> compute_pb2.ComputeResult:
                    return await _map_completion(execution, disposition, snapshots)

                server = BtActionServer(
                    server_node,
                    COMPUTE_SPEC,
                    JOINT_ROOT_UID,
                    on_goal,
                    on_completion,
                    max_concurrent_goals=3,
                    max_goals=8,
                    tick_period_ms=5,
                    cleanup_timeout_s=0.5,
                    result_timeout=30.0,
                    node_registry=local,
                    bt_plugins=["device", "resource"],
                    dependencies={RESOURCE_SITE_ID_DEPENDENCY: SITE_ID},
                )
                async with server, Node("phase3-cleanup-client", client_session) as client_node:
                    client: ComputeClient = client_node.create_action_client(
                        JOINT_ROOT_UID,
                        COMPUTE_SPEC,
                    )
                    await _wait_until(lambda: client.is_matching, label="cleanup root readiness")
                    fail_handle = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=1),
                        timeout=2.0,
                    )
                    assert fail_handle.accepted
                    await asyncio.wait_for(cleanup_started.wait(), timeout=3.0)
                    parent_claim = services.store.acquire_requests[0]
                    assert parent_claim.resource.resource_id == "UAV-CLEANUP-A"

                    ok_handle = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=2),
                        timeout=2.0,
                    )
                    assert ok_handle.accepted
                    ok_outcome = await ok_handle.result(timeout=5.0)
                    assert ok_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert ok_outcome.result == compute_pb2.ComputeResult(done=1)
                    assert len(recorder.navigations) == 1
                    assert recorder.navigations[0].goal.device_id == "UAV-CLEANUP-B"
                    assert server.goal_status(fail_handle.goal_id) not in {
                        action_pb2.GOAL_STATUS_ABORTED,
                        action_pb2.GOAL_STATUS_SUCCEEDED,
                        action_pb2.GOAL_STATUS_CANCELED,
                    }
                    active = services.store.active_snapshot()
                    assert active == frozenset(
                        {
                            ActiveSnapshot(
                                site_id=SITE_ID,
                                resource_id=parent_claim.resource.resource_id,
                                owner_task_id=TASK_ID,
                                claim_ids=frozenset({parent_claim.claim_id}),
                            )
                        }
                    )

                    fail_outcome = await fail_handle.result(timeout=5.0)
                    assert fail_outcome.status == action_pb2.GOAL_STATUS_ABORTED
                    assert "RESOURCE_CLEANUP_UNRESOLVED" in fail_outcome.reason
                    assert parent_claim.claim_id in fail_outcome.reason
                    second_fail = await fail_handle.result(timeout=2.0)
                    assert second_fail.status == fail_outcome.status
                    assert second_fail.reason == fail_outcome.reason
                    late_cancel = await fail_handle.cancel(timeout=2.0)
                    assert late_cancel.decision == action_pb2.CANCEL_DECISION_DENIED
                    assert late_cancel.reason == "GOAL_TERMINAL"
                    third_fail = await fail_handle.result(timeout=2.0)
                    assert third_fail.status == fail_outcome.status
                    assert third_fail.reason == fail_outcome.reason
                    second_ok = await ok_handle.result(timeout=2.0)
                    assert second_ok.status == ok_outcome.status
                    assert second_ok.reason == ok_outcome.reason
                    assert len(snapshots) == 1
                    assert snapshots[ok_handle.goal_id].disposition is (
                        CompletionDisposition.SUCCEEDED
                    )
                    assert len(services.store.release_requests) == 2
                    assert all(
                        claim.resource.resource_id == "UAV-CLEANUP-B"
                        for claim in services.store.release_requests
                    )

            assert services.store.active_snapshot() == frozenset(
                {
                    ActiveSnapshot(
                        site_id=SITE_ID,
                        resource_id=parent_claim.resource.resource_id,
                        owner_task_id=TASK_ID,
                        claim_ids=frozenset({parent_claim.claim_id}),
                    )
                }
            )
            # Fixture cleanup only: product behavior must retain the unresolved Claim.
            services.store.release(parent_claim)
            assert services.store.active_snapshot() == frozenset()
        finally:
            if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                client_session.close()  # pyright: ignore[reportUnknownMemberType]
            if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
                server_session.close()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_result_waiter_63_64_65_boundaries_preserve_other_goals(
    isolated_router: RouterEndpoint,
) -> None:
    """A2-3-19/R3: both endpoint counts are explicit and another Goal stays observable."""
    entered = asyncio.Event()
    release = asyncio.Event()
    completion_counts: Counter[int] = Counter()
    server_session = await open_session(client_session_config(isolated_router.endpoint))
    client_session = await open_session(client_session_config(isolated_router.endpoint))
    try:
        async with Node("phase3-r3-server", server_session) as server_node:
            local = NodeRegistry()
            local.register(
                NodeSpec(
                    "HoldForResultWaiters",
                    NodeCategory.ACTION,
                    lambda build: _HoldForResultWaiters(
                        build,
                        entered=entered,
                        release=release,
                    ),
                )
            )
            local.register(
                NodeSpec(
                    "InstantSuccess",
                    NodeCategory.ACTION,
                    lambda build: Success(name=build.spec.node_id),
                )
            )

            async def on_goal(
                execution: ExecutionContext,
                goal: compute_pb2.ComputeGoal,
            ) -> None:
                execution.blackboard.set_shared("expected_done", goal.steps)
                plan = NodePlan("HoldForResultWaiters" if goal.steps == 1 else "InstantSuccess")
                execution.create_engine(server.node_registry.make_tree_factory(plan))

            async def on_completion(
                execution: ExecutionContext,
                disposition: CompletionDisposition,
            ) -> compute_pb2.ComputeResult:
                raw_done = execution.blackboard.get_shared("expected_done", 0)
                expected = raw_done if isinstance(raw_done, int) else 0
                completion_counts[expected] += 1
                return compute_pb2.ComputeResult(
                    done=expected if disposition is CompletionDisposition.SUCCEEDED else 0
                )

            server = BtActionServer(
                server_node,
                COMPUTE_SPEC,
                R3_ROOT_UID,
                on_goal,
                on_completion,
                max_concurrent_goals=3,
                max_goals=8,
                tick_period_ms=5,
                cleanup_timeout_s=1.0,
                result_timeout=30.0,
                node_registry=local,
                bt_plugins=[],
            )
            waiters: list[asyncio.Task[Outcome[compute_pb2.ComputeResult]]] = []
            try:
                async with server, Node("phase3-r3-client", client_session) as client_node:
                    client: ComputeClient = client_node.create_action_client(
                        R3_ROOT_UID,
                        COMPUTE_SPEC,
                    )
                    await _wait_until(lambda: client.is_matching, label="R3 root readiness")
                    handle_a = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=1),
                        timeout=2.0,
                    )
                    assert handle_a.accepted
                    await asyncio.wait_for(entered.wait(), timeout=2.0)

                    handle_b = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=2),
                        timeout=2.0,
                    )
                    assert handle_b.accepted
                    await _wait_until(
                        lambda: (
                            server.goal_status(handle_b.goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED
                        ),
                        label="second Goal terminal status",
                    )
                    outcome_b = await handle_b.result(timeout=2.0)
                    assert outcome_b.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert outcome_b.result == compute_pb2.ComputeResult(done=2)
                    assert client.active_route_count == 1

                    waiters = [
                        asyncio.create_task(handle_a.result(timeout=10.0)) for _index in range(63)
                    ]
                    await _wait_until(
                        lambda: server.result_waiter_count == 63 and client.active_call_count == 63,
                        label="63 active result waiters",
                    )
                    assert all(not waiter.done() for waiter in waiters)
                    assert client.active_route_count == 1

                    waiters.append(asyncio.create_task(handle_a.result(timeout=10.0)))
                    await _wait_until(
                        lambda: server.result_waiter_count == 64 and client.active_call_count == 64,
                        label="64 active result waiters",
                    )
                    assert server.result_waiter_capacity == 64
                    assert all(not waiter.done() for waiter in waiters)
                    assert client.active_route_count == 1

                    with pytest.raises(ActionServerError) as exhausted:
                        await handle_a.result(timeout=2.0)
                    assert exhausted.value.code == error_pb2.ERROR_CODE_BUSY
                    assert exhausted.value.reason == "RESULT_WAITERS_EXHAUSTED"
                    assert server.result_waiter_count == 64
                    assert client.active_call_count == 64
                    assert client.active_route_count == 1

                    repeated_b = await handle_b.result(timeout=2.0)
                    assert repeated_b.status == outcome_b.status
                    assert repeated_b.result == outcome_b.result
                    assert server.result_waiter_count == 64
                    assert client.active_call_count == 64

                    handle_c = await client.send_goal(
                        compute_pb2.ComputeGoal(steps=3),
                        timeout=2.0,
                    )
                    assert handle_c.accepted
                    await _wait_until(
                        lambda: (
                            server.goal_status(handle_c.goal_id) == action_pb2.GOAL_STATUS_SUCCEEDED
                        ),
                        label="third Goal terminal status",
                    )
                    outcome_c = await handle_c.result(timeout=2.0)
                    assert outcome_c.status == action_pb2.GOAL_STATUS_SUCCEEDED
                    assert outcome_c.result == compute_pb2.ComputeResult(done=3)
                    assert server.result_waiter_count == 64
                    assert client.active_call_count == 64
                    assert client.active_route_count == 1

                    release.set()
                    completed = await asyncio.wait_for(asyncio.gather(*waiters), timeout=10.0)
                    assert len(completed) == 64
                    assert all(
                        outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
                        and outcome.result == compute_pb2.ComputeResult(done=1)
                        for outcome in completed
                    )
                    await _wait_until(
                        lambda: (
                            server.result_waiter_count == 0
                            and client.active_call_count == 0
                            and client.active_route_count == 0
                        ),
                        label="waiter and client route cleanup",
                    )
                    assert dict(completion_counts) == {1: 1, 2: 1, 3: 1}
                    assert server.unfinished_goal_count == 0
            finally:
                release.set()
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                if waiters:
                    await asyncio.gather(*waiters, return_exceptions=True)
    finally:
        if not client_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            client_session.close()  # pyright: ignore[reportUnknownMemberType]
        if not server_session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            server_session.close()  # pyright: ignore[reportUnknownMemberType]
