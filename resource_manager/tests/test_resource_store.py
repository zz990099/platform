"""In-memory resource arbitration tests for A3-03 through A3-06."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from typing import Any, cast
from uuid import UUID

import pytest

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    ResourceValidationError,
    ResourceValidationReason,
)
from command_platform_runtime import MetricsRegistry
from resource_manager import (
    ActiveSnapshot,
    MemoryResourceStore,
    RecentDecision,
    RecentSnapshot,
)

pytestmark = pytest.mark.unit

SITE_ID = "site-a"
RESOURCE_A = "UAV-A"
RESOURCE_B = "UAV-B"
TASK_T1 = "task-t1"
TASK_T2 = "task-t2"

CLAIM_P = "11111111-1111-4111-8111-111111111111"
CLAIM_A = "123e4567-e89b-42d3-a456-426614174000"
CLAIM_B = "223e4567-e89b-42d3-a456-426614174001"
CLAIM_T2_BUSY = "323e4567-e89b-42d3-a456-426614174002"
CLAIM_T2_GRANTED = "423e4567-e89b-42d3-a456-426614174003"
CLAIM_T1_EXTRA = "523e4567-e89b-42d3-a456-426614174004"


class _ManualClock:
    def __init__(self, start: float = 0.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _claim_id(index: int) -> str:
    return str(UUID(int=index))


def _resource(
    resource_id: str,
    *,
    site_id: str = SITE_ID,
) -> resource_pb2.ResourceKey:
    return resource_pb2.ResourceKey(site_id=site_id, resource_id=resource_id)


def _claim(
    resource_id: str,
    task_id: str,
    claim_id: str,
    *,
    site_id: str = SITE_ID,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=_resource(resource_id, site_id=site_id),
        task_id=task_id,
        claim_id=claim_id,
    )


def _assert_invariants(store: MemoryResourceStore) -> None:
    active_rows = store.active_snapshot()
    recent_rows = store.recent_snapshot()
    active_claims: set[tuple[str, str, str, str]] = set()
    for row in active_rows:
        assert row.claim_ids
        assert row.ref_count == len(row.claim_ids)
        assert isinstance(row.claim_ids, frozenset)
        for claim_id in row.claim_ids:
            key = (row.site_id, row.resource_id, row.owner_task_id, claim_id)
            assert key not in active_claims
            active_claims.add(key)
    recent_claims = {
        (row.site_id, row.resource_id, row.task_id, row.claim_id) for row in recent_rows
    }
    assert active_claims.isdisjoint(recent_claims)


def _recent_row(
    store: MemoryResourceStore,
    *,
    resource_id: str,
    task_id: str,
    claim_id: str,
) -> RecentSnapshot:
    matches = [
        row
        for row in store.recent_snapshot()
        if row.resource_id == resource_id and row.task_id == task_id and row.claim_id == claim_id
    ]
    assert len(matches) == 1
    return matches[0]


def test_a303_duplicate_acquire_and_partial_release() -> None:
    """A3-03: duplicate acquire keeps one ref and partial release stays occupied."""
    store = MemoryResourceStore(
        site_id=SITE_ID,
        retention_s=60.0,
        clock=_ManualClock(100.0),
    )
    claim_a = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    claim_b = _claim(RESOURCE_A, TASK_T1, CLAIM_B)
    unknown_claim = _claim(RESOURCE_A, TASK_T1, CLAIM_T1_EXTRA)
    wrong_task_claim = _claim(RESOURCE_A, TASK_T2, CLAIM_A)

    assert store.acquire(claim_a).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    assert store.get_claim(claim_a).status == resource_pb2.GetResponse.STATUS_GRANTED
    assert store.get_claim(unknown_claim).status == resource_pb2.GetResponse.STATUS_NOT_FOUND
    assert store.get_claim(wrong_task_claim).status == resource_pb2.GetResponse.STATUS_NOT_FOUND
    _assert_invariants(store)

    assert store.acquire(claim_a).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    assert store.get_claim(claim_a).status == resource_pb2.GetResponse.STATUS_GRANTED
    _assert_invariants(store)

    assert store.acquire(claim_b).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 2
    assert store.get_claim(claim_a).status == resource_pb2.GetResponse.STATUS_GRANTED
    assert store.get_claim(claim_b).status == resource_pb2.GetResponse.STATUS_GRANTED
    _assert_invariants(store)

    assert store.release(claim_a).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    assert store.get_claim(claim_a).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.get_claim(claim_b).status == resource_pb2.GetResponse.STATUS_GRANTED
    _assert_invariants(store)

    assert store.release(claim_b).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    free = store.get(_resource(RESOURCE_A))
    assert free.status == resource_pb2.GetResponse.STATUS_FREE
    assert not free.HasField("owner_task_id")
    assert not free.HasField("ref_count")
    _assert_invariants(store)


def test_a304_six_release_orders_keep_ref_counts_and_block_other_tasks() -> None:
    """A3-04: all six release orders count 3/2/1/0 and block T2 until empty."""
    for permutation_index, order in enumerate(itertools.permutations(("P", "A", "B"))):
        clock = _ManualClock(10.0)
        store = MemoryResourceStore(site_id=SITE_ID, retention_s=60.0, clock=clock)
        claims = {
            "P": _claim(RESOURCE_A, TASK_T1, _claim_id(permutation_index * 10 + 1)),
            "A": _claim(RESOURCE_A, TASK_T1, _claim_id(permutation_index * 10 + 2)),
            "B": _claim(RESOURCE_A, TASK_T1, _claim_id(permutation_index * 10 + 3)),
        }

        for expected_count, name in enumerate(("P", "A", "B"), start=1):
            assert store.acquire(claims[name]).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            summary = store.get(_resource(RESOURCE_A))
            assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
            assert summary.owner_task_id == TASK_T1
            assert summary.ref_count == expected_count
            _assert_invariants(store)

        for step, name in enumerate(order):
            t2_busy = _claim(
                RESOURCE_A,
                TASK_T2,
                _claim_id(500 + permutation_index * 10 + step),
            )
            assert store.acquire(t2_busy).status == resource_pb2.AcquireResponse.STATUS_BUSY
            before_release = 3 - step
            summary = store.get(_resource(RESOURCE_A))
            assert summary.owner_task_id == TASK_T1
            assert summary.ref_count == before_release
            assert store.release(claims[name]).status == (
                resource_pb2.ReleaseResponse.STATUS_RELEASED
            )
            remaining = before_release - 1
            summary = store.get(_resource(RESOURCE_A))
            if remaining == 0:
                assert summary.status == resource_pb2.GetResponse.STATUS_FREE
            else:
                assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
                assert summary.owner_task_id == TASK_T1
                assert summary.ref_count == remaining
            _assert_invariants(store)

        t2_granted = _claim(
            RESOURCE_A,
            TASK_T2,
            _claim_id(900 + permutation_index),
        )
        assert store.acquire(t2_granted).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        summary = store.get(_resource(RESOURCE_A))
        assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
        assert summary.owner_task_id == TASK_T2
        assert summary.ref_count == 1
        assert store.get_claim(t2_granted).status == resource_pb2.GetResponse.STATUS_GRANTED
        _assert_invariants(store)


def test_a305_rejected_claim_stays_busy_while_new_claim_is_granted() -> None:
    """A3-05: a rejected claim stays BUSY after release; a new ID can acquire."""
    clock = _ManualClock(50.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=20.0, clock=clock)
    t1_claim = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    t2_old = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)
    t2_new = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_GRANTED)

    assert store.acquire(t1_claim).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(t2_old).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.release(t2_old).status == resource_pb2.ReleaseResponse.STATUS_MISMATCH
    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_FREE

    clock.advance(5.0)
    assert store.acquire(t2_old).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.get_claim(t2_old).status == resource_pb2.GetResponse.STATUS_BUSY
    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_FREE

    assert store.acquire(t2_new).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T2
    assert summary.ref_count == 1
    assert store.get_claim(t2_old).status == resource_pb2.GetResponse.STATUS_BUSY
    assert store.get_claim(t2_new).status == resource_pb2.GetResponse.STATUS_GRANTED
    assert store.release(t2_old).status == resource_pb2.ReleaseResponse.STATUS_MISMATCH
    assert store.get_claim(t2_new).status == resource_pb2.GetResponse.STATUS_GRANTED
    _assert_invariants(store)


def test_a306_mismatches_duplicate_release_and_late_old_release() -> None:
    """A3-06: wrong matches do nothing; duplicate and late releases are safe."""
    clock = _ManualClock(200.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0, clock=clock)
    t1_claim = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    wrong_task = _claim(RESOURCE_A, TASK_T2, CLAIM_A)
    wrong_claim = _claim(RESOURCE_A, TASK_T1, CLAIM_B)
    wrong_resource = _claim(RESOURCE_B, TASK_T1, CLAIM_A)
    t2_claim = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_GRANTED)

    assert store.acquire(t1_claim).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    active_before = store.active_snapshot()
    recent_before = store.recent_snapshot()
    for mismatch in (wrong_task, wrong_claim, wrong_resource):
        assert store.release(mismatch).status == resource_pb2.ReleaseResponse.STATUS_MISMATCH
    assert store.active_snapshot() == active_before
    assert store.recent_snapshot() == recent_before

    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_FREE
    assert store.get_claim(t1_claim).status == resource_pb2.GetResponse.STATUS_CLOSED
    clock.advance(5.0)
    released_at = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T1,
        claim_id=CLAIM_A,
    ).expires_at
    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T1,
            claim_id=CLAIM_A,
        ).expires_at
        == released_at
    )

    assert store.acquire(t2_claim).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T2
    assert summary.ref_count == 1
    assert store.get_claim(t2_claim).status == resource_pb2.GetResponse.STATUS_GRANTED
    _assert_invariants(store)


def test_a307_withdraw_before_acquire_preserves_parent_and_closes_child() -> None:
    """A3-07: withdrawing an unacquired child keeps the parent's single claim."""
    clock = _ManualClock(100.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0, clock=clock)
    parent = _claim(RESOURCE_A, TASK_T1, CLAIM_P)
    child = _claim(RESOURCE_A, TASK_T1, CLAIM_A)

    assert store.acquire(parent).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.withdraw(child).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_GRANTED
    assert store.get_claim(child).status == resource_pb2.GetResponse.STATUS_CLOSED
    _assert_invariants(store)

    clock.advance(5.0)
    assert store.withdraw(child).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    assert store.get_claim(child).status == resource_pb2.GetResponse.STATUS_CLOSED
    child_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T1,
        claim_id=CLAIM_A,
    )
    assert child_row.decision is RecentDecision.WITHDRAWN
    assert child_row.expires_at == 130.0
    assert store.acquire(child).status == resource_pb2.AcquireResponse.STATUS_CLOSED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    _assert_invariants(store)


