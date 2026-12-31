"""PlatformClient entity counts, event relay, ownership, and rollback tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

import web_gateway.platform_client as platform_client_module
from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from tests.support.web_gateway_fakes import (
    FakeClient,
    FakeNode,
    FakeSession,
    make_device_info,
    make_device_state,
    make_task_summary,
)
from web_gateway.config import GatewayConfig, parse_gateway_config
from web_gateway.models import DeviceStateEvent, TaskStateEvent
from web_gateway.platform_client import PlatformClient

ROOT = Path(__file__).resolve().parents[4]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _config() -> GatewayConfig:
    return parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": "tcp/127.0.0.1:17447"},
            "frames_file": "configs/frames.yaml",
            "device_queries": {
                "max_concurrency": 8,
                "single_timeout_ms": 500,
                "total_timeout_ms": 2000,
            },
            "websocket": {"queue_capacity": 128},
        },
        base_dir=ROOT,
    )


async def test_platform_client_creates_fixed_entities_and_relays_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: exactly 8 clients, 2 subscriptions, 0 ActionClients, no history."""
    session = FakeSession()
    node = FakeNode("unused", session)
    monkeypatch.setattr(
        platform_client_module,
        "Node",
        _node_factory(node),
    )
    relayed: list[DeviceStateEvent | TaskStateEvent] = []
    platform = await PlatformClient.start(
        _config(),
        session=cast(Any, session),
        event_consumer=relayed.append,
    )

    expected_client_uids = (
        DEVICE_CATALOG_SERVICE_BINDINGS.list.uid,
        DEVICE_CATALOG_SERVICE_BINDINGS.get.uid,
        RESOURCE_SERVICE_BINDINGS.get.uid,
        TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
        TASK_CONTROL_SERVICE_BINDINGS.get.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list.uid,
        TASK_CONTROL_SERVICE_BINDINGS.cancel.uid,
        TASK_CONTROL_SERVICE_BINDINGS.list_types.uid,
    )
    assert platform.client_uids == expected_client_uids
    assert platform.subscription_uids == ("devices/state", "tasks/state")
    assert [client.uid for client in node.clients] == list(expected_client_uids)
    assert [subscription.uid for subscription in node.subscriptions] == [
        "devices/state",
        "tasks/state",
    ]
    assert node.subscriptions[0].message_type is device_pb2.DeviceState
    assert node.subscriptions[1].message_type is task_pb2.TaskSummary
    assert node.action_client_count == 0

    state = make_device_state("UAV-001", connected=False, with_orientation=False)
    node.subscriptions[0].callback(state)
    summary = make_task_summary(revision=9007199254740993)
    node.subscriptions[1].callback(summary)
    assert len(relayed) == 2
    assert isinstance(relayed[0], DeviceStateEvent)
    assert relayed[0].data.device_id == "UAV-001"
    assert relayed[0].data.connected is False
    assert relayed[0].data.pose is not None
    assert relayed[0].data.pose.orientation is None
    assert isinstance(relayed[1], TaskStateEvent)
    assert relayed[1].data.revision == "9007199254740993"
    assert relayed[1].data.status == "RUNNING"

    bad_state = device_pb2.DeviceState(device_id="BAD-001", connected=True)
    bad_state.pose.SetInParent()
    node.subscriptions[0].callback(bad_state)
    node.subscriptions[1].callback(make_task_summary(status=task_pb2.TASK_STATUS_UNSPECIFIED))
    assert len(relayed) == 2

    await platform.close()
    assert platform.is_closed
    assert node.closed
    assert node.close_count == 1
    assert not session.closed
    assert node.events[node.events.index("node.close") :] == [
        "node.close",
        "subscription.close:tasks/state",
        "subscription.close:devices/state",
        "client.close:tasks/list_types",
        "client.close:tasks/cancel",
        "client.close:tasks/list",
        "client.close:tasks/get",
        "client.close:tasks/submit",
        "client.close:resources/get",
        "client.close:devices/get",
        "client.close:devices/list",
    ]
    node.subscriptions[0].callback(state)
    assert len(relayed) == 2
    await platform.close()
    assert node.close_count == 1


