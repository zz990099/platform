"""Bounded device snapshot aggregation and error mapping tests."""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_runtime import MetricsRegistry
from command_platform_sdk import (
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.web_gateway_fakes import (
    FakeDevicePlatform,
    make_device_info,
    make_device_state,
)
from web_gateway.codec import MessageCodec
from web_gateway.config import DeviceQueryConfig
from web_gateway.devices import DeviceSnapshotService
from web_gateway.errors import GatewayHttpError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _service(
    platform: FakeDevicePlatform,
    *,
    site_id: str = "site-a",
    max_concurrency: int = 8,
    single_timeout_s: float = 0.5,
    total_timeout_s: float = 2.0,
    metrics: MetricsRegistry | None = None,
) -> DeviceSnapshotService:
    return DeviceSnapshotService(
        platform,
        MessageCodec(),
        site_id=site_id,
        config=DeviceQueryConfig(
            max_concurrency=max_concurrency,
            single_timeout_s=single_timeout_s,
            total_timeout_s=total_timeout_s,
        ),
        metrics=metrics,
    )


def _occupied(owner: str, count: int = 1) -> resource_pb2.GetResponse:
    response = resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_OCCUPIED)
    response.owner_task_id = owner
    response.ref_count = count
    return response


async def test_empty_directory_is_a_successful_empty_list() -> None:
    """W12: an empty successful directory is distinct from directory failure."""
    platform = FakeDevicePlatform()
    assert await _service(platform).list_devices() == []
    assert platform.calls == [("list", "")]


async def test_device_service_rejects_blank_site_id() -> None:
    """P6-02: resource summaries require a non-empty site scope."""
    with pytest.raises(ValueError, match="site_id"):
        DeviceSnapshotService(
            FakeDevicePlatform(),
            MessageCodec(),
            site_id=" ",
            config=DeviceQueryConfig(
                max_concurrency=1,
                single_timeout_s=0.1,
                total_timeout_s=0.2,
            ),
        )


async def test_resource_query_failure_updates_gateway_counter() -> None:
    """A local resource read failure is counted with the bounded resource operation label."""
    metrics = MetricsRegistry()
    info = make_device_info("UAV-001")
    platform = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": make_device_state("UAV-001")},
        resources={"UAV-001": ServiceTimeoutError(visible_replies=0)},
    )
    device = await _service(platform, metrics=metrics).get_device("UAV-001")
    assert device.resource.status == "UNKNOWN"
    assert (
        metrics.get(
            "command_platform_gateway_query_failures_total",
            labels={"operation": "resource"},
        )
        == 1.0
    )


async def test_three_devices_use_seven_queries_in_order_and_read_resource_branch() -> None:
    """P6-02: 1 list + 3 state + 3 resource calls preserve order and site scope."""
    infos = [
        make_device_info("ROBOT-001", name="robot"),
        make_device_info("UAV-001", name="uav", actions=["navigation/navigate"]),
        make_device_info("DOG-001", name="dog"),
    ]
    platform = FakeDevicePlatform(
        directory=infos,
        states={
            "ROBOT-001": make_device_state("ROBOT-001", frame_id="map1", x=10.0, y=10.0),
            "UAV-001": make_device_state("UAV-001", frame_id="map2", x=10.0, y=5.0),
            "DOG-001": make_device_state(
                "DOG-001",
                frame_id="map3",
                x=20.0,
                y=30.0,
                with_orientation=False,
            ),
        },
        resources={
            "ROBOT-001": _occupied("task-robot"),
            "UAV-001": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE),
            "DOG-001": _occupied("task-dog", 2),
        },
    )
    devices = await _service(platform).list_devices()

    assert [device.device_id for device in devices] == [
        "ROBOT-001",
        "UAV-001",
        "DOG-001",
    ]
    assert devices[0].resource.status == "OCCUPIED"
    assert devices[0].resource.owner_task_id == "task-robot"
    assert devices[1].resource.status == "FREE"
    assert devices[1].resource.owner_task_id is None
    assert devices[2].state is not None
    assert devices[2].state.pose is not None
    assert devices[2].state.pose.orientation is None

    assert len(platform.calls) == 7
    assert Counter(kind for kind, _device_id in platform.calls) == {
        "list": 1,
        "get": 3,
        "resource": 3,
    }
    assert len(platform.resource_requests) == 3
    for request in platform.resource_requests:
        assert request.WhichOneof("target") == "resource"
        assert request.resource.site_id == "site-a"
        assert request.resource.resource_id in {"ROBOT-001", "UAV-001", "DOG-001"}


