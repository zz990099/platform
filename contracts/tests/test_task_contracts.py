"""Task control contract, message presence, and Service binding tests."""

from __future__ import annotations

from typing import Any, cast

import pytest
from google.protobuf import any_pb2, timestamp_pb2

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.tasks.v1 import move_to_pb2, task_control_pb2, task_pb2
from command_platform_contracts.tasks.v1.bindings import (
    CANCEL_TASK_SPEC,
    GET_TASK_SPEC,
    LIST_TASK_TYPES_SPEC,
    LIST_TASKS_SPEC,
    SUBMIT_TASK_SPEC,
    TASK_CANCEL_UID,
    TASK_CONTROL_SERVICE_BINDINGS,
    TASK_GET_UID,
    TASK_LIST_TYPES_UID,
    TASK_LIST_UID,
    TASK_STATE_UID,
    TASK_SUBMIT_UID,
    TaskControlServiceBindings,
    TaskServiceBinding,
)
from command_platform_sdk import ContractValidationError, InvalidUidError

pytestmark = pytest.mark.contract


def _summary() -> task_pb2.TaskSummary:
    return task_pb2.TaskSummary(
        task_id="task-01",
        task_type="move_to",
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=3,
        reason="accepted",
    )


def test_p501_task_fields_enums_and_bindings_are_frozen() -> None:
    """P5-01: task enums, field numbers, UIDs, and service methods stay stable."""
    assert task_pb2.TASK_STATUS_UNSPECIFIED == 0
    assert task_pb2.TASK_STATUS_PENDING == 1
    assert task_pb2.TASK_STATUS_RUNNING == 2
    assert task_pb2.TASK_STATUS_CANCELING == 3
    assert task_pb2.TASK_STATUS_SUCCEEDED == 4
    assert task_pb2.TASK_STATUS_FAILED == 5
    assert task_pb2.TASK_STATUS_CANCELED == 6
    assert task_pb2.TASK_STATUS_UNKNOWN == 7

    assert task_pb2.TaskSummary.TASK_ID_FIELD_NUMBER == 1
    assert task_pb2.TaskSummary.TASK_TYPE_FIELD_NUMBER == 2
    assert task_pb2.TaskSummary.STATUS_FIELD_NUMBER == 3
    assert task_pb2.TaskSummary.REVISION_FIELD_NUMBER == 4
    assert task_pb2.TaskSummary.REASON_FIELD_NUMBER == 5
    assert task_pb2.TaskSummary.FEEDBACK_FIELD_NUMBER == 6
    assert task_pb2.TaskSummary.CREATED_AT_FIELD_NUMBER == 7
    assert task_pb2.TaskSummary.STARTED_AT_FIELD_NUMBER == 8
    assert task_pb2.TaskSummary.FINISHED_AT_FIELD_NUMBER == 9
    assert task_pb2.TaskInfo.SUMMARY_FIELD_NUMBER == 1
    assert task_pb2.TaskInfo.PARAMS_FIELD_NUMBER == 2
    assert task_pb2.TaskInfo.RESULT_FIELD_NUMBER == 3

    assert move_to_pb2.MoveToParams.DEVICE_ID_FIELD_NUMBER == 1
    assert move_to_pb2.MoveToParams.TARGET_FIELD_NUMBER == 2
    assert move_to_pb2.MoveToParams.SPEED_MPS_FIELD_NUMBER == 3

    assert task_control_pb2.TaskTypeInfo.TASK_TYPE_FIELD_NUMBER == 1
    assert task_control_pb2.TaskTypeInfo.DISPLAY_NAME_FIELD_NUMBER == 2
    assert task_control_pb2.TaskTypeInfo.DESCRIPTION_FIELD_NUMBER == 3
    assert task_control_pb2.TaskTypeInfo.PARAMS_TYPE_FIELD_NUMBER == 4
    assert task_control_pb2.TaskTypeInfo.FEEDBACK_TYPE_FIELD_NUMBER == 5
    assert task_control_pb2.TaskTypeInfo.RESULT_TYPE_FIELD_NUMBER == 6
    assert task_control_pb2.SubmitTaskRequest.REQUEST_ID_FIELD_NUMBER == 1
    assert task_control_pb2.SubmitTaskRequest.TASK_TYPE_FIELD_NUMBER == 2
    assert task_control_pb2.SubmitTaskRequest.PARAMS_FIELD_NUMBER == 3
    assert task_control_pb2.SubmitTaskResponse.TASK_FIELD_NUMBER == 1
    assert task_control_pb2.GetTaskRequest.TASK_ID_FIELD_NUMBER == 1
    assert task_control_pb2.GetTaskRequest.REFRESH_RESULT_FIELD_NUMBER == 2
    assert task_control_pb2.GetTaskResponse.TASK_FIELD_NUMBER == 1
    assert task_control_pb2.ListTasksRequest.STATUS_FIELD_NUMBER == 1
    assert task_control_pb2.ListTasksRequest.TASK_TYPE_FIELD_NUMBER == 2
    assert task_control_pb2.ListTasksRequest.LIMIT_FIELD_NUMBER == 3
    assert task_control_pb2.ListTasksResponse.TASKS_FIELD_NUMBER == 1
    assert task_control_pb2.CancelTaskRequest.TASK_ID_FIELD_NUMBER == 1
    assert task_control_pb2.CancelTaskResponse.TASK_FIELD_NUMBER == 1
    assert task_control_pb2.ListTaskTypesResponse.TYPES_FIELD_NUMBER == 1

    assert TASK_SUBMIT_UID == "tasks/submit"
    assert TASK_GET_UID == "tasks/get"
    assert TASK_LIST_UID == "tasks/list"
    assert TASK_CANCEL_UID == "tasks/cancel"
    assert TASK_LIST_TYPES_UID == "tasks/list_types"
    assert TASK_STATE_UID == "tasks/state"
    assert TASK_CONTROL_SERVICE_BINDINGS.state_uid == TASK_STATE_UID
    assert (
        len(
            {
                TASK_SUBMIT_UID,
                TASK_GET_UID,
                TASK_LIST_UID,
                TASK_CANCEL_UID,
                TASK_LIST_TYPES_UID,
                TASK_STATE_UID,
            }
        )
        == 6
    )

    assert SUBMIT_TASK_SPEC.contract == "command_platform.tasks.v1.TaskControlService.SubmitTask"
    assert GET_TASK_SPEC.contract == "command_platform.tasks.v1.TaskControlService.GetTask"
    assert LIST_TASKS_SPEC.contract == "command_platform.tasks.v1.TaskControlService.ListTasks"
    assert CANCEL_TASK_SPEC.contract == "command_platform.tasks.v1.TaskControlService.CancelTask"
    assert (
        LIST_TASK_TYPES_SPEC.contract
        == "command_platform.tasks.v1.TaskControlService.ListTaskTypes"
    )
    assert TASK_CONTROL_SERVICE_BINDINGS.submit.spec is SUBMIT_TASK_SPEC
    assert TASK_CONTROL_SERVICE_BINDINGS.get.spec is GET_TASK_SPEC
    assert TASK_CONTROL_SERVICE_BINDINGS.list.spec is LIST_TASKS_SPEC
    assert TASK_CONTROL_SERVICE_BINDINGS.cancel.spec is CANCEL_TASK_SPEC
    assert TASK_CONTROL_SERVICE_BINDINGS.list_types.spec is LIST_TASK_TYPES_SPEC


