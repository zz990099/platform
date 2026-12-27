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


class ControllableSleep:
    """Deterministic async sleep driven only by explicit ManualClock advancements."""

    def __init__(self, clock: ManualClock) -> None:
        self._clock = clock
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    async def __call__(self, delay: float) -> None:
        """Wait until the manual clock reaches the requested deadline."""
        if delay <= 0:
            return
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        entry = (self._clock.now() + delay, future)
        self._waiters.append(entry)
        try:
            await future
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)

    def wake_due(self) -> None:
        """Complete all sleepers whose deadlines have been reached."""
        now = self._clock.now()
        for deadline, future in list(self._waiters):
            if deadline <= now and not future.done():
                future.set_result(None)

    def advance(self, seconds: float) -> float:
        """Advance the shared clock and wake all now-due sleepers."""
        now = self._clock.advance(seconds)
        self.wake_due()
        return now

    @property
    def pending_count(self) -> int:
        """Return how many sleepers are currently waiting for the manual clock."""
        return len(self._waiters)
