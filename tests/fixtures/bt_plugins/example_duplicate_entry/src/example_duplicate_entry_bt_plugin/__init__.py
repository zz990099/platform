"""Plugin intentionally reusing another installed distribution's entry-point name."""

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


def _factory(build: NodeBuildContext) -> Behaviour:
    return Success(name=build.spec.node_id)


def register_nodes(registry: NodeRegistry) -> None:
    """Declare a unique node behind the duplicate entry-point name."""
    registry.register(
        NodeSpec("DuplicateEntryNode", NodeCategory.ACTION, _factory),
    )
