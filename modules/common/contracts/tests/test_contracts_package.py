"""Common geometry and task contract metadata and round-trip tests."""

from __future__ import annotations

from importlib.metadata import version

import pytest

from command_platform.common.v1 import geometry_pb2, task_pb2

pytestmark = pytest.mark.contract


def test_common_contract_distribution_and_messages() -> None:
    """The common distribution exposes geometry and TaskHeader only once."""
    assert version("command-platform-common-contracts") == "0.1.0"
    position = geometry_pb2.LocalPosition(frame_id="map1", x=1.0, y=2.0, z=3.0)
    header = task_pb2.TaskHeader(task_id="task-01")
    decoded_position = geometry_pb2.Position.FromString(
        geometry_pb2.Position(local=position).SerializeToString()
    )
    assert decoded_position.local == position
    assert task_pb2.TaskHeader.FromString(header.SerializeToString()) == header
