"""Validated generic bindings for generated service and action descriptors."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, cast

from google.protobuf import descriptor, message

from command_platform_sdk.platform.contract.v1 import options_pb2


class ContractValidationError(ValueError):
    """Raised when a generated descriptor does not match a declared binding."""


class _MessageClass(Protocol):
    """Runtime view of a generated Protobuf message class."""

    DESCRIPTOR: descriptor.Descriptor


type ServiceHandler[RequestT: message.Message, ResponseT: message.Message] = Callable[
    [RequestT], Awaitable[ResponseT]
]


def _message_descriptor(
    message_type: object,
    *,
    label: str,
    method: descriptor.MethodDescriptor,
) -> descriptor.Descriptor:
    """Return a generated message descriptor after validating the Python type."""
    if not isinstance(message_type, type) or not issubclass(message_type, message.Message):
        raise ContractValidationError(
            f"{method.full_name} {label} must be a generated Protobuf message class"
        )
    message_class = cast(_MessageClass, message_type)
    return message_class.DESCRIPTOR


def _validate_method(method: object) -> None:
    """Require a unary method descriptor for every public binding."""
    if not isinstance(method, descriptor.MethodDescriptor):
        raise ContractValidationError("binding requires a Protobuf MethodDescriptor")
    if method.client_streaming or method.server_streaming:
        raise ContractValidationError(f"{method.full_name} must be a unary method")


def _validate_message_binding(
    message_type: object,
    expected: descriptor.Descriptor,
    *,
    label: str,
    method: descriptor.MethodDescriptor,
) -> None:
    """Require one message class to match the method descriptor's expected type."""
    actual = _message_descriptor(message_type, label=label, method=method)
    if actual.full_name != expected.full_name:
        raise ContractValidationError(
            f"{method.full_name} {label} must be {expected.full_name}, got {actual.full_name}"
        )


def _action_options(
    method: descriptor.MethodDescriptor,
) -> options_pb2.ActionMethodOptions | None:
    """Return the Action method option when present."""
    options = method.GetOptions()
    if not options.HasExtension(
        options_pb2.action  # pyright: ignore[reportArgumentType]
    ):
        return None
    value: object = options.Extensions[  # pyright: ignore[reportArgumentType, reportUnknownVariableType]
        options_pb2.action  # pyright: ignore[reportArgumentType]
    ]
    if not isinstance(value, options_pb2.ActionMethodOptions):
        raise ContractValidationError(f"{method.full_name} has an invalid Action option payload")
    return value


def _normalize_type_name(raw_name: str, *, method: descriptor.MethodDescriptor) -> str:
    """Normalize a leading-dot Protobuf full name for descriptor-pool lookup."""
    full_name = raw_name[1:] if raw_name.startswith(".") else raw_name
    if not full_name or full_name != full_name.strip() or full_name.startswith("."):
        raise ContractValidationError(
            f"{method.full_name} Action feedback_type must be a valid non-empty full name"
        )
    return full_name


@dataclass(frozen=True)
class ServiceSpec[RequestT: message.Message, ResponseT: message.Message]:
    """Validated unary request/response binding for one generated RPC method."""

    method: descriptor.MethodDescriptor
    request_type: type[RequestT]
    response_type: type[ResponseT]

    def __post_init__(self) -> None:
        _validate_method(self.method)
        _validate_message_binding(
            self.request_type,
            self.method.input_type,
            label="request_type",
            method=self.method,
        )
        _validate_message_binding(
            self.response_type,
            self.method.output_type,
            label="response_type",
            method=self.method,
        )
        if _action_options(self.method) is not None:
            raise ContractValidationError(
                f"{self.method.full_name} declares an Action option and requires ActionSpec"
            )

    @property
    def contract(self) -> str:
        """Return the full Protobuf method name used as the wire contract identity."""
        return self.method.full_name


@dataclass(frozen=True)
class ActionSpec[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Validated Action binding with explicit Goal, Feedback, and Result types."""

    method: descriptor.MethodDescriptor
    goal_type: type[GoalT]
    feedback_type: type[FeedbackT]
    result_type: type[ResultT]

    def __post_init__(self) -> None:
        _validate_method(self.method)
        _validate_message_binding(
            self.goal_type,
            self.method.input_type,
            label="goal_type",
            method=self.method,
        )
        _validate_message_binding(
            self.result_type,
            self.method.output_type,
            label="result_type",
            method=self.method,
        )

        action_options = _action_options(self.method)
        if action_options is None:
            raise ContractValidationError(
                f"{self.method.full_name} is missing the platform.contract.v1.action option"
            )
        feedback_name = _normalize_type_name(
            action_options.feedback_type,
            method=self.method,
        )
        try:
            resolved_feedback = self.method.containing_service.file.pool.FindMessageTypeByName(
                feedback_name
            )
        except KeyError:
            raise ContractValidationError(
                f"{self.method.full_name} references unknown feedback type "
                f"{action_options.feedback_type!r}"
            ) from None
        actual_feedback = _message_descriptor(
            self.feedback_type,
            label="feedback_type",
            method=self.method,
        )
        if resolved_feedback.full_name != actual_feedback.full_name:
            raise ContractValidationError(
                f"{self.method.full_name} feedback_type declares {resolved_feedback.full_name}, "
                f"got {actual_feedback.full_name}"
            )

    @property
    def contract(self) -> str:
        """Return the full Protobuf method name used as the wire contract identity."""
        return self.method.full_name
