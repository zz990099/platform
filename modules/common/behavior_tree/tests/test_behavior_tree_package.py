"""Public package surface smoke checks."""

from __future__ import annotations

import pytest

import command_platform_behavior_tree

pytestmark = pytest.mark.unit


def test_public_package_exports_stage2_primitives() -> None:
    """The wheel exposes its version and Stage 2 primitive API."""
    assert command_platform_behavior_tree.__version__ == "0.1.0"
    required = {
        "ActionNode",
        "Activation",
        "BehaviorTreeEngine",
        "BehaviorTreeXmlError",
        "Blackboard",
        "BlackboardAliasError",
        "BlackboardError",
        "BlackboardPathError",
        "BlackboardReadOnlyError",
        "BlackboardReference",
        "BlackboardScopeError",
        "BtActionServer",
        "CompletionDisposition",
        "ConstantBinding",
        "ContractBindingError",
        "DEFAULT_ACTION_READINESS_POLL_S",
        "DEFAULT_ACTION_RESULT_TIMEOUT_S",
        "DEFAULT_ACTION_SUBMIT_TIMEOUT_S",
        "DEFAULT_TICK_PERIOD_MS",
        "NODE_RUNTIME_DEPENDENCY",
        "ExecutionContext",
        "Fallback",
        "IfThenElse",
        "Inverter",
        "NO_PORT_VALUE",
        "NodeBuildContext",
        "NodeCategory",
        "NodePlan",
        "NodeRegistry",
        "NodeRuntime",
        "NodeRuntimeError",
        "NodeSpec",
        "Operation",
        "OutputBinding",
        "ParallelAll",
        "ParallelAny",
        "PortBindings",
        "PortDirection",
        "PortNode",
        "PortSpec",
        "ReferenceBinding",
        "RecoveryNode",
        "Scope",
        "Sequence",
        "SubTree",
        "TreeFactory",
        "bind_action",
        "bind_publish_event",
        "bind_service",
        "bind_wait_event",
        "register_control_nodes",
    }
    assert required <= set(command_platform_behavior_tree.__all__)
    for name in required:
        assert hasattr(command_platform_behavior_tree, name), name
