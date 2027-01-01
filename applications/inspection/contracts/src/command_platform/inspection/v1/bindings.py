"""Public Action binding for the standalone inspection root contract."""

from __future__ import annotations

from command_platform.inspection.v1 import inspection_pb2
from command_platform_sdk import ActionSpec

INSPECTION_EXECUTE_UID = "inspection/execute"

_INSPECTION_SERVICE = inspection_pb2.DESCRIPTOR.services_by_name["Inspection"]
INSPECTION_EXECUTE_SPEC: ActionSpec[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
] = ActionSpec(
    _INSPECTION_SERVICE.methods_by_name["Execute"],
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
)

__all__ = [
    "INSPECTION_EXECUTE_SPEC",
    "INSPECTION_EXECUTE_UID",
]
