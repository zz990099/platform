"""Generated contract round-trips, descriptors, and generic binding validation."""

from __future__ import annotations

from typing import cast

import pytest
from google.protobuf import descriptor, descriptor_pb2, descriptor_pool

from command_platform.contracts.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import (
    ActionSpec,
    ContractValidationError,
    ServiceSpec,
)
from command_platform_sdk.platform.contract.v1 import (
    action_pb2,
    error_pb2,
    options_pb2,
)

pytestmark = pytest.mark.contract

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]


def _modified_compute_method(
    *,
    feedback_type: str | None = ".tests.contracts.v1.Feedback",
    client_streaming: bool = False,
    server_streaming: bool = False,
) -> descriptor.MethodDescriptor:
    """Build a Compute method variant in an isolated descriptor pool."""
    file_proto = descriptor_pb2.FileDescriptorProto()
    compute_pb2.DESCRIPTOR.CopyToProto(file_proto)
    method_proto = file_proto.service[0].method[1]
    method_proto.client_streaming = client_streaming
    method_proto.server_streaming = server_streaming
    if feedback_type is None:
        method_proto.options.ClearExtension(
            options_pb2.action  # pyright: ignore[reportArgumentType]
        )
    else:
        method_proto.options.Extensions[
            options_pb2.action  # pyright: ignore[reportArgumentType]
        ].feedback_type = feedback_type

    pool = descriptor_pool.DescriptorPool()
    for dependency in (
        descriptor_pb2.DESCRIPTOR,
        error_pb2.DESCRIPTOR,
        options_pb2.DESCRIPTOR,
        ping_pb2.DESCRIPTOR,
    ):
        pool.AddSerializedFile(dependency.serialized_pb)
    pool.Add(file_proto)
    return pool.FindServiceByName("command_platform.contracts.v1.Calculator").methods_by_name[
        "Compute"
    ]


def test_generated_messages_round_trip_and_preserve_presence() -> None:
    """Generated messages preserve values, oneofs, and explicit empty payloads."""
    request = ping_pb2.PingRequest(message="ping")
    assert ping_pb2.PingRequest.FromString(request.SerializeToString()) == request

    success_reply = ping_pb2.PingReply(message="pong")
    assert success_reply.WhichOneof("outcome") == "message"
    assert ping_pb2.PingReply.FromString(success_reply.SerializeToString()) == success_reply

    error_reply = ping_pb2.PingReply(
        error=error_pb2.Error(
            code=error_pb2.ERROR_CODE_INVALID_REQUEST,
            reason="INVALID_REQUEST",
            message="bad ping",
        )
    )
    assert error_reply.WhichOneof("outcome") == "error"
    decoded_error_reply = ping_pb2.PingReply.FromString(error_reply.SerializeToString())
    assert decoded_error_reply.error.reason == "INVALID_REQUEST"

    telemetry = telemetry_pb2.Telemetry(source_id="UAV-001", value=1.25, sequence=7)
    assert telemetry_pb2.Telemetry.FromString(telemetry.SerializeToString()) == telemetry

    goal = compute_pb2.ComputeGoal(steps=3)
    feedback = compute_pb2.ComputeFeedback(done=2)
    result = compute_pb2.ComputeResult(done=3)
    assert compute_pb2.ComputeGoal.FromString(goal.SerializeToString()) == goal
    assert compute_pb2.ComputeFeedback.FromString(feedback.SerializeToString()) == feedback
    assert compute_pb2.ComputeResult.FromString(result.SerializeToString()) == result

    without_result = action_pb2.GoalResult(
        status=action_pb2.GOAL_STATUS_SUCCEEDED,
    )
    with_empty_result = action_pb2.GoalResult(
        status=action_pb2.GOAL_STATUS_SUCCEEDED,
        result=b"",
    )
    assert not without_result.HasField("result")
    assert with_empty_result.HasField("result")
    assert action_pb2.GoalResult.FromString(with_empty_result.SerializeToString()).HasField(
        "result"
    )


def test_generated_descriptors_and_field_numbers_are_stable() -> None:
    """Field numbers, full names, and the Action option match the frozen contract."""
    assert ping_pb2.PingRequest.MESSAGE_FIELD_NUMBER == 1
    assert ping_pb2.PingReply.MESSAGE_FIELD_NUMBER == 1
    assert ping_pb2.PingReply.ERROR_FIELD_NUMBER == 2
    assert telemetry_pb2.Telemetry.SOURCE_ID_FIELD_NUMBER == 1
    assert telemetry_pb2.Telemetry.VALUE_FIELD_NUMBER == 2
    assert telemetry_pb2.Telemetry.SEQUENCE_FIELD_NUMBER == 3
    assert compute_pb2.ComputeGoal.STEPS_FIELD_NUMBER == 1
    assert compute_pb2.ComputeFeedback.DONE_FIELD_NUMBER == 1
    assert compute_pb2.ComputeResult.DONE_FIELD_NUMBER == 1

    assert COMPUTE_METHOD.full_name == "command_platform.contracts.v1.Calculator.Compute"
    assert PING_METHOD.full_name == "command_platform.contracts.v1.Calculator.Ping"
    assert not PING_METHOD.GetOptions().HasExtension(
        options_pb2.action  # pyright: ignore[reportArgumentType]
    )
    raw_action_options: object = COMPUTE_METHOD.GetOptions().Extensions[  # pyright: ignore[reportArgumentType, reportUnknownVariableType]
        options_pb2.action  # pyright: ignore[reportArgumentType]
    ]
    assert isinstance(raw_action_options, options_pb2.ActionMethodOptions)
    assert raw_action_options.feedback_type == ".command_platform.contracts.v1.ComputeFeedback"


