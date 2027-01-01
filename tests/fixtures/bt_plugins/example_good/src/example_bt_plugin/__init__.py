"""Independent trusted behavior-tree plugin fixture."""

from __future__ import annotations

from typing import cast

from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success
from py_trees.common import Status

from command_platform_behavior_tree import (
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
    PortDirection,
    PortNode,
    PortSpec,
)

__version__ = "0.1.0"

registration_count = 0
instantiation_count = 0


class _ExampleEcho(PortNode):
    def execute(self) -> Status:
        value = cast(int, self.read_input("value"))
        self.write_output("result", value + 1)
        return Status.SUCCESS


def _echo_factory(build: NodeBuildContext) -> _ExampleEcho:
    global instantiation_count
    instantiation_count += 1
    return _ExampleEcho(build.spec.node_id, build)


def _success_factory(build: NodeBuildContext) -> Behaviour:
    global instantiation_count
    instantiation_count += 1
    return Success(name=build.spec.node_id)


def register_nodes(registry: NodeRegistry) -> None:
    """Publish node descriptions only; factories remain lazy."""
    global registration_count
    registration_count += 1
    registry.register(
        NodeSpec(
            "ExampleEcho",
            NodeCategory.ACTION,
            _echo_factory,
            ports=(
                PortSpec("value", int),
                PortSpec(
                    "result",
                    int,
                    direction=PortDirection.OUT,
                    required=True,
                ),
            ),
        ),
    )
    registry.register(
        NodeSpec(
            "ExampleSucceed",
            NodeCategory.ACTION,
            _success_factory,
        ),
    )
