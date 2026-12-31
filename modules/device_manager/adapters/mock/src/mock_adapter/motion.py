"""Independent mock navigation operations and planar motion simulation."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import uuid4

from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import GoalContext, Outcome
from mock_adapter.resources import MockDeviceSession

_MOTION_TICK_S = 0.1
_TIME_EPSILON_S = 1e-9


class MockNavigationSessionError(RuntimeError):
    """Raised when an enqueued navigation loses its original session."""

    def __init__(self, *, session_id: int, operation_id: str) -> None:
        self.session_id = session_id
        self.operation_id = operation_id
        super().__init__(
            f"mock navigation session {session_id} lost for operation {operation_id} "
            "before stop confirmation"
        )


def _copy_pose(pose: geometry_pb2.Pose) -> geometry_pb2.Pose:
    copied = geometry_pb2.Pose()
    copied.CopyFrom(pose)
    return copied


def _copy_local(position: geometry_pb2.LocalPosition) -> geometry_pb2.LocalPosition:
    copied = geometry_pb2.LocalPosition()
    copied.CopyFrom(position)
    return copied


@dataclass(slots=True, eq=False)
class MockNavigationOperation:
    """One independently enqueued mock navigation with its own wait and stop state."""

    goal: navigation_pb2.NavigateGoal
    target: geometry_pb2.LocalPosition
    session: MockDeviceSession
    start_pose: geometry_pb2.Pose
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    publish_pose: Callable[[geometry_pb2.Pose], None]
    current_session: Callable[[], MockDeviceSession | None]
    connected: Callable[[], bool]
    operation_id: str = field(default_factory=lambda: str(uuid4()))
    _cancel_event: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _done: bool = field(init=False, default=False)
    _stop_confirmed: bool = field(init=False, default=False)
    _last_progress: float = field(init=False, default=-1.0)
    _start_x: float = field(init=False)
    _start_y: float = field(init=False)
    _delta_x: float = field(init=False)
    _delta_y: float = field(init=False)
    _distance: float = field(init=False)
    _duration_s: float = field(init=False)

    def __post_init__(self) -> None:
        self.target = _copy_local(self.target)
        self.start_pose = _copy_pose(self.start_pose)
        start_local = self.start_pose.position.local
        self._start_x = start_local.x
        self._start_y = start_local.y
        self._delta_x = self.target.x - self._start_x
        self._delta_y = self.target.y - self._start_y
        self._distance = math.hypot(self._delta_x, self._delta_y)
        speed = self.goal.speed_mps
        if not math.isfinite(speed) or speed <= 0.0:
            raise ValueError("mock navigation speed must be positive and finite")
        self._duration_s = self._distance / speed if self._distance > 0.0 else 0.0

    @property
    def done(self) -> bool:
        """Return whether this operation has completed or confirmed a stop."""
        return self._done

    @property
    def stop_confirmed(self) -> bool:
        """Return whether this operation is confirmed stopped or naturally finished."""
        return self._stop_confirmed

    def request_cancel(self) -> bool:
        """Cancel only this operation; natural completion wins if already complete."""
        if self._done:
            return False
        self._cancel_event.set()
        return True

    async def wait_result(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        """Advance this operation until arrival, confirmed cancel, or session loss."""
        if self._done:
            raise RuntimeError(f"mock navigation operation {self.operation_id} already finished")
        if self._distance == 0.0:
            return await self._complete_success(context)

        started_at = self.clock()
        while True:
            elapsed = self.clock() - started_at
            if elapsed >= self._duration_s - _TIME_EPSILON_S:
                return await self._complete_success(context)
            if context.cancel_requested or self._cancel_event.is_set():
                return self._complete_cancel()
            self._require_session()
            if elapsed > 0.0:
                progress = min(elapsed / self._duration_s, 1.0)
                if progress != self._last_progress:
                    self._publish_progress(progress)
                    self._last_progress = progress
                    await context.publish_feedback(
                        navigation_pb2.NavigateFeedback(
                            remaining_distance_m=self._distance * (1.0 - progress),
                        )
                    )
            await self.sleep(min(_MOTION_TICK_S, self._duration_s - elapsed))

    async def _complete_success(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        self._publish_progress(1.0)
        self._last_progress = 1.0
        await context.publish_feedback(navigation_pb2.NavigateFeedback(remaining_distance_m=0.0))
        self._stop_confirmed = True
        return self._finish(
            Outcome.succeeded(
                navigation_pb2.NavigateResult(
                    final_position=self.goal.target,
                    remaining_distance_m=0.0,
                )
            )
        )

    def _complete_cancel(self) -> Outcome[navigation_pb2.NavigateResult]:
        self._stop_confirmed = True
        return self._finish(Outcome.canceled("USER_CANCEL"))

    def _finish(
        self,
        outcome: Outcome[navigation_pb2.NavigateResult],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        self._done = True
        self.session.finish_operation(self)
        return outcome

    def _require_session(self) -> None:
        if (
            self.session.closed
            or not self.session.connected
            or not self.connected()
            or self.current_session() is not self.session
        ):
            raise MockNavigationSessionError(
                session_id=self.session.session_id,
                operation_id=self.operation_id,
            )

    def _publish_progress(self, progress: float) -> None:
        clamped = max(0.0, min(progress, 1.0))
        if clamped == 1.0:
            x = self.target.x
            y = self.target.y
        else:
            x = self._start_x + self._delta_x * clamped
            y = self._start_y + self._delta_y * clamped
        pose = geometry_pb2.Pose(
            position=geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(
                    frame_id=self.target.frame_id,
                    x=x,
                    y=y,
                    z=0.0,
                )
            )
        )
        if self._distance > 0.0:
            yaw = math.atan2(self._delta_y, self._delta_x)
            pose.orientation.CopyFrom(
                geometry_pb2.Quaternion(
                    x=0.0,
                    y=0.0,
                    z=math.sin(yaw / 2.0),
                    w=math.cos(yaw / 2.0),
                )
            )
        elif self.start_pose.HasField("orientation"):
            pose.orientation.CopyFrom(self.start_pose.orientation)
        self.publish_pose(pose)


__all__ = [
    "MockNavigationOperation",
    "MockNavigationSessionError",
]
