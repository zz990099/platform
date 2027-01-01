"""Broken plugin used to prove selected-only import isolation."""

from __future__ import annotations

from command_platform_behavior_tree import NodeRegistry

__version__ = "0.1.0"


def register_nodes(registry: NodeRegistry) -> None:
    del registry
    raise RuntimeError("broken plugin registrar must never run")


raise RuntimeError("broken plugin module must never be imported")
