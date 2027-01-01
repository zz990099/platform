"""Bounded XML DSL loading, mappings, limits, and cancellation tests."""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import py_trees
import pytest
from google.protobuf import wrappers_pb2
from py_trees.common import Status

from command_platform_behavior_tree import (
    DEFAULT_MAX_EXECUTION_DEPTH,
    BehaviorTreeEngine,
    BehaviorTreeXmlBindingError,
    BehaviorTreeXmlError,
    BehaviorTreeXmlFileError,
    BehaviorTreeXmlLimitError,
    BehaviorTreeXmlSecurityError,
    BehaviorTreeXmlStructureError,
    BehaviorTreeXmlSyntaxError,
    BlackboardReadOnlyError,
    ControlConfigError,
    EngineAlreadyAttemptedError,
    EngineCreationError,
    EngineStoppedError,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeCreationError,
    NodeRegistry,
    NodeSpec,
    PortDirection,
    PortNode,
    PortSpec,
    RegistryFrozenError,
    TreeDepthError,
    TreeInterruptedError,
    register_control_nodes,
)
from command_platform_behavior_tree.xml import (
    MAX_EXPANDED_EXECUTION_NODES,
    MAX_INCLUDE_DEPTH,
    MAX_SUBTREE_EXPANSION_DEPTH,
    MAX_XML_ELEMENT_DEPTH,
    MAX_XML_FILE_BYTES,
    MAX_XML_FILES,
    MAX_XML_TOTAL_BYTES,
    load_behavior_tree_plan,
    make_behavior_tree_factory,
)

pytestmark = pytest.mark.unit

xml_module = import_module("command_platform_behavior_tree.xml")

type NodeCallback = Callable[["CallbackPortNode"], Status]


class CallbackPortNode(PortNode):
    """Typed test node whose business logic is supplied by a registration callback."""

    def __init__(
        self,
        name: str,
        environment: NodeBuildContext,
        callback: NodeCallback,
    ) -> None:
        super().__init__(name, environment)
        self._callback = callback

    def execute(self) -> Status:
        return self._callback(self)


class CountingLeaf(py_trees.behaviour.Behaviour):
    """Leaf recording setup and tick, used to prove cancellation cleanup."""

    def __init__(self) -> None:
        super().__init__("counting-leaf")
        self.setup_count = 0
        self.tick_count = 0

    def setup(self, **kwargs: int) -> None:
        _ = kwargs
        self.setup_count += 1

    def update(self) -> Status:
        self.tick_count += 1
        return Status.SUCCESS


def _register_callback(
    registry: NodeRegistry,
    node_id: str,
    callback: NodeCallback,
    *,
    ports: tuple[PortSpec, ...] = (),
    category: NodeCategory = NodeCategory.ACTION,
    min_children: int = 0,
    max_children: int | None = 0,
) -> None:
    def factory(build: NodeBuildContext) -> CallbackPortNode:
        return CallbackPortNode(build.spec.node_id, build, callback)

    registry.register(
        NodeSpec(
            node_id,
            category,
            factory,
            ports=ports,
            min_children=min_children,
            max_children=max_children,
        ),
        source="xml-test",
    )


def _base_registry() -> NodeRegistry:
    registry = NodeRegistry()
    register_control_nodes(registry)
    return registry


def _new_execution(registry: NodeRegistry) -> ExecutionContext:
    return ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        cleanup_timeout_s=5.0,
        node_registry=registry,
    )


def _drive(engine: BehaviorTreeEngine, *, limit: int = 200) -> Status:
    for _ in range(limit):
        status = engine.tick()
        if status in (Status.SUCCESS, Status.FAILURE):
            return status
    raise AssertionError(f"tree did not terminate in {limit} ticks")


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _write_padded(path: Path, xml: bytes, target_size: int) -> Path:
    if len(xml) > target_size:
        raise ValueError("XML exceeds requested padded size")
    path.write_bytes(xml + b" " * (target_size - len(xml)))
    return path


def _enclose(inner: str, tag: str, count: int) -> str:
    result = inner
    for _ in range(count):
        result = f"<{tag}>{result}</{tag}>"
    return result