def test_a308_withdraw_after_grant_and_late_withdraws_preserve_decisions() -> None:
    """A3-08: only active matching claims are removed; BUSY and RELEASED stay."""
    clock = _ManualClock(100.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0, clock=clock)
    parent = _claim(RESOURCE_A, TASK_T1, CLAIM_P)
    child = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    busy_t2 = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)
    other_resource_claim = _claim(RESOURCE_B, TASK_T1, CLAIM_B)
    foreign_withdraw = _claim(RESOURCE_B, TASK_T2, CLAIM_T2_GRANTED)

    assert store.acquire(parent).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(child).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.withdraw(child).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    assert store.get_claim(child).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1

    assert store.acquire(busy_t2).status == resource_pb2.AcquireResponse.STATUS_BUSY
    busy_expires_at = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T2,
        claim_id=CLAIM_T2_BUSY,
    ).expires_at
    clock.advance(5.0)
    assert store.withdraw(busy_t2).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    assert store.get_claim(busy_t2).status == resource_pb2.GetResponse.STATUS_BUSY
    busy_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T2,
        claim_id=CLAIM_T2_BUSY,
    )
    assert busy_row.decision is RecentDecision.BUSY
    assert busy_row.expires_at == busy_expires_at
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_GRANTED

    assert store.release(parent).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    released_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T1,
        claim_id=CLAIM_P,
    )
    assert released_row.decision is RecentDecision.RELEASED
    clock.advance(5.0)
    assert store.withdraw(parent).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.release(parent).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    preserved_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T1,
        claim_id=CLAIM_P,
    )
    assert preserved_row.decision is RecentDecision.RELEASED
    assert preserved_row.expires_at == released_row.expires_at
    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_FREE

    assert store.acquire(other_resource_claim).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.withdraw(foreign_withdraw).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    summary = store.get(_resource(RESOURCE_B))
    assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1
    assert store.get_claim(foreign_withdraw).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.withdraw(other_resource_claim).status == (
        resource_pb2.WithdrawResponse.STATUS_CLOSED
    )
    assert store.get(_resource(RESOURCE_B)).status == resource_pb2.GetResponse.STATUS_FREE
    _assert_invariants(store)


