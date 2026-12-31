"""Phase 7 A7-08 shutdown and A7-09 actual-role ACL integration tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, suppress
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
import zenoh

import mock_adapter.adapter as mock_adapter_module
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.common.v1 import task_pb2 as common_task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform.examples.v1 import compute_pb2, ping_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceClient,
    ServiceRejectedError,
    ServiceSpec,
    action_endpoints,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from device_manager import DeviceManagerRuntime, load_device_manager_config
from mock_adapter import DiscoveryAnnouncement, MockDiscovery, MockInstance
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime
from task_control import TaskControlConfig, TaskControlServer, TaskRegistry
from tests.integration.phase7.observations import RunObservations, TaskControlObservations
from tests.integration.phase7.site_driver import (
    SiteFactory,
    advance_device,
    device_command,
    mapping,
    move_payload,
    read_json,
    require_report,
    response_object,
    start_task,
    submit_payload,
    task_id,
    task_summary,
    wait_file,
    wait_resource,
    wait_task_status,
)
from tests.support.phase6_site import DEVICE_MANAGER_CONFIG
from tests.support.router import RouterEndpoint, start_isolated_router_with_config
from tests.support.task_control_scenarios import (
    STAGE_TC_CLOSED,
    STAGE_TC_STOP_ACCEPTING,
    TAG_RESULT_TIMEOUT_RUNNING,
    TAG_SUBMIT_UNKNOWN,
    reach_file,
    speed_for_tag,
)
from tests.support.tls_router import (
    CONTAINER_CERT_DIR,
    TlsMaterial,
    generate_tls_material,
    render_tls_router_config,
)

pytestmark = pytest.mark.integration

SITE_ID = "phase7-acl-site"
NAVIGATE_UID = "navigation/navigate"
NAVIGATE = action_endpoints(NAVIGATE_UID)
TEST_UID = "test/a7-09/restricted"
ROLES = (
    "gateway",
    "task-control",
    "device-manager",
    "resource-manager",
    "restricted",
    "test-provider",
)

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

_PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    _PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
SERVICE_ATTACHMENT_PREFIX = b"command-platform.service.v1:"


def _access_control() -> dict[str, object]:
    """Build isolated default-deny ACL for actual service, action, and event roles."""
    res = RESOURCE_SERVICE_BINDINGS
    dev = DEVICE_CATALOG_SERVICE_BINDINGS
    tasks = TASK_CONTROL_SERVICE_BINDINGS
    rules: list[dict[str, object]] = []
    policy_rules: dict[str, list[str]] = {role: [] for role in ROLES}

    def allow(
        rule_id: str,
        subjects: tuple[str, ...],
        flows: tuple[str, ...],
        messages: tuple[str, ...],
        uids: tuple[str, ...],
    ) -> None:
        rules.append(
            {
                "id": rule_id,
                "permission": "allow",
                "flows": list(flows),
                "messages": list(messages),
                "key_exprs": list(uids),
            }
        )
        for subject in subjects:
            policy_rules[subject].append(rule_id)

    def allow_service(prefix: str, uid: str, server: str, clients: tuple[str, ...]) -> None:
        allow(f"{prefix}_query_in", clients, ("ingress",), ("query",), (uid,))
        allow(f"{prefix}_declare_in", (server,), ("ingress",), ("declare_queryable",), (uid,))
        allow(f"{prefix}_declare_out", clients, ("egress",), ("declare_queryable",), (uid,))
        allow(f"{prefix}_query_out", (server,), ("egress",), ("query",), (uid,))
        allow(f"{prefix}_reply_in", (server,), ("ingress",), ("reply",), (uid,))
        allow(f"{prefix}_reply_out", clients, ("egress",), ("reply",), (uid,))

    def allow_live(prefix: str, uid: str, publisher: str, subscribers: tuple[str, ...]) -> None:
        allow(f"{prefix}_sub_in", subscribers, ("ingress",), ("declare_subscriber",), (uid,))
        allow(f"{prefix}_sub_out", (publisher,), ("egress",), ("declare_subscriber",), (uid,))
        allow(f"{prefix}_put_in", (publisher,), ("ingress",), ("put",), (uid,))
        allow(f"{prefix}_put_out", subscribers, ("egress",), ("put",), (uid,))

    allow_service("res_acquire", res.acquire.uid, "resource-manager", ("device-manager",))
    allow_service("res_release", res.release.uid, "resource-manager", ("device-manager",))
    allow_service("res_withdraw", res.withdraw.uid, "resource-manager", ("device-manager",))
    allow_service(
        "res_get",
        res.get.uid,
        "resource-manager",
        ("gateway", "device-manager"),
    )
    allow_service("res_get_claim", res.get_claim.uid, "resource-manager", ("device-manager",))
    allow_service("dev_list", dev.list.uid, "device-manager", ("gateway",))
    allow_service("dev_get", dev.get.uid, "device-manager", ("gateway",))
    allow_service("task_submit", tasks.submit.uid, "task-control", ("gateway",))
    allow_service("task_get", tasks.get.uid, "task-control", ("gateway",))
    allow_service("task_list", tasks.list.uid, "task-control", ("gateway",))
    allow_service("task_cancel", tasks.cancel.uid, "task-control", ("gateway",))
    allow_service("task_list_types", tasks.list_types.uid, "task-control", ("gateway",))
    allow_service("action_submit", NAVIGATE.submit, "device-manager", ("task-control",))
    allow_service("action_cancel", NAVIGATE.cancel, "device-manager", ("task-control",))
    allow_service(
        "action_get_result",
        NAVIGATE.get_result,
        "device-manager",
        ("task-control",),
    )
    allow_service("probe", TEST_UID, "test-provider", ("restricted",))
    allow_live("device_state", dev.state_uid, "device-manager", ("gateway",))
    allow_live("task_state", tasks.state_uid, "task-control", ("gateway",))
    allow_live("action_feedback", NAVIGATE.feedback, "device-manager", ("task-control",))
    allow_live("action_status", NAVIGATE.status, "device-manager", ("task-control",))
    return {
        "enabled": True,
        "default_permission": "deny",
        "rules": rules,
        "subjects": [{"id": role, "cert_common_names": [role]} for role in ROLES],
        "policies": [
            {
                "id": f"policy_{role}",
                "subjects": [role],
                "rules": policy_rules[role],
            }
            for role in ROLES
            if policy_rules[role]
        ],
    }


def _render_config(
    *,
    listen_endpoint: str,
    ca_certificate: str,
    server_certificate: str,
    server_private_key: str,
) -> str:
    return render_tls_router_config(
        listen_endpoint=listen_endpoint,
        ca_certificate=ca_certificate,
        server_certificate=server_certificate,
        server_private_key=server_private_key,
        access_control=_access_control(),
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


def _close_session(session: zenoh.Session) -> None:
    session.close()  # pyright: ignore[reportUnknownMemberType]


async def _open_role_node(
    stack: AsyncExitStack,
    material: TlsMaterial,
    endpoint: str,
    role: str,
    *,
    name: str | None = None,
) -> Node:
    session = await open_session(material.client_config(endpoint, role))
    stack.callback(_close_session, session)
    return await stack.enter_async_context(Node(name or f"a709-{role}", session))


def _uav_announcement(observed_at: float) -> DiscoveryAnnouncement:
    pose = geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id="map2", x=10.0, y=5.0, z=0.0)
        )
    )
    return DiscoveryAnnouncement(
        group="site",
        device_id="UAV-001",
        name="Mock UAV",
        device_type="uav",
        connected=True,
        observed_at=observed_at,
        pose=pose,
        battery_percent=90.0,
    )


def _claim(
    *, resource_id: str = "UAV-001", task_id: str, claim_id: str, site_id: str = SITE_ID
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=site_id, resource_id=resource_id),
        task_id=task_id,
        claim_id=claim_id,
    )


def _task_registry() -> TaskRegistry:
    return TaskRegistry.load(
        entry_points=(
            EntryPoint(
                name="move_to",
                value="builtin_tasks.move_to:MoveToTask",
                group="command_platform.tasks",
            ),
        )
    )


def _submit_request(task_id: str) -> task_control_pb2.SubmitTaskRequest:
    del task_id
    params = move_to_pb2.MoveToParams(device_id="UAV-001", speed_mps=2.0)
    params.target.local.frame_id = "map2"
    params.target.local.x = 10.2
    params.target.local.y = 5.0
    params.target.local.z = 0.0
    request = task_control_pb2.SubmitTaskRequest(
        request_id=str(uuid4()),
        task_type="move_to",
    )
    request.params.Pack(params)
    return request


async def _raw_query(
    session: zenoh.Session,
    uid: str,
    *,
    payload: bytes,
    attachment: bytes | None = None,
    timeout: float = 0.4,
) -> list[bytes]:
    querier = session.declare_querier(
        uid,
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=timeout,
    )
    try:
        handler = querier.get(
            handler=zenoh.handlers.FifoChannel(16),
            payload=payload,
            attachment=attachment,
            cancellation_token=zenoh.CancellationToken(),  # pyright: ignore[reportArgumentType]
        )

        def read_replies() -> list[bytes]:
            replies: list[bytes] = []
            while True:
                try:
                    reply = handler.recv()
                except zenoh.ZError:
                    return replies
                sample = reply.ok
                if sample is not None:
                    replies.append(bytes(sample.payload))

        return await asyncio.to_thread(read_replies)
    except zenoh.ZError:
        return []
    finally:
        with suppress(zenoh.ZError):
            querier.undeclare()  # pyright: ignore[reportUnknownMemberType]


def _service_attachment(contract: str) -> bytes:
    return SERVICE_ATTACHMENT_PREFIX + contract.encode("utf-8")


async def _raw_publish(session: zenoh.Session, uid: str, payload: bytes) -> None:
    publisher: Any = None
    try:
        publisher = session.declare_publisher(uid)
        publisher.put(payload)  # pyright: ignore[reportUnknownMemberType]
    except zenoh.ZError:
        return
    finally:
        if publisher is not None:
            with suppress(zenoh.ZError):
                publisher.undeclare()  # pyright: ignore[reportUnknownMemberType]


async def _run_a709(
    router: RouterEndpoint,
    material: TlsMaterial,
    navigate_calls: list[tuple[str, str]],
) -> None:
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=60.0)
    async with AsyncExitStack() as stack:
        rm_session = await open_session(material.client_config(router.endpoint, "resource-manager"))
        stack.callback(_close_session, rm_session)
        rm_runtime = await ResourceManagerRuntime.start(
            ResourceManagerConfig(
                site_id=SITE_ID,
                retention_s=60.0,
                router_endpoint=router.endpoint,
            ),
            session=rm_session,
            store=store,
        )
        stack.push_async_callback(rm_runtime.close)

        dm_session = await open_session(material.client_config(router.endpoint, "device-manager"))
        stack.callback(_close_session, dm_session)
        dm_runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(DEVICE_MANAGER_CONFIG),
            session=dm_session,
            site_id=SITE_ID,
        )
        stack.push_async_callback(dm_runtime.close)
        discovery = cast(MockDiscovery, dm_runtime.manager.resources.get("discovery"))
        discovery.publish(_uav_announcement(1000.0))

        def device_ready() -> bool:
            raw_instance = dm_runtime.index.get("UAV-001")
            if raw_instance is None:
                return False
            instance = cast(MockInstance, raw_instance)
            return bool(instance.connected) and instance.session is not None

        await _wait_until(device_ready)

        tc_session = await open_session(material.client_config(router.endpoint, "task-control"))
        stack.callback(_close_session, tc_session)
        tc_runtime = await TaskControlServer.start(
            TaskControlConfig(
                max_tasks=16,
                result_timeout_s=60.0,
                router_endpoint=router.endpoint,
            ),
            session=tc_session,
            registry=_task_registry(),
        )
        stack.push_async_callback(tc_runtime.close)

        gateway = await _open_role_node(stack, material, router.endpoint, "gateway")
        gateway_forger = await _open_role_node(
            stack,
            material,
            router.endpoint,
            "gateway",
            name="a709-gateway-forger",
        )
        restricted = await _open_role_node(stack, material, router.endpoint, "restricted")
        dm_probe = await stack.enter_async_context(Node("a709-dm-probe", dm_session))

        res = RESOURCE_SERVICE_BINDINGS
        dev = DEVICE_CATALOG_SERVICE_BINDINGS
        tasks = TASK_CONTROL_SERVICE_BINDINGS
        gateway_devices: ServiceClient[
            device_pb2.ListDevicesRequest, device_pb2.ListDevicesReply
        ] = gateway.create_client(dev.list.uid, dev.list.spec)
        gateway_device: ServiceClient[device_pb2.GetDeviceRequest, device_pb2.GetDeviceReply] = (
            gateway.create_client(dev.get.uid, dev.get.spec)
        )
        gateway_resource: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            gateway.create_client(res.get.uid, res.get.spec)
        )
        gateway_submit: ServiceClient[
            task_control_pb2.SubmitTaskRequest,
            task_control_pb2.SubmitTaskResponse,
        ] = gateway.create_client(tasks.submit.uid, tasks.submit.spec)
        gateway_get: ServiceClient[
            task_control_pb2.GetTaskRequest, task_control_pb2.GetTaskResponse
        ] = gateway.create_client(tasks.get.uid, tasks.get.spec)
        gateway_list: ServiceClient[
            task_control_pb2.ListTasksRequest,
            task_control_pb2.ListTasksResponse,
        ] = gateway.create_client(tasks.list.uid, tasks.list.spec)
        gateway_task_types: ServiceClient[
            task_control_pb2.ListTaskTypesRequest,
            task_control_pb2.ListTaskTypesResponse,
        ] = gateway.create_client(tasks.list_types.uid, tasks.list_types.spec)
        dm_acquire: ServiceClient[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse] = (
            dm_probe.create_client(res.acquire.uid, res.acquire.spec)
        )
        dm_release: ServiceClient[resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse] = (
            dm_probe.create_client(res.release.uid, res.release.spec)
        )
        dm_claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            dm_probe.create_client(res.get_claim.uid, res.get_claim.spec)
        )
        await _wait_until(
            lambda: (
                gateway_devices.is_matching
                and gateway_device.is_matching
                and gateway_resource.is_matching
                and gateway_submit.is_matching
                and gateway_get.is_matching
                and gateway_list.is_matching
                and gateway_task_types.is_matching
                and dm_acquire.is_matching
                and dm_release.is_matching
                and dm_claim.is_matching
            )
        )

        device_events: list[tuple[str, float, float | None]] = []
        task_events: list[tuple[str, int]] = []
        event_ready = asyncio.Event()

        def record_device(message: device_pb2.DeviceState) -> None:
            local_x = (
                message.pose.position.local.x
                if message.HasField("pose") and message.pose.position.WhichOneof("value") == "local"
                else None
            )
            observed = (
                float(message.observed_at.seconds) + message.observed_at.nanos / 1_000_000_000.0
            )
            device_events.append((message.device_id, observed, local_x))
            if message.device_id == "UAV-001" and observed >= 1001.0:
                event_ready.set()

        gateway.create_subscription(dev.state_uid, device_pb2.DeviceState, record_device)
        gateway.create_subscription(
            tasks.state_uid,
            task_pb2.TaskSummary,
            lambda message: task_events.append((message.task_id, int(message.status))),
        )
        loop = asyncio.get_running_loop()
        observation_counter = [1000.0]

        def publish_next_observation() -> None:
            observation_counter[0] += 1.0
            discovery.publish(_uav_announcement(observation_counter[0]))

        deadline = loop.time() + 3.0
        while not event_ready.is_set():
            publish_next_observation()
            if loop.time() >= deadline:
                raise AssertionError("gateway did not receive authorized device state event")
            await asyncio.sleep(0.02)

        # Allowed Device Manager claim path: acquire, verify exact claim, release.
        probe_claim = _claim(
            task_id="a709-dm-probe",
            claim_id=str(uuid4()),
        )
        acquire_reply = await dm_acquire.call(
            resource_pb2.AcquireRequest(claim=probe_claim),
            timeout=2.0,
        )
        assert acquire_reply.status == resource_pb2.AcquireResponse.STATUS_GRANTED
        get_claim_reply = await dm_claim.call(
            resource_pb2.GetRequest(claim=probe_claim),
            timeout=2.0,
        )
        assert get_claim_reply.status == resource_pb2.GetResponse.STATUS_GRANTED
        release_reply = await dm_release.call(
            resource_pb2.ReleaseRequest(claim=probe_claim),
            timeout=2.0,
        )
        assert release_reply.status == resource_pb2.ReleaseResponse.STATUS_RELEASED

        # Allowed Gateway reads and task submission through the real service chain.
        listed = await gateway_devices.call(device_pb2.ListDevicesRequest(), timeout=2.0)
        assert [item.device_id for item in listed.devices] == ["UAV-001"]
        device_reply = await gateway_device.call(
            device_pb2.GetDeviceRequest(device_id="UAV-001"),
            timeout=2.0,
        )
        assert device_reply.WhichOneof("outcome") == "device"
        before_task_resource = await gateway_resource.call(
            resource_pb2.GetRequest(
                resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-001")
            ),
            timeout=2.0,
        )
        assert before_task_resource.status == resource_pb2.GetResponse.STATUS_FREE

        submitted = await gateway_submit.call(_submit_request("allowed"), timeout=2.0)
        task_id = submitted.task.summary.task_id
        terminal_status = 0
        for _attempt in range(50):
            fetched = await gateway_get.call(
                task_control_pb2.GetTaskRequest(task_id=task_id),
                timeout=2.0,
            )
            terminal_status = int(fetched.task.summary.status)
            if terminal_status in (4, 5, 6, 7):
                break
            await asyncio.sleep(0.1)
        assert terminal_status == int(task_pb2.TASK_STATUS_SUCCEEDED)
        listed_tasks = await gateway_list.call(
            task_control_pb2.ListTasksRequest(),
            timeout=2.0,
        )
        assert task_id in {item.task_id for item in listed_tasks.tasks}
        task_types = await gateway_task_types.call(
            task_control_pb2.ListTaskTypesRequest(),
            timeout=2.0,
        )
        assert "move_to" in {item.task_type for item in task_types.types}
        after_task_resource = await gateway_resource.call(
            resource_pb2.GetRequest(
                resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-001")
            ),
            timeout=2.0,
        )
        assert after_task_resource.status == resource_pb2.GetResponse.STATUS_FREE
        assert navigate_calls == [(task_id, "UAV-001")]
        assert any(
            event_task == task_id and event_status == int(task_pb2.TASK_STATUS_SUCCEEDED)
            for event_task, event_status in task_events
        )
        assert any(
            event_device == "UAV-001" and x is not None and abs(x - 10.2) < 1e-6
            for event_device, _observed, x in device_events
        )
        assert store.active_snapshot() == frozenset()

        state_before_denials = (store.active_snapshot(), store.recent_snapshot())
        entries_before_invalid = rm_runtime.handler_entries
        delivered_claim = _claim(task_id="a709-invalid", claim_id=str(uuid4()))
        with pytest.raises(ServiceRejectedError):
            await gateway_resource.call(
                resource_pb2.GetRequest(claim=delivered_claim),
                timeout=2.0,
            )
        with pytest.raises(ServiceRejectedError):
            await gateway_resource.call(
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(
                        site_id="other-site",
                        resource_id="UAV-001",
                    )
                ),
                timeout=2.0,
            )
        with pytest.raises(ServiceRejectedError):
            await dm_claim.call(
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(
                        site_id=SITE_ID,
                        resource_id="UAV-001",
                    )
                ),
                timeout=2.0,
            )
        with pytest.raises(ServiceRejectedError):
            await dm_claim.call(
                resource_pb2.GetRequest(
                    claim=_claim(
                        task_id="a709-cross-site",
                        claim_id=str(uuid4()),
                        site_id="other-site",
                    )
                ),
                timeout=2.0,
            )
        entries_after_invalid = rm_runtime.handler_entries
        assert entries_after_invalid[res.get.uid] == entries_before_invalid[res.get.uid] + 2
        assert (
            entries_after_invalid[res.get_claim.uid]
            == entries_before_invalid[res.get_claim.uid] + 2
        )
        assert (store.active_snapshot(), store.recent_snapshot()) == state_before_denials

        # Router-denied calls must not reach actual handlers or mutate state.
        entries_before_denied = rm_runtime.handler_entries
        denied_resource_payloads = (
            (
                res.get_claim.uid,
                res.get_claim.spec.contract,
                resource_pb2.GetRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.acquire.uid,
                res.acquire.spec.contract,
                resource_pb2.AcquireRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.release.uid,
                res.release.spec.contract,
                resource_pb2.ReleaseRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.withdraw.uid,
                res.withdraw.spec.contract,
                resource_pb2.WithdrawRequest(claim=delivered_claim).SerializeToString(),
            ),
        )
        for uid, contract, payload in denied_resource_payloads:
            assert (
                await _raw_query(
                    gateway.session,
                    uid,
                    payload=payload,
                    attachment=_service_attachment(contract),
                )
                == []
            )
        task_control_denied_resource_queries = (
            (
                res.get.uid,
                res.get.spec.contract,
                resource_pb2.GetRequest(resource=delivered_claim.resource).SerializeToString(),
            ),
            (
                res.get_claim.uid,
                res.get_claim.spec.contract,
                resource_pb2.GetRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.acquire.uid,
                res.acquire.spec.contract,
                resource_pb2.AcquireRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.release.uid,
                res.release.spec.contract,
                resource_pb2.ReleaseRequest(claim=delivered_claim).SerializeToString(),
            ),
            (
                res.withdraw.uid,
                res.withdraw.spec.contract,
                resource_pb2.WithdrawRequest(claim=delivered_claim).SerializeToString(),
            ),
        )
        for uid, contract, payload in task_control_denied_resource_queries:
            assert (
                await _raw_query(
                    tc_session,
                    uid,
                    payload=payload,
                    attachment=_service_attachment(contract),
                )
                == []
            )
        denied_goal = navigation_pb2.NavigateGoal(
            header=common_task_pb2.TaskHeader(task_id="a709-denied-action"),
            device_id="UAV-001",
            speed_mps=2.0,
        )
        denied_goal.target.local.frame_id = "map2"
        denied_goal.target.local.x = 10.3
        denied_goal.target.local.y = 5.0
        denied_goal.target.local.z = 0.0
        denied_submit = action_pb2.SubmitRequest(
            goal_id=str(uuid4()),
            contract=NAVIGATE_SPEC.contract,
            payload=denied_goal.SerializeToString(),
        ).SerializeToString()
        assert await _raw_query(gateway.session, NAVIGATE.submit, payload=denied_submit) == []
        assert await _raw_query(restricted.session, NAVIGATE.submit, payload=denied_submit) == []
        for uid, contract, payload in (
            (
                res.get.uid,
                res.get.spec.contract,
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-001")
                ).SerializeToString(),
            ),
            (
                dev.get.uid,
                dev.get.spec.contract,
                device_pb2.GetDeviceRequest(device_id="UAV-001").SerializeToString(),
            ),
            (
                tasks.get.uid,
                tasks.get.spec.contract,
                task_control_pb2.GetTaskRequest(task_id=task_id).SerializeToString(),
            ),
        ):
            assert (
                await _raw_query(
                    restricted.session,
                    uid,
                    payload=payload,
                    attachment=_service_attachment(contract),
                )
                == []
            )
        assert rm_runtime.handler_entries == entries_before_denied
        assert (store.active_snapshot(), store.recent_snapshot()) == state_before_denials
        assert navigate_calls == [(task_id, "UAV-001")]

        # Unauthorized reply providers cannot register under another role's UID.
        restricted_reply_calls = 0

        def restricted_reply(query: zenoh.Query) -> None:
            nonlocal restricted_reply_calls
            restricted_reply_calls += 1
            with suppress(zenoh.ZError):
                query.reply(query.key_expr, b"forged")  # pyright: ignore[reportUnknownMemberType]
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        restricted_queryable: zenoh.Queryable[object] | None = None
        try:
            restricted_queryable = cast(
                zenoh.Queryable[object],
                restricted.session.declare_queryable(
                    res.get.uid,
                    zenoh.handlers.Callback(restricted_reply, indirect=False),
                    complete=True,
                ),
            )
        except zenoh.ZError:
            restricted_queryable = None
        try:
            before_unauthorized_reply = rm_runtime.handler_entries
            summary = await gateway_resource.call(
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-001")
                ),
                timeout=2.0,
            )
            assert summary.status == resource_pb2.GetResponse.STATUS_FREE
            assert restricted_reply_calls == 0
            assert (
                rm_runtime.handler_entries[res.get.uid]
                == before_unauthorized_reply[res.get.uid] + 1
            )
        finally:
            if restricted_queryable is not None:
                with suppress(zenoh.ZError):
                    restricted_queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]

        fake_task_queryable_calls = 0

        def fake_task_reply(query: zenoh.Query) -> None:
            nonlocal fake_task_queryable_calls
            fake_task_queryable_calls += 1
            with suppress(zenoh.ZError):
                query.reply(query.key_expr, b"forged-task")  # pyright: ignore[reportUnknownMemberType]
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        fake_task_queryable: zenoh.Queryable[object] | None = None
        try:
            fake_task_queryable = cast(
                zenoh.Queryable[object],
                dm_session.declare_queryable(
                    tasks.get.uid,
                    zenoh.handlers.Callback(fake_task_reply, indirect=False),
                    complete=True,
                ),
            )
        except zenoh.ZError:
            fake_task_queryable = None
        try:
            real_task = await gateway_get.call(
                task_control_pb2.GetTaskRequest(task_id=task_id),
                timeout=2.0,
            )
            assert real_task.task.summary.task_id == task_id
            assert fake_task_queryable_calls == 0
        finally:
            if fake_task_queryable is not None:
                with suppress(zenoh.ZError):
                    fake_task_queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]

        # No client role may impersonate Task Control or Device Manager state authority.
        forged_gateway = task_pb2.TaskSummary(
            task_id="forged-by-gateway",
            status=task_pb2.TASK_STATUS_RUNNING,
        )
        forged_tc_device = device_pb2.DeviceState(
            device_id="forged-by-task-control",
            connected=True,
        )
        forged_dm_task = task_pb2.TaskSummary(
            task_id="forged-by-device-manager",
            status=task_pb2.TASK_STATUS_SUCCEEDED,
        )
        await _raw_publish(
            gateway_forger.session,
            tasks.state_uid,
            forged_gateway.SerializeToString(),
        )
        await _raw_publish(tc_session, dev.state_uid, forged_tc_device.SerializeToString())
        await _raw_publish(dm_session, tasks.state_uid, forged_dm_task.SerializeToString())
        await asyncio.sleep(0.25)
        assert "forged-by-gateway" not in {item[0] for item in task_events}
        assert "forged-by-device-manager" not in {item[0] for item in task_events}
        assert "forged-by-task-control" not in {item[0] for item in device_events}

        # Restricted identity is allowed only on the explicitly isolated probe endpoint.
        test_provider = await _open_role_node(
            stack,
            material,
            router.endpoint,
            "test-provider",
        )
        provider_calls = 0

        async def probe_handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
            nonlocal provider_calls
            provider_calls += 1
            return ping_pb2.PingReply(message=f"probe:{request.message}")

        test_provider.create_service(TEST_UID, PING_SPEC, probe_handler)
        restricted_probe: ServiceClient[ping_pb2.PingRequest, ping_pb2.PingReply] = (
            restricted.create_client(TEST_UID, PING_SPEC)
        )
        await _wait_until(lambda: restricted_probe.is_matching)
        reply = await restricted_probe.call(
            ping_pb2.PingRequest(message="allowed"),
            timeout=2.0,
        )
        assert reply.message == "probe:allowed"
        assert provider_calls == 1

        # No-certificate client remains blocked, and allowed reads still work afterwards.
        entries_before_no_cert = rm_runtime.handler_entries
        no_cert_config = material.client_config(router.endpoint, None)
        try:
            no_cert_session = await open_session(no_cert_config)
        except zenoh.ZError:
            no_cert_session = None
        if no_cert_session is not None:
            try:
                assert (
                    await _raw_query(
                        no_cert_session,
                        res.get.uid,
                        payload=resource_pb2.GetRequest(
                            resource=resource_pb2.ResourceKey(
                                site_id=SITE_ID,
                                resource_id="UAV-001",
                            )
                        ).SerializeToString(),
                        attachment=_service_attachment(res.get.spec.contract),
                    )
                    == []
                )
            finally:
                _close_session(no_cert_session)
        assert rm_runtime.handler_entries == entries_before_no_cert

        final_summary = await gateway_resource.call(
            resource_pb2.GetRequest(
                resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-001")
            ),
            timeout=2.0,
        )
        assert final_summary.status == resource_pb2.GetResponse.STATUS_FREE
        assert rm_runtime.handler_entries[res.get.uid] == entries_before_no_cert[res.get.uid] + 1


@pytest.mark.asyncio
async def test_a7_09_actual_roles_acl_handler_and_side_effect_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    navigate_calls: list[tuple[str, str]] = []

    class RecordingMockInstance(MockInstance):
        async def navigate(
            self,
            context: GoalContext[
                navigation_pb2.NavigateGoal,
                navigation_pb2.NavigateFeedback,
            ],
        ) -> Outcome[navigation_pb2.NavigateResult]:
            navigate_calls.append(
                (
                    context.goal.header.task_id,
                    context.goal.device_id,
                )
            )
            return await super().navigate(context)

    monkeypatch.setattr(mock_adapter_module, "MockInstance", RecordingMockInstance)
    material = generate_tls_material(tmp_path / "tls", client_roles=ROLES)

    def render_native(port: int) -> str:
        return _render_config(
            listen_endpoint=f"tls/127.0.0.1:{port}",
            ca_certificate=str(material.ca_certificate),
            server_certificate=str(material.server_certificate),
            server_private_key=str(material.server_private_key),
        )

    def render_compose() -> str:
        return _render_config(
            listen_endpoint="tls/0.0.0.0:7447",
            ca_certificate=f"{CONTAINER_CERT_DIR}/ca.pem",
            server_certificate=f"{CONTAINER_CERT_DIR}/server.pem",
            server_private_key=f"{CONTAINER_CERT_DIR}/server.key",
        )

    with start_isolated_router_with_config(
        render_native=render_native,
        render_compose=render_compose,
        client_endpoint=lambda port: f"tls/localhost:{port}",
        compose_volumes=((material.root, CONTAINER_CERT_DIR),),
    ) as router:
        await _run_a709(router, material, navigate_calls)


def _final_task_map(report: Mapping[str, object]) -> dict[str, dict[str, object]]:
    raw = report.get("final_tasks")
    assert isinstance(raw, list), "final_tasks must be a list"
    result: dict[str, dict[str, object]] = {}
    for index, item in enumerate(cast(list[object], raw)):
        task = mapping(item, label=f"final_tasks[{index}]")
        result[cast(str, task["task_id"])] = task
    return result


def _listed_task_ids(payload: Mapping[str, object]) -> set[str]:
    raw = payload.get("tasks")
    assert isinstance(raw, list), "tasks must be a list"
    return {cast(str, mapping(item, label="task")["task_id"]) for item in cast(list[object], raw)}


@pytest.mark.asyncio
async def test_a7_08_task_control_normal_close_drains_active_result_wait(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        task_control_result_timeout_s=60.0,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            payload = move_payload(
                request_id=str(uuid4()),
                speed_mps=speed_for_tag(TAG_RESULT_TIMEOUT_RUNNING),
                y=65.0,
            )
            task = task_id(await submit_payload(client, payload))
            await wait_file(site.control_dir / f"enqueued-{task}.json")
            await start_task(site, task)
            await wait_file(site.control_dir / f"result-call-{task}-1.json")
            await wait_task_status(
                client,
                task,
                status="RUNNING",
                reason="RESULT_TIMEOUT",
            )

            site.request_worker_shutdown("task-control")
            await wait_file(reach_file(site.control_dir, STAGE_TC_STOP_ACCEPTING, 0))
            assert site.worker_running("task-control")

            denied = await client.post(
                "/api/v1/tasks",
                json=move_payload(
                    request_id=str(uuid4()),
                    speed_mps=1.0,
                    y=60.0,
                ),
            )
            assert denied.status_code == 503, denied.text
            assert response_object(denied).get("code") == "SERVER_CLOSING"
            replay = await client.post("/api/v1/tasks", json=payload)
            assert replay.status_code == 202, replay.text
            assert task_id(response_object(replay)) == task

            fetched = await client.get(f"/api/v1/tasks/{task}")
            assert fetched.status_code == 200, fetched.text
            assert task_summary(response_object(fetched)).get("status") == "RUNNING"
            listed = await client.get("/api/v1/tasks")
            assert listed.status_code == 200, listed.text
            assert task in _listed_task_ids(response_object(listed))

            refresh = await client.post(f"/api/v1/tasks/{task}/refresh-result")
            assert refresh.status_code == 200, refresh.text
            assert task_summary(response_object(refresh)).get("status") == "RUNNING"
            await wait_file(site.control_dir / f"result-call-{task}-2.json")
            assert site.worker_running("task-control")

            await advance_device(site, 321.0)
            await wait_file(site.control_dir / f"finished-{task}.json")
            site.wait_worker_exit("task-control", timeout_s=30.0)
            await wait_resource(client, "UAV-001", status="FREE")

    task_control_report = require_report(site.task_control_report, "task control")
    task_control = TaskControlObservations.from_report(task_control_report)
    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    assert task_control_report["primary_error"] is None
    assert task_control_report["node_closed"] is True
    assert task_control_report["session_closed"] is True
    final = _final_task_map(task_control_report)[task]
    assert final["status"] == "SUCCEEDED"
    assert task_control.send_calls[task] == 1
    assert task_control.cancel_calls.get(task, 0) == 0
    command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    assert command.stop_confirmed is True
    observations.assert_claim_lifecycle(
        task_id=task,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    assert observations.stop_requests == ()
    task_control.assert_stopped()
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_08_unknown_task_allows_upper_close_but_active_goal_blocks_device_close(
    phase7_site: SiteFactory,
) -> None:
    with phase7_site(
        task_control_worker=True,
        device_faults=True,
    ) as site:
        async with httpx.AsyncClient(base_url=site.gateway_url, timeout=10.0) as client:
            payload = move_payload(
                request_id=str(uuid4()),
                speed_mps=speed_for_tag(TAG_SUBMIT_UNKNOWN),
                y=65.0,
            )
            task = task_id(await submit_payload(client, payload))
            await wait_file(site.control_dir / f"enqueued-{task}.json")
            await start_task(site, task)
            await wait_task_status(
                client,
                task,
                status="UNKNOWN",
                reason="SUBMISSION_UNKNOWN",
            )
            held = await client.get("/api/v1/devices/UAV-001")
            assert held.status_code == 200, held.text
            resource = mapping(
                response_object(held).get("resource"),
                label="device resource",
            )
            assert resource.get("status") == "OCCUPIED"
            assert resource.get("owner_task_id") == task
            assert resource.get("ref_count") == 1

            site.request_worker_shutdown("task-control")
            await wait_file(reach_file(site.control_dir, STAGE_TC_CLOSED, 0))
            site.wait_worker_exit("task-control", timeout_s=30.0)

            first = await device_command(
                site,
                {"op": "attempt-close"},
            )
            first_result = mapping(
                first.get("result"),
                label="first attempt-close result",
            )
            assert first_result == {
                "closed": False,
                "active_goals": {"navigation/navigate": 1},
                "error": "ActiveGoalsError",
            }
            assert site.worker_running("device-manager")
            still_held = await client.get("/api/v1/devices/UAV-001")
            assert still_held.status_code == 200, still_held.text
            assert (
                mapping(
                    response_object(still_held).get("resource"),
                    label="device resource after refused close",
                ).get("owner_task_id")
                == task
            )
            assert not (site.control_dir / f"stop-requested-{task}.json").exists()

            await advance_device(site, 406.0)
            await wait_file(site.control_dir / f"finished-{task}.json")
            await wait_resource(client, "UAV-001", status="FREE")
            second = await device_command(
                site,
                {"op": "attempt-close"},
            )
            second_result = mapping(
                second.get("result"),
                label="second attempt-close result",
            )
            assert second_result == {
                "closed": True,
                "active_goals": {},
                "error": None,
            }

    task_control_report = require_report(site.task_control_report, "task control")
    task_control = TaskControlObservations.from_report(task_control_report)
    final = _final_task_map(task_control_report)[task]
    assert final["status"] == "UNKNOWN"
    assert final["reason"] == "SUBMISSION_UNKNOWN"
    assert task_control.cancel_calls.get(task, 0) == 0
    task_control.assert_stopped()

    device_report = require_report(site.device_report, "device manager")
    assert device_report["close_attempts"] == [
        {
            "closed": False,
            "active_goals": {"navigation/navigate": 1},
            "error": "ActiveGoalsError",
        },
        {"closed": True, "active_goals": {}, "error": None},
    ]
    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=device_report,
    )
    command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    assert command.stop_confirmed is True
    observations.assert_claim_lifecycle(
        task_id=task,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    assert observations.stop_requests == ()
    observations.assert_clean_teardown()


@pytest.mark.asyncio
async def test_a7_08_browser_exit_keeps_remote_operation_running(
    phase7_site: SiteFactory,
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "a7-08-browser-exit.json"
    with phase7_site(
        task_control_worker=True,
        gateway_metrics=True,
    ) as site:
        site.run_browser_spec(
            "e2e-real/phase7-shutdown.spec.ts",
            report_path,
            grep="A7-08 browser exit",
        )

    report = read_json(report_path)
    assert report["scenario"] == "a7_08_browser_exit"
    task = cast(str, report["task_id"])
    assert report["websocket_active_after_close"] == 0
    assert report["open_sender_tasks_after_close"] == 0
    assert report["queued_frames_after_close"] == 0
    assert report["final_task_status"] == "SUCCEEDED"
    assert report["final_resource_status"] == "FREE"

    gateway = require_report(site.gateway_metrics, "gateway metrics")
    assert gateway["active_connections"] == 0
    assert gateway["open_sender_tasks"] == 0
    assert gateway["queued_frames"] == 0

    task_control = TaskControlObservations.from_report(
        require_report(site.task_control_report, "task control")
    )
    assert task_control.send_calls[task] == 1
    assert task_control.cancel_calls.get(task, 0) == 0
    task_control.assert_stopped()

    observations = RunObservations.from_reports(
        resource_report=require_report(site.resource_report, "resource manager"),
        device_report=require_report(site.device_report, "device manager"),
    )
    command = observations.assert_single_enqueue(task_id=task, device_id="UAV-001")
    assert command.status == "SUCCEEDED"
    observations.assert_claim_lifecycle(
        task_id=task,
        device_id="UAV-001",
        expected_claim_ids=(command.claim_id,),
    )
    assert observations.stop_requests == ()
    observations.assert_clean_teardown()