async def test_partial_failures_preserve_every_device_and_attach_diagnostics() -> None:
    """W06/W12: state and resource failures degrade per item without clearing the list."""
    infos = [
        make_device_info("DEV-A", name="alpha"),
        make_device_info("DEV-B", name="bravo"),
        make_device_info("DEV-C", name="charlie"),
    ]
    platform = FakeDevicePlatform(
        directory=infos,
        states={
            "DEV-A": make_device_state("DEV-A"),
            "DEV-B": ServiceTimeoutError(visible_replies=0),
        },
        device_replies={
            "DEV-C": device_pb2.GetDeviceReply(
                error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_UNSPECIFIED,
                    reason="DEVICE_NOT_FOUND",
                    message="device disappeared",
                )
            )
        },
        resources={
            "DEV-A": ServiceUnavailableError(),
            "DEV-B": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED),
            "DEV-C": _occupied("task-c"),
        },
    )
    devices = await _service(platform).list_devices()

    assert [device.device_id for device in devices] == ["DEV-A", "DEV-B", "DEV-C"]
    assert devices[0].name == "alpha"
    assert devices[0].state is not None
    assert devices[0].resource.status == "UNKNOWN"
    assert devices[0].resource_error is not None
    assert devices[0].resource_error.code == "NO_MATCHING_SERVICE"

    assert devices[1].name == "bravo"
    assert devices[1].state is None
    assert devices[1].state_error is not None
    assert devices[1].state_error.code == "DEVICE_LOOKUP_TIMEOUT"
    assert devices[1].resource.status == "UNKNOWN"
    assert devices[1].resource_error is not None
    assert devices[1].resource_error.code == "INVALID_STATUS"

    assert devices[2].name == "charlie"
    assert devices[2].state is None
    assert devices[2].state_error is not None
    assert devices[2].state_error.code == "DEVICE_NOT_FOUND"
    assert devices[2].resource.status == "OCCUPIED"
    assert devices[2].resource.owner_task_id == "task-c"


async def test_directory_errors_are_explicit_http_errors_not_empty_lists() -> None:
    """W12: timeout, unavailable, busy, protocol, and internal directory errors differ."""
    info = make_device_info("UAV-001")
    cases: list[tuple[FakeDevicePlatform, int, str]] = [
        (
            FakeDevicePlatform(directory=[info], directory_error=ServiceUnavailableError()),
            503,
            "NO_MATCHING_SERVICE",
        ),
        (
            FakeDevicePlatform(
                directory=[info],
                directory_error=ServiceTimeoutError(visible_replies=0),
            ),
            504,
            "DEVICE_DIRECTORY_TIMEOUT",
        ),
        (
            FakeDevicePlatform(
                directory=[info],
                directory_reply_error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_BUSY,
                    reason="BUSY",
                    message="directory busy",
                ),
            ),
            503,
            "BUSY",
        ),
        (
            FakeDevicePlatform(
                directory=[info],
                directory_reply_error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_TIMEOUT,
                    reason="TIMEOUT",
                    message="directory timed out",
                ),
            ),
            504,
            "DEVICE_DIRECTORY_TIMEOUT",
        ),
        (
            FakeDevicePlatform(
                directory=[info],
                directory_reply_error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_INTERNAL,
                    reason="DETAILS_UNAVAILABLE",
                    message="directory details unavailable",
                ),
            ),
            502,
            "DETAILS_UNAVAILABLE",
        ),
        (
            FakeDevicePlatform(
                directory=[info],
                directory_error=ServiceProtocolError("CONTRACT_MISMATCH", visible_replies=1),
            ),
            502,
            "CONTRACT_MISMATCH",
        ),
    ]
    for platform, status_code, code in cases:
        with pytest.raises(GatewayHttpError) as exc_info:
            await _service(platform).list_devices()
        assert exc_info.value.status_code == status_code
        assert exc_info.value.code == code
        assert platform.calls == [("list", "")]


