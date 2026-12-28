"""Shared scenario constants and barrier protocol for P5-06 multiprocess tests."""

from __future__ import annotations

from pathlib import Path

SITE_ID = "site-a"
DEVICE_A = "UAV-001"
DEVICE_B = "UAV-002"
BASE_X = 10.0
DEVICE_A_Y = 5.0
DEVICE_B_Y = 10.0
DEVICE_A_FRAME = "map2"
DEVICE_B_FRAME = "map1"

TAG_NORMAL = 1
TAG_SHARED = 2
TAG_AFTER_ACCEPT_CANCEL = 3
TAG_REJECT_AFTER_SEND = 4
TAG_SUBMIT_UNKNOWN = 5
TAG_BEFORE_ENQUEUE = 6
TAG_AFTER_ENQUEUE = 7
TAG_STOP_GATE = 8
TAG_RESULT_TIMEOUT_RUNNING = 9
TAG_RESULT_TIMEOUT_CANCELING = 10
TAG_LATE_CANCEL_REPLY = 11
TAG_DROP_TERMINAL_EVENT = 12
TAG_STOP_UNKNOWN = 13
TAG_CAPACITY_A = 14
TAG_CAPACITY_B = 15
TAG_CAPACITY_C = 16
TAG_CLOSE_ACTIVE = 17
TAG_CANCEL_DENIED_ACTIVE = 18
TAG_CANCEL_REPLY_UNKNOWN = 19

TC_BEFORE_SEND_TAGS = frozenset(
    {
        TAG_CAPACITY_A,
        TAG_CAPACITY_B,
        TAG_CAPACITY_C,
        TAG_CLOSE_ACTIVE,
    }
)
TC_AFTER_SEND_TAGS = frozenset({TAG_AFTER_ACCEPT_CANCEL, TAG_REJECT_AFTER_SEND})
TC_RESULT_TIMEOUT_COUNTS = {
    TAG_RESULT_TIMEOUT_RUNNING: 1,
    TAG_RESULT_TIMEOUT_CANCELING: 2,
}
TC_LATE_CANCEL_TAGS = frozenset({TAG_LATE_CANCEL_REPLY})
TC_DROP_TERMINAL_TAGS = frozenset({TAG_DROP_TERMINAL_EVENT})
TC_CANCEL_DENIED_TAGS = frozenset({TAG_CANCEL_DENIED_ACTIVE})
TC_CANCEL_REPLY_UNKNOWN_TAGS = frozenset({TAG_CANCEL_REPLY_UNKNOWN})

DM_BEFORE_ENQUEUE_TAGS = frozenset({TAG_BEFORE_ENQUEUE})
DM_AFTER_ENQUEUE_TAGS = frozenset(
    {
        TAG_AFTER_ENQUEUE,
        TAG_LATE_CANCEL_REPLY,
        TAG_DROP_TERMINAL_EVENT,
    }
)
DM_CANCEL_GATE_TAGS = frozenset({TAG_STOP_GATE, TAG_RESULT_TIMEOUT_CANCELING})
DM_STOP_UNKNOWN_TAGS = frozenset({TAG_STOP_UNKNOWN})
DM_BEFORE_RESULT_REPLY_TAGS = frozenset({TAG_RESULT_TIMEOUT_RUNNING})

STAGE_TC_BEFORE_SEND = "tc-before-send"
STAGE_TC_AFTER_SEND = "tc-after-send"
STAGE_TC_SUBMIT_ACCEPTED = "tc-submit-accepted"
STAGE_TC_RESULT_TIMEOUT = "tc-result-timeout"
STAGE_TC_BEFORE_CANCEL_SEND = "tc-before-cancel-send"
STAGE_TC_CANCEL_REPLY = "tc-cancel-reply"
STAGE_TC_STOP_ACCEPTING = "tc-stop-accepting"
STAGE_TC_DROPPED_TERMINAL = "tc-dropped-terminal"
STAGE_TC_CANCEL_DENIED = "tc-cancel-denied"
STAGE_TC_CANCEL_REPLY_UNKNOWN = "tc-cancel-reply-unknown"
STAGE_TC_CLOSED = "tc-closed"

STAGE_DM_BEFORE_ENQUEUE = "dm-before-enqueue"
STAGE_DM_ENQUEUED = "dm-enqueued"
STAGE_DM_AFTER_ENQUEUE = "dm-after-enqueue"
STAGE_DM_STOP_CONFIRM = "dm-stop-confirm"
STAGE_DM_STOP_UNKNOWN = "dm-stop-unknown"
STAGE_DM_BEFORE_RESULT_REPLY = "dm-before-result-reply"

