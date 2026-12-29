"""Focused unit checks for Device Manager runtime routing guards."""

from __future__ import annotations

from typing import Any, cast

import pytest

from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActiveGoalsError, ServiceSpec
from command_platform_sdk.platform.contract.v1 import error_pb2
from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
    EventPublishError,
)
from device_manager import (
    DeviceIndex,
    DeviceManagerConfig,
    DeviceManagerRuntime,
    runtime,
)

pytestmark = pytest.mark.unit

GET_LIMITS_UID = "navigation/get_limits"
DIAGNOSTICS_UID = "mock/diagnostics"
GET_LIMITS_SPEC: ServiceSpec[
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
] = ServiceSpec(
    navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name["GetLimits"],
    navigation_pb2.GetLimitsRequest,
    navigation_pb2.GetLimitsReply,
)


class _Resources:
    def get(self, name: str) -> object:
        raise KeyError(name)


class _ActiveActionServer:
    def __init__(self) -> None:
        self.unfinished_goal_count = 1


class _NodeStub:
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class _ManagerStub:
    def __init__(self) -> None:
        self.stop_adapters_calls = 0
        self.close_resources_calls = 0

    async def stop_adapters(self) -> None:
        self.stop_adapters_calls += 1

    async def close_resources(self) -> None:
        self.close_resources_calls += 1


class _PendingExecutor:
    def __init__(self) -> None:
        self.pending_claims: frozenset[object] = frozenset()


@pytest.mark.asyncio
async def test_runtime_close_preserves_inflight_goals_before_stopping_adapters() -> None:
    """Active Action Goals reject close without stopping sessions or resource clients."""
    server = _ActiveActionServer()
    node = _NodeStub()
    manager = _ManagerStub()
    runtime_instance = DeviceManagerRuntime(
        config=DeviceManagerConfig(resources=(), adapters=()),
        session=cast(Any, object()),
        node=cast(Any, node),
        state_publisher=cast(Any, object()),
        index=cast(Any, object()),
        manager=cast(Any, manager),
        action_servers={"navigation/navigate": cast(Any, server)},
    )

    with pytest.raises(ActiveGoalsError) as error:
        await runtime_instance.close()
    assert error.value.active_goals == {"navigation/navigate": 1}
    assert not runtime_instance.is_closed
    assert manager.stop_adapters_calls == 0
    assert manager.close_resources_calls == 0
    assert node.close_calls == 0

    server.unfinished_goal_count = 0
    await runtime_instance.close()
    assert runtime_instance.is_closed
    assert manager.stop_adapters_calls == 1
    assert node.close_calls == 1
    assert manager.close_resources_calls == 1


@pytest.mark.asyncio
async def test_runtime_reports_pending_claims_and_goal_gate_stops_synchronously() -> None:
    """Formal control can inspect unresolved claims after disabling new Goal admission."""
    node = _NodeStub()
    manager = _ManagerStub()
    executor = _PendingExecutor()
    gate = runtime._GoalAdmissionGate()  # pyright: ignore[reportPrivateUsage]
    runtime_instance = DeviceManagerRuntime(
        config=DeviceManagerConfig(resources=(), adapters=()),
        session=cast(Any, object()),
        node=cast(Any, node),
        state_publisher=cast(Any, object()),
        index=cast(Any, object()),
        manager=cast(Any, manager),
        action_servers={},
        goal_gate=gate,
        action_executor=cast(Any, executor),
    )
    assert runtime_instance.accepting_goals is True
    executor.pending_claims = frozenset({object()})
    assert runtime_instance.pending_claim_count == 1
    runtime_instance.stop_accepting_goals()
    assert not runtime_instance.accepting_goals
    assert not runtime_instance.is_closed
    await runtime_instance.close()
    assert runtime_instance.is_closed
    assert manager.stop_adapters_calls == 1
    assert node.close_calls == 1
    assert manager.close_resources_calls == 1