async def test_concurrency_limit_is_shared_by_concurrent_pages() -> None:
    """P6-02: all HTTP pages share one bounded concurrency semaphore."""
    infos = [make_device_info(f"DEV-{index}") for index in range(3)]
    platform = FakeDevicePlatform(
        directory=infos,
        states={info.device_id: make_device_state(info.device_id) for info in infos},
        block_queries=True,
        saturated_at=2,
    )
    service = _service(
        platform,
        max_concurrency=2,
        single_timeout_s=1.0,
        total_timeout_s=3.0,
    )
    first = asyncio.create_task(service.list_devices())
    second = asyncio.create_task(service.list_devices())
    await asyncio.wait_for(platform.saturated.wait(), timeout=2.0)
    assert platform.active_children == 2
    assert platform.peak_children == 2
    assert platform.peak_total <= 2

    platform.release()
    first_result, second_result = await asyncio.gather(first, second)
    assert len(first_result) == len(second_result) == 3
    assert platform.peak_children == 2
    assert platform.peak_total <= 2
    assert platform.active_total == 0
    assert len(platform.calls) == 14


async def test_total_budget_times_out_and_reclaims_all_local_tasks() -> None:
    """P6-02: total deadline bounds queued reads and leaves no local tasks behind."""
    infos = [make_device_info(f"DEV-{index}") for index in range(3)]
    platform = FakeDevicePlatform(
        directory=infos,
        states={info.device_id: make_device_state(info.device_id) for info in infos},
        block_queries=True,
    )
    service = _service(
        platform,
        max_concurrency=1,
        single_timeout_s=0.03,
        total_timeout_s=0.05,
    )
    baseline_tasks = set(asyncio.all_tasks())
    loop = asyncio.get_running_loop()
    started = loop.time()
    devices = await service.list_devices()
    elapsed = loop.time() - started

    assert len(devices) == 3
    assert all(device.state is None for device in devices)
    assert all(
        device.state_error is not None and device.state_error.code == "DEVICE_LOOKUP_TIMEOUT"
        for device in devices
    )
    assert all(device.resource.status == "UNKNOWN" for device in devices)
    assert all(
        device.resource_error is not None and device.resource_error.code == "TIMEOUT"
        for device in devices
    )
    assert 0.045 <= elapsed < 0.5
    assert platform.active_total == 0
    assert platform.active_children == 0
    assert platform.cancelled_children >= 1
    assert set(asyncio.all_tasks()) - baseline_tasks == set()

    directory_timeout = FakeDevicePlatform(directory=infos, block_directory=True)
    with pytest.raises(GatewayHttpError) as exc_info:
        await _service(
            directory_timeout,
            single_timeout_s=0.02,
            total_timeout_s=0.05,
        ).list_devices()
    assert exc_info.value.status_code == 504
    assert exc_info.value.code == "DEVICE_DIRECTORY_TIMEOUT"
    assert directory_timeout.active_total == 0