def test_a309_retention_boundary_purges_recent_without_touching_active() -> None:
    """A3-09: decisions purge at now >= expires_at; active claims never expire."""
    clock = _ManualClock(100.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0, clock=clock)
    parent = _claim(RESOURCE_A, TASK_T1, CLAIM_P)
    child = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    t2_old = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)
    t2_new = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_GRANTED)

    assert store.acquire(parent).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(t2_old).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T2,
            claim_id=CLAIM_T2_BUSY,
        ).expires_at
        == 130.0
    )

    clock.advance(29.0)
    assert store.acquire(t2_old).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.get_claim(t2_old).status == resource_pb2.GetResponse.STATUS_BUSY
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T2,
            claim_id=CLAIM_T2_BUSY,
        ).expires_at
        == 130.0
    )
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_GRANTED

    clock.advance(1.0)
    assert store.get_claim(t2_old).status == resource_pb2.GetResponse.STATUS_NOT_FOUND
    assert store.recent_snapshot() == frozenset()
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 1

    assert store.acquire(t2_old).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.acquire(t2_new).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.release(parent).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_FREE
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T1,
            claim_id=CLAIM_P,
        ).expires_at
        == 160.0
    )

    clock.advance(29.0)
    assert store.acquire(parent).status == resource_pb2.AcquireResponse.STATUS_CLOSED
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_CLOSED

    clock.advance(1.0)
    assert store.get_claim(parent).status == resource_pb2.GetResponse.STATUS_NOT_FOUND
    assert store.recent_snapshot() == frozenset()
    assert store.acquire(parent).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.get(_resource(RESOURCE_A)).owner_task_id == TASK_T1

    assert store.withdraw(child).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T1,
            claim_id=CLAIM_A,
        ).expires_at
        == 190.0
    )
    clock.advance(29.0)
    assert store.get_claim(child).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.acquire(child).status == resource_pb2.AcquireResponse.STATUS_CLOSED

    clock.advance(1.0)
    assert store.get_claim(child).status == resource_pb2.GetResponse.STATUS_NOT_FOUND
    assert store.recent_snapshot() == frozenset()
    assert store.acquire(child).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    summary = store.get(_resource(RESOURCE_A))
    assert summary.owner_task_id == TASK_T1
    assert summary.ref_count == 2
    _assert_invariants(store)