@pytest.mark.parametrize("failure_kind", ["client", "subscription"])
async def test_platform_client_partial_start_rolls_back_in_reverse_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    """P6-02: startup failure closes created entities and an owned Session."""
    events: list[str] = []
    session = FakeSession(events=events)
    node = FakeNode(
        "unused",
        session,
        events=events,
        fail_on_client_uid="devices/get" if failure_kind == "client" else None,
        fail_on_subscription_uid="tasks/state" if failure_kind == "subscription" else None,
    )
    monkeypatch.setattr(
        platform_client_module,
        "Node",
        _node_factory(node),
    )

    async def fake_open_session(_config: object) -> FakeSession:
        return session

    monkeypatch.setattr(platform_client_module, "open_session", fake_open_session)
    with pytest.raises(RuntimeError, match="injected"):
        await PlatformClient.start(_config())

    assert node.closed
    assert node.close_count == 1
    assert session.closed
    assert session.close_count == 1
    assert node.action_client_count == 0
    assert events.index("node.close") < events.index("session.close")
    if failure_kind == "client":
        assert [client.uid for client in node.clients] == ["devices/list"]
        assert node.subscriptions == []
    else:
        assert len(node.clients) == 8
        assert [subscription.uid for subscription in node.subscriptions] == ["devices/state"]
        assert node.subscriptions[0].closed


async def test_platform_client_closes_owned_session_after_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: an owned Session closes only after the Node and its entities."""
    events: list[str] = []
    session = FakeSession(events=events)
    node = FakeNode("unused", session, events=events)
    monkeypatch.setattr(
        platform_client_module,
        "Node",
        _node_factory(node),
    )

    async def fake_open_session(_config: object) -> FakeSession:
        return session

    monkeypatch.setattr(platform_client_module, "open_session", fake_open_session)
    platform = await PlatformClient.start(_config())
    await platform.close()
    assert session.close_count == 1
    assert events.index("node.close") < events.index("session.close")


async def test_platform_client_builds_typed_read_requests_and_drops_unhandled_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: read wrappers send exact requests; live events have no hidden cache."""
    session = FakeSession()
    node = FakeNode("unused", session)
    monkeypatch.setattr(platform_client_module, "Node", _node_factory(node))

    platform = await PlatformClient.start(_config(), session=cast(Any, session))
    list_reply = device_pb2.ListDevicesReply(devices=[make_device_info("UAV-001")])
    get_reply = device_pb2.GetDeviceReply(
        device=device_pb2.DeviceRecord(info=make_device_info("UAV-001"))
    )
    resource_reply = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
    _client(node, "devices/list").call_result = list_reply
    _client(node, "devices/get").call_result = get_reply
    _client(node, "resources/get").call_result = resource_reply

    node.subscriptions[0].callback(make_device_state("UAV-001"))
    node.subscriptions[1].callback(make_task_summary())

    assert await platform.list_devices(timeout=0.25) == list_reply
    assert await platform.get_device("UAV-001", timeout=0.5) == get_reply
    resource_key = resource_pb2.ResourceKey(site_id="site-a", resource_id="UAV-001")
    assert await platform.get_resource(resource_key, timeout=0.75) == resource_reply

    list_request, list_timeout = _client(node, "devices/list").call_requests[0]
    assert isinstance(list_request, device_pb2.ListDevicesRequest)
    assert list_timeout == 0.25
    get_request, get_timeout = _client(node, "devices/get").call_requests[0]
    assert isinstance(get_request, device_pb2.GetDeviceRequest)
    assert get_request.device_id == "UAV-001"
    assert get_timeout == 0.5
    resource_request, resource_timeout = _client(node, "resources/get").call_requests[0]
    assert isinstance(resource_request, resource_pb2.GetRequest)
    assert resource_request.WhichOneof("target") == "resource"
    assert resource_request.resource.site_id == "site-a"
    assert resource_request.resource.resource_id == "UAV-001"
    assert resource_timeout == 0.75

    await platform.close()
    node.subscriptions[1].callback(make_task_summary())


