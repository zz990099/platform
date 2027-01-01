"""Plugin intentionally declaring a node label already provided by another plugin."""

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
    """Declare a conflicting ExampleEcho node."""
    registry.register(
        NodeSpec("ExampleEcho", NodeCategory.ACTION, _factory),
    )