def test_recent_expiry_metadata_is_set_once_and_never_refreshed() -> None:
    """P3-02: first decisions record expires_at; replays never refresh it."""
    clock = _ManualClock(100.0)
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0, clock=clock)
    t1_claim = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    t2_claim = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)

    assert store.acquire(t1_claim).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.recent_snapshot() == frozenset()
    assert store.acquire(t2_claim).status == resource_pb2.AcquireResponse.STATUS_BUSY
    busy_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T2,
        claim_id=CLAIM_T2_BUSY,
    )
    assert busy_row.decision is RecentDecision.BUSY
    assert busy_row.expires_at == 130.0

    clock.advance(10.0)
    assert store.acquire(t2_claim).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.get_claim(t2_claim).status == resource_pb2.GetResponse.STATUS_BUSY
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T2,
            claim_id=CLAIM_T2_BUSY,
        ).expires_at
        == 130.0
    )

    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    released_row = _recent_row(
        store,
        resource_id=RESOURCE_A,
        task_id=TASK_T1,
        claim_id=CLAIM_A,
    )
    assert released_row.decision is RecentDecision.RELEASED
    assert released_row.expires_at == 140.0

    clock.advance(5.0)
    assert store.release(t1_claim).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert store.acquire(t1_claim).status == resource_pb2.AcquireResponse.STATUS_CLOSED
    assert store.get_claim(t1_claim).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert (
        _recent_row(
            store,
            resource_id=RESOURCE_A,
            task_id=TASK_T1,
            claim_id=CLAIM_A,
        ).expires_at
        == 140.0
    )
    _assert_invariants(store)


