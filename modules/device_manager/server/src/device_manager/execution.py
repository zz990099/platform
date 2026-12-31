"""Claimed Action execution through the Resource Service binding."""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, Self, cast
from uuid import UUID

from command_platform.common.v1 import task_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    ResourceValidationError,
    validate_acquire_response,
    validate_claim,
    validate_get_claim_response,
    validate_release_response,
    validate_withdraw_response,
)
from command_platform_runtime import MetricsRegistry
from command_platform_sdk import (
    GoalContext,
    Node,
    Outcome,
    ServiceCallError,
    ServiceClient,
    ServiceRejectedError,
    ServiceUnavailableError,
)
from device_manager.actions import (
    ActionRoute,
    recheck_action_route,
)
from device_manager.index import DeviceIndex

_DEFAULT_RESOURCE_TIMEOUT_S = 2.0
_MAX_DIAGNOSTICS = 32
_LOGGER = logging.getLogger(__name__)


class _TaskGoal(Protocol):
    header: task_pb2.TaskHeader
    device_id: str


@dataclass(frozen=True, slots=True)
class ClaimIdentity:
    """Immutable four-part claim identity used for every Resource Service call."""

    site_id: str
    resource_id: str
    task_id: str
    claim_id: str

    @classmethod
    def from_context(
        cls,
        *,
        site_id: str,
        resource_id: str,
        context: GoalContext[Any, Any],
    ) -> Self:
        """Build and validate the exact claim for one Action Goal."""
        goal = cast(_TaskGoal, context.goal)
        identity = cls(
            site_id=site_id,
            resource_id=resource_id,
            task_id=goal.header.task_id,
            claim_id=str(context.goal_id),
        )
        validate_claim(identity.to_proto(), expected_site_id=site_id)
        return identity

    def to_proto(self) -> resource_pb2.Claim:
        """Return a fresh generated Claim message for one Service call."""
        return resource_pb2.Claim(
            resource=resource_pb2.ResourceKey(
                site_id=self.site_id,
                resource_id=self.resource_id,
            ),
            task_id=self.task_id,
            claim_id=self.claim_id,
        )


class PendingClaimReason(StrEnum):
    """Why one exact claim remains unresolved in this process."""

    RELEASE_UNCONFIRMED = "RELEASE_UNCONFIRMED"
    STOP_UNCONFIRMED = "STOP_UNCONFIRMED"


class ReleaseResolution(StrEnum):
    """Result of one release attempt or explicit pending-claim confirmation."""

    RELEASED = "RELEASED"
    CLOSED = "CLOSED"
    PENDING = "PENDING"
    NOT_TRACKED = "NOT_TRACKED"
    STOP_UNCONFIRMED = "STOP_UNCONFIRMED"


