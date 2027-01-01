"""NodeSpec, registry freeze, typed factory construction, and PortNode tests."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from typing import Any, cast

import py_trees
import pytest
from google.protobuf import wrappers_pb2
from py_trees.behaviour import Behaviour
from py_trees.common import Status

from command_platform_behavior_tree import (
    ActivationClosedError,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeCreationError,
    NodePlan,
    NodePlanError,
    NodeRegistrationError,
    NodeRegistry,
    NodeRegistryError,
    NodeSpec,
    NodeSpecError,
    PortDirection,
    PortMissingError,
    PortNode,
    PortSpec,
    RegistryFrozenError,
    TypeRegistrationError,
    UnknownNodeError,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

pytestmark = pytest.mark.unit


def _success_factory(build: NodeBuildContext) -> Behaviour:
    return py_trees.behaviours.Success(name=build.spec.node_id)


def _context(*, dependencies: dict[str, object] | None = None) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies=dependencies,
    )


def test_node_spec_validates_categories_ports_children_and_dependencies() -> None:
    """Node declarations enforce leaf/decorator shape and unique names."""
    spec = NodeSpec(
        "Probe",
        NodeCategory.ACTION,
        _success_factory,
        ports=(
            PortSpec("value", int),
            PortSpec("result", int, direction=PortDirection.OUT),
        ),
        dependencies=("node",),
    )
    assert [port.name for port in spec.inputs] == ["value"]
    assert [port.name for port in spec.outputs] == ["result"]

    control = NodeSpec(
        "Sequence",
        NodeCategory.CONTROL,
        _success_factory,
        min_children=1,
        max_children=None,
    )
    assert control.max_children is None
    NodeSpec(
        "Decorate",
        NodeCategory.DECORATOR,
        _success_factory,
        min_children=1,
        max_children=1,
    )

    async def async_factory(build: NodeBuildContext) -> Behaviour:
        return _success_factory(build)

    invalid_cases: tuple[tuple[type[NodeSpecError], dict[str, object]], ...] = (
        (NodeSpecError, {"node_id": "bad name"}),
        (NodeSpecError, {"node_id": ""}),
        (NodeSpecError, {"category": cast(Any, "ACTION")}),
        (NodeSpecError, {"factory": cast(Any, object())}),
        (NodeSpecError, {"factory": cast(Any, async_factory)}),
        (NodeSpecError, {"min_children": -1}),
        (NodeSpecError, {"min_children": True}),
        (NodeSpecError, {"max_children": -1}),
        (NodeSpecError, {"min_children": 2, "max_children": 1}),
        (NodeSpecError, {"min_children": 1}),
        (NodeSpecError, {"dependencies": ("bad name",)}),
        (NodeSpecError, {"dependencies": ("same", "same")}),
    )
    for error_type, overrides in invalid_cases:
        values: dict[str, object] = {
            "node_id": "Bad",
            "category": NodeCategory.ACTION,
            "factory": _success_factory,
        }
        values.update(overrides)
        with pytest.raises(error_type):
            NodeSpec(**cast(Any, values))

    with pytest.raises(NodeSpecError, match="decorator"):
        NodeSpec(
            "Decorate",
            NodeCategory.DECORATOR,
            _success_factory,
            min_children=0,
            max_children=1,
        )
    with pytest.raises(Exception, match="duplicate port"):
        NodeSpec(
            "Duplicate",
            NodeCategory.ACTION,
            _success_factory,
            ports=(PortSpec("same", int), PortSpec("same", str)),
        )
    with pytest.raises(Exception, match="PortSpec"):
        NodeSpec(
            "BadPort",
            NodeCategory.ACTION,
            _success_factory,
            ports=(cast(Any, object()),),
        )

    class AsyncCallable:
        async def __call__(self, build: NodeBuildContext) -> Behaviour:
            return _success_factory(build)

    with pytest.raises(NodeSpecError, match="synchronous"):
        NodeSpec(
            "AsyncCallable",
            NodeCategory.ACTION,
            cast(Any, AsyncCallable()),
        )


def test_registry_types_are_explicit_descriptor_checked_and_frozen() -> None:
    """Built-in/custom types coexist with duplicate source diagnostics and freezing."""
    registry = NodeRegistry()
    assert registry.frozen is False
    assert {"bool", "int", "float", "str", "bytes"} <= registry.type_names
    assert registry.resolve_type("int") is int
    assert registry.resolve_type("bool") is bool

    registry.register_type(
        "Text",
        wrappers_pb2.StringValue,
        source="host-a",
    )
    assert registry.resolve_type("Text") is wrappers_pb2.StringValue
    registry.register_type(
        "Status",
        action_pb2.GoalStatus,
        source="host-b",
    )
    assert registry.resolve_type("Status") is action_pb2.GoalStatus
    registry.register_type("CustomInt", int, source="host-c")
    assert registry.resolve_type("CustomInt") is int

    with pytest.raises(TypeRegistrationError, match=r"host-c.*host-a"):
        registry.register_type(
            "Text",
            wrappers_pb2.StringValue,
            source="host-c",
        )
    with pytest.raises(TypeRegistrationError, match="already registered as 'Text'"):
        registry.register_type(
            "TextAlias",
            wrappers_pb2.StringValue,
            source="host-c",
        )
    with pytest.raises(TypeRegistrationError, match="already registered as 'Status'"):
        registry.register_type(
            "StatusAlias",
            action_pb2.GoalStatus,
            source="host-c",
        )
    with pytest.raises(TypeRegistrationError, match="identifier"):
        registry.register_type("bad name", int)
    with pytest.raises(TypeRegistrationError, match="port type"):
        registry.register_type("Bad", list)
    with pytest.raises(TypeRegistrationError, match="source"):
        registry.register_type("BadSource", int, source=" ")
    with pytest.raises(TypeRegistrationError, match="unknown registered type"):
        registry.resolve_type("Missing")

    registry.freeze()
    registry.freeze()
    assert registry.frozen is True
    with pytest.raises(RegistryFrozenError):
        registry.register_type("Late", int)


def test_node_plan_rejects_invalid_shapes_and_recursive_references() -> None:
    """Plan construction and compilation reject malformed or recursive structures."""
    with pytest.raises(NodePlanError, match="identifier"):
        NodePlan(cast(Any, 1))
    with pytest.raises(NodePlanError, match="inputs"):
        NodePlan("Bad", inputs=cast(Any, []))
    with pytest.raises(NodePlanError, match="outputs"):
        NodePlan("Bad", outputs=cast(Any, []))
    with pytest.raises(NodePlanError, match="children"):
        NodePlan("Bad", children=(cast(Any, object()),))

    registry = NodeRegistry()
    registry.register(
        NodeSpec(
            "Node",
            NodeCategory.CONTROL,
            _success_factory,
            min_children=0,
            max_children=None,
        )
    )
    registry.freeze()
    with pytest.raises(NodePlanError, match="expected NodePlan"):
        registry.make_tree_factory(cast(Any, object()))

    recursive = NodePlan("Node")
    object.__setattr__(recursive, "children", (recursive,))
    with pytest.raises(NodePlanError, match="recursive"):
        registry.make_tree_factory(recursive)


def test_node_registry_registration_freeze_and_lookup() -> None:
    """Node registration shares one label space with source diagnostics."""
    registry = NodeRegistry()
    spec = NodeSpec("Probe", NodeCategory.ACTION, _success_factory)
    registry.register(spec, source="local-test")
    assert registry.node_ids == frozenset({"Probe"})
    assert registry.get_node_spec("Probe") is spec

    with pytest.raises(NodeRegistrationError, match=r"other.*local-test"):
        registry.register(
            NodeSpec("Probe", NodeCategory.ACTION, _success_factory),
            source="other",
        )
    with pytest.raises(NodeRegistrationError, match="NodeSpec"):
        registry.register(cast(Any, object()))
    with pytest.raises(NodeRegistryError, match="source"):
        registry.register(spec, source=" ")
    with pytest.raises(UnknownNodeError):
        registry.get_node_spec("Missing")
    with pytest.raises(RegistryFrozenError, match="frozen"):
        registry.make_tree_factory(NodePlan("Probe"))

    registry.freeze()
    with pytest.raises(RegistryFrozenError):
        registry.register(NodeSpec("Late", NodeCategory.ACTION, _success_factory))


def test_plan_validation_and_static_binding_errors() -> None:
    """Frozen registry validates labels, child bounds, and every port binding."""
    registry = NodeRegistry()
    registry.register(
        NodeSpec(
            "Leaf",
            NodeCategory.ACTION,
            _success_factory,
            ports=(
                PortSpec("value", int),
                PortSpec(
                    "required_out",
                    int,
                    direction=PortDirection.OUT,
                    required=True,
                ),
                PortSpec(
                    "optional_out",
                    int,
                    direction=PortDirection.OUT,
                    required=False,
                ),
            ),
        )
    )
    registry.register(
        NodeSpec(
            "Parent",
            NodeCategory.CONTROL,
            _success_factory,
            min_children=1,
            max_children=2,
        )
    )
    registry.freeze()

    valid = NodePlan(
        "Leaf",
        inputs={"value": 1},
        outputs={"required_out": "{result}"},
    )
    factory = registry.make_tree_factory(valid)
    assert callable(factory)

    with pytest.raises(UnknownNodeError):
        registry.make_tree_factory(NodePlan("Missing"))
    with pytest.raises(NodePlanError, match=r"expected 1\.\.2"):
        registry.make_tree_factory(NodePlan("Parent"))
    with pytest.raises(NodePlanError, match=r"expected 1\.\.2"):
        registry.make_tree_factory(
            NodePlan(
                "Parent",
                children=(valid, valid, valid),
            )
        )
    with pytest.raises(PortMissingError, match="required input"):
        registry.make_tree_factory(NodePlan("Leaf", outputs={"required_out": "{result}"}))
    with pytest.raises(PortMissingError, match="required output"):
        registry.make_tree_factory(NodePlan("Leaf", inputs={"value": 1}))
    with pytest.raises(Exception, match="unknown input"):
        registry.make_tree_factory(
            NodePlan(
                "Leaf",
                inputs={"value": 1, "extra": 2},
                outputs={"required_out": "{result}"},
            )
        )

    original_inputs = {"value": 1}
    original_outputs = {"required_out": "{result}"}
    plan = NodePlan("Leaf", original_inputs, original_outputs)
    original_inputs["value"] = 99
    original_outputs["required_out"] = "{changed}"
    assert plan.inputs["value"] == 1
    assert plan.outputs["required_out"] == "{result}"
    with pytest.raises(TypeError):
        cast(Any, plan.inputs)["value"] = 2


@pytest.mark.asyncio
async def test_plan_children_and_factory_instances_are_independent() -> None:
    """A frozen plan builds a complete fresh py_trees instance graph per Goal."""
    registry = NodeRegistry()
    leaf_nodes: list[Behaviour] = []
    parent_nodes: list[Behaviour] = []

    def leaf_factory(build: NodeBuildContext) -> Behaviour:
        node = py_trees.behaviours.Success(name=build.spec.node_id)
        leaf_nodes.append(node)
        return node

    def parent_factory(build: NodeBuildContext) -> Behaviour:
        node = py_trees.composites.Sequence(
            name=build.spec.node_id,
            memory=True,
            children=list(build.children),
        )
        parent_nodes.append(node)
        return node

    registry.register(NodeSpec("Leaf", NodeCategory.ACTION, leaf_factory))
    registry.register(
        NodeSpec(
            "Parent",
            NodeCategory.CONTROL,
            parent_factory,
            min_children=1,
            max_children=2,
        )
    )
    registry.freeze()
    tree_factory = registry.make_tree_factory(
        NodePlan(
            "Parent",
            children=(NodePlan("Leaf"), NodePlan("Leaf")),
        )
    )

    first_context = _context()
    second_context = _context()
    first_root = tree_factory(first_context, first_context.blackboard)
    second_root = tree_factory(second_context, second_context.blackboard)
    assert first_root is not second_root
    assert first_root is not second_root.children[0]
    assert len({id(node) for node in (*leaf_nodes, *parent_nodes)}) == 6

    first_engine = first_context.create_engine(tree_factory)
    assert first_engine.tick() is Status.SUCCESS
    second_engine = second_context.create_engine(tree_factory)
    assert second_engine.tick() is Status.SUCCESS
    first_engine.stop()
    second_engine.stop()


@pytest.mark.asyncio
async def test_factory_dependencies_and_failure_modes() -> None:
    """Factory exceptions, awaitables, bad outputs, and missing deps stay scoped."""
    registry = NodeRegistry()
    captured: list[NodeBuildContext] = []

    def needs_dependency(build: NodeBuildContext) -> Behaviour:
        captured.append(build)
        return _success_factory(build)

    registry.register(
        NodeSpec(
            "NeedsNode",
            NodeCategory.ACTION,
            needs_dependency,
            dependencies=("node",),
        )
    )
    registry.freeze()
    factory = registry.make_tree_factory(NodePlan("NeedsNode"))

    missing = _context()
    with pytest.raises(NodeCreationError, match="missing execution dependency"):
        factory(missing, missing.blackboard)

    dependency = object()
    provided = _context(dependencies={"node": dependency})
    node = factory(provided, provided.blackboard)
    assert isinstance(node, Behaviour)
    assert captured[0].execution is provided
    assert captured[0].scope is provided.scope
    assert captured[0].blackboard is provided.blackboard
    assert captured[0].dependencies["node"] is dependency

    base_node = PortNode("Base", captured[0])
    assert base_node.execution is provided
    assert base_node.scope is provided.scope
    assert base_node.blackboard is provided.blackboard
    assert base_node.ports is captured[0].ports
    with pytest.raises(NotImplementedError):
        base_node.update()
    base_node.terminate(Status.SUCCESS)
    base_node.initialise()
    first_activation = base_node.activation
    assert first_activation is not None
    base_node.initialise()
    assert first_activation.is_active is False
    assert base_node.activation is not None
    assert base_node.activation.is_active
    base_node.terminate(Status.INVALID)

    def raises(_build: NodeBuildContext) -> Behaviour:
        raise ValueError("factory exploded")

    def raises_creation_error(_build: NodeBuildContext) -> Behaviour:
        raise NodeCreationError("already wrapped")

    def bad_result(_build: NodeBuildContext) -> Behaviour:
        return cast(Any, object())

    created: list[Any] = []

    async def coroutine_result() -> Behaviour:
        return py_trees.behaviours.Success(name="late")

    def returns_coroutine(_build: NodeBuildContext) -> Behaviour:
        coroutine = coroutine_result()
        created.append(coroutine)
        return cast(Any, coroutine)

    class CustomAwaitable:
        def __await__(self) -> Any:
            return iter(())

    def returns_awaitable(_build: NodeBuildContext) -> Behaviour:
        return cast(Any, CustomAwaitable())

    for name, function, message in (
        ("Raises", raises, "factory exploded"),
        ("RaisesWrapped", raises_creation_error, "already wrapped"),
        ("BadResult", bad_result, "must return a Behaviour"),
        ("Coroutine", returns_coroutine, "return synchronously"),
        ("Awaitable", returns_awaitable, "return synchronously"),
    ):
        failure_registry = NodeRegistry()
        failure_registry.register(
            NodeSpec(name, NodeCategory.ACTION, function),
            source="failure-test",
        )
        failure_registry.freeze()
        context = _context()
        with pytest.raises(NodeCreationError, match=message):
            failure_registry.make_tree_factory(NodePlan(name))(
                context,
                context.blackboard,
            )
    assert inspect.getcoroutinestate(created[0]) == inspect.CORO_CLOSED


class _SnapshotProbe(PortNode):
    def __init__(
        self,
        name: str,
        build: NodeBuildContext,
        *,
        created: list[_SnapshotProbe],
        dispatches: list[int],
        live_inputs: list[bool],
        events: list[str],
        done: list[bool],
    ) -> None:
        super().__init__(name, build)
        created.append(self)
        self._dispatches = dispatches
        self._live_inputs = live_inputs
        self._events = events
        self._done = done
        self._snapshot: int | None = None

    def on_start(self) -> None:
        self._events.append("start")

    def on_stop(self, new_status: Status) -> None:
        self._events.append(f"stop:{new_status.name}")

    def execute(self) -> Status:
        if self._snapshot is None:
            self._snapshot = cast(int, self.read_input("steps"))
            self._dispatches.append(self._snapshot)
        enabled = cast(bool, self.read_input("enabled"))
        self._live_inputs.append(enabled)
        self.write_output("result", self._snapshot + len(self._live_inputs))
        if self._done[0]:
            self.write_output("result", self._snapshot)
            return Status.SUCCESS
        return Status.RUNNING


@pytest.mark.asyncio
async def test_port_node_reads_live_values_snapshots_action_and_rejects_late_write() -> None:
    """RUNNING inputs stay live while an action-like value snapshots only once."""
    context = _context()
    context.blackboard.set("steps", 3)
    context.blackboard.set("enabled", True)
    created: list[_SnapshotProbe] = []
    dispatches: list[int] = []
    live_inputs: list[bool] = []
    events: list[str] = []
    done = [False]

    def factory(build: NodeBuildContext) -> Behaviour:
        return _SnapshotProbe(
            "Probe",
            build,
            created=created,
            dispatches=dispatches,
            live_inputs=live_inputs,
            events=events,
            done=done,
        )

    registry = NodeRegistry()
    registry.register(
        NodeSpec(
            "Probe",
            NodeCategory.ACTION,
            factory,
            ports=(
                PortSpec("steps", int),
                PortSpec("enabled", bool),
                PortSpec("result", int, direction=PortDirection.OUT),
            ),
        )
    )
    registry.freeze()
    tree_factory = registry.make_tree_factory(
        NodePlan(
            "Probe",
            inputs={"steps": "{steps}", "enabled": "{enabled}"},
            outputs={"result": "{result}"},
        )
    )
    engine = context.create_engine(tree_factory)
    assert engine.tick() is Status.RUNNING
    assert dispatches == [3]
    assert live_inputs == [True]
    assert context.blackboard.get("result") == 4
    captured_activation = created[0].activation
    assert captured_activation is not None

    context.blackboard.set("steps", 10)
    context.blackboard.set("enabled", False)
    assert engine.tick() is Status.RUNNING
    assert dispatches == [3]
    assert live_inputs == [True, False]
    assert context.blackboard.get("result") == 5

    done[0] = True
    assert engine.tick() is Status.SUCCESS
    assert context.blackboard.get("result") == 3
    assert events == ["start", "stop:SUCCESS"]

    with pytest.raises(ActivationClosedError):
        created[0].write_output("result", 99)
    with pytest.raises(ActivationClosedError):
        created[0].ports.write_output(
            "result",
            99,
            activation=captured_activation,
        )
    assert context.blackboard.get("result") == 3


class _EchoNode(PortNode):
    def __init__(
        self,
        name: str,
        build: NodeBuildContext,
        *,
        dispatches: list[object],
        output_error: bool = False,
    ) -> None:
        super().__init__(name, build)
        self._dispatches = dispatches
        self._output_error = output_error

    def execute(self) -> Status:
        value = self.read_input("value")
        self._dispatches.append(value)
        if self._output_error:
            self.write_output("result", cast(Any, "wrong type"))
        else:
            self.write_output("result", value)
        return Status.SUCCESS


@pytest.mark.asyncio
async def test_port_node_missing_or_wrong_input_fails_before_dispatch() -> None:
    """Required missing or mistyped dynamic values map to FAILURE before work."""
    dispatches: list[object] = []

    def factory(build: NodeBuildContext) -> Behaviour:
        return _EchoNode("Echo", build, dispatches=dispatches)

    registry = NodeRegistry()
    registry.register(
        NodeSpec(
            "Echo",
            NodeCategory.ACTION,
            factory,
            ports=(
                PortSpec("value", int),
                PortSpec("result", int, direction=PortDirection.OUT),
            ),
        )
    )
    registry.freeze()
    tree_factory = registry.make_tree_factory(
        NodePlan(
            "Echo",
            inputs={"value": "{value}"},
            outputs={"result": "{result}"},
        )
    )

    context = _context()
    engine = context.create_engine(tree_factory)
    assert engine.tick() is Status.FAILURE
    assert dispatches == []
    assert not context.blackboard.exists("result")

    context2 = _context()
    context2.blackboard.set("value", "not-an-int")
    engine2 = context2.create_engine(tree_factory)
    assert engine2.tick() is Status.FAILURE
    assert dispatches == []
    assert not context2.blackboard.exists("result")

    output_dispatches: list[object] = []

    def bad_output_factory(build: NodeBuildContext) -> Behaviour:
        return _EchoNode(
            "BadOutput",
            build,
            dispatches=output_dispatches,
            output_error=True,
        )

    output_registry = NodeRegistry()
    output_registry.register(
        NodeSpec(
            "BadOutput",
            NodeCategory.ACTION,
            bad_output_factory,
            ports=(
                PortSpec("value", str),
                PortSpec("result", int, direction=PortDirection.OUT),
            ),
        )
    )
    output_registry.freeze()
    context3 = _context()
    context3.blackboard.set("value", "valid")
    output_engine = context3.create_engine(
        output_registry.make_tree_factory(
            NodePlan(
                "BadOutput",
                inputs={"value": "{value}"},
                outputs={"result": "{result}"},
            )
        )
    )
    assert output_engine.tick() is Status.FAILURE
    assert output_dispatches == ["valid"]
    assert not context3.blackboard.exists("result")


@pytest.mark.asyncio
async def test_explicit_native_pytrees_adapter_uses_same_registry_and_stop_path() -> None:
    """Native py_trees nodes remain fresh and stop through the shared engine."""
    registry = NodeRegistry()
    created_leaves: list[Behaviour] = []

    def leaf_factory(build: NodeBuildContext) -> Behaviour:
        node = py_trees.behaviours.Success(name=build.spec.node_id)
        created_leaves.append(node)
        return node

    def sequence_factory(build: NodeBuildContext) -> Behaviour:
        return py_trees.composites.Sequence(
            name=build.spec.node_id,
            memory=False,
            children=list(build.children),
        )

    registry.register(NodeSpec("NativeLeaf", NodeCategory.ACTION, leaf_factory))
    registry.register(
        NodeSpec(
            "NativeSequence",
            NodeCategory.CONTROL,
            sequence_factory,
            min_children=1,
            max_children=None,
        )
    )
    registry.freeze()
    tree_factory = registry.make_tree_factory(
        NodePlan(
            "NativeSequence",
            children=(NodePlan("NativeLeaf"), NodePlan("NativeLeaf")),
        )
    )

    context = _context()
    engine = context.create_engine(tree_factory)
    assert engine.tick() is Status.SUCCESS
    assert len(created_leaves) == 2
    assert created_leaves[0] is not created_leaves[1]
    engine.stop()