def test_invalid_inputs_raise_and_leave_both_tables_unchanged() -> None:
    """Invalid resource keys and claims fail validation without side effects."""
    store = MemoryResourceStore(
        site_id=SITE_ID,
        retention_s=10.0,
        clock=_ManualClock(),
    )
    store.acquire(_claim(RESOURCE_A, TASK_T1, CLAIM_A))
    store.acquire(_claim(RESOURCE_B, TASK_T1, CLAIM_B))
    store.acquire(_claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY))
    active_before = store.active_snapshot()
    recent_before = store.recent_snapshot()

    invalid_resources = (
        (_resource(RESOURCE_A, site_id="site-b"), ResourceValidationReason.SITE_MISMATCH),
        (_resource(RESOURCE_A, site_id=" "), ResourceValidationReason.INVALID_SITE_ID),
        (_resource("", site_id=SITE_ID), ResourceValidationReason.INVALID_RESOURCE_ID),
    )
    for resource, reason in invalid_resources:
        with pytest.raises(ResourceValidationError) as exc_info:
            store.get(resource)
        assert exc_info.value.reason is reason

    invalid_claims = (
        (
            _claim(RESOURCE_A, TASK_T1, CLAIM_A, site_id="site-b"),
            ResourceValidationReason.SITE_MISMATCH,
        ),
        (
            resource_pb2.Claim(task_id=TASK_T1, claim_id=CLAIM_A),
            ResourceValidationReason.MISSING_RESOURCE,
        ),
        (
            _claim(RESOURCE_A, " ", CLAIM_A),
            ResourceValidationReason.MISSING_TASK_ID,
        ),
        (
            _claim(RESOURCE_A, TASK_T1, ""),
            ResourceValidationReason.MISSING_CLAIM_ID,
        ),
        (
            _claim(RESOURCE_A, TASK_T1, "not-a-uuid"),
            ResourceValidationReason.INVALID_CLAIM_ID,
        ),
        (
            _claim(RESOURCE_A, TASK_T1, CLAIM_A.upper()),
            ResourceValidationReason.INVALID_CLAIM_ID,
        ),
    )
    calls: tuple[Callable[[resource_pb2.Claim], object], ...] = (
        store.acquire,
        store.release,
        store.withdraw,
        store.get_claim,
    )
    for invalid_claim, reason in invalid_claims:
        for call in calls:
            with pytest.raises(ResourceValidationError) as exc_info:
                call(invalid_claim)
            assert exc_info.value.reason is reason

    with pytest.raises(TypeError, match="Claim"):
        store.acquire(cast(Any, _resource(RESOURCE_A)))
    with pytest.raises(TypeError, match="Claim"):
        store.withdraw(cast(Any, _resource(RESOURCE_A)))
    with pytest.raises(TypeError, match="ResourceKey"):
        store.get(cast(Any, _claim(RESOURCE_A, TASK_T1, CLAIM_A)))

    assert store.active_snapshot() == active_before
    assert store.recent_snapshot() == recent_before


def test_store_configuration_rejects_invalid_site_retention_and_clock() -> None:
    """Constructor inputs and clock values must stay finite and valid."""
    clock = _ManualClock()
    for site_id in ("", "   "):
        with pytest.raises(ValueError, match="site_id"):
            MemoryResourceStore(site_id=site_id, retention_s=10.0, clock=clock)
    for retention_s in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="retention_s"):
            MemoryResourceStore(site_id=SITE_ID, retention_s=retention_s, clock=clock)
    with pytest.raises(ValueError, match="retention_s"):
        MemoryResourceStore(
            site_id=SITE_ID,
            retention_s=cast(Any, "invalid"),
            clock=clock,
        )

    bad_clock_store = MemoryResourceStore(
        site_id=SITE_ID,
        retention_s=10.0,
        clock=lambda: float("nan"),
    )
    with pytest.raises(ValueError, match="clock"):
        bad_clock_store.acquire(_claim(RESOURCE_A, TASK_T1, CLAIM_A))
    assert bad_clock_store.active_snapshot() == frozenset()
    assert bad_clock_store.recent_snapshot() == frozenset()
    with pytest.raises(ResourceValidationError):
        bad_clock_store.acquire(_claim(RESOURCE_A, TASK_T1, "not-a-uuid"))


