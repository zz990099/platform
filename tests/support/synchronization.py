"""Deterministic clocks and execution barriers for integration tests."""

from __future__ import annotations

import asyncio
import threading


class ManualClock:
    """Thread-safe monotonic clock advanced explicitly by tests."""

    def __init__(self, initial: float = 0.0) -> None:
        if initial < 0:
            raise ValueError("initial monotonic time must be non-negative")
        self._now = initial
        self._lock = threading.Lock()

    def now(self) -> float:
        """Return the current simulated monotonic time in seconds."""
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        """Advance simulated time and return the new value."""
        if seconds < 0:
            raise ValueError("manual clock cannot move backwards")
        with self._lock:
            self._now += seconds
            return self._now


class AsyncGate:
    """A two-event barrier that records entry and waits for explicit release."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.released = asyncio.Event()

    async def arrive_and_wait(self) -> None:
        """Mark that the participant reached the gate, then wait for release."""
        self.entered.set()
        await self.released.wait()

    def release(self) -> None:
        """Release every participant waiting at the gate."""
        self.released.set()
