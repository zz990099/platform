"""Built-in move_to parameter contract tests."""

from __future__ import annotations

from importlib.metadata import version

import pytest
from google.protobuf import any_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2

pytestmark = pytest.mark.contract


def test_builtin_task_contract_distribution_and_move_to_round_trip() -> None:
    """MoveToParams keeps its business fields under the built-in task namespace."""
    assert version("command-platform-builtin-task-contracts") == "0.1.0"
    assert move_to_pb2.MoveToParams.DEVICE_ID_FIELD_NUMBER == 1
    assert move_to_pb2.MoveToParams.TARGET_FIELD_NUMBER == 2
    assert move_to_pb2.MoveToParams.SPEED_MPS_FIELD_NUMBER == 3
    assert move_to_pb2.MoveToParams.DESCRIPTOR.full_name == (
        "command_platform.builtin_tasks.v1.MoveToParams"
    )

    params = move_to_pb2.MoveToParams(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=20.0,
                y=35.0,
                z=0.0,
            )
        ),
        speed_mps=1.0,
    )
    packed = any_pb2.Any()
    packed.Pack(params)
    assert packed.TypeName() == "command_platform.builtin_tasks.v1.MoveToParams"
    unpacked = move_to_pb2.MoveToParams()
    assert packed.Unpack(unpacked)
    assert unpacked == params
