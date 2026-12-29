"""Synchronous in-memory resource arbitration store."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    validate_acquire_response,
    validate_claim,
    validate_get_claim_response,
    validate_get_resource_response,
    validate_release_response,
    validate_resource_key,
    validate_withdraw_response,
)
from command_platform_runtime import MetricsRegistry

type _ResourceKey = tuple[str, str]
type _ClaimKey = tuple[str, str, str, str]
_LOGGER = logging.getLogger(__name__)


class RecentDecision(StrEnum):
    """Retained decisions for one complete claim."""

    BUSY = "BUSY"
    RELEASED = "RELEASED"
    WITHDRAWN = "WITHDRAWN"


@dataclass(frozen=True, slots=True)
class ActiveSnapshot:
    """Immutable view of one active resource owner and its claims."""

    site_id: str
    resource_id: str
    owner_task_id: str
    claim_ids: frozenset[str]

    @property
    def ref_count(self) -> int:
        """Return the number of active claims held by the owner."""
        return len(self.claim_ids)


@dataclass(frozen=True, slots=True)
class RecentSnapshot:
    """Immutable view of one retained BUSY, RELEASED, or WITHDRAWN decision."""

    site_id: str
    resource_id: str
    task_id: str
    claim_id: str
    decision: RecentDecision
    expires_at: float


@dataclass(slots=True)
class _ActiveOccupancy:
    task_id: str
    claim_ids: set[str]


@dataclass(frozen=True, slots=True)
class _RecentEntry:
    decision: RecentDecision
    expires_at: float


class MemoryResourceStore:
    """Single-process arbiter backed by active and recent tables."""

    def __init__(
        self,
        *,
        site_id: str,
        retention_s: float,
        clock: Callable[[], float] = time.monotonic,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        if not site_id.strip():
            raise ValueError("site_id must be a non-empty string")
        try:
            retention = float(retention_s)
        except (TypeError, ValueError):
            raise ValueError("retention_s must be a positive finite number") from None
        if not math.isfinite(retention) or retention <= 0.0:
            raise ValueError("retention_s must be a positive finite number")
        self._site_id = site_id
        self._retention_s = retention
        self._clock = clock
        self._metrics = metrics
        self._active: dict[_ResourceKey, _ActiveOccupancy] = {}
        self._recent: dict[_ClaimKey, _RecentEntry] = {}
        self._update_gauges()

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        """Acquire one claim according to retained decisions and ownership."""
        validated = validate_claim(claim, expected_site_id=self._site_id)
        now = self._begin_operation()
        claim_key = _claim_key(validated)
        recent = self._recent.get(claim_key)
        if recent is not None:
            status = (
                resource_pb2.AcquireResponse.STATUS_BUSY
                if recent.decision is RecentDecision.BUSY
                else resource_pb2.AcquireResponse.STATUS_CLOSED
            )
            outcome = "BUSY" if status == resource_pb2.AcquireResponse.STATUS_BUSY else "CLOSED"
            response = validate_acquire_response(resource_pb2.AcquireResponse(status=status))
            self._observe("acquire", outcome, validated)
            return response

        resource_key = _resource_key(validated.resource)
        occupancy = self._active.get(resource_key)
        if occupancy is None:
            self._active[resource_key] = _ActiveOccupancy(
                task_id=validated.task_id,
                claim_ids={validated.claim_id},
            )
            response = validate_acquire_response(
                resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)
            )
            self._observe("acquire", "GRANTED", validated, active_changed=True)
            return response
        if occupancy.task_id == validated.task_id:
            occupancy.claim_ids.add(validated.claim_id)
            response = validate_acquire_response(
                resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_GRANTED)
            )
            self._observe("acquire", "GRANTED", validated, active_changed=True)
            return response

        self._record_recent(claim_key, RecentDecision.BUSY, now)
        response = validate_acquire_response(
            resource_pb2.AcquireResponse(status=resource_pb2.AcquireResponse.STATUS_BUSY)
        )
        self._observe("acquire", "BUSY", validated)
        return response

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        """Release one exact active claim or replay an already released result."""
        validated = validate_claim(claim, expected_site_id=self._site_id)
        now = self._begin_operation()
        claim_key = _claim_key(validated)
        recent = self._recent.get(claim_key)
        if recent is not None and recent.decision is RecentDecision.RELEASED:
            response = validate_release_response(
                resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)
            )
            self._observe("release", "RELEASED", validated)
            return response

        if not self._remove_active_claim(validated):
            response = validate_release_response(
                resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_MISMATCH)
            )
            self._observe("release", "MISMATCH", validated)
            return response

        self._record_recent(claim_key, RecentDecision.RELEASED, now)
        response = validate_release_response(
            resource_pb2.ReleaseResponse(status=resource_pb2.ReleaseResponse.STATUS_RELEASED)
        )
        self._observe("release", "RELEASED", validated, active_changed=True)
        return response

    def withdraw(self, claim: resource_pb2.Claim) -> resource_pb2.WithdrawResponse:
        """Close one claim, removing its exact active reference if still held."""
        validated = validate_claim(claim, expected_site_id=self._site_id)
        now = self._begin_operation()
        self._remove_active_claim(validated)
        self._record_recent(_claim_key(validated), RecentDecision.WITHDRAWN, now)
        response = validate_withdraw_response(
            resource_pb2.WithdrawResponse(status=resource_pb2.WithdrawResponse.STATUS_CLOSED)
        )
        self._observe("withdraw", "CLOSED", validated, active_changed=True)
        return response

    def get(self, resource: resource_pb2.ResourceKey) -> resource_pb2.GetResponse:
        """Return the current FREE or OCCUPIED summary for one resource."""
        validated = validate_resource_key(resource, expected_site_id=self._site_id)
        self._begin_operation()
        occupancy = self._active.get(_resource_key(validated))
        if occupancy is None:
            response = validate_get_resource_response(
                resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
            )
            self._observe_resource("get", "FREE", validated.resource_id)
            return response
        response = validate_get_resource_response(
            resource_pb2.GetResponse(
                status=resource_pb2.GetResponse.STATUS_OCCUPIED,
                owner_task_id=occupancy.task_id,
                ref_count=len(occupancy.claim_ids),
            )
        )
        self._observe_resource("get", "OCCUPIED", validated.resource_id)
        return response

    def get_claim(self, claim: resource_pb2.Claim) -> resource_pb2.GetResponse:
        """Return one exact active claim state or its retained decision."""
        validated = validate_claim(claim, expected_site_id=self._site_id)
        self._begin_operation()
        occupancy = self._active.get(_resource_key(validated.resource))
        if (
            occupancy is not None
            and occupancy.task_id == validated.task_id
            and validated.claim_id in occupancy.claim_ids
        ):
            response = validate_get_claim_response(
                resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_GRANTED)
            )
            self._observe("get_claim", "GRANTED", validated)
            return response
        recent = self._recent.get(_claim_key(validated))
        if recent is None:
            response = validate_get_claim_response(
                resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_NOT_FOUND)
            )
            self._observe("get_claim", "NOT_FOUND", validated)
            return response
        status = (
            resource_pb2.GetResponse.STATUS_BUSY
            if recent.decision is RecentDecision.BUSY
            else resource_pb2.GetResponse.STATUS_CLOSED
        )
        outcome = "BUSY" if status == resource_pb2.GetResponse.STATUS_BUSY else "CLOSED"
        response = validate_get_claim_response(resource_pb2.GetResponse(status=status))
        self._observe("get_claim", outcome, validated)
        return response

    def active_snapshot(self) -> frozenset[ActiveSnapshot]:
        """Return an immutable defensive snapshot of active occupancies."""
        return frozenset(
            ActiveSnapshot(
                site_id=site_id,
                resource_id=resource_id,
                owner_task_id=occupancy.task_id,
                claim_ids=frozenset(occupancy.claim_ids),
            )
            for (site_id, resource_id), occupancy in self._active.items()
        )

    def recent_snapshot(self) -> frozenset[RecentSnapshot]:
        """Return an immutable defensive snapshot of retained decisions."""
        return frozenset(
            RecentSnapshot(
                site_id=site_id,
                resource_id=resource_id,
                task_id=task_id,
                claim_id=claim_id,
                decision=entry.decision,
                expires_at=entry.expires_at,
            )
            for (site_id, resource_id, task_id, claim_id), entry in self._recent.items()
        )

    def _now(self) -> float:
        now = self._clock()
        if not math.isfinite(now):
            raise ValueError("clock must return a finite monotonic value")
        return float(now)

    def _begin_operation(self) -> float:
        now = self._now()
        expired = [
            claim_key for claim_key, entry in self._recent.items() if now >= entry.expires_at
        ]
        for claim_key in expired:
            del self._recent[claim_key]
        return now

    def _remove_active_claim(self, claim: resource_pb2.Claim) -> bool:
        resource_key = _resource_key(claim.resource)
        occupancy = self._active.get(resource_key)
        if (
            occupancy is None
            or occupancy.task_id != claim.task_id
            or claim.claim_id not in occupancy.claim_ids
        ):
            return False
        occupancy.claim_ids.remove(claim.claim_id)
        if not occupancy.claim_ids:
            del self._active[resource_key]
        return True

    def _record_recent(
        self,
        claim_key: _ClaimKey,
        decision: RecentDecision,
        now: float,
    ) -> None:
        self._recent.setdefault(
            claim_key,
            _RecentEntry(
                decision=decision,
                expires_at=now + self._retention_s,
            ),
        )

    def _observe(
        self,
        operation: str,
        outcome: str,
        claim: resource_pb2.Claim,
        *,
        active_changed: bool = False,
    ) -> None:
        self._observe_resource(
            operation,
            outcome,
            claim.resource.resource_id,
            task_id=claim.task_id,
            claim_id=claim.claim_id,
        )
        if active_changed:
            self._update_gauges()

    def _observe_resource(
        self,
        operation: str,
        outcome: str,
        resource_id: str,
        *,
        task_id: str | None = None,
        claim_id: str | None = None,
    ) -> None:
        if self._metrics is not None:
            self._metrics.inc(
                "command_platform_resource_operations_total",
                help="Resource manager operations by operation and outcome",
                labels={"operation": operation, "outcome": outcome},
            )
        extras: dict[str, object] = {
            "event": "resource_operation",
            "operation": operation,
            "outcome": outcome,
            "device_id": resource_id,
        }
        if task_id is not None:
            extras["task_id"] = task_id
        if claim_id is not None:
            extras["claim_id"] = claim_id
        _LOGGER.info("resource operation completed", extra=extras)

    def _update_gauges(self) -> None:
        if self._metrics is None:
            return
        snapshots = self.active_snapshot()
        self._metrics.set(
            "command_platform_active_resources",
            len(snapshots),
            help="Resources with at least one active claim",
        )
        self._metrics.set(
            "command_platform_active_claims",
            sum(item.ref_count for item in snapshots),
            help="Active resource claims across all resources",
        )


def _resource_key(resource: resource_pb2.ResourceKey) -> _ResourceKey:
    return (resource.site_id, resource.resource_id)


def _claim_key(claim: resource_pb2.Claim) -> _ClaimKey:
    return (
        claim.resource.site_id,
        claim.resource.resource_id,
        claim.task_id,
        claim.claim_id,
    )


__all__ = [
    "ActiveSnapshot",
    "MemoryResourceStore",
    "RecentDecision",
    "RecentSnapshot",
]
