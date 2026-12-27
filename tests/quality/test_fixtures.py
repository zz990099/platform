"""Tests for deterministic test-support fixtures."""

from __future__ import annotations

import asyncio

import pytest

from tests.support.synchronization import AsyncGate, ManualClock

pytestmark = pytest.mark.unit


def test_manual_clock_advances_without_wall_clock(manual_clock: ManualClock) -> None:
    """The injected monotonic clock only changes when explicitly advanced."""
    assert manual_clock.now() == 0.0
    assert manual_clock.advance(2.5) == 2.5
    assert manual_clock.now() == 2.5
    with pytest.raises(ValueError, match="backwards"):
        manual_clock.advance(-1.0)


@pytest.mark.asyncio
async def test_execution_barrier_requires_explicit_release(
    execution_barrier: AsyncGate,
) -> None:
    """A participant must stay blocked until the test releases the gate."""
    participant = asyncio.create_task(execution_barrier.arrive_and_wait())
    await asyncio.wait_for(execution_barrier.entered.wait(), timeout=1.0)
    assert not participant.done()

    execution_barrier.release()
    await asyncio.wait_for(participant, timeout=1.0)
