"""Plugin whose registrar partially mutates a temporary registry before failing."""

from __future__ import annotations

from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success

from command_platform_behavior_tree import (
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
)

__version__ = "0.1.0"

registration_count = 0


def _factory(build: NodeBuildContext) -> Behaviour:
    return Success(name=build.spec.node_id)


def register_nodes(registry: NodeRegistry) -> None:
    """Register one partial node, then fail so assembly must discard everything."""
    global registration_count
    registration_count += 1
    registry.register(
        NodeSpec("RegistrationPartial", NodeCategory.ACTION, _factory),
    )
    raise RuntimeError("synthetic registration failure")