async def test_device_detail_confirms_existence_before_reading_resource() -> None:
    """P6-02: offline snapshots remain readable and resource reads follow existence."""
    info = make_device_info("UAV-001", name="uav")
    state = make_device_state(
        "UAV-001",
        connected=False,
        frame_id="map2",
        x=10.0,
        y=5.0,
        with_orientation=False,
    )
    platform = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": state},
        resources={
            "UAV-001": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
        },
    )
    device = await _service(platform).get_device("UAV-001")
    assert device.device_id == "UAV-001"
    assert device.state is not None
    assert device.state.connected is False
    assert device.state.observed_at == "2026-12-26T10:00:00Z"
    assert device.state.pose is not None
    assert device.state.pose.orientation is None
    assert device.resource.status == "FREE"
    assert platform.calls == [("get", "UAV-001"), ("resource", "UAV-001")]
    request = platform.resource_requests[0]
    assert request.WhichOneof("target") == "resource"
    assert request.resource.site_id == "site-a"

    missing = FakeDevicePlatform(
        directory=[info],
        device_replies={
            "MISSING": device_pb2.GetDeviceReply(
                error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_UNSPECIFIED,
                    reason="DEVICE_NOT_FOUND",
                    message="not found",
                )
            )
        },
    )
    with pytest.raises(GatewayHttpError) as missing_exc:
        await _service(missing).get_device("MISSING")
    assert missing_exc.value.status_code == 404
    assert missing_exc.value.code == "DEVICE_NOT_FOUND"
    assert missing.calls == [("get", "MISSING")]
    assert missing.resource_requests == []

    native_missing = FakeDevicePlatform(
        directory=[info],
        device_replies={
            "UAV-001": ServiceRejectedError(
                error_pb2.Error(
                    code=error_pb2.ERROR_CODE_UNSPECIFIED,
                    reason="DEVICE_NOT_FOUND",
                    message="missing",
                ),
                visible_replies=1,
            )
        },
    )
    with pytest.raises(GatewayHttpError) as native_missing_exc:
        await _service(native_missing).get_device("UAV-001")
    assert native_missing_exc.value.status_code == 404
    assert native_missing_exc.value.code == "DEVICE_NOT_FOUND"


async def test_device_detail_never_maps_service_failure_to_not_found() -> None:
    """P6-02: unavailable, invalid, mismatched, and blank requests keep distinct errors."""
    info = make_device_info("UAV-001")
    unavailable = FakeDevicePlatform(
        directory=[info],
        device_replies={"UAV-001": ServiceUnavailableError()},
    )
    with pytest.raises(GatewayHttpError) as unavailable_exc:
        await _service(unavailable).get_device("UAV-001")
    assert unavailable_exc.value.status_code == 503
    assert unavailable_exc.value.code == "NO_MATCHING_SERVICE"
    assert unavailable.resource_requests == []

    empty_reply = FakeDevicePlatform(
        directory=[info],
        device_replies={"UAV-001": device_pb2.GetDeviceReply()},
    )
    with pytest.raises(GatewayHttpError) as invalid_exc:
        await _service(empty_reply).get_device("UAV-001")
    assert invalid_exc.value.status_code == 502
    assert invalid_exc.value.code == "INVALID_DEVICE_RESPONSE"

    mismatch = FakeDevicePlatform(
        directory=[info],
        device_replies={
            "UAV-001": device_pb2.GetDeviceReply(
                device=device_pb2.DeviceRecord(info=make_device_info("OTHER-001"))
            )
        },
    )
    with pytest.raises(GatewayHttpError) as mismatch_exc:
        await _service(mismatch).get_device("UAV-001")
    assert mismatch_exc.value.status_code == 502
    assert mismatch_exc.value.code == "INVALID_DEVICE_RESPONSE"

    blank = FakeDevicePlatform()
    with pytest.raises(GatewayHttpError) as blank_exc:
        await _service(blank).get_device(" ")
    assert blank_exc.value.status_code == 400
    assert blank_exc.value.code == "INVALID_DEVICE_ID"
    assert blank.calls == []


async def test_device_detail_degrades_missing_state_and_resource_failures() -> None:
    """P6-02: missing state and failed/wrong resource summaries remain item-level errors."""
    info = make_device_info("UAV-001")
    no_state = FakeDevicePlatform(
        directory=[info],
        resources={"UAV-001": ServiceTimeoutError(visible_replies=0)},
    )
    device = await _service(no_state).get_device("UAV-001")
    assert device.state is None
    assert device.state_error is not None
    assert device.state_error.code == "STATE_UNAVAILABLE"
    assert device.resource.status == "UNKNOWN"
    assert device.resource_error is not None
    assert device.resource_error.code == "TIMEOUT"

    invalid_resource = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": make_device_state("UAV-001")},
        resources={
            "UAV-001": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED)
        },
    )
    degraded = await _service(invalid_resource).get_device("UAV-001")
    assert degraded.state is not None
    assert degraded.resource.status == "UNKNOWN"
    assert degraded.resource_error is not None
    assert degraded.resource_error.code == "INVALID_STATUS"

    protocol_failure = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": make_device_state("UAV-001")},
        resources={"UAV-001": ServiceProtocolError("MALFORMED", visible_replies=1)},
    )
    protocol_device = await _service(protocol_failure).get_device("UAV-001")
    assert protocol_device.resource.status == "UNKNOWN"
    assert protocol_device.resource_error is not None
    assert protocol_device.resource_error.code == "MALFORMED"