class ResourceClaimService(Protocol):
    """Async Resource Service operations used by claimed Action execution."""

    async def acquire(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.AcquireResponse:
        """Acquire one exact claim."""
        ...

    async def withdraw(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.WithdrawResponse:
        """Close one claim without using it."""
        ...

    async def release(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.ReleaseResponse:
        """Release one exact active claim."""
        ...

    async def get_claim(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        """Verify one exact claim through resources/get_claim."""
        ...


class ZenohResourceClaimService:
    """Node-owned Service clients for the four Resource operations used here."""

    def __init__(
        self,
        *,
        acquire: ServiceClient[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse],
        release: ServiceClient[resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse],
        withdraw: ServiceClient[resource_pb2.WithdrawRequest, resource_pb2.WithdrawResponse],
        get_claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse],
    ) -> None:
        self._acquire = acquire
        self._release = release
        self._withdraw = withdraw
        self._get_claim = get_claim

    @classmethod
    def from_node(cls, node: Node) -> Self:
        """Create the four SDK clients on a Node that retains their close ownership."""
        bindings = RESOURCE_SERVICE_BINDINGS
        return cls(
            acquire=node.create_client(bindings.acquire.uid, bindings.acquire.spec),
            release=node.create_client(bindings.release.uid, bindings.release.spec),
            withdraw=node.create_client(bindings.withdraw.uid, bindings.withdraw.spec),
            get_claim=node.create_client(bindings.get_claim.uid, bindings.get_claim.spec),
        )

    @property
    def is_matching(self) -> bool:
        """Return whether all four Resource Service providers are visible."""
        return all(
            (
                self._acquire.is_matching,
                self._release.is_matching,
                self._withdraw.is_matching,
                self._get_claim.is_matching,
            )
        )

    async def acquire(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.AcquireResponse:
        return await self._acquire.call(
            resource_pb2.AcquireRequest(claim=claim),
            timeout=timeout,
        )

    async def withdraw(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.WithdrawResponse:
        return await self._withdraw.call(
            resource_pb2.WithdrawRequest(claim=claim),
            timeout=timeout,
        )

    async def release(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.ReleaseResponse:
        return await self._release.call(
            resource_pb2.ReleaseRequest(claim=claim),
            timeout=timeout,
        )

    async def get_claim(
        self,
        claim: resource_pb2.Claim,
        *,
        timeout: float,
    ) -> resource_pb2.GetResponse:
        return await self._get_claim.call(
            resource_pb2.GetRequest(claim=claim),
            timeout=timeout,
        )


class ClaimedActionExecutor:
    """Action executor that acquires and conditionally releases one claim per Goal."""

    def __init__(
        self,
        *,
        site_id: str,
        index: DeviceIndex,
        resources: ResourceClaimService,
        resource_timeout_s: float = _DEFAULT_RESOURCE_TIMEOUT_S,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        if not site_id.strip():
            raise ValueError("site_id must be a non-empty string")
        if not math.isfinite(resource_timeout_s) or resource_timeout_s <= 0.0:
            raise ValueError("resource_timeout_s must be a positive finite number")
        self._site_id = site_id
        self._index = index
        self._resources = resources
        self._resource_timeout_s = float(resource_timeout_s)
        self._metrics = metrics
        self._cancel_events: dict[UUID, asyncio.Event] = {}
        self._pending_claims: dict[ClaimIdentity, PendingClaimReason] = {}
        self._pending_details: dict[ClaimIdentity, str] = {}
        self._releasing: set[ClaimIdentity] = set()
        self._diagnostics: deque[str] = deque(maxlen=_MAX_DIAGNOSTICS)
        self._update_pending_gauge()

    @property
    def pending_claims(self) -> frozenset[ClaimIdentity]:
        """Return the exact claims retained for explicit later verification."""
        return frozenset(self._pending_claims)

    @property
    def pending_claim_reasons(self) -> dict[ClaimIdentity, PendingClaimReason]:
        """Return a copy of pending claims and their first unresolved reason."""
        return dict(self._pending_claims)

    @property
    def pending_claim_details(self) -> dict[ClaimIdentity, str]:
        """Return the first diagnostic detail retained for each pending claim."""
        return dict(self._pending_details)

    @property
    def diagnostics(self) -> tuple[str, ...]:
        """Return bounded, secret-free diagnostics for failed cleanup attempts."""
        return tuple(self._diagnostics)

    def cancel(self, context: GoalContext[Any, Any]) -> None:
        """Wake an in-flight acquisition when the SDK accepts cooperative cancel."""
        event = self._cancel_events.get(context.goal_id)
        if event is not None:
            event.set()

    async def execute(
        self,
        route: ActionRoute,
        context: GoalContext[Any, Any],
    ) -> Outcome[Any]:
        """Acquire, recheck, execute, and settle one exact Action claim."""
        cancel_event = asyncio.Event()
        existing = self._cancel_events.get(context.goal_id)
        if existing is not None:
            raise RuntimeError(f"Action Goal {context.goal_id} is already executing")
        self._cancel_events[context.goal_id] = cancel_event
        try:
            if context.cancel_requested:
                return Outcome.canceled("USER_CANCEL")

            claim = ClaimIdentity.from_context(
                site_id=self._site_id,
                resource_id=route.instance.device_id,
                context=context,
            )
            _LOGGER.info(
                "device action goal started",
                extra={
                    "event": "device_goal_started",
                    "task_id": claim.task_id,
                    "goal_id": claim.claim_id,
                    "claim_id": claim.claim_id,
                    "device_id": claim.resource_id,
                },
            )
            acquire_outcome = await self._acquire_claim(claim, cancel_event)
            if acquire_outcome is not None:
                return acquire_outcome
            _LOGGER.info(
                "device resource claim acquired",
                extra={
                    "event": "resource_claim_acquired",
                    "task_id": claim.task_id,
                    "goal_id": claim.claim_id,
                    "claim_id": claim.claim_id,
                    "device_id": claim.resource_id,
                },
            )

            if cancel_event.is_set() or context.cancel_requested:
                await self._release_claim(claim)
                return Outcome.canceled("USER_CANCEL")

            route_failure = recheck_action_route(route, index=self._index)
            if route_failure is not None:
                await self._release_claim(claim)
                return Outcome.aborted(route_failure.reason)

            try:
                outcome = await route.handler(route.instance, context)
            except asyncio.CancelledError:
                self._record_pending(
                    claim,
                    PendingClaimReason.STOP_UNCONFIRMED,
                    f"{route.instance.adapter.config_name}:CancelledError",
                )
                raise
            except Exception as exc:
                self._record_pending(
                    claim,
                    PendingClaimReason.STOP_UNCONFIRMED,
                    f"{route.instance.adapter.config_name}:{_describe_exception(exc)}",
                )
                raise

            if not isinstance(outcome, Outcome):  # pyright: ignore[reportUnnecessaryIsInstance]
                self._record_pending(
                    claim,
                    PendingClaimReason.STOP_UNCONFIRMED,
                    f"{route.instance.adapter.config_name}:INVALID_OUTCOME",
                )
                raise TypeError("Action handler must return Outcome")

            await self._release_claim(claim)
            return outcome
        finally:
            current = self._cancel_events.get(context.goal_id)
            if current is cancel_event:
                del self._cancel_events[context.goal_id]

    async def release_pending(self, claim: ClaimIdentity) -> ReleaseResolution:
        """Resend Release only for one tracked RELEASE_UNCONFIRMED claim."""
        reason = self._pending_claims.get(claim)
        if reason is None:
            return ReleaseResolution.NOT_TRACKED
        if reason is PendingClaimReason.STOP_UNCONFIRMED:
            return ReleaseResolution.STOP_UNCONFIRMED
        if claim in self._releasing:
            return ReleaseResolution.PENDING
        self._releasing.add(claim)
        try:
            resolution = await self._settle_release(claim)
        finally:
            self._releasing.discard(claim)
        if resolution in (
            ReleaseResolution.RELEASED,
            ReleaseResolution.CLOSED,
        ):
            self._pending_claims.pop(claim, None)
            self._pending_details.pop(claim, None)
            self._update_pending_gauge()
        else:
            self._pending_claims.setdefault(
                claim,
                PendingClaimReason.RELEASE_UNCONFIRMED,
            )
        return resolution

    async def confirm_stopped(self, claim: ClaimIdentity) -> ReleaseResolution:
        """Release one matching STOP_UNCONFIRMED claim after manual confirmation."""
        if self._pending_claims.get(claim) is not PendingClaimReason.STOP_UNCONFIRMED:
            return ReleaseResolution.NOT_TRACKED
        if claim in self._releasing:
            return ReleaseResolution.PENDING
        self._releasing.add(claim)
        try:
            resolution = await self._settle_release(claim)
        finally:
            self._releasing.discard(claim)
        if resolution in (
            ReleaseResolution.RELEASED,
            ReleaseResolution.CLOSED,
        ):
            self._pending_claims.pop(claim, None)
            self._pending_details.pop(claim, None)
            self._update_pending_gauge()
        return resolution

    async def _acquire_claim(
        self,
        claim: ClaimIdentity,
        cancel_event: asyncio.Event,
    ) -> Outcome[Any] | None:
        acquire_task = asyncio.create_task(
            self._resources.acquire(
                claim.to_proto(),
                timeout=self._resource_timeout_s,
            )
        )
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            await asyncio.wait(
                {acquire_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_event.is_set():
                acquire_task.cancel()
                await self._withdraw_once(claim)
                return Outcome.canceled("USER_CANCEL")

            try:
                response = acquire_task.result()
            except (ServiceRejectedError, ServiceUnavailableError) as exc:
                self._diagnose(claim, "acquire", _describe_error(exc))
                return Outcome.aborted("CLAIM_UNKNOWN")
            except Exception as exc:
                self._diagnose(claim, "acquire", _describe_error(exc))
                await self._withdraw_once(claim)
                return Outcome.aborted("CLAIM_UNKNOWN")

            try:
                validated = validate_acquire_response(response)
            except ResourceValidationError as exc:
                self._diagnose(claim, "acquire", _describe_error(exc))
                await self._withdraw_once(claim)
                return Outcome.aborted("CLAIM_UNKNOWN")

            if validated.status == resource_pb2.AcquireResponse.STATUS_GRANTED:
                return None
            if validated.status == resource_pb2.AcquireResponse.STATUS_BUSY:
                return Outcome.aborted("DEVICE_BUSY")
            return Outcome.aborted("CLAIM_CLOSED")
        except asyncio.CancelledError:
            acquire_task.cancel()
            await self._withdraw_once(claim)
            raise
        finally:
            acquire_task.cancel()
            cancel_task.cancel()
            await asyncio.gather(
                acquire_task,
                cancel_task,
                return_exceptions=True,
            )

    async def _withdraw_once(self, claim: ClaimIdentity) -> None:
        try:
            response = await self._resources.withdraw(
                claim.to_proto(),
                timeout=self._resource_timeout_s,
            )
            validate_withdraw_response(response)
        except Exception as exc:
            self._diagnose(claim, "withdraw", _describe_error(exc))

    async def _release_claim(self, claim: ClaimIdentity) -> ReleaseResolution:
        resolution = await self._settle_release(claim)
        if resolution in (
            ReleaseResolution.RELEASED,
            ReleaseResolution.CLOSED,
        ):
            self._pending_claims.pop(claim, None)
            self._pending_details.pop(claim, None)
            self._update_pending_gauge()
        else:
            self._record_pending(
                claim,
                PendingClaimReason.RELEASE_UNCONFIRMED,
                resolution.value,
            )
        return resolution

    async def _settle_release(self, claim: ClaimIdentity) -> ReleaseResolution:
        try:
            response = await self._resources.release(
                claim.to_proto(),
                timeout=self._resource_timeout_s,
            )
        except Exception as exc:
            self._diagnose(claim, "release", _describe_error(exc))
            return await self._verify_claim_closed(claim)
        try:
            validated = validate_release_response(response)
        except ResourceValidationError as exc:
            self._diagnose(claim, "release", _describe_error(exc))
            return await self._verify_claim_closed(claim)
        if validated.status == resource_pb2.ReleaseResponse.STATUS_RELEASED:
            return ReleaseResolution.RELEASED
        self._diagnose(claim, "release", "MISMATCH")
        return ReleaseResolution.PENDING

    async def _verify_claim_closed(self, claim: ClaimIdentity) -> ReleaseResolution:
        try:
            response = await self._resources.get_claim(
                claim.to_proto(),
                timeout=self._resource_timeout_s,
            )
            validated = validate_get_claim_response(response)
        except Exception as exc:
            self._diagnose(claim, "get_claim", _describe_error(exc))
            return ReleaseResolution.PENDING
        if validated.status == resource_pb2.GetResponse.STATUS_CLOSED:
            return ReleaseResolution.CLOSED
        if validated.status == resource_pb2.GetResponse.STATUS_GRANTED:
            self._diagnose(claim, "get_claim", "GRANTED")
            return ReleaseResolution.PENDING
        self._diagnose(claim, "get_claim", f"STATUS_{int(validated.status)}")
        return ReleaseResolution.PENDING

    def _record_pending(
        self,
        claim: ClaimIdentity,
        reason: PendingClaimReason,
        detail: str,
    ) -> None:
        self._pending_claims.setdefault(claim, reason)
        self._pending_details.setdefault(claim, detail)
        self._update_pending_gauge()
        self._diagnose(claim, reason.value, detail)

    def _diagnose(self, claim: ClaimIdentity, operation: str, detail: str) -> None:
        rendered = (
            f"{claim.site_id}/{claim.resource_id}/{claim.task_id}/{claim.claim_id} "
            f"{operation}: {detail}"
        )
        self._diagnostics.append(rendered)
        _LOGGER.warning(
            "device claim lifecycle operation failed",
            extra={
                "event": "device_claim_operation_failed",
                "operation": operation,
                "reason": detail,
                "task_id": claim.task_id,
                "goal_id": claim.claim_id,
                "claim_id": claim.claim_id,
                "device_id": claim.resource_id,
            },
        )

    def _update_pending_gauge(self) -> None:
        if self._metrics is None:
            return
        self._metrics.set(
            "command_platform_device_manager_pending_claims",
            len(self._pending_claims),
            help="Device Manager claims awaiting explicit cleanup verification",
        )


def _describe_error(exc: Exception) -> str:
    if isinstance(exc, ResourceValidationError):
        return f"{type(exc).__name__}({exc.reason.value})"
    if isinstance(exc, ServiceCallError) and exc.reason:
        return f"{type(exc).__name__}({exc.reason})"
    return type(exc).__name__


def _describe_exception(exc: Exception) -> str:
    identifiers: list[str] = []
    for field_name in ("session_id", "operation_id"):
        value = getattr(exc, field_name, None)
        if isinstance(value, (int, str)) and str(value):
            identifiers.append(f"{field_name}={value}")
    if identifiers:
        return f"{type(exc).__name__}({','.join(identifiers)})"
    return type(exc).__name__


__all__ = [
    "ClaimIdentity",
    "ClaimedActionExecutor",
    "PendingClaimReason",
    "ReleaseResolution",
    "ResourceClaimService",
    "ZenohResourceClaimService",
]