FILE_A511_READY = "a5-11-ready.json"
FILE_A511_SIGNALED = "a5-11-signaled.json"
FILE_CLOCK_REQUEST = "clock-request.json"


def speed_for_tag(tag: int) -> float:
    """Encode one fixture profile tag into a valid Mock navigation speed."""
    if tag <= 0 or tag > 190:
        raise ValueError("scenario tag must be between 1 and 190")
    return round(0.1 + tag * 0.01, 2)


def tag_from_speed(speed_mps: float) -> int:
    """Decode one fixture profile tag from the goal speed."""
    return round((speed_mps - 0.1) * 100.0)


def reach_file(control_dir: Path, stage: str, tag: int) -> Path:
    """Return the explicit barrier-reached marker path."""
    return control_dir / f"reach-{stage}-{tag}.json"


def release_file(control_dir: Path, stage: str, tag: int) -> Path:
    """Return the explicit barrier-release command path."""
    return control_dir / f"release-{stage}-{tag}.json"


__all__ = [
    "BASE_X",
    "DEVICE_A",
    "DEVICE_A_FRAME",
    "DEVICE_A_Y",
    "DEVICE_B",
    "DEVICE_B_FRAME",
    "DEVICE_B_Y",
    "DM_AFTER_ENQUEUE_TAGS",
    "DM_BEFORE_ENQUEUE_TAGS",
    "DM_BEFORE_RESULT_REPLY_TAGS",
    "DM_CANCEL_GATE_TAGS",
    "DM_STOP_UNKNOWN_TAGS",
    "FILE_A511_READY",
    "FILE_A511_SIGNALED",
    "FILE_CLOCK_REQUEST",
    "SITE_ID",
    "STAGE_DM_AFTER_ENQUEUE",
    "STAGE_DM_BEFORE_ENQUEUE",
    "STAGE_DM_BEFORE_RESULT_REPLY",
    "STAGE_DM_ENQUEUED",
    "STAGE_DM_STOP_CONFIRM",
    "STAGE_DM_STOP_UNKNOWN",
    "STAGE_TC_AFTER_SEND",
    "STAGE_TC_BEFORE_CANCEL_SEND",
    "STAGE_TC_BEFORE_SEND",
    "STAGE_TC_CANCEL_DENIED",
    "STAGE_TC_CANCEL_REPLY",
    "STAGE_TC_CANCEL_REPLY_UNKNOWN",
    "STAGE_TC_CLOSED",
    "STAGE_TC_DROPPED_TERMINAL",
    "STAGE_TC_RESULT_TIMEOUT",
    "STAGE_TC_STOP_ACCEPTING",
    "STAGE_TC_SUBMIT_ACCEPTED",
    "TAG_AFTER_ACCEPT_CANCEL",
    "TAG_AFTER_ENQUEUE",
    "TAG_BEFORE_ENQUEUE",
    "TAG_CANCEL_DENIED_ACTIVE",
    "TAG_CANCEL_REPLY_UNKNOWN",
    "TAG_CAPACITY_A",
    "TAG_CAPACITY_B",
    "TAG_CAPACITY_C",
    "TAG_CLOSE_ACTIVE",
    "TAG_DROP_TERMINAL_EVENT",
    "TAG_LATE_CANCEL_REPLY",
    "TAG_NORMAL",
    "TAG_REJECT_AFTER_SEND",
    "TAG_RESULT_TIMEOUT_CANCELING",
    "TAG_RESULT_TIMEOUT_RUNNING",
    "TAG_SHARED",
    "TAG_STOP_GATE",
    "TAG_STOP_UNKNOWN",
    "TAG_SUBMIT_UNKNOWN",
    "TC_AFTER_SEND_TAGS",
    "TC_BEFORE_SEND_TAGS",
    "TC_CANCEL_DENIED_TAGS",
    "TC_CANCEL_REPLY_UNKNOWN_TAGS",
    "TC_DROP_TERMINAL_TAGS",
    "TC_LATE_CANCEL_TAGS",
    "TC_RESULT_TIMEOUT_COUNTS",
    "reach_file",
    "release_file",
    "speed_for_tag",
    "tag_from_speed",
]
