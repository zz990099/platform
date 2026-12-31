"""Public Task Control Service bindings and stable event UID."""

from __future__ import annotations

from dataclasses import dataclass

from google.protobuf import message

from command_platform.tasks.v1 import task_control_pb2
from command_platform_sdk import ContractValidationError, ServiceSpec, validate_uid

TASK_SUBMIT_UID = "tasks/submit"
TASK_GET_UID = "tasks/get"
TASK_LIST_UID = "tasks/list"
TASK_CANCEL_UID = "tasks/cancel"
TASK_LIST_TYPES_UID = "tasks/list_types"
TASK_STATE_UID = validate_uid("tasks/state")

_TASK_CONTROL_SERVICE = task_control_pb2.DESCRIPTOR.services_by_name["TaskControlService"]
SUBMIT_TASK_SPEC: ServiceSpec[
    task_control_pb2.SubmitTaskRequest,
    task_control_pb2.SubmitTaskResponse,
] = ServiceSpec(
    _TASK_CONTROL_SERVICE.methods_by_name["SubmitTask"],
    task_control_pb2.SubmitTaskRequest,
    task_control_pb2.SubmitTaskResponse,
)
GET_TASK_SPEC: ServiceSpec[
    task_control_pb2.GetTaskRequest,
    task_control_pb2.GetTaskResponse,
] = ServiceSpec(
    _TASK_CONTROL_SERVICE.methods_by_name["GetTask"],
    task_control_pb2.GetTaskRequest,
    task_control_pb2.GetTaskResponse,
)
LIST_TASKS_SPEC: ServiceSpec[
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
] = ServiceSpec(
    _TASK_CONTROL_SERVICE.methods_by_name["ListTasks"],
    task_control_pb2.ListTasksRequest,
    task_control_pb2.ListTasksResponse,
)
CANCEL_TASK_SPEC: ServiceSpec[
    task_control_pb2.CancelTaskRequest,
    task_control_pb2.CancelTaskResponse,
] = ServiceSpec(
    _TASK_CONTROL_SERVICE.methods_by_name["CancelTask"],
    task_control_pb2.CancelTaskRequest,
    task_control_pb2.CancelTaskResponse,
)
LIST_TASK_TYPES_SPEC: ServiceSpec[
    task_control_pb2.ListTaskTypesRequest,
    task_control_pb2.ListTaskTypesResponse,
] = ServiceSpec(
    _TASK_CONTROL_SERVICE.methods_by_name["ListTaskTypes"],
    task_control_pb2.ListTaskTypesRequest,
    task_control_pb2.ListTaskTypesResponse,
)


@dataclass(frozen=True, slots=True)
class TaskServiceBinding[
    RequestT: message.Message,
    ResponseT: message.Message,
]:
    """One validated Task Control Service UID and typed contract binding."""

    uid: str
    spec: ServiceSpec[RequestT, ResponseT]

    def __post_init__(self) -> None:
        validate_uid(self.uid)


@dataclass(frozen=True, slots=True)
class TaskControlServiceBindings:
    """The five unique Task Control Service bindings and one LIVE state event UID."""

    submit: TaskServiceBinding[
        task_control_pb2.SubmitTaskRequest,
        task_control_pb2.SubmitTaskResponse,
    ]
    get: TaskServiceBinding[
        task_control_pb2.GetTaskRequest,
        task_control_pb2.GetTaskResponse,
    ]
    list: TaskServiceBinding[
        task_control_pb2.ListTasksRequest,
        task_control_pb2.ListTasksResponse,
    ]
    cancel: TaskServiceBinding[
        task_control_pb2.CancelTaskRequest,
        task_control_pb2.CancelTaskResponse,
    ]
    list_types: TaskServiceBinding[
        task_control_pb2.ListTaskTypesRequest,
        task_control_pb2.ListTaskTypesResponse,
    ]

    def __post_init__(self) -> None:
        bindings = (
            ("SubmitTask", self.submit),
            ("GetTask", self.get),
            ("ListTasks", self.list),
            ("CancelTask", self.cancel),
            ("ListTaskTypes", self.list_types),
        )
        if len({binding.uid for _, binding in bindings}) != len(bindings):
            raise ContractValidationError("task Service UIDs must be distinct")
        if TASK_STATE_UID in {binding.uid for _, binding in bindings}:
            raise ContractValidationError("task state event UID must differ from Service UIDs")
        expected_service = "command_platform.tasks.v1.TaskControlService"
        for method_name, binding in bindings:
            method = binding.spec.method
            if (
                method.name != method_name
                or method.containing_service.full_name != expected_service
            ):
                raise ContractValidationError(
                    f"task binding {binding.uid!r} must bind {expected_service}.{method_name}"
                )

    @property
    def state_uid(self) -> str:
        """Return the fixed LIVE TaskSummary UID."""
        return TASK_STATE_UID


TASK_CONTROL_SERVICE_BINDINGS = TaskControlServiceBindings(
    submit=TaskServiceBinding(TASK_SUBMIT_UID, SUBMIT_TASK_SPEC),
    get=TaskServiceBinding(TASK_GET_UID, GET_TASK_SPEC),
    list=TaskServiceBinding(TASK_LIST_UID, LIST_TASKS_SPEC),
    cancel=TaskServiceBinding(TASK_CANCEL_UID, CANCEL_TASK_SPEC),
    list_types=TaskServiceBinding(TASK_LIST_TYPES_UID, LIST_TASK_TYPES_SPEC),
)

__all__ = [
    "CANCEL_TASK_SPEC",
    "GET_TASK_SPEC",
    "LIST_TASKS_SPEC",
    "LIST_TASK_TYPES_SPEC",
    "SUBMIT_TASK_SPEC",
    "TASK_CANCEL_UID",
    "TASK_CONTROL_SERVICE_BINDINGS",
    "TASK_GET_UID",
    "TASK_LIST_TYPES_UID",
    "TASK_LIST_UID",
    "TASK_STATE_UID",
    "TASK_SUBMIT_UID",
    "TaskControlServiceBindings",
    "TaskServiceBinding",
]