def test_snapshots_are_frozen_defensive_and_do_not_leak_mutable_sets() -> None:
    """Snapshots expose only frozen dataclasses and frozenset claim IDs."""
    store = MemoryResourceStore(
        site_id=SITE_ID,
        retention_s=15.0,
        clock=_ManualClock(5.0),
    )
    t1_a = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    t1_b = _claim(RESOURCE_A, TASK_T1, CLAIM_B)
    t2_busy = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)
    assert store.acquire(t1_a).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(t1_b).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(t2_busy).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert store.release(t1_a).status == resource_pb2.ReleaseResponse.STATUS_RELEASED

    active = store.active_snapshot()
    recent = store.recent_snapshot()
    assert isinstance(active, frozenset)
    assert isinstance(recent, frozenset)
    assert len(active) == 1
    active_row = next(iter(active))
    assert isinstance(active_row, ActiveSnapshot)
    assert isinstance(active_row.claim_ids, frozenset)
    assert active_row.claim_ids == frozenset({CLAIM_B})
    assert active_row.ref_count == 1
    with pytest.raises(FrozenInstanceError):
        cast(Any, active_row).owner_task_id = TASK_T2
    with pytest.raises(AttributeError):
        cast(Any, active_row.claim_ids).add(CLAIM_T1_EXTRA)

    recent_rows = [
        row
        for row in recent
        if row.resource_id == RESOURCE_A and row.task_id == TASK_T1 and row.claim_id == CLAIM_A
    ]
    assert len(recent_rows) == 1
    recent_row = recent_rows[0]
    assert isinstance(recent_row, RecentSnapshot)
    assert recent_row.decision is RecentDecision.RELEASED
    with pytest.raises(FrozenInstanceError):
        cast(Any, recent_row).decision = RecentDecision.BUSY

    extra = _claim(RESOURCE_A, TASK_T1, CLAIM_T1_EXTRA)
    assert store.acquire(extra).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    current_row = next(iter(store.active_snapshot()))
    assert current_row.ref_count == 2
    assert current_row.claim_ids == frozenset({CLAIM_B, CLAIM_T1_EXTRA})
    assert active_row.ref_count == 1
    assert active_row.claim_ids == frozenset({CLAIM_B})
    assert store.recent_snapshot() == recent
    _assert_invariants(store)


def test_resource_store_records_operation_counters_and_active_gauges() -> None:
    """Bounded Prometheus counters distinguish grants, rejections, and active references."""
    metrics = MetricsRegistry()
    store = MemoryResourceStore(
        site_id=SITE_ID,
        retention_s=10.0,
        clock=_ManualClock(),
        metrics=metrics,
    )
    first = _claim(RESOURCE_A, TASK_T1, CLAIM_A)
    competing = _claim(RESOURCE_A, TASK_T2, CLAIM_T2_BUSY)
    assert store.acquire(first).status == resource_pb2.AcquireResponse.STATUS_GRANTED
    assert store.acquire(competing).status == resource_pb2.AcquireResponse.STATUS_BUSY
    assert (
        metrics.get(
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "GRANTED"},
        )
        == 1.0
    )
    assert (
        metrics.get(
            "command_platform_resource_operations_total",
            labels={"operation": "acquire", "outcome": "BUSY"},
        )
        == 1.0
    )
    assert metrics.get("command_platform_active_resources") == 1.0
    assert metrics.get("command_platform_active_claims") == 1.0

    assert store.get(_resource(RESOURCE_A)).status == resource_pb2.GetResponse.STATUS_OCCUPIED
    assert store.get(_resource(RESOURCE_B)).status == resource_pb2.GetResponse.STATUS_FREE
    assert store.get_claim(first).status == resource_pb2.GetResponse.STATUS_GRANTED
    assert store.get_claim(competing).status == resource_pb2.GetResponse.STATUS_BUSY
    assert store.release(first).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
    assert metrics.get("command_platform_active_resources") == 0.0
    assert metrics.get("command_platform_active_claims") == 0.0
    assert store.get_claim(first).status == resource_pb2.GetResponse.STATUS_CLOSED
    assert store.withdraw(competing).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
    _assert_invariants(store)
