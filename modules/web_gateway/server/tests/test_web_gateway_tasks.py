"""Task route service mapping, strict payloads, and no-retry behavior tests."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf import any_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_runtime import (
    MetricsRegistry,
    SiteAdmissionGate,
    SiteAdmissionSnapshot,
    SiteState,
)
from command_platform_sdk import (
    ServiceMultipleRepliesError,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.web_gateway_fakes import (
    FakeGatewayPlatform,
    make_task_info,
    make_task_summary,
)
from web_gateway.codec import MessageCodec
from web_gateway.errors import GatewayHttpError
from web_gateway.models import SubmitTaskRequestJson
from web_gateway.tasks import TASK_CALL_TIMEOUT_S, TaskService
from web_gateway.values import UINT32_MAX

ROOT = Path(__file__).resolve().parents[4]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TASK_ID = "008e305f-858a-40ff-97ca-367535e997e0"


def _submit_request() -> SubmitTaskRequestJson:
    tasks = json.loads((WEB_FIXTURES / "tasks.json").read_text(encoding="utf-8"))
    return SubmitTaskRequestJson.model_validate(tasks["submit_request"])


def _service(
    platform: FakeGatewayPlatform,
    *,
    call_timeout_s: float = TASK_CALL_TIMEOUT_S,
    admission: SiteAdmissionGate | None = None,
    metrics: MetricsRegistry | None = None,
) -> TaskService:
    return TaskService(
        platform,
        MessageCodec(),
        call_timeout_s=call_timeout_s,
        admission=admission,
        metrics=metrics,
    )


def _rejected(
    reason: str,
    *,
    code: error_pb2.ErrorCode = error_pb2.ERROR_CODE_REJECTED,
) -> ServiceRejectedError:
    return ServiceRejectedError(
        error_pb2.Error(
            code=code,
            reason=reason,
            message=f"{reason} detail",
        ),
        visible_replies=1,
    )


def _move_to_params() -> move_to_pb2.MoveToParams:
    return move_to_pb2.MoveToParams(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )


@pytest.mark.parametrize("value", [0, -1, math.inf, math.nan, True, "1"])
async def test_task_service_requires_positive_finite_timeout(value: object) -> None:
    """P6-03: task call timeout is validated independently of YAML."""
    platform = FakeGatewayPlatform()
    with pytest.raises(ValueError, match="positive finite"):
        TaskService(platform, MessageCodec(), call_timeout_s=cast(Any, value))


async def test_task_types_and_submit_match_fixed_contract_and_call_once() -> None:
    """P6-03/W02/W07: list_types resolves params; submit is exact and never retried."""
    platform = FakeGatewayPlatform()
    service = _service(platform, call_timeout_s=0.75)

    task_types = await service.list_task_types()
    assert task_types.model_dump(mode="json", exclude_none=True) == {
        "types": [
            {
                "task_type": "move_to",
                "display_name": "前往目标位置",
                "description": "控制指定设备前往给定坐标",
                "params_type": "command_platform.builtin_tasks.v1.MoveToParams",
                "feedback_type": "command_platform.devices.v1.NavigateFeedback",
                "result_type": "command_platform.devices.v1.NavigateResult",
            }
        ]
    }

    submitted = await service.submit_task(_submit_request())
    assert submitted.summary.task_id == TASK_ID
    assert submitted.summary.task_type == "move_to"
    assert submitted.summary.status == "PENDING"
    assert submitted.params is not None
    assert submitted.params["device_id"] == "UAV-001"

    assert len(platform.submit_requests) == 1
    proto_request = platform.submit_requests[0]
    assert proto_request.request_id == "f4a82459-82ec-49ee-80ca-3ccf7fa98e2e"
    assert proto_request.task_type == "move_to"
    expected_params = any_pb2.Any()
    expected_params.Pack(_move_to_params())
    assert proto_request.params == expected_params
    assert platform.task_timeouts == [
        ("list_types", 0.75),
        ("list_types", 0.75),
        ("submit", 0.75),
    ]


async def test_submit_site_states_preserve_replay_and_submission_unknown_timeout() -> None:
    """Gateway enriches known 503s from local markers but forwards replay and keeps 504."""
    gate = SiteAdmissionGate(clock=lambda: 100.0)
    metrics = MetricsRegistry()
    platform = FakeGatewayPlatform(
        submit_error=_rejected(
            "SERVER_CLOSING",
            code=error_pb2.ERROR_CODE_SERVER_CLOSING,
        )
    )
    service = _service(platform, admission=gate, metrics=metrics)
    payload = _submit_request()

    gate.apply(
        SiteAdmissionSnapshot(
            state=SiteState.DRAINING,
            reason="NORMAL_STOP",
            generation="drain-1",
            ready_until=None,
            observed_at=100.0,
        )
    )
    with pytest.raises(GatewayHttpError) as draining:
        await service.submit_task(payload)
    assert draining.value.status_code == 503
    assert draining.value.code == "SERVER_CLOSING"
    assert "draining" in draining.value.message

    platform.submit_error = None
    replay = await service.submit_task(payload)
    assert replay.summary.task_id == TASK_ID
    assert len(platform.submit_requests) == 2

    platform.submit_error = _rejected(
        "SERVER_CLOSING",
        code=error_pb2.ERROR_CODE_SERVER_CLOSING,
    )
    gate.apply(
        SiteAdmissionSnapshot(
            state=SiteState.FAULT,
            reason="FAULT_RECORDED",
            generation="fault-1",
            ready_until=None,
            observed_at=100.0,
        )
    )
    with pytest.raises(GatewayHttpError) as fault:
        await service.submit_task(payload)
    assert fault.value.status_code == 503
    assert fault.value.code == "SITE_FAULT"

    platform.submit_error = ServiceUnavailableError()
    gate.apply(
        SiteAdmissionSnapshot(
            state=SiteState.READY,
            reason="READY",
            generation=None,
            ready_until=90.0,
            observed_at=100.0,
        )
    )
    with pytest.raises(GatewayHttpError) as expired:
        await service.submit_task(payload)
    assert expired.value.status_code == 503
    assert expired.value.code == "SERVER_NOT_READY"

    platform.submit_error = ServiceTimeoutError(visible_replies=0)
    gate.apply(
        SiteAdmissionSnapshot(
            state=SiteState.DRAINING,
            reason="NORMAL_STOP",
            generation="drain-2",
            ready_until=None,
            observed_at=100.0,
        )
    )
    with pytest.raises(GatewayHttpError) as unknown_timeout:
        await service.submit_task(payload)
    assert unknown_timeout.value.status_code == 504
    assert unknown_timeout.value.code == "TASK_SUBMIT_TIMEOUT"
    assert "will not retry" in unknown_timeout.value.message
    assert (
        metrics.get(
            "command_platform_gateway_task_operations_total",
            labels={"operation": "submit", "outcome": "returned"},
        )
        == 1.0
    )


async def test_task_query_failures_are_counted_with_bounded_operation_labels() -> None:
    """Read failures increment the Gateway query failure metric once per failed call."""
    metrics = MetricsRegistry()
    platform = FakeGatewayPlatform(list_task_error=ServiceTimeoutError(visible_replies=0))
    service = _service(platform, metrics=metrics)
    with pytest.raises(GatewayHttpError) as failed:
        await service.list_tasks()
    assert failed.value.status_code == 504
    assert (
        metrics.get(
            "command_platform_gateway_query_failures_total",
            labels={"operation": "task_list"},
        )
        == 1.0
    )


async def test_submit_rejects_unknown_unsupported_and_invalid_params_before_submit() -> None:
    """P6-03/W11: unknown type, missing contract, and bad params stay distinct."""
    payload = _submit_request()

    unknown_platform = FakeGatewayPlatform(task_type_infos=[])
    with pytest.raises(GatewayHttpError) as unknown_exc:
        await _service(unknown_platform).submit_task(payload)
    assert unknown_exc.value.status_code == 400
    assert unknown_exc.value.code == "UNKNOWN_TASK_TYPE"
    assert unknown_exc.value.field == "task_type"
    assert unknown_platform.submit_requests == []

    unsupported_info = task_control_pb2.TaskTypeInfo(
        task_type="move_to",
        display_name="Move",
        description="",
        params_type="example.v1.MissingParams",
        feedback_type="",
        result_type="",
    )
    unsupported_platform = FakeGatewayPlatform(task_type_infos=[unsupported_info])
    with pytest.raises(GatewayHttpError) as unsupported_exc:
        await _service(unsupported_platform).submit_task(payload)
    assert unsupported_exc.value.status_code == 422
    assert unsupported_exc.value.code == "UNSUPPORTED_TASK_TYPE_PARAMS"
    assert unsupported_exc.value.field == "params"
    assert unsupported_platform.submit_requests == []

    invalid_params = SubmitTaskRequestJson(
        request_id=payload.request_id,
        task_type="move_to",
        params={
            "device_id": "UAV-001",
            "target": {
                "local": {"frame_id": "map2", "x": 20.0, "y": 35.0, "z": 0.0},
                "geo": {"latitude": 31.0, "longitude": 121.0, "altitude": 0.0},
            },
            "speed_mps": 1.0,
        },
    )
    invalid_platform = FakeGatewayPlatform()
    with pytest.raises(GatewayHttpError) as invalid_exc:
        await _service(invalid_platform).submit_task(invalid_params)
    assert invalid_exc.value.status_code == 422
    assert invalid_exc.value.code == "INVALID_TASK_PARAMS"
    assert invalid_exc.value.field == "params"
    assert invalid_platform.submit_requests == []


async def test_task_type_and_list_response_validation_degrades_payloads_only() -> None:
    """P6-03/W11: bad metadata is 502; unavailable Any payloads stay readable."""
    duplicate_platform = FakeGatewayPlatform(
        task_type_infos=[
            task_control_pb2.TaskTypeInfo(
                task_type="move_to",
                display_name="one",
                params_type="command_platform.builtin_tasks.v1.MoveToParams",
            ),
            task_control_pb2.TaskTypeInfo(
                task_type="move_to",
                display_name="two",
                params_type="command_platform.builtin_tasks.v1.MoveToParams",
            ),
        ]
    )
    with pytest.raises(GatewayHttpError) as duplicate_exc:
        await _service(duplicate_platform).list_task_types()
    assert duplicate_exc.value.status_code == 502
    assert duplicate_exc.value.code == "DUPLICATE_TASK_TYPE"

    blank_name_platform = FakeGatewayPlatform(
        task_type_infos=[
            task_control_pb2.TaskTypeInfo(
                task_type="move_to",
                display_name=" ",
                description="",
                params_type="command_platform.builtin_tasks.v1.MoveToParams",
            )
        ]
    )
    with pytest.raises(GatewayHttpError) as blank_name_exc:
        await _service(blank_name_platform).list_task_types()
    assert blank_name_exc.value.status_code == 502
    assert blank_name_exc.value.code == "INVALID_TASK_TYPES_RESPONSE"

    degraded_summary = make_task_summary(
        task_id=TASK_ID,
        status=task_pb2.TASK_STATUS_UNKNOWN,
        revision=9007199254740993,
    )
    degraded_summary.feedback.CopyFrom(
        any_pb2.Any(type_url="type.googleapis.com/example.v1.FutureFeedback")
    )
    list_platform = FakeGatewayPlatform(
        list_task_response=task_control_pb2.ListTasksResponse(tasks=[degraded_summary])
    )
    listed = await _service(list_platform).list_tasks()
    assert listed.tasks[0].revision == "9007199254740993"
    assert listed.tasks[0].feedback is None
    assert listed.tasks[0].feedback_error is not None
    assert listed.tasks[0].feedback_error.code == "PAYLOAD_TYPE_UNAVAILABLE"

    degraded_info = make_task_info(with_params=False)
    degraded_info.result.CopyFrom(
        any_pb2.Any(
            type_url="type.googleapis.com/command_platform.devices.v1.NavigateResult",
            value=b"\xff",
        )
    )
    get_platform = FakeGatewayPlatform(get_task_infos={TASK_ID: degraded_info})
    detail = await _service(get_platform).get_task(TASK_ID, refresh_result=False)
    assert detail.params is None
    assert detail.params_error is not None
    assert detail.params_error.code == "PAYLOAD_MISSING"
    assert detail.result is None
    assert detail.result_error is not None
    assert detail.result_error.code == "PAYLOAD_DECODE_FAILED"


async def test_get_refresh_and_cancel_use_exact_flags_and_preserve_real_state() -> None:
    """P6-03/W09/W10: ordinary get never refreshes; cancel keeps current status."""
    platform = FakeGatewayPlatform()
    platform.get_task_infos[TASK_ID] = make_task_info(
        task_id=TASK_ID,
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=5,
    )
    platform.cancel_task_infos[TASK_ID] = make_task_info(
        task_id=TASK_ID,
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=6,
    )
    service = _service(platform)

    detail = await service.get_task(TASK_ID, refresh_result=False)
    assert detail.summary.status == "RUNNING"
    assert detail.summary.revision == "5"
    assert platform.get_requests[0].task_id == TASK_ID
    assert platform.get_requests[0].refresh_result is False

    refreshed = await service.get_task(TASK_ID, refresh_result=True)
    assert refreshed.summary.status == "RUNNING"
    assert platform.get_requests[1].task_id == TASK_ID
    assert platform.get_requests[1].refresh_result is True

    canceled = await service.cancel_task(TASK_ID)
    assert canceled.summary.status == "RUNNING"
    assert canceled.summary.revision == "6"
    assert platform.cancel_requests == [task_control_pb2.CancelTaskRequest(task_id=TASK_ID)]

    submit_platform = FakeGatewayPlatform(
        submit_response=task_control_pb2.SubmitTaskResponse(
            task=make_task_info(
                task_id=TASK_ID,
                status=task_pb2.TASK_STATUS_SUCCEEDED,
                revision=10,
            )
        )
    )
    repeated = await _service(submit_platform).submit_task(_submit_request())
    assert repeated.summary.status == "SUCCEEDED"
    assert repeated.summary.revision == "10"


async def test_list_tasks_sends_only_optional_query_filters_and_checks_bounds() -> None:
    """P6-03: omitted filters stay unset; limit 0 means all and range is uint32."""
    platform = FakeGatewayPlatform(task_summaries=[make_task_summary(task_id=TASK_ID)])
    service = _service(platform)

    listed = await service.list_tasks()
    assert [task.task_id for task in listed.tasks] == [TASK_ID]
    first = platform.list_task_requests[0]
    assert first.limit == 0
    assert not first.HasField("status")
    assert not first.HasField("task_type")

    await service.list_tasks(status="CANCELING", task_type="move_to", limit=2)
    second = platform.list_task_requests[1]
    assert second.status == task_pb2.TASK_STATUS_CANCELING
    assert second.HasField("status")
    assert second.task_type == "move_to"
    assert second.HasField("task_type")
    assert second.limit == 2

    for invalid_limit in (-1, UINT32_MAX + 1, True):
        with pytest.raises(GatewayHttpError) as limit_exc:
            await service.list_tasks(limit=cast(Any, invalid_limit))
        assert limit_exc.value.status_code == 422
        assert limit_exc.value.field == "limit"

    with pytest.raises(GatewayHttpError) as task_type_exc:
        await service.list_tasks(task_type=" move_to")
    assert task_type_exc.value.status_code == 422
    assert task_type_exc.value.field == "task_type"

    with pytest.raises(GatewayHttpError) as status_exc:
        await service.list_tasks(status=cast(Any, "BAD"))
    assert status_exc.value.status_code == 422
    assert status_exc.value.code == "INVALID_TASK_STATUS"
    assert status_exc.value.field == "status"


@pytest.mark.parametrize(
    ("operation", "error", "status_code", "code", "message_fragment"),
    [
        (
            "list_types",
            _rejected("INVALID_REQUEST", code=error_pb2.ERROR_CODE_INVALID_REQUEST),
            400,
            "INVALID_REQUEST",
            None,
        ),
        (
            "submit",
            _rejected("UNKNOWN_TASK_TYPE", code=error_pb2.ERROR_CODE_INVALID_REQUEST),
            400,
            "UNKNOWN_TASK_TYPE",
            None,
        ),
        ("submit", _rejected("INVALID_TASK_PARAMS"), 422, "INVALID_TASK_PARAMS", None),
        ("submit", _rejected("REQUEST_CONFLICT"), 409, "REQUEST_CONFLICT", None),
        (
            "submit",
            _rejected("BUSY", code=error_pb2.ERROR_CODE_BUSY),
            503,
            "BUSY",
            None,
        ),
        (
            "get",
            _rejected("SERVER_CLOSING", code=error_pb2.ERROR_CODE_SERVER_CLOSING),
            503,
            "SERVER_CLOSING",
            None,
        ),
        ("list", ServiceUnavailableError(), 503, "NO_MATCHING_SERVICE", None),
        ("cancel", _rejected("TASK_NOT_FOUND"), 404, "TASK_NOT_FOUND", None),
        (
            "submit",
            _rejected("INTERNAL_ERROR", code=error_pb2.ERROR_CODE_INTERNAL),
            500,
            "INTERNAL_ERROR",
            None,
        ),
        (
            "submit",
            ServiceProtocolError("CONTRACT_MISMATCH", visible_replies=1),
            502,
            "CONTRACT_MISMATCH",
            "will not retry",
        ),
        (
            "submit",
            ServiceTimeoutError(visible_replies=0),
            504,
            "TASK_SUBMIT_TIMEOUT",
            "will not retry",
        ),
        (
            "get",
            ServiceTimeoutError(visible_replies=0),
            504,
            "TASK_LOOKUP_TIMEOUT",
            None,
        ),
        (
            "refresh",
            ServiceTimeoutError(visible_replies=0),
            504,
            "TASK_REFRESH_TIMEOUT",
            None,
        ),
        (
            "list",
            ServiceTimeoutError(visible_replies=0),
            504,
            "TASK_LIST_TIMEOUT",
            None,
        ),
        (
            "cancel",
            ServiceMultipleRepliesError(visible_replies=2),
            502,
            "MULTIPLE_REPLIES",
            "will not retry",
        ),
    ],
)
async def test_service_error_mapping_matrix(
    operation: str,
    error: BaseException,
    status_code: int,
    code: str,
    message_fragment: str | None,
) -> None:
    """P6-03: SDK and Task Control errors map to one stable HTTP contract."""
    platform = FakeGatewayPlatform()
    if operation == "list_types":
        platform.list_types_error = error
    elif operation == "submit":
        platform.submit_error = error
    elif operation in {"get", "refresh"}:
        platform.get_task_error = error
    elif operation == "list":
        platform.list_task_error = error
    else:
        platform.cancel_task_error = error
    service = _service(platform)

    with pytest.raises(GatewayHttpError) as exc_info:
        if operation == "list_types":
            await service.list_task_types()
        elif operation == "submit":
            await service.submit_task(_submit_request())
        elif operation == "get":
            await service.get_task(TASK_ID, refresh_result=False)
        elif operation == "refresh":
            await service.get_task(TASK_ID, refresh_result=True)
        elif operation == "list":
            await service.list_tasks()
        else:
            await service.cancel_task(TASK_ID)

    assert exc_info.value.status_code == status_code
    assert exc_info.value.code == code
    if message_fragment is not None:
        assert message_fragment in exc_info.value.message
    if operation == "submit":
        assert len(platform.submit_requests) == 1
    if operation == "cancel":
        assert len(platform.cancel_requests) == 1


async def test_blocked_submit_timeout_reclaims_local_call_without_retry() -> None:
    """P6-03/W07: a hung submit is cancelled locally, maps 504, and is never retried."""
    platform = FakeGatewayPlatform(block_task_operation="submit")
    service = _service(platform, call_timeout_s=0.02)
    baseline = set(asyncio.all_tasks())

    with pytest.raises(GatewayHttpError) as exc_info:
        await service.submit_task(_submit_request())

    assert exc_info.value.status_code == 504
    assert exc_info.value.code == "TASK_SUBMIT_TIMEOUT"
    assert "will not retry" in exc_info.value.message
    assert len(platform.submit_requests) == 1
    assert platform.active_task_calls == 0
    assert platform.cancelled_task_calls == 1
    assert set(asyncio.all_tasks()) - baseline == set()


async def test_invalid_task_catalog_and_downstream_structures_map_to_502() -> None:
    """P6-03: malformed TaskControl metadata or payload envelopes fail as protocol errors."""
    duplicate_types = [
        task_control_pb2.TaskTypeInfo(
            task_type="move_to",
            display_name="one",
            params_type="command_platform.builtin_tasks.v1.MoveToParams",
        ),
        task_control_pb2.TaskTypeInfo(
            task_type="move_to",
            display_name="two",
            params_type="command_platform.builtin_tasks.v1.MoveToParams",
        ),
    ]
    catalog_platform = FakeGatewayPlatform(task_type_infos=duplicate_types)
    with pytest.raises(GatewayHttpError) as catalog_exc:
        await _service(catalog_platform).submit_task(_submit_request())
    assert catalog_exc.value.status_code == 502
    assert catalog_exc.value.code == "DUPLICATE_TASK_TYPE"
    assert catalog_platform.submit_requests == []

    invalid_list_platform = FakeGatewayPlatform(
        list_task_response=task_control_pb2.ListTasksResponse(
            tasks=[make_task_summary(task_id=" ")]
        )
    )
    with pytest.raises(GatewayHttpError) as list_exc:
        await _service(invalid_list_platform).list_tasks()
    assert list_exc.value.status_code == 502
    assert list_exc.value.code == "INVALID_TASK_LIST_RESPONSE"

    empty_info_platform = FakeGatewayPlatform(get_task_infos={TASK_ID: task_pb2.TaskInfo()})
    with pytest.raises(GatewayHttpError) as empty_info_exc:
        await _service(empty_info_platform).get_task(TASK_ID, refresh_result=False)
    assert empty_info_exc.value.status_code == 502
    assert empty_info_exc.value.code == "INVALID_TASK_INFO"

    invalid_id_platform = FakeGatewayPlatform(get_task_infos={TASK_ID: make_task_info(task_id=" ")})
    with pytest.raises(GatewayHttpError) as invalid_id_exc:
        await _service(invalid_id_platform).get_task(TASK_ID, refresh_result=False)
    assert invalid_id_exc.value.status_code == 502
    assert invalid_id_exc.value.code == "INVALID_TASK_RESPONSE"


async def test_invalid_task_ids_and_mismatched_downstream_identity_are_structured() -> None:
    """P6-03: bad IDs are 400; mismatched task identity/type is a 502 protocol error."""
    platform = FakeGatewayPlatform()
    service = _service(platform)
    with pytest.raises(GatewayHttpError) as blank_exc:
        await service.get_task(" ", refresh_result=False)
    assert blank_exc.value.status_code == 400
    assert blank_exc.value.code == "INVALID_TASK_ID"
    assert blank_exc.value.field == "task_id"
    assert platform.get_requests == []

    with pytest.raises(GatewayHttpError) as cancel_blank_exc:
        await service.cancel_task("")
    assert cancel_blank_exc.value.status_code == 400
    assert cancel_blank_exc.value.code == "INVALID_TASK_ID"

    mismatch_platform = FakeGatewayPlatform(
        get_task_infos={TASK_ID: make_task_info(task_id="7b2e8a55-3bbd-4f0e-9c7e-2b8f64a1d111")}
    )
    with pytest.raises(GatewayHttpError) as mismatch_exc:
        await _service(mismatch_platform).get_task(TASK_ID, refresh_result=False)
    assert mismatch_exc.value.status_code == 502
    assert mismatch_exc.value.code == "INVALID_TASK_RESPONSE"

    type_platform = FakeGatewayPlatform(
        submit_response=task_control_pb2.SubmitTaskResponse(
            task=make_task_info(task_type="other_task")
        )
    )
    with pytest.raises(GatewayHttpError) as type_exc:
        await _service(type_platform).submit_task(_submit_request())
    assert type_exc.value.status_code == 502
    assert type_exc.value.code == "INVALID_TASK_SUBMIT_RESPONSE"

    invalid_status_platform = FakeGatewayPlatform(
        list_task_response=task_control_pb2.ListTasksResponse(
            tasks=[make_task_summary(status=task_pb2.TASK_STATUS_UNSPECIFIED)]
        )
    )
    with pytest.raises(GatewayHttpError) as status_exc:
        await _service(invalid_status_platform).list_tasks()
    assert status_exc.value.status_code == 502
    assert status_exc.value.code == "INVALID_TASK_STATUS"