@pytest.mark.asyncio
async def test_xml_loads_all_controls_with_typed_ports_on_shared_engine(
    tmp_path: Path,
) -> None:
    """XML uses registered typed nodes, all Phase 2 controls, and the common engine."""
    registry = _base_registry()
    echoes: list[int] = []
    recovered: list[int] = []
    toggle_calls = 0

    def echo(node: CallbackPortNode) -> Status:
        value = cast(int, node.read_input("value"))
        echoes.append(value)
        node.write_output("result", value + 2)
        return Status.SUCCESS

    def toggle(_node: CallbackPortNode) -> Status:
        nonlocal toggle_calls
        toggle_calls += 1
        return Status.FAILURE if toggle_calls == 1 else Status.SUCCESS

    def recover(node: CallbackPortNode) -> Status:
        recovered.append(cast(int, node.execution.blackboard.get("fallback_value")))
        return Status.SUCCESS

    _register_callback(
        registry,
        "Echo",
        echo,
        ports=(
            PortSpec("value", int),
            PortSpec("result", int, direction=PortDirection.OUT, required=True),
        ),
    )
    _register_callback(registry, "Fail", lambda _node: Status.FAILURE)
    _register_callback(registry, "Succeed", lambda _node: Status.SUCCESS)
    _register_callback(registry, "Toggle", toggle)
    _register_callback(registry, "Recover", recover)
    registry.freeze()

    path = _write(
        tmp_path / "controls.xml",
        """\
<BehaviorTrees version="1" main="Main">
  <BehaviorTree id="Main">
    <Sequence>
      <Echo value="2" result="{echo_result}"/>
      <Fallback>
        <Fail/>
        <Echo value="{echo_result}" result="{fallback_value}"/>
      </Fallback>
      <IfThenElse condition="true">
        <Succeed/>
        <Fail/>
      </IfThenElse>
      <RecoveryNode number_of_retries="1">
        <Toggle/>
        <Recover/>
      </RecoveryNode>
      <Inverter><Fail/></Inverter>
      <ParallelAll><Succeed/><Succeed/></ParallelAll>
      <ParallelAny><Fail/><Succeed/></ParallelAny>
    </Sequence>
  </BehaviorTree>
</BehaviorTrees>
""",
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(path)
    assert context.engine is engine
    assert _drive(engine) is Status.SUCCESS
    assert echoes == [2, 4]
    assert recovered == [6]
    assert toggle_calls == 2
    assert context.blackboard.get("echo_result") == 4
    assert context.blackboard.get("fallback_value") == 6
    engine.stop()


@pytest.mark.asyncio
async def test_xml_subtree_live_field_path_constant_and_output_mapping(
    tmp_path: Path,
) -> None:
    """SubTree inputs read live Protobuf fields/constants read-only and outputs are live."""
    registry = _base_registry()
    reads: list[tuple[str, str, bool, bool, bool]] = []
    recovery_results: list[object] = []

    def join(node: CallbackPortNode) -> Status:
        point = cast(str, node.read_input("point"))
        label = cast(str, node.read_input("label"))
        scratch_present = node.blackboard.exists("scratch")
        rejected = True
        for key in ("point", "label"):
            try:
                node.blackboard.set(key, "bad")
            except BlackboardReadOnlyError:
                pass
            else:
                rejected = False
        activation = node.activation
        assert activation is not None
        node.blackboard.set("scratch", len(reads) + 1, activation=activation)
        node.write_output("result", f"{point}:{label}")
        reads.append((point, label, scratch_present, rejected, activation.is_active))
        return Status.FAILURE if len(reads) == 1 else Status.SUCCESS

    def change_message(node: CallbackPortNode) -> Status:
        recovery_results.append(node.execution.blackboard.get("answer"))
        node.execution.blackboard.set_shared(
            "message",
            wrappers_pb2.StringValue(value="second"),
        )
        return Status.SUCCESS

    _register_callback(
        registry,
        "Join",
        join,
        ports=(
            PortSpec("point", str),
            PortSpec("label", str),
            PortSpec("result", str, direction=PortDirection.OUT, required=True),
        ),
    )
    _register_callback(registry, "Change", change_message)
    registry.freeze()

    path = _write(
        tmp_path / "subtree.xml",
        """\
<BehaviorTrees version="1" main="Main">
  <BehaviorTree id="Main">
    <RecoveryNode number_of_retries="1">
      <SubTree ref="Step" point="{@message.value}" label="fixed" result="{answer}"/>
      <Change/>
    </RecoveryNode>
  </BehaviorTree>
  <BehaviorTree id="Step">
    <Input name="point" type="str"/>
    <Input name="label" type="str"/>
    <Output name="result" type="str"/>
    <Join point="{point}" label="{label}" result="{result}"/>
  </BehaviorTree>
</BehaviorTrees>
""",
    )
    context = _new_execution(registry)
    context.blackboard.set_shared(
        "message",
        wrappers_pb2.StringValue(value="first"),
    )
    engine = await context.load_behavior_tree(path)
    assert _drive(engine) is Status.SUCCESS
    assert reads == [
        ("first", "fixed", False, True, True),
        ("second", "fixed", False, True, True),
    ]
    assert recovery_results == ["first:fixed"]
    assert context.blackboard.get("answer") == "second:fixed"
    engine.stop()


@pytest.mark.asyncio
async def test_xml_reloads_changed_file_only_for_new_goal(tmp_path: Path) -> None:
    """Each load rereads local files, while one immutable loaded plan stays fixed."""
    registry = _base_registry()
    seen: list[int] = []

    def record(node: CallbackPortNode) -> Status:
        seen.append(cast(int, node.read_input("value")))
        return Status.SUCCESS

    _register_callback(
        registry,
        "Record",
        record,
        ports=(PortSpec("value", int),),
    )
    registry.freeze()
    path = _write(
        tmp_path / "tree.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Record value="1"/></BehaviorTree>'
        "</BehaviorTrees>",
    )
    first = _new_execution(registry)
    first_engine = await first.load_behavior_tree(path)
    _write(
        path,
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Record value="2"/></BehaviorTree>'
        "</BehaviorTrees>",
    )
    second = _new_execution(registry)
    second_engine = await second.load_behavior_tree(path)
    assert _drive(first_engine) is Status.SUCCESS
    assert _drive(second_engine) is Status.SUCCESS
    assert seen == [1, 2]
    first_engine.stop()
    second_engine.stop()


@pytest.mark.asyncio
async def test_xml_relative_include_and_multiple_instances(tmp_path: Path) -> None:
    """Relative includes share definitions while each SubTree call creates fresh nodes."""
    registry = _base_registry()
    values: list[str] = []

    def record(node: CallbackPortNode) -> Status:
        values.append(cast(str, node.read_input("value")))
        return Status.SUCCESS

    _register_callback(
        registry,
        "Record",
        record,
        ports=(PortSpec("value", str),),
    )
    registry.freeze()
    nested = tmp_path / "nested"
    nested.mkdir()
    _write(
        nested / "step.xml",
        '<BehaviorTrees version="1">'
        '<BehaviorTree id="Step">'
        '<Input name="value" type="str"/>'
        '<Record value="{value}"/>'
        "</BehaviorTree></BehaviorTrees>",
    )
    _write(
        tmp_path / "entry.xml",
        '<BehaviorTrees version="1" main="Main">'
        '<Include path="nested/step.xml"/>'
        '<BehaviorTree id="Main"><Sequence>'
        '<SubTree ref="Step" value="a"/>'
        '<SubTree ref="Step" value="b"/>'
        "</Sequence></BehaviorTree></BehaviorTrees>",
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(tmp_path / "entry.xml")
    assert _drive(engine) is Status.SUCCESS
    assert values == ["a", "b"]
    engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("xml", "error_type", "message"),
    (
        ("<Bad/>", BehaviorTreeXmlStructureError, "root element"),
        (
            '<BehaviorTrees version="2" main="M"/>',
            BehaviorTreeXmlStructureError,
            "version",
        ),
        (
            '<BehaviorTrees version="1"/>',
            BehaviorTreeXmlStructureError,
            "requires main",
        ),
        (
            '<BehaviorTrees version="1" main="bad-name"/>',
            BehaviorTreeXmlStructureError,
            "identifier",
        ),
        (
            '<BehaviorTrees version="1" main="M" extra="x"/>',
            BehaviorTreeXmlStructureError,
            "unknown BehaviorTrees",
        ),
        (
            '<BehaviorTrees version="1" main="M"><Other/></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "unknown BehaviorTrees child",
        ),
        (
            '<BehaviorTrees version="1" main="Missing"/>',
            BehaviorTreeXmlStructureError,
            "main definition",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M"/></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "exactly one executable root",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            "<Succeed/><Succeed/></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "exactly one executable root",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Succeed/></BehaviorTree><BehaviorTree id="M"><Succeed/></BehaviorTree>'
            "</BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "duplicate BehaviorTree",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Input name="x" type="Missing"/><Succeed/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlBindingError,
            "unknown registered type",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Input name="x" type="int"/><Input name="x" type="str"/>'
            "<Succeed/></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "duplicate Input/Output",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Input name="x" type="int"><Succeed/></Input>'
            "<Succeed/></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "cannot have children",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M" extra="x">'
            "<Succeed/></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "requires only id",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Input name="x" type="int" extra="y"/><Succeed/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "requires only name and type",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Sequence><Input name="x" type="int"/></Sequence></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "not an executable node",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            "<Succeed><Succeed/></Succeed></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "has 1 children",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<SubTree ref="M"><Succeed/></SubTree></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "SubTree cannot have child",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            "<Unknown/></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "unknown registered node",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Succeed extra="1"/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlBindingError,
            "unknown attribute",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Echo value="7" result="{out.field}"/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlBindingError,
            "output binding",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<Echo result="{out}"/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlBindingError,
            "required input",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            '<IfThenElse condition="yes"><Succeed/><Fail/></IfThenElse>'
            "</BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlBindingError,
            "strict bool",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            "<Succeed>text</Succeed></BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlSyntaxError,
            "text and expressions",
        ),
        (
            '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
            "</BehaviorTree></BehaviorTrees>",
            BehaviorTreeXmlStructureError,
            "exactly one",
        ),
        (
            "<BehaviorTrees",
            BehaviorTreeXmlSyntaxError,
            "malformed XML",
        ),
        ("", BehaviorTreeXmlSyntaxError, "malformed XML"),
        ("   ", BehaviorTreeXmlSyntaxError, "malformed XML"),
        ("<A/><B/>", BehaviorTreeXmlSyntaxError, "malformed XML"),
        (
            '<?probe value?><BehaviorTrees version="1" main="M"/>',
            BehaviorTreeXmlSecurityError,
            "processing instruction",
        ),
        (
            '<!DOCTYPE BehaviorTrees [<!ENTITY x "y">]><BehaviorTrees version="1" main="M"/>',
            BehaviorTreeXmlSecurityError,
            "DTD",
        ),
    ),
)
async def test_xml_syntax_structure_and_binding_rejections(
    tmp_path: Path,
    xml: str,
    error_type: type[BehaviorTreeXmlError],
    message: str,
) -> None:
    """Malformed grammar, unknown declarations, and invalid static bindings fail closed."""
    registry = _base_registry()
    _register_callback(
        registry,
        "Echo",
        lambda _node: Status.SUCCESS,
        ports=(
            PortSpec("value", int),
            PortSpec("result", int, direction=PortDirection.OUT, required=True),
        ),
    )
    _register_callback(registry, "Succeed", lambda _node: Status.SUCCESS)
    _register_callback(registry, "Fail", lambda _node: Status.FAILURE)
    registry.freeze()
    path = _write(tmp_path / "invalid.xml", xml)
    context = _new_execution(registry)
    with pytest.raises(error_type, match=message):
        await context.load_behavior_tree(path)
    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(lambda _context, _board: py_trees.behaviours.Success("late"))


@pytest.mark.asyncio
async def test_xml_subtree_validation_and_reference_cycle(tmp_path: Path) -> None:
    """SubTree rejects unknown refs, cycles, missing/unknown/wrong mappings."""
    registry = _base_registry()
    _register_callback(
        registry,
        "Echo",
        lambda _node: Status.SUCCESS,
        ports=(PortSpec("value", int),),
    )
    registry.freeze()
    invalid_documents = (
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="Missing"/></BehaviorTree>'
            "</BehaviorTrees>",
            "unknown SubTree ref",
        ),
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="A"/></BehaviorTree>'
            '<BehaviorTree id="A"><SubTree ref="M"/></BehaviorTree>'
            "</BehaviorTrees>",
            "reference cycle",
        ),
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="A"/></BehaviorTree>'
            '<BehaviorTree id="A"><Input name="x" type="int"/><Echo value="{x}"/></BehaviorTree>'
            "</BehaviorTrees>",
            "missing mappings",
        ),
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="A" x="1" y="2"/></BehaviorTree>'
            '<BehaviorTree id="A"><Input name="x" type="int"/><Echo value="{x}"/></BehaviorTree>'
            "</BehaviorTrees>",
            "unknown mappings",
        ),
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="A" x="bad"/></BehaviorTree>'
            '<BehaviorTree id="A"><Input name="x" type="int"/><Echo value="{x}"/></BehaviorTree>'
            "</BehaviorTrees>",
            "input 'x'",
        ),
        (
            '<BehaviorTrees version="1" main="M">'
            '<BehaviorTree id="M"><SubTree ref="A" x="{bad.path}"/></BehaviorTree>'
            '<BehaviorTree id="A"><Output name="x" type="int"/><Echo value="1"/></BehaviorTree>'
            "</BehaviorTrees>",
            "output binding",
        ),
    )
    for index, (xml, message) in enumerate(invalid_documents):
        path = _write(tmp_path / f"subtree-{index}.xml", xml)
        with pytest.raises(BehaviorTreeXmlError, match=message):
            await _new_execution(registry).load_behavior_tree(path)