async def test_platform_client_builds_task_requests_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03: all five task wrappers delegate exact requests with explicit timeouts."""
    session = FakeSession()
    node = FakeNode("unused", session)
    monkeypatch.setattr(platform_client_module, "Node", _node_factory(node))

    platform = await PlatformClient.start(_config(), session=cast(Any, session))
    list_types_reply = task_control_pb2.ListTaskTypesResponse()
    submit_reply = task_control_pb2.SubmitTaskResponse()
    get_reply = task_control_pb2.GetTaskResponse()
    list_reply = task_control_pb2.ListTasksResponse()
    cancel_reply = task_control_pb2.CancelTaskResponse()
    _client(node, "tasks/list_types").call_result = list_types_reply
    _client(node, "tasks/submit").call_result = submit_reply
    _client(node, "tasks/get").call_result = get_reply
    _client(node, "tasks/list").call_result = list_reply
    _client(node, "tasks/cancel").call_result = cancel_reply

    submit_request = task_control_pb2.SubmitTaskRequest(
        request_id="f4a82459-82ec-49ee-80ca-3ccf7fa98e2e",
        task_type="move_to",
    )
    get_request = task_control_pb2.GetTaskRequest(task_id="task-1", refresh_result=True)
    list_request = task_control_pb2.ListTasksRequest(limit=3, task_type="move_to")
    list_request.status = task_pb2.TASK_STATUS_RUNNING
    cancel_request = task_control_pb2.CancelTaskRequest(task_id="task-1")

    assert await platform.list_task_types(timeout=0.1) == list_types_reply
    assert await platform.submit_task(submit_request, timeout=0.2) == submit_reply
    assert await platform.get_task(get_request, timeout=0.3) == get_reply
    assert await platform.list_tasks(list_request, timeout=0.4) == list_reply
    assert await platform.cancel_task(cancel_request, timeout=0.5) == cancel_reply

    assert _client(node, "tasks/list_types").call_requests == [
        (task_control_pb2.ListTaskTypesRequest(), 0.1)
    ]
    assert _client(node, "tasks/submit").call_requests == [(submit_request, 0.2)]
    assert _client(node, "tasks/get").call_requests == [(get_request, 0.3)]
    assert _client(node, "tasks/list").call_requests == [(list_request, 0.4)]
    assert _client(node, "tasks/cancel").call_requests == [(cancel_request, 0.5)]
    assert len(node.clients) == 8
    assert node.action_client_count == 0

    await platform.close()


async def test_platform_client_closes_owned_session_when_node_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: Session created by PlatformClient is closed if Node construction fails."""
    session = FakeSession()

    async def fake_open_session(_config: object) -> FakeSession:
        return session

    def fail_node(_name: str, _active_session: object) -> object:
        raise RuntimeError("node creation failed")

    monkeypatch.setattr(platform_client_module, "open_session", fake_open_session)
    monkeypatch.setattr(platform_client_module, "Node", fail_node)
    with pytest.raises(RuntimeError, match="node creation failed"):
        await PlatformClient.start(_config())
    assert session.closed
    assert session.close_count == 1


def _client(node: FakeNode, uid: str) -> FakeClient:
    for client in node.clients:
        if client.uid == uid:
            return client
    raise AssertionError(f"missing fake client {uid}")


def _bind_node(node: FakeNode, name: str, active_session: object) -> FakeNode:
    node.name = name
    node.session = active_session
    return node


def _node_factory(node: FakeNode) -> Callable[[str, object], FakeNode]:
    def create(name: str, active_session: object) -> FakeNode:
        return _bind_node(node, name, active_session)

    return create
