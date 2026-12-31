"""Node-backed Task Control runtime exposing five Services and one LIVE event."""

from __future__ import annotations

from types import TracebackType
from typing import Self, cast

import zenoh

from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_runtime import MetricsRegistry, SiteAdmissionGate
from command_platform_sdk import Node, ServiceHandlerError
from command_platform_sdk.platform.contract.v1 import error_pb2
from task_control.config import TaskControlConfig
from task_control.manager import TaskControlError, TaskControlReason, TaskManager
from task_control.models import ActionClientLike
from task_control.registry import TaskRegistry

_ERROR_CODES: dict[TaskControlReason, error_pb2.ErrorCode] = {
    TaskControlReason.INVALID_REQUEST: error_pb2.ERROR_CODE_INVALID_REQUEST,
    TaskControlReason.UNKNOWN_TASK_TYPE: error_pb2.ERROR_CODE_INVALID_REQUEST,
    TaskControlReason.INVALID_TASK_PARAMS: error_pb2.ERROR_CODE_INVALID_REQUEST,
    TaskControlReason.REQUEST_CONFLICT: error_pb2.ERROR_CODE_REJECTED,
    TaskControlReason.BUSY: error_pb2.ERROR_CODE_BUSY,
    TaskControlReason.SERVER_CLOSING: error_pb2.ERROR_CODE_SERVER_CLOSING,
    TaskControlReason.TASK_NOT_FOUND: error_pb2.ERROR_CODE_REJECTED,
    TaskControlReason.INTERNAL_ERROR: error_pb2.ERROR_CODE_INTERNAL,
}


class ActiveTasksError(RuntimeError):
    """Raised when Task Control cannot close while tasks remain actively tracked."""

    def __init__(self, active_count: int) -> None:
        super().__init__(f"task control still has {active_count} active task(s)")
        self.active_count = active_count


def _service_error(exc: TaskControlError) -> ServiceHandlerError:
    return ServiceHandlerError(
        error_pb2.Error(
            code=_ERROR_CODES[exc.reason],
            reason=exc.reason.value,
            message=exc.detail,
        )
    )


class TaskControlServer:
    """Own one Node with all Task Control clients, Services, and state publishing."""

    def __init__(
        self,
        *,
        config: TaskControlConfig,
        session: zenoh.Session,
        node: Node,
        registry: TaskRegistry,
        manager: TaskManager,
        site_admission: SiteAdmissionGate | None = None,
    ) -> None:
        self._config = config
        self._session = session
        self._node = node
        self._registry = registry
        self._manager = manager
        self._site_admission = site_admission
        self._closed = False

    @classmethod
    async def start(
        cls,
        config: TaskControlConfig,
        *,
        session: zenoh.Session,
        registry: TaskRegistry | None = None,
        site_admission: SiteAdmissionGate | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> Self:
        """Create all communication entities and roll back the Node on failure."""
        active_registry = TaskRegistry.load() if registry is None else registry
        node = Node("task-control", session)
        bindings = TASK_CONTROL_SERVICE_BINDINGS
        try:
            clients: dict[str, ActionClientLike] = {}
            for uid, spec in active_registry.action_specs.items():
                clients[uid] = cast(
                    ActionClientLike,
                    node.create_action_client(uid, spec),
                )
            publisher = node.create_publisher(bindings.state_uid, task_pb2.TaskSummary)
            manager = TaskManager(
                active_registry,
                clients=clients,
                max_tasks=config.max_tasks,
                result_timeout_s=config.result_timeout_s,
                publisher=publisher.publish,
                admission=site_admission,
                metrics=metrics,
            )

            async def submit(
                request: task_control_pb2.SubmitTaskRequest,
            ) -> task_control_pb2.SubmitTaskResponse:
                try:
                    return manager.submit(request)
                except TaskControlError as exc:
                    raise _service_error(exc) from exc

            async def get(
                request: task_control_pb2.GetTaskRequest,
            ) -> task_control_pb2.GetTaskResponse:
                try:
                    return manager.get(request)
                except TaskControlError as exc:
                    raise _service_error(exc) from exc

            async def list_tasks(
                request: task_control_pb2.ListTasksRequest,
            ) -> task_control_pb2.ListTasksResponse:
                return manager.list_tasks(request)

            async def cancel(
                request: task_control_pb2.CancelTaskRequest,
            ) -> task_control_pb2.CancelTaskResponse:
                try:
                    return manager.cancel(request)
                except TaskControlError as exc:
                    raise _service_error(exc) from exc

            async def list_types(
                request: task_control_pb2.ListTaskTypesRequest,
            ) -> task_control_pb2.ListTaskTypesResponse:
                return manager.list_task_types(request)

            node.create_service(bindings.submit.uid, bindings.submit.spec, submit)
            node.create_service(bindings.get.uid, bindings.get.spec, get)
            node.create_service(bindings.list.uid, bindings.list.spec, list_tasks)
            node.create_service(bindings.cancel.uid, bindings.cancel.spec, cancel)
            node.create_service(bindings.list_types.uid, bindings.list_types.spec, list_types)
        except BaseException:
            await node.close()
            raise

        return cls(
            config=config,
            session=session,
            node=node,
            registry=active_registry,
            manager=manager,
            site_admission=site_admission,
        )

    @property
    def config(self) -> TaskControlConfig:
        """Return the validated startup configuration."""
        return self._config

    @property
    def session(self) -> zenoh.Session:
        """Return the caller-owned Session used by this runtime."""
        return self._session

    @property
    def node(self) -> Node:
        """Return the owned SDK Node."""
        return self._node

    @property
    def registry(self) -> TaskRegistry:
        """Return the read-only task registry used by this runtime."""
        return self._registry

    @property
    def manager(self) -> TaskManager:
        """Return the single TaskManager shared by all five Services."""
        return self._manager

    @property
    def site_admission(self) -> SiteAdmissionGate | None:
        """Return the optional deployment admission gate read by TaskManager."""
        return self._site_admission

    @property
    def active_task_count(self) -> int:
        """Return the number of tasks still under active tracking."""
        return self._manager.active_task_count

    @property
    def is_closed(self) -> bool:
        """Return whether this runtime has closed its Node."""
        return self._closed

    def stop_accepting(self) -> None:
        """Stop new task intents while leaving existing task operations available."""
        self._manager.stop_accepting()

    async def wait_until_no_active(self) -> None:
        """Wait until no registered task remains under active tracking."""
        await self._manager.wait_until_no_active()

    async def close(self) -> None:
        """Stop admission and close the Node only after active tracking has ended."""
        if self._closed:
            return
        self._manager.stop_accepting()
        active_count = self._manager.active_task_count
        if active_count:
            raise ActiveTasksError(active_count)
        await self._manager.wait_for_background_tasks()
        await self._node.close()
        self._closed = True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()


__all__ = ["ActiveTasksError", "TaskControlServer"]
