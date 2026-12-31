"""Unit tests for claimed Action execution and conditional release."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import (
    ActionSpec,
    GoalContext,
    Outcome,
    ServiceRejectedError,
    ServiceTimeoutError,
    ServiceUnavailableError,
)
from command_platform_sdk.platform.contract.v1 import error_pb2
from device_devkit import (
    AdapterContext,
    DeclarationTable,
    DeviceAdapter,
    DeviceInstance,
)
from device_manager import DeviceIndex
from device_manager.actions import ActionRoute
from device_manager.execution import (
    ClaimedActionExecutor,
    ClaimIdentity,
    PendingClaimReason,
    ReleaseResolution,
)

pytestmark = pytest.mark.unit

SITE_ID = "site-a"
DEVICE_ID = "UAV-001"
TASK_ID = "task-1"
NAVIGATE_UID = "navigation/navigate"
GOAL_ID = UUID("123e4567-e89b-42d3-a456-426614174000")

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


class _Resources:
    def get(self, name: str) -> object:
        raise KeyError(name)


@dataclass(slots=True)
class _ContextView:
    goal: navigation_pb2.NavigateGoal
    goal_id: UUID = GOAL_ID
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_event.is_set()


class _World:
    def __init__(self) -> None:
        self.handler_calls: list[UUID] = []
        self.handler_error: BaseException | None = None
        self.invalid_outcome = False
        declarations = DeclarationTable()

        async def handle(
            _instance: DeviceInstance,
            context: GoalContext[Any, Any],
        ) -> Outcome[Any]:
            self.handler_calls.append(context.goal_id)
            if self.handler_error is not None:
                raise self.handler_error
            if self.invalid_outcome:
                return cast(Outcome[Any], object())
            return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))

        declarations.register_action("fleet_a", NAVIGATE_UID, NAVIGATE_SPEC, handle)
        self.index = DeviceIndex(
            event_publisher=lambda _instance, _uid, _payload: None,
            state_publisher=lambda _instance, _state: None,
        )
        adapter = DeviceAdapter(
            AdapterContext(
                config_name="fleet_a",
                resources=_Resources(),
                declarations=declarations,
                host=self.index,
            ),
            object(),
        )
        self.instance = DeviceInstance(adapter, DEVICE_ID)
        self.index.get_or_create_instance(
            adapter=adapter,
            device_id=DEVICE_ID,
            factory=lambda: self.instance,
        )
        self.mark_online()
        self.route = ActionRoute(
            uid=NAVIGATE_UID,
            spec=NAVIGATE_SPEC,
            instance=self.instance,
            session_generation=self.instance.session_generation,
            handler=self.instance.action_handler(NAVIGATE_UID),
        )

    def mark_online(self) -> None:
        self.index.update_state(
            instance=self.instance,
            state=device_pb2.DeviceState(
                device_id=DEVICE_ID,
                connected=True,
                pose=geometry_pb2.Pose(
                    position=geometry_pb2.Position(
                        local=geometry_pb2.LocalPosition(
                            frame_id="map2",
                            x=10.0,
                            y=5.0,
                            z=0.0,
                        )
                    )
                ),
            ),
        )

    def mark_offline(self) -> None:
        self.index.update_state(
            instance=self.instance,
            state=device_pb2.DeviceState(
                device_id=DEVICE_ID,
                connected=False,
            ),
        )


type _AcquireResult = resource_pb2.AcquireResponse | BaseException
type _WithdrawResult = resource_pb2.WithdrawResponse | BaseException
type _ReleaseResult = resource_pb2.ReleaseResponse | BaseException
type _GetClaimResult = resource_pb2.GetResponse | BaseException


def _copy_claim(claim: resource_pb2.Claim) -> resource_pb2.Claim:
    copied = resource_pb2.Claim()
    copied.CopyFrom(claim)
    return copied


class _FakeResourceService:
    def __init__(
        self,
        *,
        acquire_result: _AcquireResult | None = None,
        withdraw_result: _WithdrawResult | None = None,
        release_result: _ReleaseResult | None = None,
        get_claim_result: _GetClaimResult | None = None,
        acquire_wait: asyncio.Event | None = None,
        release_wait: asyncio.Event | None = None,
        acquire_on_result: Callable[[resource_pb2.Claim], None] | None = None,
    ) -> None:
        self.acquire_result: _AcquireResult = (
            acquire_result
            if acquire_result is not None
            else resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)
        )
        self.withdraw_result: _WithdrawResult = (
            withdraw_result
            if withdraw_result is not None
            else resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_CLOSED)
        )
        self.release_result: _ReleaseResult = (
            release_result
            if release_result is not None
            else resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)
        )
        self.get_claim_result: _GetClaimResult = (
            get_claim_result
            if get_claim_result is not None
            else resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_CLOSED)
        )
        self.acquire_wait = acquire_wait
        self.release_wait = release_wait
        self.acquire_on_result = acquire_on_result
        self.acquire_started = asyncio.Event()
        self.release_started = asyncio.Event()
        self.release_results: deque[_ReleaseResult] = deque()
        self.acquire_calls: list[resource_pb2.Claim] = []
        self.withdraw_calls: list[resource_pb2.Claim] = []
        self.release_calls: list[resource_pb2.Claim] = []
        self.get_claim_calls: list[resource_pb2.Claim] = []

    async def acquire(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.AcquireResponse:
        del timeout
        self.acquire_calls.append(_copy_claim(claim))
        self.acquire_started.set()
        if self.acquire_wait is not None:
            await self.acquire_wait.wait()
        if self.acquire_on_result is not None:
            self.acquire_on_result(claim)
        result = self.acquire_result
        if isinstance(result, BaseException):
            raise result
        return result

    async def withdraw(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.WithdrawResponse:
        del timeout
        self.withdraw_calls.append(_copy_claim(claim))
        result = self.withdraw_result
        if isinstance(result, BaseException):
            raise result
        return result

    async def release(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.ReleaseResponse:
        del timeout
        self.release_calls.append(_copy_claim(claim))
        self.release_started.set()
        if self.release_wait is not None:
            await self.release_wait.wait()
        result = self.release_results.popleft() if self.release_results else self.release_result
        if isinstance(result, BaseException):
            raise result
        return result

    async def get_claim(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        del timeout
        self.get_claim_calls.append(_copy_claim(claim))
        result = self.get_claim_result
        if isinstance(result, BaseException):
            raise result
        return result


def _goal() -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=TASK_ID),
        device_id=DEVICE_ID,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=2.0,
                y=3.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )


def _context() -> _ContextView:
    return _ContextView(goal=_goal())


def _claim() -> ClaimIdentity:
    return ClaimIdentity(
        site_id=SITE_ID,
        resource_id=DEVICE_ID,
        task_id=TASK_ID,
        claim_id=str(GOAL_ID),
    )


def _executor(
    world: _World,
    service: _FakeResourceService,
    *,
    timeout: float = 2.0,
) -> ClaimedActionExecutor:
    return ClaimedActionExecutor(
        site_id=SITE_ID,
        index=world.index,
        resources=service,
        resource_timeout_s=timeout,
    )


def test_claim_identity_and_executor_validation() -> None:
    """Claim construction uses the exact Goal identity and validates startup inputs."""
    world = _World()
    service = _FakeResourceService()
    context = _context()
    identity = ClaimIdentity.from_context(
        site_id=SITE_ID,
        resource_id=DEVICE_ID,
        context=cast(GoalContext[Any, Any], context),
    )
    assert identity == _claim()
    assert identity.to_proto() == resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(
            site_id=SITE_ID,
            resource_id=DEVICE_ID,
        ),
        task_id=TASK_ID,
        claim_id=str(GOAL_ID),
    )
    with pytest.raises(ValueError, match="site_id"):
        ClaimedActionExecutor(site_id=" ", index=world.index, resources=service)
    with pytest.raises(ValueError, match="resource_timeout_s"):
        _executor(world, service, timeout=0.0)
    with pytest.raises(ValueError, match="resource_timeout_s"):
        _executor(world, service, timeout=math.nan)

    executor = _executor(world, service)
    executor.cancel(cast(GoalContext[Any, Any], context))
    assert service.acquire_calls == []


@pytest.mark.asyncio
async def test_acquire_outcome_and_cleanup_matrix() -> None:
    """BUSY/CLOSED never clean up; timeout and unknown results withdraw exactly once."""
    busy_world = _World()
    busy_service = _FakeResourceService(
        acquire_result=resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_BUSY)
    )
    busy = await _executor(busy_world, busy_service).execute(
        busy_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert busy == Outcome.aborted("DEVICE_BUSY")
    assert busy_service.acquire_calls == [_claim().to_proto()]
    assert busy_service.withdraw_calls == []
    assert busy_service.release_calls == []
    assert busy_world.handler_calls == []

    closed_world = _World()
    closed_service = _FakeResourceService(
        acquire_result=resource_pb2.AcquireResponse(
            status=resource_pb2.AcquireResponse.STATUS_CLOSED
        )
    )
    closed = await _executor(closed_world, closed_service).execute(
        closed_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert closed == Outcome.aborted("CLAIM_CLOSED")
    assert closed_service.withdraw_calls == []
    assert closed_service.release_calls == []
    assert closed_world.handler_calls == []

    timeout_world = _World()
    timeout_service = _FakeResourceService(acquire_result=ServiceTimeoutError(visible_replies=0))
    timeout = await _executor(timeout_world, timeout_service).execute(
        timeout_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert timeout == Outcome.aborted("CLAIM_UNKNOWN")
    assert timeout_service.withdraw_calls == [_claim().to_proto()]
    assert timeout_service.release_calls == []
    assert timeout_service.get_claim_calls == []
    assert timeout_world.handler_calls == []

    unavailable_world = _World()
    unavailable_service = _FakeResourceService(acquire_result=ServiceUnavailableError())
    unavailable_executor = _executor(unavailable_world, unavailable_service)
    unavailable = await unavailable_executor.execute(
        unavailable_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert unavailable == Outcome.aborted("CLAIM_UNKNOWN")
    assert unavailable_service.withdraw_calls == []
    assert any(
        "ServiceUnavailableError(NO_MATCHING_SERVICE)" in entry
        for entry in unavailable_executor.diagnostics
    )


@pytest.mark.asyncio
async def test_acquire_unknown_errors_invalid_responses_and_withdraw_failure() -> None:
    """All ambiguous acquisition failures remain non-executing and bounded to one cleanup."""
    world = _World()
    service = _FakeResourceService(
        acquire_result=ServiceRejectedError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_INVALID_REQUEST,
                reason="BAD_CLAIM",
                message="claim rejected",
            ),
            visible_replies=1,
        )
    )
    executor = _executor(world, service)
    rejected = await executor.execute(
        world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert rejected == Outcome.aborted("CLAIM_UNKNOWN")
    assert service.withdraw_calls == []
    assert "ServiceRejectedError(BAD_CLAIM)" in executor.diagnostics[0]

    runtime_world = _World()
    runtime_service = _FakeResourceService(acquire_result=RuntimeError("lost"))
    runtime_executor = _executor(runtime_world, runtime_service)
    runtime = await runtime_executor.execute(
        runtime_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert runtime == Outcome.aborted("CLAIM_UNKNOWN")
    assert runtime_service.withdraw_calls == [_claim().to_proto()]
    assert "RuntimeError" in runtime_executor.diagnostics[0]

    invalid_world = _World()
    invalid_service = _FakeResourceService(
        acquire_result=resource_pb2.AcquireResponse(),
        withdraw_result=ServiceTimeoutError(visible_replies=0),
    )
    invalid_executor = _executor(invalid_world, invalid_service)
    invalid = await invalid_executor.execute(
        invalid_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert invalid == Outcome.aborted("CLAIM_UNKNOWN")
    assert len(invalid_service.withdraw_calls) == 1
    assert any("INVALID_STATUS" in entry for entry in invalid_executor.diagnostics)
    assert any("ServiceTimeoutError" in entry for entry in invalid_executor.diagnostics)
    assert invalid_world.handler_calls == []


@pytest.mark.asyncio
async def test_cancel_before_during_and_after_acquire() -> None:
    """Cancellation chooses zero calls, one Withdraw, or one Release by exact phase."""
    pre_world = _World()
    pre_service = _FakeResourceService()
    pre_context = _context()
    pre_context.cancel_event.set()
    pre = await _executor(pre_world, pre_service).execute(
        pre_world.route,
        cast(GoalContext[Any, Any], pre_context),
    )
    assert pre == Outcome.canceled("USER_CANCEL")
    assert pre_service.acquire_calls == []
    assert pre_service.withdraw_calls == []
    assert pre_service.release_calls == []
    assert pre_world.handler_calls == []

    during_world = _World()
    during_service = _FakeResourceService(acquire_wait=asyncio.Event())
    during_executor = _executor(during_world, during_service)
    during_context = _context()
    during_task = asyncio.create_task(
        during_executor.execute(
            during_world.route,
            cast(GoalContext[Any, Any], during_context),
        )
    )
    await during_service.acquire_started.wait()
    during_context.cancel_event.set()
    during_executor.cancel(cast(GoalContext[Any, Any], during_context))
    during = await during_task
    assert during == Outcome.canceled("USER_CANCEL")
    assert during_service.withdraw_calls == [_claim().to_proto()]
    assert during_service.release_calls == []
    assert during_world.handler_calls == []
    assert during_service.acquire_wait is not None
    during_service.acquire_wait.set()
    assert during_world.handler_calls == []

    task_world = _World()
    task_service = _FakeResourceService(acquire_wait=asyncio.Event())
    task_executor = _executor(task_world, task_service)
    canceled_task = asyncio.create_task(
        task_executor.execute(
            task_world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    )
    await task_service.acquire_started.wait()
    canceled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await canceled_task
    assert task_service.withdraw_calls == [_claim().to_proto()]
    assert task_service.release_calls == []
    assert task_world.handler_calls == []

    post_world = _World()
    post_service = _FakeResourceService()
    post_executor = _executor(post_world, post_service)
    post_context = _context()

    def cancel_after_acquire(_claim: resource_pb2.Claim) -> None:
        post_context.cancel_event.set()

    post_service.acquire_on_result = cancel_after_acquire
    post = await post_executor.execute(
        post_world.route,
        cast(GoalContext[Any, Any], post_context),
    )
    assert post == Outcome.canceled("USER_CANCEL")
    assert post_service.withdraw_calls == []
    assert post_service.release_calls == [_claim().to_proto()]
    assert post_world.handler_calls == []


@pytest.mark.asyncio
async def test_post_grant_recheck_execution_and_stop_unconfirmed() -> None:
    """Granted claims recheck target state, execute once, and retain uncertain stops."""
    success_world = _World()
    success_service = _FakeResourceService()
    success_executor = _executor(success_world, success_service)
    succeeded = await success_executor.execute(
        success_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert succeeded == Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))
    assert success_world.handler_calls == [GOAL_ID]
    assert success_service.release_calls == [_claim().to_proto()]
    assert success_executor.pending_claims == frozenset()

    offline_world = _World()

    def go_offline(_claim: resource_pb2.Claim) -> None:
        offline_world.mark_offline()

    offline_service = _FakeResourceService(acquire_on_result=go_offline)
    offline = await _executor(offline_world, offline_service).execute(
        offline_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert offline == Outcome.aborted("DEVICE_OFFLINE")
    assert offline_service.release_calls == [_claim().to_proto()]
    assert offline_world.handler_calls == []

    reconnected = _World()

    def reconnect(_claim: resource_pb2.Claim) -> None:
        reconnected.instance.advance_session_generation()

    service = _FakeResourceService(acquire_on_result=reconnect)
    result = await _executor(reconnected, service).execute(
        reconnected.route, cast(GoalContext[Any, Any], _context())
    )
    assert result == Outcome.aborted("DEVICE_OFFLINE")
    assert service.release_calls == [_claim().to_proto()]
    assert reconnected.handler_calls == []

    error_world = _World()
    error_world.handler_error = RuntimeError("device failure")
    error_service = _FakeResourceService()
    error_executor = _executor(error_world, error_service)
    with pytest.raises(RuntimeError, match="device failure"):
        await error_executor.execute(
            error_world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    assert error_service.release_calls == []
    assert error_executor.pending_claim_reasons == {_claim(): PendingClaimReason.STOP_UNCONFIRMED}
    assert await error_executor.release_pending(_claim()) is ReleaseResolution.STOP_UNCONFIRMED
    assert error_service.release_calls == []
    assert error_executor.pending_claim_reasons == {_claim(): PendingClaimReason.STOP_UNCONFIRMED}

    cancel_world = _World()
    cancel_world.handler_error = asyncio.CancelledError()
    cancel_service = _FakeResourceService()
    cancel_executor = _executor(cancel_world, cancel_service)
    with pytest.raises(asyncio.CancelledError):
        await cancel_executor.execute(
            cancel_world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    assert cancel_service.release_calls == []
    assert cancel_executor.pending_claims == frozenset({_claim()})

    invalid_world = _World()
    invalid_world.invalid_outcome = True
    invalid_service = _FakeResourceService()
    invalid_executor = _executor(invalid_world, invalid_service)
    with pytest.raises(TypeError, match="must return Outcome"):
        await invalid_executor.execute(
            invalid_world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    assert invalid_service.release_calls == []
    assert invalid_executor.pending_claim_reasons == {_claim(): PendingClaimReason.STOP_UNCONFIRMED}
    assert any("INVALID_OUTCOME" in entry for entry in invalid_executor.diagnostics)


@pytest.mark.asyncio
async def test_duplicate_goal_execution_is_rejected_while_active() -> None:
    """Only one execute lifecycle may own a concrete Goal cancellation signal."""
    world = _World()
    service = _FakeResourceService(acquire_wait=asyncio.Event())
    executor = _executor(world, service)
    context = cast(GoalContext[Any, Any], _context())
    first = asyncio.create_task(executor.execute(world.route, context))
    await service.acquire_started.wait()
    with pytest.raises(RuntimeError, match="already executing"):
        await executor.execute(world.route, context)
    executor.cancel(context)
    assert await first == Outcome.canceled("USER_CANCEL")


@pytest.mark.asyncio
async def test_release_recovery_pending_claims_and_explicit_resend() -> None:
    """Lost Release replies use exact GetClaim verification and tracked resend."""
    granted_world = _World()
    granted_service = _FakeResourceService(
        release_result=ServiceTimeoutError(visible_replies=0),
        get_claim_result=resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED),
    )
    granted_executor = _executor(granted_world, granted_service)
    result = await granted_executor.execute(
        granted_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert result == Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))
    assert granted_service.release_calls == [_claim().to_proto()]
    assert granted_service.get_claim_calls == [_claim().to_proto()]
    assert granted_executor.pending_claim_reasons == {
        _claim(): PendingClaimReason.RELEASE_UNCONFIRMED
    }
    assert any("GRANTED" in entry for entry in granted_executor.diagnostics)

    granted_service.release_result = resource_pb2.ReleaseResponse(
        status=resource_pb2.ReleaseResponse.STATUS_RELEASED
    )
    resolution = await granted_executor.release_pending(_claim())
    assert resolution is ReleaseResolution.RELEASED
    assert granted_executor.pending_claims == frozenset()
    assert granted_executor.pending_claim_reasons == {}
    assert granted_executor.pending_claim_details == {}
    assert granted_service.release_calls == [
        _claim().to_proto(),
        _claim().to_proto(),
    ]
    assert await granted_executor.release_pending(_claim()) is ReleaseResolution.NOT_TRACKED
    assert len(granted_service.release_calls) == 2


@pytest.mark.asyncio
async def test_release_closed_mismatch_and_unknown_resolution_paths() -> None:
    """Only CLOSED or RELEASED resolves a pending release; ambiguity stays tracked."""
    closed_world = _World()
    closed_service = _FakeResourceService(
        release_result=ServiceTimeoutError(visible_replies=0),
        get_claim_result=resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_CLOSED),
    )
    closed_executor = _executor(closed_world, closed_service)
    closed_result = await closed_executor.execute(
        closed_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert closed_result == Outcome.succeeded(
        navigation_pb2.NavigateResult(remaining_distance_m=0.0)
    )
    assert closed_executor.pending_claims == frozenset()
    assert closed_service.get_claim_calls == [_claim().to_proto()]
    assert await closed_executor.release_pending(_claim()) is ReleaseResolution.NOT_TRACKED

    mismatch_world = _World()
    mismatch_service = _FakeResourceService(
        release_result=resource_pb2.ReleaseResponse(
            status=resource_pb2.ReleaseResponse.STATUS_MISMATCH
        )
    )
    mismatch_executor = _executor(mismatch_world, mismatch_service)
    await mismatch_executor.execute(
        mismatch_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert mismatch_executor.pending_claim_reasons == {
        _claim(): PendingClaimReason.RELEASE_UNCONFIRMED
    }
    assert mismatch_service.get_claim_calls == []
    assert any("MISMATCH" in entry for entry in mismatch_executor.diagnostics)
    assert await mismatch_executor.release_pending(_claim()) is ReleaseResolution.PENDING
    assert mismatch_executor.pending_claims == frozenset({_claim()})

    not_found_world = _World()
    not_found_service = _FakeResourceService(
        release_result=resource_pb2.ReleaseResponse(),
        get_claim_result=resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_NOT_FOUND),
    )
    not_found_executor = _executor(not_found_world, not_found_service)
    await not_found_executor.execute(
        not_found_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert not_found_executor.pending_claims == frozenset({_claim()})
    assert any("INVALID_STATUS" in entry for entry in not_found_executor.diagnostics)
    assert any("STATUS_6" in entry for entry in not_found_executor.diagnostics)

    unknown_world = _World()
    unknown_service = _FakeResourceService(
        release_result=ServiceTimeoutError(visible_replies=0),
        get_claim_result=ServiceUnavailableError(),
    )
    unknown_executor = _executor(unknown_world, unknown_service)
    await unknown_executor.execute(
        unknown_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert unknown_executor.pending_claims == frozenset({_claim()})
    assert any(
        "ServiceUnavailableError(NO_MATCHING_SERVICE)" in entry
        for entry in unknown_executor.diagnostics
    )


@pytest.mark.asyncio
async def test_release_pending_is_single_flight_per_claim() -> None:
    """Concurrent explicit confirmations do not send duplicate Release requests."""
    world = _World()
    service = _FakeResourceService(
        release_result=ServiceTimeoutError(visible_replies=0),
        get_claim_result=resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED),
    )
    executor = _executor(world, service)
    await executor.execute(
        world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert executor.pending_claims == frozenset({_claim()})

    service.release_result = resource_pb2.ReleaseResponse(
        status=resource_pb2.ReleaseResponse.STATUS_RELEASED
    )
    service.release_wait = asyncio.Event()
    service.release_started = asyncio.Event()
    first = asyncio.create_task(executor.release_pending(_claim()))
    await service.release_started.wait()
    assert await executor.release_pending(_claim()) is ReleaseResolution.PENDING
    assert len(service.release_calls) == 2
    service.release_wait.set()
    assert await first is ReleaseResolution.RELEASED
    assert executor.pending_claims == frozenset()
    assert len(service.release_calls) == 2


class _SessionLossError(RuntimeError):
    def __init__(self) -> None:
        self.session_id = 7
        self.operation_id = "op-1"
        super().__init__("session lost")


@pytest.mark.asyncio
async def test_confirm_stopped_only_releases_matching_stop_unconfirmed_claim() -> None:
    """Manual confirmation releases only the matching unresolved stop claim."""
    world = _World()
    world.handler_error = _SessionLossError()
    service = _FakeResourceService()
    executor = _executor(world, service)
    with pytest.raises(_SessionLossError):
        await executor.execute(
            world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    assert executor.pending_claim_reasons == {_claim(): PendingClaimReason.STOP_UNCONFIRMED}
    assert executor.pending_claim_details == {
        _claim(): "fleet_a:_SessionLossError(session_id=7,operation_id=op-1)"
    }

    unknown = ClaimIdentity(
        site_id=SITE_ID,
        resource_id=DEVICE_ID,
        task_id=TASK_ID,
        claim_id="00000000-0000-4000-8000-000000000001",
    )
    assert await executor.confirm_stopped(unknown) is ReleaseResolution.NOT_TRACKED
    assert service.release_calls == []

    service.release_result = ServiceTimeoutError(visible_replies=0)
    service.get_claim_result = resource_pb2.GetResponse(
        status=resource_pb2.GetResponse.STATUS_GRANTED
    )
    assert await executor.confirm_stopped(_claim()) is ReleaseResolution.PENDING
    assert executor.pending_claim_reasons == {_claim(): PendingClaimReason.STOP_UNCONFIRMED}
    assert executor.pending_claim_details
    assert len(service.release_calls) == 1

    service.release_result = resource_pb2.ReleaseResponse(
        status=resource_pb2.ReleaseResponse.STATUS_RELEASED
    )
    assert await executor.confirm_stopped(_claim()) is ReleaseResolution.RELEASED
    assert executor.pending_claims == frozenset()
    assert executor.pending_claim_details == {}
    assert len(service.release_calls) == 2
    assert await executor.confirm_stopped(_claim()) is ReleaseResolution.NOT_TRACKED
    assert len(service.release_calls) == 2


@pytest.mark.asyncio
async def test_confirm_stopped_refuses_release_only_claim_and_is_single_flight() -> None:
    """Release-only pending claims are not stop confirmations, and confirmations serialize."""
    release_world = _World()
    release_service = _FakeResourceService(
        release_result=ServiceTimeoutError(visible_replies=0),
        get_claim_result=resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED),
    )
    release_executor = _executor(release_world, release_service)
    await release_executor.execute(
        release_world.route,
        cast(GoalContext[Any, Any], _context()),
    )
    assert release_executor.pending_claim_reasons == {
        _claim(): PendingClaimReason.RELEASE_UNCONFIRMED
    }
    assert await release_executor.confirm_stopped(_claim()) is ReleaseResolution.NOT_TRACKED
    assert len(release_service.release_calls) == 1

    stop_world = _World()
    stop_world.handler_error = _SessionLossError()
    stop_service = _FakeResourceService()
    stop_executor = _executor(stop_world, stop_service)
    with pytest.raises(_SessionLossError):
        await stop_executor.execute(
            stop_world.route,
            cast(GoalContext[Any, Any], _context()),
        )
    stop_service.release_result = resource_pb2.ReleaseResponse(
        status=resource_pb2.ReleaseResponse.STATUS_RELEASED
    )
    stop_service.release_wait = asyncio.Event()
    stop_service.release_started = asyncio.Event()
    first = asyncio.create_task(stop_executor.confirm_stopped(_claim()))
    await stop_service.release_started.wait()
    assert await stop_executor.confirm_stopped(_claim()) is ReleaseResolution.PENDING
    assert len(stop_service.release_calls) == 1
    stop_service.release_wait.set()
    assert await first is ReleaseResolution.RELEASED
    assert stop_executor.pending_claims == frozenset()
    assert len(stop_service.release_calls) == 1