@pytest.mark.asyncio
async def test_runtime_routing_guards_and_response_error_representation() -> None:
    """Routing rejects missing, offline, and unsupported targets and requires Error replies."""
    declarations = DeclarationTable()
    calls: list[str] = []

    async def handle_limits(
        instance: DeviceInstance,
        request: navigation_pb2.GetLimitsRequest,
    ) -> navigation_pb2.GetLimitsReply:
        calls.append(f"{instance.device_id}:{request.device_id}")
        return navigation_pb2.GetLimitsReply(
            limits=navigation_pb2.NavigationLimits(
                min_speed_mps=0.1,
                max_speed_mps=2.0,
            )
        )

    declarations.register_service(
        "fleet_a",
        GET_LIMITS_UID,
        GET_LIMITS_SPEC,
        handle_limits,
    )
    declarations.register_event(
        "fleet_a",
        DIAGNOSTICS_UID,
        navigation_pb2.GetLimitsRequest,
    )
    index = DeviceIndex(
        event_publisher=lambda _instance, _uid, _payload: None,
        state_publisher=lambda _instance, _state: None,
    )
    context = AdapterContext(
        config_name="fleet_a",
        resources=_Resources(),
        declarations=declarations,
        host=index,
    )
    adapter = DeviceAdapter(context, object())

    unobserved = DeviceInstance(adapter, "UAV-000")
    unsupported = DeviceInstance(
        adapter,
        "UAV-001",
        supported_services=(),
        supported_events=(),
    )
    supported = DeviceInstance(adapter, "UAV-002")
    for instance in (unobserved, unsupported, supported):

        def factory(target: DeviceInstance = instance) -> DeviceInstance:
            return target

        index.get_or_create_instance(
            adapter=adapter,
            device_id=instance.device_id,
            factory=factory,
        )

    no_snapshot = runtime._get_device(  # pyright: ignore[reportPrivateUsage]
        index,
        device_pb2.GetDeviceRequest(device_id="UAV-000"),
    )
    assert no_snapshot.WhichOneof("outcome") == "device"
    assert not no_snapshot.device.HasField("state")

    index.update_state(
        instance=unsupported,
        state=device_pb2.DeviceState(device_id="UAV-001", connected=True),
    )
    index.update_state(
        instance=supported,
        state=device_pb2.DeviceState(device_id="UAV-002", connected=False),
    )
    handler = runtime._plugin_service_handler(  # pyright: ignore[reportPrivateUsage]
        uid=GET_LIMITS_UID,
        response_type=navigation_pb2.GetLimitsReply,
        index=index,
        declarations=declarations,
    )

    blank = await handler(navigation_pb2.GetLimitsRequest())
    assert blank.WhichOneof("outcome") == "error"
    assert blank.error.reason == "DEVICE_NOT_FOUND"

    missing = await handler(navigation_pb2.GetLimitsRequest(device_id="missing"))
    assert missing.WhichOneof("outcome") == "error"
    assert missing.error.reason == "DEVICE_NOT_FOUND"

    offline = await handler(navigation_pb2.GetLimitsRequest(device_id="UAV-002"))
    assert offline.WhichOneof("outcome") == "error"
    assert offline.error.reason == "DEVICE_OFFLINE"

    index.update_state(
        instance=supported,
        state=device_pb2.DeviceState(device_id="UAV-002", connected=True),
    )
    success = await handler(navigation_pb2.GetLimitsRequest(device_id="UAV-002"))
    assert success.WhichOneof("outcome") == "limits"
    assert calls == ["UAV-002:UAV-002"]

    unsupported_reply = await handler(navigation_pb2.GetLimitsRequest(device_id="UAV-001"))
    assert unsupported_reply.WhichOneof("outcome") == "error"
    assert unsupported_reply.error.reason == "UNSUPPORTED_SERVICE"

    with pytest.raises(runtime._ServiceRoutingError):  # pyright: ignore[reportPrivateUsage]
        runtime._service_error_response(  # pyright: ignore[reportPrivateUsage]
            device_pb2.DeviceState,
            code=error_pb2.ERROR_CODE_UNAVAILABLE,
            reason="TEST",
            detail="cannot encode",
        )

    bindings = runtime._RuntimeBindings(  # pyright: ignore[reportPrivateUsage]
        declarations=declarations
    )
    with pytest.raises(EventPublishError, match="not authorized"):
        runtime._publish_plugin_event(  # pyright: ignore[reportPrivateUsage]
            bindings,
            unsupported,
            DIAGNOSTICS_UID,
            navigation_pb2.GetLimitsRequest(device_id="UAV-001"),
        )
    with pytest.raises(EventPublishError, match="no host publisher"):
        runtime._publish_plugin_event(  # pyright: ignore[reportPrivateUsage]
            bindings,
            supported,
            DIAGNOSTICS_UID,
            navigation_pb2.GetLimitsRequest(device_id="UAV-002"),
        )