async def test_unexpected_state_and_resource_errors_stay_per_device() -> None:
    """P6-02: unexpected per-device errors become diagnostics without clearing siblings."""
    infos = [make_device_info("DEV-A"), make_device_info("DEV-B")]
    platform = FakeDevicePlatform(
        directory=infos,
        states={"DEV-B": make_device_state("DEV-B")},
        device_replies={"DEV-A": RuntimeError("state exploded")},
        resources={
            "DEV-A": RuntimeError("resource exploded"),
            "DEV-B": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE),
        },
    )
    devices = await _service(platform).list_devices()
    assert [device.device_id for device in devices] == ["DEV-A", "DEV-B"]
    assert devices[0].state_error is not None
    assert devices[0].state_error.code == "STATE_READ_FAILED"
    assert devices[0].resource.status == "UNKNOWN"
    assert devices[0].resource_error is not None
    assert devices[0].resource_error.code == "RESOURCE_READ_FAILED"
    assert devices[1].state is not None
    assert devices[1].resource.status == "FREE"


async def test_invalid_device_info_and_state_map_to_downstream_errors() -> None:
    """P6-02: invalid records fail the route; invalid embedded state stays readable."""
    invalid_info = make_device_info("UAV-001", actions=[""])
    invalid_list = FakeDevicePlatform(
        directory=[invalid_info],
        states={"UAV-001": make_device_state("UAV-001")},
    )
    with pytest.raises(GatewayHttpError) as invalid_list_exc:
        await _service(invalid_list).list_devices()
    assert invalid_list_exc.value.status_code == 502
    assert invalid_list_exc.value.code == "INVALID_DEVICE_DIRECTORY_RESPONSE"

    get_invalid = FakeDevicePlatform(
        directory=[invalid_info],
        device_replies={
            "UAV-001": device_pb2.GetDeviceReply(
                device=device_pb2.DeviceRecord(
                    info=invalid_info,
                    state=make_device_state("UAV-001"),
                )
            )
        },
    )
    with pytest.raises(GatewayHttpError) as get_invalid_exc:
        await _service(get_invalid).get_device("UAV-001")
    assert get_invalid_exc.value.status_code == 502
    assert get_invalid_exc.value.code == "INVALID_DEVICE_RESPONSE"

    bad_state = device_pb2.DeviceState(device_id="UAV-001", connected=True)
    bad_state.pose.SetInParent()
    valid_info = make_device_info("UAV-001")
    invalid_state = FakeDevicePlatform(
        directory=[valid_info],
        device_replies={
            "UAV-001": device_pb2.GetDeviceReply(
                device=device_pb2.DeviceRecord(info=valid_info, state=bad_state)
            )
        },
    )
    degraded = await _service(invalid_state).get_device("UAV-001")
    assert degraded.state is None
    assert degraded.state_error is not None
    assert degraded.state_error.code == "INVALID_DEVICE_STATE"
    assert degraded.resource.status == "FREE"

    mismatched_state = FakeDevicePlatform(
        directory=[valid_info],
        device_replies={
            "UAV-001": device_pb2.GetDeviceReply(
                device=device_pb2.DeviceRecord(
                    info=valid_info,
                    state=make_device_state("OTHER-001"),
                )
            )
        },
    )
    mismatched = await _service(mismatched_state).get_device("UAV-001")
    assert mismatched.device_id == "UAV-001"
    assert mismatched.state is None
    assert mismatched.state_error is not None
    assert mismatched.state_error.code == "INVALID_DEVICE_STATE"
    assert mismatched.resource.status == "FREE"