def test_p501_task_messages_round_trip_with_presence_and_any_payloads() -> None:
    """P5-01: presence, repeats, Any payloads, and optional filters round trip."""
    params = move_to_pb2.MoveToParams(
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
    packed_params = any_pb2.Any()
    packed_params.Pack(params)
    assert packed_params.TypeName() == move_to_pb2.MoveToParams.DESCRIPTOR.full_name
    unpacked = move_to_pb2.MoveToParams()
    assert packed_params.Unpack(unpacked)
    assert unpacked == params

    feedback_message = navigation_pb2.NavigateFeedback(remaining_distance_m=2.5)
    packed_feedback = any_pb2.Any()
    packed_feedback.Pack(feedback_message)
    created = timestamp_pb2.Timestamp(seconds=1_797_800_400, nanos=10_000_000)
    summary = task_pb2.TaskSummary(
        task_id="task-01",
        task_type="move_to",
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=4,
        reason="moving",
        feedback=packed_feedback,
        created_at=created,
        started_at=timestamp_pb2.Timestamp(seconds=1_797_800_401),
    )
    assert summary.HasField("feedback")
    assert summary.HasField("created_at")
    assert summary.HasField("started_at")
    assert not summary.HasField("finished_at")
    assert task_pb2.TaskSummary.FromString(summary.SerializeToString()) == summary

    summary_without_optional = _summary()
    assert not summary_without_optional.HasField("feedback")
    assert not summary_without_optional.HasField("created_at")
    assert not summary_without_optional.HasField("started_at")
    assert not summary_without_optional.HasField("finished_at")

    with_result = task_pb2.TaskInfo(
        summary=summary,
        params=packed_params,
        result=any_pb2.Any(),
    )
    assert with_result.HasField("params")
    assert with_result.HasField("result")
    assert task_pb2.TaskInfo.FromString(with_result.SerializeToString()) == with_result
    without_result = task_pb2.TaskInfo(summary=summary, params=packed_params)
    assert not without_result.HasField("result")

    submit_request = task_control_pb2.SubmitTaskRequest(
        request_id="request-01",
        task_type="move_to",
        params=packed_params,
    )
    assert submit_request.HasField("params")
    assert (
        task_control_pb2.SubmitTaskRequest.FromString(submit_request.SerializeToString())
        == submit_request
    )
    submit_response = task_control_pb2.SubmitTaskResponse(task=with_result)
    assert (
        task_control_pb2.SubmitTaskResponse.FromString(submit_response.SerializeToString())
        == submit_response
    )

    get_request = task_control_pb2.GetTaskRequest(task_id="task-01", refresh_result=True)
    assert (
        task_control_pb2.GetTaskRequest.FromString(get_request.SerializeToString()) == get_request
    )
    get_response = task_control_pb2.GetTaskResponse(task=with_result)
    assert (
        task_control_pb2.GetTaskResponse.FromString(get_response.SerializeToString())
        == get_response
    )

    unfiltered_list = task_control_pb2.ListTasksRequest()
    assert not unfiltered_list.HasField("status")
    assert not unfiltered_list.HasField("task_type")
    assert unfiltered_list.limit == 0
    filtered_list = task_control_pb2.ListTasksRequest(
        status=task_pb2.TASK_STATUS_RUNNING,
        task_type="move_to",
        limit=20,
    )
    assert filtered_list.HasField("status")
    assert filtered_list.HasField("task_type")
    assert (
        task_control_pb2.ListTasksRequest.FromString(filtered_list.SerializeToString())
        == filtered_list
    )
    list_response = task_control_pb2.ListTasksResponse(tasks=[summary])
    assert (
        task_control_pb2.ListTasksResponse.FromString(list_response.SerializeToString())
        == list_response
    )

    cancel_request = task_control_pb2.CancelTaskRequest(task_id="task-01")
    assert (
        task_control_pb2.CancelTaskRequest.FromString(cancel_request.SerializeToString())
        == cancel_request
    )
    cancel_response = task_control_pb2.CancelTaskResponse(task=with_result)
    assert (
        task_control_pb2.CancelTaskResponse.FromString(cancel_response.SerializeToString())
        == cancel_response
    )

    type_info = task_control_pb2.TaskTypeInfo(
        task_type="move_to",
        display_name="Move to",
        description="Navigate to one local target",
        params_type="command_platform.tasks.v1.MoveToParams",
        feedback_type="command_platform.devices.v1.NavigateFeedback",
        result_type="command_platform.devices.v1.NavigateResult",
    )
    assert task_control_pb2.TaskTypeInfo.FromString(type_info.SerializeToString()) == type_info
    type_response = task_control_pb2.ListTaskTypesResponse(types=[type_info])
    assert (
        task_control_pb2.ListTaskTypesResponse.FromString(type_response.SerializeToString())
        == type_response
    )
    assert (
        task_control_pb2.ListTaskTypesRequest.FromString(
            task_control_pb2.ListTaskTypesRequest().SerializeToString()
        )
        == task_control_pb2.ListTaskTypesRequest()
    )


def test_p501_task_bindings_reject_invalid_duplicates_conflicts_and_wrong_methods() -> None:
    """P5-01: task bindings fail closed on invalid IDs, duplicate UIDs, and swaps."""
    with pytest.raises(InvalidUidError):
        TaskServiceBinding(" ", SUBMIT_TASK_SPEC)

    with pytest.raises(ContractValidationError, match="must be distinct"):
        TaskControlServiceBindings(
            submit=TASK_CONTROL_SERVICE_BINDINGS.submit,
            get=cast(Any, TASK_CONTROL_SERVICE_BINDINGS.submit),
            list=TASK_CONTROL_SERVICE_BINDINGS.list,
            cancel=TASK_CONTROL_SERVICE_BINDINGS.cancel,
            list_types=TASK_CONTROL_SERVICE_BINDINGS.list_types,
        )

    with pytest.raises(ContractValidationError, match="state event UID must differ"):
        TaskControlServiceBindings(
            submit=TASK_CONTROL_SERVICE_BINDINGS.submit,
            get=TaskServiceBinding(TASK_STATE_UID, GET_TASK_SPEC),
            list=TASK_CONTROL_SERVICE_BINDINGS.list,
            cancel=TASK_CONTROL_SERVICE_BINDINGS.cancel,
            list_types=TASK_CONTROL_SERVICE_BINDINGS.list_types,
        )

    with pytest.raises(ContractValidationError, match="must bind"):
        TaskControlServiceBindings(
            submit=cast(
                Any,
                TaskServiceBinding(TASK_SUBMIT_UID, GET_TASK_SPEC),
            ),
            get=TASK_CONTROL_SERVICE_BINDINGS.get,
            list=TASK_CONTROL_SERVICE_BINDINGS.list,
            cancel=TASK_CONTROL_SERVICE_BINDINGS.cancel,
            list_types=TASK_CONTROL_SERVICE_BINDINGS.list_types,
        )