@pytest.mark.asyncio
async def test_xml_local_path_and_include_failures(tmp_path: Path) -> None:
    """Paths and includes reject URIs, links, special files, cycles, and duplicates."""
    registry = _base_registry()
    _register_callback(registry, "Succeed", lambda _node: Status.SUCCESS)
    registry.freeze()
    valid = _write(
        tmp_path / "valid.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
    )
    link = tmp_path / "link.xml"
    link.symlink_to(valid)
    fifo = tmp_path / "fifo.xml"
    os.mkfifo(fifo)
    directory = tmp_path / "directory"
    directory.mkdir()

    for path, error_type in (
        ("relative.xml", BehaviorTreeXmlFileError),
        ("file:///tmp/tree.xml", BehaviorTreeXmlSecurityError),
        (cast(Any, 1), BehaviorTreeXmlFileError),
        (tmp_path / "missing.xml", BehaviorTreeXmlFileError),
        (directory, BehaviorTreeXmlFileError),
        (link, BehaviorTreeXmlFileError),
        (fifo, BehaviorTreeXmlFileError),
    ):
        with pytest.raises(error_type):
            await _new_execution(registry).load_behavior_tree(path)

    bad_include = (
        (
            '<BehaviorTrees version="1" main="M"><Include path="x.xml" extra="1"/>'
            '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "requires only path",
        ),
        (
            '<BehaviorTrees version="1" main="M"><Include path="x.xml"><Succeed/></Include>'
            '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
            BehaviorTreeXmlStructureError,
            "cannot have children",
        ),
    )
    for index, (xml, error_type, message) in enumerate(bad_include):
        path = _write(tmp_path / f"bad-include-{index}.xml", xml)
        with pytest.raises(error_type, match=message):
            await _new_execution(registry).load_behavior_tree(path)

    _write(
        tmp_path / "included.xml",
        '<BehaviorTrees version="1"><BehaviorTree id="Included"><Succeed/></BehaviorTree>'
        "</BehaviorTrees>",
    )
    duplicate_include = _write(
        tmp_path / "duplicate-include.xml",
        '<BehaviorTrees version="1" main="M">'
        '<Include path="included.xml"/><Include path="included.xml"/>'
        '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlStructureError, match="duplicate include"):
        await _new_execution(registry).load_behavior_tree(duplicate_include)

    cycle_a = _write(
        tmp_path / "cycle-a.xml",
        '<BehaviorTrees version="1" main="M"><Include path="cycle-b.xml"/>'
        '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
    )
    _write(
        tmp_path / "cycle-b.xml",
        '<BehaviorTrees version="1"><Include path="cycle-a.xml"/></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlStructureError, match="include cycle"):
        await _new_execution(registry).load_behavior_tree(cycle_a)

    class BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/tree.xml"

    for invalid_path in ("", "bad\x00path", cast(Any, BytesPath())):
        with pytest.raises(BehaviorTreeXmlFileError):
            await _new_execution(registry).load_behavior_tree(invalid_path)

    absolute_include = _write(
        tmp_path / "absolute-include.xml",
        '<BehaviorTrees version="1" main="M">'
        f'<Include path="{tmp_path / "included.xml"}"/>'
        '<BehaviorTree id="M"><SubTree ref="Included"/></BehaviorTree>'
        "</BehaviorTrees>",
    )
    absolute_context = _new_execution(registry)
    absolute_engine = await absolute_context.load_behavior_tree(absolute_include)
    assert _drive(absolute_engine) is Status.SUCCESS
    absolute_engine.stop()


@pytest.mark.asyncio
async def test_xml_single_file_byte_limit_exact_and_over(tmp_path: Path) -> None:
    """A file exactly at the 1 MiB read limit loads; one extra byte is rejected."""
    registry = _base_registry()
    _register_callback(registry, "Leaf", lambda _node: Status.SUCCESS)
    registry.freeze()
    xml = (
        b'<BehaviorTrees version="1" main="M">'
        b'<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>'
    )
    exact = _write_padded(tmp_path / "exact.xml", xml, MAX_XML_FILE_BYTES)
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(exact)
    assert _drive(engine) is Status.SUCCESS
    engine.stop()

    oversized = _write_padded(
        tmp_path / "oversized.xml",
        xml,
        MAX_XML_FILE_BYTES + 1,
    )
    with pytest.raises(BehaviorTreeXmlLimitError, match=str(MAX_XML_FILE_BYTES)):
        await _new_execution(registry).load_behavior_tree(oversized)


@pytest.mark.asyncio
async def test_xml_total_bytes_limit_exact_and_over(tmp_path: Path) -> None:
    """Four included files at 1 MiB each pass; any fifth byte over 4 MiB fails."""
    registry = _base_registry()
    _register_callback(registry, "Leaf", lambda _node: Status.SUCCESS)
    registry.freeze()

    def write_full(name: str, text: str) -> Path:
        return _write_padded(
            tmp_path / name,
            text.encode(),
            MAX_XML_FILE_BYTES,
        )

    write_full(
        "f0.xml",
        '<BehaviorTrees version="1" main="M"><Include path="f1.xml"/>'
        '<BehaviorTree id="M"><SubTree ref="Leaf"/></BehaviorTree></BehaviorTrees>',
    )
    write_full(
        "f1.xml",
        '<BehaviorTrees version="1"><Include path="f2.xml"/></BehaviorTrees>',
    )
    write_full(
        "f2.xml",
        '<BehaviorTrees version="1"><Include path="f3.xml"/></BehaviorTrees>',
    )
    write_full(
        "f3.xml",
        '<BehaviorTrees version="1"><BehaviorTree id="Leaf"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    assert MAX_XML_TOTAL_BYTES == 4 * MAX_XML_FILE_BYTES
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(tmp_path / "f0.xml")
    assert _drive(engine) is Status.SUCCESS
    engine.stop()

    _write(
        tmp_path / "f4.xml",
        '<BehaviorTrees version="1"><BehaviorTree id="Leaf"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    write_full(
        "f3.xml",
        '<BehaviorTrees version="1"><Include path="f4.xml"/></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlLimitError, match=str(MAX_XML_TOTAL_BYTES)):
        await _new_execution(registry).load_behavior_tree(tmp_path / "f0.xml")


@pytest.mark.asyncio
async def test_xml_file_count_and_include_depth_boundaries(tmp_path: Path) -> None:
    """Distinct files 32/include depth 8 pass; 33 files/depth 9 fail."""
    registry = _base_registry()
    _register_callback(registry, "Leaf", lambda _node: Status.SUCCESS)
    registry.freeze()

    for index in range(MAX_XML_FILES):
        _write(
            tmp_path / f"i{index}.xml",
            '<BehaviorTrees version="1"/>',
        )
    includes_31 = "".join(f'<Include path="i{index}.xml"/>' for index in range(MAX_XML_FILES - 1))
    exact_files = _write(
        tmp_path / "files-exact.xml",
        f'<BehaviorTrees version="1" main="M">{includes_31}'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(exact_files)
    assert _drive(engine) is Status.SUCCESS
    engine.stop()

    includes_32 = includes_31 + f'<Include path="i{MAX_XML_FILES - 1}.xml"/>'
    over_files = _write(
        tmp_path / "files-over.xml",
        f'<BehaviorTrees version="1" main="M">{includes_32}'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlLimitError, match=str(MAX_XML_FILES)):
        await _new_execution(registry).load_behavior_tree(over_files)

    depth_files = MAX_INCLUDE_DEPTH + 1
    for index in range(depth_files):
        path = tmp_path / f"d{index}.xml"
        if index == depth_files - 1:
            text = (
                '<BehaviorTrees version="1">'
                '<BehaviorTree id="Leaf"><Leaf/></BehaviorTree>'
                "</BehaviorTrees>"
            )
        elif index == 0:
            text = (
                '<BehaviorTrees version="1" main="M"><Include path="d1.xml"/>'
                '<BehaviorTree id="M"><SubTree ref="Leaf"/></BehaviorTree>'
                "</BehaviorTrees>"
            )
        else:
            text = f'<BehaviorTrees version="1"><Include path="d{index + 1}.xml"/></BehaviorTrees>'
        _write(path, text)
    depth_exact_context = _new_execution(registry)
    depth_engine = await depth_exact_context.load_behavior_tree(tmp_path / "d0.xml")
    assert _drive(depth_engine) is Status.SUCCESS
    depth_engine.stop()

    _write(
        tmp_path / f"d{depth_files}.xml",
        '<BehaviorTrees version="1"><BehaviorTree id="Leaf"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    _write(
        tmp_path / f"d{depth_files - 1}.xml",
        f'<BehaviorTrees version="1"><Include path="d{depth_files}.xml"/></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlLimitError, match=str(MAX_INCLUDE_DEPTH)):
        await _new_execution(registry).load_behavior_tree(tmp_path / "d0.xml")


@pytest.mark.asyncio
async def test_xml_element_depth_64_passes_and_65_fails(tmp_path: Path) -> None:
    """Raw XML element nesting is bounded independently of execution depth."""
    registry = _base_registry()
    _register_callback(registry, "Leaf", lambda _node: Status.SUCCESS)
    registry.freeze()
    exact_exec_nodes = MAX_XML_ELEMENT_DEPTH - 2
    exact_body = _enclose("<Leaf/>", "Sequence", exact_exec_nodes - 1)
    exact = _write(
        tmp_path / "depth64.xml",
        '<BehaviorTrees version="1" main="M">'
        f'<BehaviorTree id="M">{exact_body}</BehaviorTree></BehaviorTrees>',
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(exact)
    assert _drive(engine) is Status.SUCCESS
    engine.stop()

    over_body = _enclose("<Leaf/>", "Sequence", exact_exec_nodes)
    over = _write(
        tmp_path / "depth65.xml",
        '<BehaviorTrees version="1" main="M">'
        f'<BehaviorTree id="M">{over_body}</BehaviorTree></BehaviorTrees>',
    )
    with pytest.raises(BehaviorTreeXmlLimitError, match=str(MAX_XML_ELEMENT_DEPTH)):
        await _new_execution(registry).load_behavior_tree(over)


@pytest.mark.asyncio
async def test_xml_expanded_node_and_subtree_reference_depth_limits(
    tmp_path: Path,
) -> None:
    """Expanded node count 4096 and SubTree reference depth 32 are exact limits."""
    registry = _base_registry()
    calls = 0

    def leaf(_node: CallbackPortNode) -> Status:
        nonlocal calls
        calls += 1
        return Status.SUCCESS

    _register_callback(registry, "Leaf", leaf)
    registry.freeze()
    exact_leaves = MAX_EXPANDED_EXECUTION_NODES - 1
    exact = _write(
        tmp_path / "nodes4096.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M"><Sequence>'
        + "<Leaf/>" * exact_leaves
        + "</Sequence></BehaviorTree></BehaviorTrees>",
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(exact)
    assert engine.tick() is Status.RUNNING
    engine.stop()
    calls = 0

    over = _write(
        tmp_path / "nodes4097.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M"><Sequence>'
        + "<Leaf/>" * MAX_EXPANDED_EXECUTION_NODES
        + "</Sequence></BehaviorTree></BehaviorTrees>",
    )
    with pytest.raises(
        BehaviorTreeXmlLimitError,
        match=str(MAX_EXPANDED_EXECUTION_NODES),
    ):
        await _new_execution(registry).load_behavior_tree(over)
    assert calls == 0

    def subtree_chain(depth: int) -> str:
        definitions = ['<BehaviorTree id="D0"><Leaf/></BehaviorTree>']
        for index in range(1, depth + 1):
            definitions.append(
                f'<BehaviorTree id="D{index}"><SubTree ref="D{index - 1}"/></BehaviorTree>'
            )
        return (
            f'<BehaviorTrees version="1" main="D{depth}">'
            + "".join(definitions)
            + "</BehaviorTrees>"
        )

    exact_chain = _write(
        tmp_path / "subtree32.xml",
        subtree_chain(MAX_SUBTREE_EXPANSION_DEPTH),
    )
    chain_engine = await _new_execution(registry).load_behavior_tree(exact_chain)
    assert chain_engine.tick() is Status.RUNNING
    chain_engine.stop()

    over_chain = _write(
        tmp_path / "subtree33.xml",
        subtree_chain(MAX_SUBTREE_EXPANSION_DEPTH + 1),
    )
    with pytest.raises(
        BehaviorTreeXmlLimitError,
        match=str(MAX_SUBTREE_EXPANSION_DEPTH),
    ):
        await _new_execution(registry).load_behavior_tree(over_chain)


@pytest.mark.asyncio
async def test_xml_execution_depth_256_257_and_24x48_chain(
    tmp_path: Path,
) -> None:
    """XML preflight accepts exact depth 256 and rejects D+1 and oversized links."""
    registry = _base_registry()
    calls = 0

    def leaf(_node: CallbackPortNode) -> Status:
        nonlocal calls
        calls += 1
        return Status.SUCCESS

    _register_callback(registry, "Leaf", leaf)
    registry.freeze()
    d0 = "<Inverter>" * 61 + "<Leaf/>" + "</Inverter>" * 61
    d1 = "<Inverter>" * 61 + '<SubTree ref="D0"/>' + "</Inverter>" * 61
    d2 = "<Inverter>" * 61 + '<SubTree ref="D1"/>' + "</Inverter>" * 61
    d3 = "<Inverter>" * 61 + '<SubTree ref="D2"/>' + "</Inverter>" * 61
    d4_inner = _enclose(
        _enclose('<SubTree ref="D3"/>', "Inverter", 6),
        "Sequence",
        1,
    )
    exact = _write(
        tmp_path / "exec256.xml",
        '<BehaviorTrees version="1" main="D4">'
        f'<BehaviorTree id="D0">{d0}</BehaviorTree>'
        f'<BehaviorTree id="D1">{d1}</BehaviorTree>'
        f'<BehaviorTree id="D2">{d2}</BehaviorTree>'
        f'<BehaviorTree id="D3">{d3}</BehaviorTree>'
        f'<BehaviorTree id="D4">{d4_inner}</BehaviorTree>'
        "</BehaviorTrees>",
    )
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(exact)
    assert _drive(engine, limit=1000) is Status.SUCCESS
    assert calls == 1
    engine.stop()
    calls = 0

    d5 = _enclose(
        _enclose('<SubTree ref="D3"/>', "Inverter", 6),
        "Sequence",
        2,
    )
    over = _write(
        tmp_path / "exec257.xml",
        '<BehaviorTrees version="1" main="D5">'
        f'<BehaviorTree id="D0">{d0}</BehaviorTree>'
        f'<BehaviorTree id="D1">{d1}</BehaviorTree>'
        f'<BehaviorTree id="D2">{d2}</BehaviorTree>'
        f'<BehaviorTree id="D3">{d3}</BehaviorTree>'
        f'<BehaviorTree id="D5">{d5}</BehaviorTree>'
        "</BehaviorTrees>",
    )
    with pytest.raises(
        BehaviorTreeXmlLimitError,
        match=str(DEFAULT_MAX_EXECUTION_DEPTH),
    ):
        await _new_execution(registry).load_behavior_tree(over)
    assert calls == 0

    definitions: list[str] = []
    for index in range(24):
        inner = "<Leaf/>" if index == 23 else f'<SubTree ref="D{index + 1}"/>'
        body = _enclose(inner, "Sequence", 48)
        definitions.append(f'<BehaviorTree id="D{index}">{body}</BehaviorTree>')
    deep = _write(
        tmp_path / "chain-24x48.xml",
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main"><Sequence>'
        '<Leaf/><SubTree ref="D0"/></Sequence></BehaviorTree>'
        + "".join(definitions)
        + "</BehaviorTrees>",
    )
    with pytest.raises(
        BehaviorTreeXmlLimitError,
        match=str(DEFAULT_MAX_EXECUTION_DEPTH),
    ):
        await _new_execution(registry).load_behavior_tree(deep)
    assert calls == 0


@pytest.mark.asyncio
async def test_xml_plugin_factory_expansion_depth_rejected_before_setup(
    tmp_path: Path,
) -> None:
    """A plan-valid node whose factory adds internal depth is rejected by the shared engine."""
    registry = _base_registry()
    setup_count = 0
    tick_count = 0

    class ExpandLeaf(py_trees.behaviour.Behaviour):
        def __init__(self) -> None:
            super().__init__("expand-leaf")

        def setup(self, **kwargs: int) -> None:
            nonlocal setup_count
            _ = kwargs
            setup_count += 1

        def update(self) -> Status:
            nonlocal tick_count
            tick_count += 1
            return Status.SUCCESS

    factory_calls = 0

    def exploding_factory(_build: NodeBuildContext) -> py_trees.behaviour.Behaviour:
        nonlocal factory_calls
        factory_calls += 1
        root: py_trees.behaviour.Behaviour = ExpandLeaf()
        for index in range(DEFAULT_MAX_EXECUTION_DEPTH):
            root = py_trees.composites.Sequence(
                f"plugin-{index}",
                memory=False,
                children=[root],
            )
        return root

    registry.register(
        NodeSpec(
            "Exploding",
            NodeCategory.ACTION,
            exploding_factory,
        ),
        source="xml-test-plugin",
    )
    registry.freeze()
    path = _write(
        tmp_path / "plugin-overflow.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Exploding/></BehaviorTree></BehaviorTrees>',
    )
    context = _new_execution(registry)
    with pytest.raises(TreeDepthError, match=str(DEFAULT_MAX_EXECUTION_DEPTH + 1)):
        await context.load_behavior_tree(path)
    assert factory_calls == 1
    assert setup_count == 0
    assert tick_count == 0


@pytest.mark.asyncio
async def test_xml_dynamic_port_failures_and_negative_recovery_property(
    tmp_path: Path,
) -> None:
    """Dynamic missing values fail before dispatch; invalid retry count never constructs."""
    registry = _base_registry()
    executed: list[str] = []

    def record(name: str) -> NodeCallback:
        def callback(_node: CallbackPortNode) -> Status:
            executed.append(name)
            return Status.SUCCESS

        return callback

    def echo(node: CallbackPortNode) -> Status:
        node.read_input("value")
        executed.append("Echo")
        return Status.SUCCESS

    _register_callback(
        registry,
        "Echo",
        echo,
        ports=(PortSpec("value", int),),
    )
    _register_callback(registry, "Child", record("Child"))
    _register_callback(
        registry,
        "TextReader",
        lambda node: (node.read_input("value"), Status.SUCCESS)[1],
        ports=(PortSpec("value", str),),
    )
    registry.freeze()

    missing_port = _write(
        tmp_path / "missing-port.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
        '<Echo value="{@missing}"/></BehaviorTree></BehaviorTrees>',
    )
    port_context = _new_execution(registry)
    port_engine = await port_context.load_behavior_tree(missing_port)
    assert port_engine.tick() is Status.FAILURE
    assert executed == []
    port_engine.stop()

    missing_condition = _write(
        tmp_path / "missing-condition.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
        '<IfThenElse condition="{@missing}"><Child/><Child/></IfThenElse>'
        "</BehaviorTree></BehaviorTrees>",
    )
    condition_context = _new_execution(registry)
    condition_engine = await condition_context.load_behavior_tree(missing_condition)
    assert condition_engine.tick() is Status.FAILURE
    assert executed == []
    condition_engine.stop()

    negative_retries = _write(
        tmp_path / "negative-retries.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
        '<RecoveryNode number_of_retries="-1"><Child/><Child/></RecoveryNode>'
        "</BehaviorTree></BehaviorTrees>",
    )
    negative_context = _new_execution(registry)
    with pytest.raises(EngineCreationError) as error:
        await negative_context.load_behavior_tree(negative_retries)
    assert isinstance(error.value.__cause__, NodeCreationError)
    assert isinstance(error.value.__cause__.__cause__, ControlConfigError)
    assert executed == []

    bad_field = _write(
        tmp_path / "bad-field.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M">'
        '<SubTree ref="Step" value="{@message.missing}"/>'
        "</BehaviorTree>"
        '<BehaviorTree id="Step">'
        '<Input name="value" type="str"/>'
        '<TextReader value="{value}"/>'
        "</BehaviorTree></BehaviorTrees>",
    )
    field_context = _new_execution(registry)
    field_context.blackboard.set_shared(
        "message",
        wrappers_pb2.StringValue(value="ignored"),
    )
    field_engine = await field_context.load_behavior_tree(bad_field)
    assert _drive(field_engine) is Status.FAILURE
    assert executed == []
    field_engine.stop()


@pytest.mark.asyncio
async def test_xml_loading_requires_registry_and_consumes_one_attempt(
    tmp_path: Path,
) -> None:
    """Missing/unfrozen registries fail closed; a consumed load attempt cannot be reused."""
    registry = _base_registry()
    _register_callback(registry, "Leaf", lambda _node: Status.SUCCESS)
    path = _write(
        tmp_path / "tree.xml",
        '<BehaviorTrees version="1" main="M"><BehaviorTree id="M">'
        "<Leaf/></BehaviorTree></BehaviorTrees>",
    )

    no_registry = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    with pytest.raises(EngineCreationError, match="NodeRegistry"):
        await no_registry.load_behavior_tree(path)
    with pytest.raises(EngineAlreadyAttemptedError):
        no_registry.create_engine(lambda _context, _board: CountingLeaf())

    unfrozen = _base_registry()
    _register_callback(unfrozen, "Leaf", lambda _node: Status.SUCCESS)
    unfrozen_context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        node_registry=unfrozen,
    )
    with pytest.raises(EngineCreationError, match="frozen"):
        await unfrozen_context.load_behavior_tree(path)

    invalid_context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    assert invalid_context.node_registry is None
    with pytest.raises(TypeError, match="NodeRegistry"):
        ExecutionContext(
            goal_id=uuid.uuid4(),
            loop=asyncio.get_running_loop(),
            node_registry=cast(Any, object()),
        )

    registry.freeze()
    context = _new_execution(registry)
    engine = await context.load_behavior_tree(path)
    with pytest.raises(EngineAlreadyAttemptedError):
        await context.load_behavior_tree(path)
    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(lambda _context, _board: CountingLeaf())
    engine.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_validation", (False, True))
async def test_xml_background_load_cancellation_discards_late_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after_validation: bool,
) -> None:
    """Cancellation before/after validation discards late work without constructing nodes."""
    registry = _base_registry()
    factory_calls = 0

    def factory(build: NodeBuildContext) -> CallbackPortNode:
        nonlocal factory_calls
        factory_calls += 1
        return CallbackPortNode(
            build.spec.node_id,
            build,
            lambda _node: Status.SUCCESS,
        )

    registry.register(
        NodeSpec("Leaf", NodeCategory.ACTION, factory),
        source="xml-cancellation-test",
    )
    registry.freeze()
    path = _write(
        tmp_path / f"cancel-{after_validation}.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    other_context = _new_execution(registry)
    other_engine = await other_context.load_behavior_tree(path)

    real_loader = xml_module.load_behavior_tree_plan
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked(path_value: object, registry_value: NodeRegistry) -> object:
        plan: object | None = None
        if after_validation:
            plan = real_loader(cast(Any, path_value), registry_value)
        started.set()
        try:
            if not release.wait(2.0):
                raise RuntimeError("test thread release timeout")
            if plan is None:
                plan = real_loader(cast(Any, path_value), registry_value)
            return plan
        finally:
            finished.set()

    monkeypatch.setattr(xml_module, "load_behavior_tree_plan", blocked)
    context = _new_execution(registry)
    load_task = asyncio.create_task(context.load_behavior_tree(path))
    assert await asyncio.to_thread(started.wait, 2.0)
    load_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await load_task
    release.set()
    assert await asyncio.to_thread(finished.wait, 2.0)
    assert factory_calls == 1  # Only the already-loaded other Goal constructed a node.
    assert context.scope.pending_task_count == 0
    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(lambda _context, _board: CountingLeaf())
    assert _drive(other_engine) is Status.SUCCESS
    other_engine.stop()


@pytest.mark.asyncio
async def test_xml_stop_before_and_during_background_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already stopped Goal skips reading; stop during load rejects the late plan."""
    registry = _base_registry()
    factory_calls = 0

    def factory(build: NodeBuildContext) -> CallbackPortNode:
        nonlocal factory_calls
        factory_calls += 1
        return CallbackPortNode(
            build.spec.node_id,
            build,
            lambda _node: Status.SUCCESS,
        )

    registry.register(
        NodeSpec("Leaf", NodeCategory.ACTION, factory),
        source="xml-stop-test",
    )
    registry.freeze()
    path = _write(
        tmp_path / "stop-load.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    real_loader = xml_module.load_behavior_tree_plan
    loader_calls = 0

    def spy(path_value: object, registry_value: NodeRegistry) -> object:
        nonlocal loader_calls
        loader_calls += 1
        return real_loader(cast(Any, path_value), registry_value)

    monkeypatch.setattr(xml_module, "load_behavior_tree_plan", spy)
    stopped_context = _new_execution(registry)
    stopped_context.request_stop()
    with pytest.raises(EngineStoppedError, match="before XML loading"):
        await stopped_context.load_behavior_tree(path)
    assert loader_calls == 0
    assert factory_calls == 0

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked(path_value: object, registry_value: NodeRegistry) -> object:
        nonlocal loader_calls
        loader_calls += 1
        started.set()
        try:
            if not release.wait(2.0):
                raise RuntimeError("test thread release timeout")
            return real_loader(cast(Any, path_value), registry_value)
        finally:
            finished.set()

    monkeypatch.setattr(xml_module, "load_behavior_tree_plan", blocked)
    context = _new_execution(registry)
    load_task = asyncio.create_task(context.load_behavior_tree(path))
    assert await asyncio.to_thread(started.wait, 2.0)
    context.request_stop()
    release.set()
    with pytest.raises(EngineStoppedError, match="before XML engine construction"):
        await load_task
    assert await asyncio.to_thread(finished.wait, 2.0)
    assert loader_calls == 1
    assert factory_calls == 0


@pytest.mark.asyncio
async def test_xml_stop_during_factory_construction_discards_tree(
    tmp_path: Path,
) -> None:
    """Stopping while registered factories assemble nodes prevents setup and tick."""
    registry = _base_registry()
    leaf = CountingLeaf()
    factory_calls = 0
    context_holder: list[ExecutionContext] = []

    def stopping_factory(_build: NodeBuildContext) -> py_trees.behaviour.Behaviour:
        nonlocal factory_calls
        factory_calls += 1
        context_holder[0].request_stop()
        return leaf

    registry.register(
        NodeSpec("Stopping", NodeCategory.ACTION, stopping_factory),
        source="xml-stop-factory",
    )
    registry.freeze()
    path = _write(
        tmp_path / "stop-factory.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Stopping/></BehaviorTree></BehaviorTrees>',
    )
    context = _new_execution(registry)
    context_holder.append(context)
    with pytest.raises(TreeInterruptedError):
        await context.load_behavior_tree(path)
    assert factory_calls == 1
    assert leaf.setup_count == 0
    assert leaf.tick_count == 0


@pytest.mark.asyncio
async def test_xml_concurrent_create_engine_poisons_inflight_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second construction attempt during XML loading invalidates the late load."""
    registry = _base_registry()
    xml_factory_calls = 0
    direct_factory_calls = 0

    def factory(build: NodeBuildContext) -> CallbackPortNode:
        nonlocal xml_factory_calls
        xml_factory_calls += 1
        return CallbackPortNode(
            build.spec.node_id,
            build,
            lambda _node: Status.SUCCESS,
        )

    registry.register(
        NodeSpec("Leaf", NodeCategory.ACTION, factory),
        source="xml-race-test",
    )
    registry.freeze()
    path = _write(
        tmp_path / "race.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Leaf/></BehaviorTree></BehaviorTrees>',
    )
    real_loader = xml_module.load_behavior_tree_plan
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked(path_value: object, registry_value: NodeRegistry) -> object:
        started.set()
        try:
            if not release.wait(2.0):
                raise RuntimeError("test thread release timeout")
            return real_loader(cast(Any, path_value), registry_value)
        finally:
            finished.set()

    monkeypatch.setattr(xml_module, "load_behavior_tree_plan", blocked)
    context = _new_execution(registry)
    load_task = asyncio.create_task(context.load_behavior_tree(path))
    assert await asyncio.to_thread(started.wait, 2.0)

    def direct_factory(
        _context: ExecutionContext,
        _blackboard: object,
    ) -> py_trees.behaviour.Behaviour:
        nonlocal direct_factory_calls
        direct_factory_calls += 1
        return py_trees.behaviours.Success("late")

    with pytest.raises(EngineAlreadyAttemptedError):
        context.create_engine(cast(Any, direct_factory))
    release.set()
    with pytest.raises(EngineCreationError, match="invalidated"):
        await load_task
    assert await asyncio.to_thread(finished.wait, 2.0)
    assert xml_factory_calls == 0
    assert direct_factory_calls == 0


def test_xml_internal_entry_validation(tmp_path: Path) -> None:
    """Internal pure planning/factory entry points validate their public types."""
    path = _write(
        tmp_path / "entry.xml",
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><Succeed/></BehaviorTree></BehaviorTrees>',
    )
    unfrozen = _base_registry()
    _register_callback(unfrozen, "Succeed", lambda _node: Status.SUCCESS)
    with pytest.raises(RegistryFrozenError):
        load_behavior_tree_plan(path, unfrozen)
    with pytest.raises(TypeError, match="NodeRegistry"):
        load_behavior_tree_plan(path, cast(Any, object()))
    unfrozen.freeze()
    plan = load_behavior_tree_plan(path, unfrozen)
    with pytest.raises(TypeError, match="loaded behavior-tree"):
        make_behavior_tree_factory(cast(Any, object()), unfrozen)
    with pytest.raises(TypeError, match="NodeRegistry"):
        make_behavior_tree_factory(plan, cast(Any, object()))