def test_action_and_service_specs_validate_generated_contracts() -> None:
    """Valid generated methods bind to their declared message classes."""
    action_spec: ActionSpec[
        compute_pb2.ComputeGoal,
        compute_pb2.ComputeFeedback,
        compute_pb2.ComputeResult,
    ] = ActionSpec(
        COMPUTE_METHOD,
        compute_pb2.ComputeGoal,
        compute_pb2.ComputeFeedback,
        compute_pb2.ComputeResult,
    )
    assert action_spec.contract == COMPUTE_METHOD.full_name

    service_spec: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
        PING_METHOD,
        ping_pb2.PingRequest,
        ping_pb2.PingReply,
    )
    assert service_spec.contract == PING_METHOD.full_name


@pytest.mark.parametrize(
    ("goal_type", "feedback_type", "result_type", "message"),
    [
        (
            telemetry_pb2.Telemetry,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
            "goal_type must be command_platform.contracts.v1.ComputeGoal",
        ),
        (
            compute_pb2.ComputeGoal,
            telemetry_pb2.Telemetry,
            compute_pb2.ComputeResult,
            "feedback_type declares command_platform.contracts.v1.ComputeFeedback",
        ),
        (
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            telemetry_pb2.Telemetry,
            "result_type must be command_platform.contracts.v1.ComputeResult",
        ),
    ],
)
def test_action_spec_rejects_wrong_generated_message_types(
    goal_type: type,
    feedback_type: type,
    result_type: type,
    message: str,
) -> None:
    """Goal, Feedback, and Result substitutions fail during binding validation."""
    with pytest.raises(ContractValidationError, match=message):
        ActionSpec(COMPUTE_METHOD, goal_type, feedback_type, result_type)  # type: ignore[arg-type]


def test_bindings_reject_missing_invalid_and_streaming_descriptors() -> None:
    """Missing options, unresolved references, stream RPCs, and misuse are rejected."""
    with pytest.raises(ContractValidationError, match=r"missing .*action option"):
        ActionSpec(
            PING_METHOD,
            ping_pb2.PingRequest,
            ping_pb2.PingReply,
            ping_pb2.PingReply,
        )

    missing_option = _modified_compute_method(feedback_type=None)
    with pytest.raises(ContractValidationError, match=r"missing .*action option"):
        ActionSpec(
            missing_option,
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        )

    unresolved = _modified_compute_method(feedback_type=".tests.contracts.v1.Missing")
    with pytest.raises(ContractValidationError, match="unknown feedback type"):
        ActionSpec(
            unresolved,
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        )

    empty_feedback = _modified_compute_method(feedback_type="")
    with pytest.raises(ContractValidationError, match="valid non-empty full name"):
        ActionSpec(
            empty_feedback,
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeFeedback,
            compute_pb2.ComputeResult,
        )

    for client_streaming, server_streaming in ((True, False), (False, True)):
        method = _modified_compute_method(
            client_streaming=client_streaming,
            server_streaming=server_streaming,
        )
        with pytest.raises(ContractValidationError, match="must be a unary method"):
            ServiceSpec(method, compute_pb2.ComputeGoal, compute_pb2.ComputeResult)

    with pytest.raises(ContractValidationError, match="declares an Action option"):
        ServiceSpec(
            COMPUTE_METHOD,
            compute_pb2.ComputeGoal,
            compute_pb2.ComputeResult,
        )
    with pytest.raises(ContractValidationError, match="request_type must be"):
        ServiceSpec(PING_METHOD, telemetry_pb2.Telemetry, ping_pb2.PingReply)
    with pytest.raises(ContractValidationError, match="response_type must be"):
        ServiceSpec(PING_METHOD, ping_pb2.PingRequest, telemetry_pb2.Telemetry)

    invalid_message_type = cast(type[ping_pb2.PingRequest], object())
    with pytest.raises(ContractValidationError, match="generated Protobuf message class"):
        ServiceSpec(PING_METHOD, invalid_message_type, ping_pb2.PingReply)

    non_message_class = cast(type[ping_pb2.PingRequest], str)
    with pytest.raises(ContractValidationError, match="generated Protobuf message class"):
        ServiceSpec(PING_METHOD, non_message_class, ping_pb2.PingReply)

    invalid_method = cast(descriptor.MethodDescriptor, object())
    with pytest.raises(ContractValidationError, match="requires a Protobuf MethodDescriptor"):
        ServiceSpec(invalid_method, ping_pb2.PingRequest, ping_pb2.PingReply)
