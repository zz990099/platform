"""Bounded local XML DSL loading and shared-registry tree construction."""

from __future__ import annotations

# XML plans intentionally call the registry's private value-instantiation helper.
# pyright: reportPrivateUsage=false
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from types import MappingProxyType
from typing import cast
from xml.parsers import expat

from py_trees.behaviour import Behaviour

from command_platform_behavior_tree.blackboard import Blackboard, BlackboardReference
from command_platform_behavior_tree.context import ExecutionContext, TreeFactory
from command_platform_behavior_tree.controls import SubTree
from command_platform_behavior_tree.engine import DEFAULT_MAX_EXECUTION_DEPTH
from command_platform_behavior_tree.ports import (
    ConstantBinding,
    InputBinding,
    OutputBinding,
    PortDirection,
    PortSpec,
    compile_input_binding,
    parse_output_binding,
    validate_port_bindings,
)
from command_platform_behavior_tree.registry import (
    NodeRegistry,
    NodeSpecError,
    RegistryFrozenError,
    TypeRegistrationError,
    UnknownNodeError,
)

MAX_XML_FILE_BYTES = 1024 * 1024
MAX_XML_TOTAL_BYTES = 4 * 1024 * 1024
MAX_XML_FILES = 32
MAX_INCLUDE_DEPTH = 8
MAX_SUBTREE_EXPANSION_DEPTH = 32
MAX_EXPANDED_EXECUTION_NODES = 4096
MAX_XML_ELEMENT_DEPTH = 64

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_EXECUTION_TAGS = frozenset(
    {"BehaviorTrees", "BehaviorTree", "Include", "Input", "Output"}
)


class BehaviorTreeXmlError(RuntimeError):
    """Base error for local XML DSL loading and validation."""


class BehaviorTreeXmlFileError(BehaviorTreeXmlError):
    """Raised for invalid paths, missing files, or non-regular inputs."""


class BehaviorTreeXmlSecurityError(BehaviorTreeXmlError):
    """Raised for DTDs, entities, processing instructions, and unsupported schemes."""


class BehaviorTreeXmlSyntaxError(BehaviorTreeXmlError):
    """Raised for malformed or disallowed XML syntax."""


class BehaviorTreeXmlStructureError(BehaviorTreeXmlError):
    """Raised for invalid roots, definitions, controls, includes, or references."""


class BehaviorTreeXmlBindingError(BehaviorTreeXmlError):
    """Raised for invalid registered nodes, ports, types, or bindings."""


class BehaviorTreeXmlLimitError(BehaviorTreeXmlError):
    """Raised when a frozen XML or expansion resource limit is exceeded."""


@dataclass(slots=True)
class _RawElement:
    name: str
    attributes: dict[str, str]
    children: list[_RawElement]
    file: Path
    line: int


@dataclass(frozen=True, slots=True)
class _Declaration:
    name: str
    value_type: object


@dataclass(frozen=True, slots=True)
class _RawTree:
    tree_id: str
    file: Path
    line: int
    inputs: tuple[_Declaration, ...]
    outputs: tuple[_Declaration, ...]
    root: _RawElement


@dataclass(frozen=True, slots=True)
class _XmlSubTreePlan:
    ref: str
    name: str
    inputs: tuple[tuple[str, InputBinding], ...]
    outputs: tuple[tuple[str, OutputBinding], ...]
    file: Path
    line: int
    tree_id: str
    path: str


@dataclass(frozen=True, slots=True)
class _XmlNodePlan:
    node_id: str
    inputs: Mapping[str, object]
    outputs: Mapping[str, object]
    children: tuple[_XmlPlanNode, ...]
    file: Path
    line: int
    tree_id: str
    path: str


type _XmlPlanNode = _XmlNodePlan | _XmlSubTreePlan


@dataclass(frozen=True, slots=True)
class _LoadedBehaviorTreePlan:
    root_path: Path
    main: str
    definitions: Mapping[str, _XmlPlanNode]


@dataclass(frozen=True, slots=True)
class _Metrics:
    height: int
    nodes: int
    reference_depth: int


def _location(file: Path, line: int, *, tree: str | None = None) -> str:
    suffix = "" if tree is None else f", tree {tree!r}"
    return f"{file}:{line}{suffix}"


def _require_identifier(
    value: str | None,
    *,
    label: str,
    element: _RawElement,
    error_type: type[BehaviorTreeXmlError] = BehaviorTreeXmlStructureError,
) -> str:
    if value is None or _IDENTIFIER.fullmatch(value) is None:
        raise error_type(f"{_location(element.file, element.line)}: {label} must be an identifier")
    return value


def _parse_xml_bytes(data: bytes, path: Path) -> _RawElement:
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    stack: list[_RawElement] = []
    root: list[_RawElement] = []

    def reject_security(label: str) -> None:
        raise BehaviorTreeXmlSecurityError(
            f"{path}:{parser.CurrentLineNumber}: {label} is not allowed"
        )

    def start(name: str, attributes: dict[str, str]) -> None:
        if len(stack) >= MAX_XML_ELEMENT_DEPTH:
            raise BehaviorTreeXmlLimitError(
                f"{path}:{parser.CurrentLineNumber}: XML element depth exceeds "
                f"{MAX_XML_ELEMENT_DEPTH}"
            )
        element = _RawElement(
            name=name,
            attributes=dict(attributes),
            children=[],
            file=path,
            line=parser.CurrentLineNumber,
        )
        if stack:
            stack[-1].children.append(element)
        elif root:
            raise BehaviorTreeXmlSyntaxError(
                f"{path}:{parser.CurrentLineNumber}: multiple root elements"
            )
        else:
            root.append(element)
        stack.append(element)

    def end(_name: str) -> None:
        stack.pop()

    def characters(text: str) -> None:
        if text.strip():
            raise BehaviorTreeXmlSyntaxError(
                f"{path}:{parser.CurrentLineNumber}: text and expressions are not allowed"
            )

    def doctype_started(
        _name: str,
        _system_id: str | None,
        _public_id: str | None,
        _has_internal_subset: bool,
    ) -> None:
        reject_security("DTD")

    def entity_declared(
        _name: str,
        _is_parameter: bool,
        _value: str | None,
        _base: str | None,
        _system_id: str | None,
        _public_id: str | None,
        _notation_name: str | None,
    ) -> None:
        reject_security("entity declaration")

    def unparsed_entity(
        _name: str,
        _base: str | None,
        _system_id: str | None,
        _public_id: str | None,
        _notation_name: str | None,
    ) -> None:
        reject_security("unparsed entity")

    def notation(
        _name: str,
        _base: str | None,
        _system_id: str | None,
        _public_id: str | None,
    ) -> None:
        reject_security("notation declaration")

    def external_entity(
        _context: str | None,
        _base: str | None,
        _system_id: str | None,
        _public_id: str | None,
    ) -> int:
        reject_security("external entity")
        return 0

    def processing_instruction(_target: str, _data: str) -> None:
        reject_security("processing instruction")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.StartDoctypeDeclHandler = doctype_started
    parser.EntityDeclHandler = entity_declared
    parser.UnparsedEntityDeclHandler = unparsed_entity
    parser.NotationDeclHandler = notation
    parser.ExternalEntityRefHandler = external_entity
    parser.ProcessingInstructionHandler = processing_instruction
    try:
        parser.Parse(data, True)
    except BehaviorTreeXmlError:
        raise
    except expat.ExpatError as exc:
        raise BehaviorTreeXmlSyntaxError(f"{path}:{exc.lineno}: malformed XML: {exc}") from exc
    if not root:
        raise BehaviorTreeXmlSyntaxError(f"{path}: XML document has no root element")
    return root[0]


def _coerce_local_path(value: object, *, label: str) -> Path:
    try:
        raw = os.fspath(cast(str | PathLike[str], value))
    except TypeError as exc:
        raise BehaviorTreeXmlFileError(f"{label} must be a local path") from exc
    if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise BehaviorTreeXmlFileError(f"{label} must be a text local path")
    if "\x00" in raw:
        raise BehaviorTreeXmlFileError(f"{label} contains a NUL byte")
    if "://" in raw:
        raise BehaviorTreeXmlSecurityError(f"{label} does not support URI schemes")
    if not raw:
        raise BehaviorTreeXmlFileError(f"{label} must not be empty")
    return Path(raw)


def _absolute_root_path(value: object) -> Path:
    path = _coerce_local_path(value, label="behavior-tree path")
    if not path.is_absolute():
        raise BehaviorTreeXmlFileError("behavior-tree path must be absolute")
    return path


def _regular_key(path: Path) -> tuple[tuple[int, int], int]:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise BehaviorTreeXmlFileError(f"{path}: cannot stat local XML file: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise BehaviorTreeXmlFileError(f"{path}: symbolic links are not regular XML files")
    if not stat.S_ISREG(info.st_mode):
        raise BehaviorTreeXmlFileError(f"{path}: XML input must be a regular file")
    if info.st_size > MAX_XML_FILE_BYTES:
        raise BehaviorTreeXmlLimitError(
            f"{path}: single-file size {info.st_size} exceeds {MAX_XML_FILE_BYTES}"
        )
    return (info.st_dev, info.st_ino), info.st_size


def _read_local_file(path: Path, expected_key: tuple[int, int]) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise BehaviorTreeXmlFileError(f"{path}: cannot open local XML file: {exc}") from exc
    try:
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != expected_key:
                raise BehaviorTreeXmlFileError(f"{path}: XML file changed while opening")
            data = stream.read(MAX_XML_FILE_BYTES + 1)
    except BehaviorTreeXmlError:
        raise
    except OSError as exc:
        raise BehaviorTreeXmlFileError(f"{path}: cannot read local XML file: {exc}") from exc
    if len(data) > MAX_XML_FILE_BYTES:
        raise BehaviorTreeXmlLimitError(
            f"{path}: single-file read exceeds {MAX_XML_FILE_BYTES} bytes"
        )
    return data


class _XmlLoader:
    def __init__(self, registry: NodeRegistry) -> None:
        self._registry = registry
        self._files: dict[tuple[int, int], Path] = {}
        self._definitions: dict[str, _RawTree] = {}
        self._bytes_total = 0

    def load(self, root_value: object) -> _LoadedBehaviorTreePlan:
        root_path = _absolute_root_path(root_value)
        main = self._visit(root_path, depth=0, chain=[])
        if main is None:
            raise BehaviorTreeXmlStructureError(
                f"{root_path}: BehaviorTrees requires a main definition"
            )
        if main not in self._definitions:
            raise BehaviorTreeXmlStructureError(
                f"{root_path}: main definition {main!r} does not exist"
            )
        return self._compile(main, root_path)

    def _visit(
        self,
        path: Path,
        *,
        depth: int,
        chain: list[tuple[tuple[int, int], Path]],
    ) -> str | None:
        if depth > MAX_INCLUDE_DEPTH:
            raise BehaviorTreeXmlLimitError(f"{path}: include depth exceeds {MAX_INCLUDE_DEPTH}")
        key, _size = _regular_key(path)
        if any(current == key for current, _current_path in chain):
            cycle = [str(item) for _item_key, item in chain]
            cycle.append(str(path))
            raise BehaviorTreeXmlStructureError(
                f"{path}: include cycle detected: {' -> '.join(cycle)}"
            )
        if key in self._files:
            raise BehaviorTreeXmlStructureError(f"{path}: duplicate include of {self._files[key]}")
        if len(self._files) >= MAX_XML_FILES:
            raise BehaviorTreeXmlLimitError(
                f"{path}: referenced XML file count exceeds {MAX_XML_FILES}"
            )
        data = _read_local_file(path, key)
        self._bytes_total += len(data)
        if self._bytes_total > MAX_XML_TOTAL_BYTES:
            raise BehaviorTreeXmlLimitError(
                f"{path}: cumulative XML bytes exceeds {MAX_XML_TOTAL_BYTES}"
            )
        self._files[key] = path
        root = _parse_xml_bytes(data, path)
        if root.name != "BehaviorTrees":
            raise BehaviorTreeXmlStructureError(
                f"{_location(path, root.line)}: root element must be BehaviorTrees"
            )
        if set(root.attributes) - {"version", "main"}:
            raise BehaviorTreeXmlStructureError(
                f"{_location(path, root.line)}: unknown BehaviorTrees attributes "
                f"{sorted(set(root.attributes) - {'version', 'main'})}"
            )
        if root.attributes.get("version") != "1":
            raise BehaviorTreeXmlStructureError(
                f"{_location(path, root.line)}: version must be '1'"
            )
        raw_main = root.attributes.get("main")
        main: str | None = None
        if raw_main is not None:
            main = _require_identifier(raw_main, label="main", element=root)
        elif depth == 0:
            raise BehaviorTreeXmlStructureError(
                f"{_location(path, root.line)}: root BehaviorTrees requires main"
            )

        next_chain = [*chain, (key, path)]
        for child in root.children:
            if child.name == "Include":
                include_path = self._include_path(child, path)
                self._visit(include_path, depth=depth + 1, chain=next_chain)
            elif child.name == "BehaviorTree":
                self._add_tree(self._parse_tree(child))
            else:
                raise BehaviorTreeXmlStructureError(
                    f"{_location(path, child.line)}: unknown BehaviorTrees child {child.name!r}"
                )
        return main

    def _include_path(self, element: _RawElement, declaring_file: Path) -> Path:
        if set(element.attributes) != {"path"}:
            raise BehaviorTreeXmlStructureError(
                f"{_location(element.file, element.line)}: Include requires only path"
            )
        if element.children:
            raise BehaviorTreeXmlStructureError(
                f"{_location(element.file, element.line)}: Include cannot have children"
            )
        value = _coerce_local_path(element.attributes["path"], label="Include path")
        if value.is_absolute():
            return value
        return declaring_file.parent / value

    def _parse_tree(self, element: _RawElement) -> _RawTree:
        if set(element.attributes) != {"id"}:
            raise BehaviorTreeXmlStructureError(
                f"{_location(element.file, element.line)}: BehaviorTree requires only id"
            )
        tree_id = _require_identifier(
            element.attributes.get("id"),
            label="BehaviorTree id",
            element=element,
        )
        inputs: list[_Declaration] = []
        outputs: list[_Declaration] = []
        executable: list[_RawElement] = []
        for child in element.children:
            if child.name in {"Input", "Output"}:
                if set(child.attributes) != {"name", "type"}:
                    raise BehaviorTreeXmlStructureError(
                        f"{_location(child.file, child.line, tree=tree_id)}: "
                        f"{child.name} requires only name and type"
                    )
                if child.children:
                    raise BehaviorTreeXmlStructureError(
                        f"{_location(child.file, child.line, tree=tree_id)}: "
                        f"{child.name} cannot have children"
                    )
                name = _require_identifier(
                    child.attributes.get("name"),
                    label=f"{child.name} name",
                    element=child,
                )
                try:
                    value_type = self._registry.resolve_type(child.attributes["type"])
                except TypeRegistrationError as exc:
                    raise BehaviorTreeXmlBindingError(
                        f"{_location(child.file, child.line, tree=tree_id)}: {exc}"
                    ) from exc
                declaration = _Declaration(name=name, value_type=value_type)
                if child.name == "Input":
                    inputs.append(declaration)
                else:
                    outputs.append(declaration)
            else:
                executable.append(child)
        names = [item.name for item in (*inputs, *outputs)]
        if len(names) != len(set(names)):
            raise BehaviorTreeXmlStructureError(
                f"{_location(element.file, element.line, tree=tree_id)}: "
                "duplicate Input/Output declaration"
            )
        if len(executable) != 1:
            raise BehaviorTreeXmlStructureError(
                f"{_location(element.file, element.line, tree=tree_id)}: "
                f"BehaviorTree requires exactly one executable root, got {len(executable)}"
            )
        return _RawTree(
            tree_id=tree_id,
            file=element.file,
            line=element.line,
            inputs=tuple(inputs),
            outputs=tuple(outputs),
            root=executable[0],
        )

    def _add_tree(self, tree: _RawTree) -> None:
        existing = self._definitions.get(tree.tree_id)
        if existing is not None:
            raise BehaviorTreeXmlStructureError(
                f"{_location(tree.file, tree.line)}: duplicate BehaviorTree "
                f"{tree.tree_id!r}; first declared at {existing.file}:{existing.line}"
            )
        self._definitions[tree.tree_id] = tree

    def _compile(
        self,
        main: str,
        root_path: Path,
    ) -> _LoadedBehaviorTreePlan:
        dependencies = self._validate_dependencies()
        order = self._topological_order(dependencies)
        ref_metrics: dict[str, _Metrics] = {}
        for tree_id in order:
            ref_metrics[tree_id] = self._measure_tree(
                self._definitions[tree_id],
                ref_metrics,
            )
        plans = tuple(
            (
                tree_id,
                self._compile_node(
                    self._definitions[tree_id].root,
                    tree_id=tree_id,
                    path="root",
                ),
            )
            for tree_id in order
        )
        if main not in ref_metrics:
            raise BehaviorTreeXmlStructureError(
                f"{root_path}: main definition {main!r} was not compiled"
            )
        return _LoadedBehaviorTreePlan(
            root_path=root_path,
            main=main,
            definitions=MappingProxyType(dict(plans)),
        )

    def _validate_dependencies(self) -> dict[str, tuple[str, ...]]:
        dependencies: dict[str, tuple[str, ...]] = {}
        for tree_id, tree in self._definitions.items():
            refs: list[str] = []
            seen: set[str] = set()
            stack = [tree.root]
            while stack:
                element = stack.pop()
                if element.name in _RESERVED_EXECUTION_TAGS:
                    raise BehaviorTreeXmlStructureError(
                        f"{_location(element.file, element.line, tree=tree_id)}: "
                        f"{element.name} is not an executable node"
                    )
                if element.name == "SubTree":
                    if element.children:
                        raise BehaviorTreeXmlStructureError(
                            f"{_location(element.file, element.line, tree=tree_id)}: "
                            "SubTree cannot have child elements"
                        )
                    ref = _require_identifier(
                        element.attributes.get("ref"),
                        label="SubTree ref",
                        element=element,
                    )
                    if ref not in self._definitions:
                        raise BehaviorTreeXmlStructureError(
                            f"{_location(element.file, element.line, tree=tree_id)}: "
                            f"unknown SubTree ref {ref!r}"
                        )
                    if ref not in seen:
                        seen.add(ref)
                        refs.append(ref)
                    continue
                stack.extend(reversed(element.children))
            dependencies[tree_id] = tuple(refs)
        return dependencies

    def _topological_order(
        self,
        dependencies: dict[str, tuple[str, ...]],
    ) -> tuple[str, ...]:
        state: dict[str, int] = {}
        postorder: list[str] = []
        for start in sorted(self._definitions):
            if state.get(start, 0) != 0:
                continue
            state[start] = 1
            active = [start]
            stack: list[tuple[str, int]] = [(start, 0)]
            while stack:
                tree_id, index = stack[-1]
                child_refs = dependencies[tree_id]
                if index >= len(child_refs):
                    stack.pop()
                    active.pop()
                    state[tree_id] = 2
                    postorder.append(tree_id)
                    continue
                ref = child_refs[index]
                stack[-1] = (tree_id, index + 1)
                ref_state = state.get(ref, 0)
                if ref_state == 0:
                    state[ref] = 1
                    active.append(ref)
                    stack.append((ref, 0))
                elif ref_state == 1:
                    cycle_start = active.index(ref)
                    cycle = [*active[cycle_start:], ref]
                    locations = " -> ".join(
                        f"{name}@{self._definitions[name].file}" for name in cycle
                    )
                    raise BehaviorTreeXmlStructureError(
                        f"SubTree reference cycle detected: {locations}"
                    )
        return tuple(postorder)

    def _measure_tree(
        self,
        tree: _RawTree,
        ref_metrics: Mapping[str, _Metrics],
    ) -> _Metrics:
        memo: dict[int, _Metrics] = {}
        stack: list[tuple[_RawElement, str, bool]] = [(tree.root, "root", False)]
        while stack:
            element, node_path, expanded = stack.pop()
            marker = id(element)
            if marker in memo:
                continue
            if not expanded:
                stack.append((element, node_path, True))
                for index in range(len(element.children) - 1, -1, -1):
                    child = element.children[index]
                    stack.append((child, f"{node_path}/{index}:{child.name}", False))
                continue
            if element.name == "SubTree":
                ref = element.attributes["ref"]
                referenced = ref_metrics[ref]
                metrics = _Metrics(
                    height=referenced.height + 1,
                    nodes=referenced.nodes + 1,
                    reference_depth=referenced.reference_depth + 1,
                )
            else:
                child_metrics = [memo[id(child)] for child in element.children]
                metrics = _Metrics(
                    height=1 + max((child.height for child in child_metrics), default=0),
                    nodes=1 + sum(child.nodes for child in child_metrics),
                    reference_depth=max(
                        (child.reference_depth for child in child_metrics),
                        default=0,
                    ),
                )
            where = _location(element.file, element.line, tree=tree.tree_id)
            if metrics.height > DEFAULT_MAX_EXECUTION_DEPTH:
                raise BehaviorTreeXmlLimitError(
                    f"{where}: expanded execution depth {metrics.height} exceeds "
                    f"{DEFAULT_MAX_EXECUTION_DEPTH} at {node_path}"
                )
            if metrics.nodes > MAX_EXPANDED_EXECUTION_NODES:
                raise BehaviorTreeXmlLimitError(
                    f"{where}: expanded execution nodes {metrics.nodes} exceeds "
                    f"{MAX_EXPANDED_EXECUTION_NODES} at {node_path}"
                )
            if metrics.reference_depth > MAX_SUBTREE_EXPANSION_DEPTH:
                raise BehaviorTreeXmlLimitError(
                    f"{where}: SubTree expansion depth {metrics.reference_depth} exceeds "
                    f"{MAX_SUBTREE_EXPANSION_DEPTH} at {node_path}"
                )
            memo[marker] = metrics
        return memo[id(tree.root)]

    def _compile_node(
        self,
        element: _RawElement,
        *,
        tree_id: str,
        path: str,
    ) -> _XmlPlanNode:
        where = _location(element.file, element.line, tree=tree_id)
        if element.name == "SubTree":
            return self._compile_subtree(element, tree_id=tree_id, path=path, where=where)
        try:
            spec = self._registry.get_node_spec(element.name)
        except (UnknownNodeError, NodeSpecError) as exc:
            raise BehaviorTreeXmlStructureError(
                f"{where}: unknown registered node {element.name!r}"
            ) from exc
        children = tuple(
            self._compile_node(
                child,
                tree_id=tree_id,
                path=f"{path}/{index}:{child.name}",
            )
            for index, child in enumerate(element.children)
        )
        child_count = len(children)
        if child_count < spec.min_children or (
            spec.max_children is not None and child_count > spec.max_children
        ):
            upper = "unbounded" if spec.max_children is None else str(spec.max_children)
            raise BehaviorTreeXmlStructureError(
                f"{where}: node {element.name!r} at {path} has {child_count} children, "
                f"expected {spec.min_children}..{upper}"
            )
        ports = {port.name: port for port in spec.ports}
        inputs: dict[str, object] = {}
        outputs: dict[str, object] = {}
        for attribute, value in element.attributes.items():
            port = ports.get(attribute)
            if port is None:
                raise BehaviorTreeXmlBindingError(
                    f"{where}: node {element.name!r} at {path} has unknown attribute {attribute!r}"
                )
            if port.direction is PortDirection.IN:
                inputs[attribute] = value
            else:
                outputs[attribute] = value
        try:
            validate_port_bindings(spec.ports, inputs, outputs)
        except Exception as exc:
            raise BehaviorTreeXmlBindingError(
                f"{where}: node {element.name!r} at {path}: {exc}"
            ) from exc
        return _XmlNodePlan(
            node_id=element.name,
            inputs=MappingProxyType(inputs),
            outputs=MappingProxyType(outputs),
            children=children,
            file=element.file,
            line=element.line,
            tree_id=tree_id,
            path=path,
        )

    def _compile_subtree(
        self,
        element: _RawElement,
        *,
        tree_id: str,
        path: str,
        where: str,
    ) -> _XmlSubTreePlan:
        ref = _require_identifier(
            element.attributes.get("ref"),
            label="SubTree ref",
            element=element,
        )
        target = self._definitions.get(ref)
        if target is None:
            raise BehaviorTreeXmlStructureError(f"{where}: unknown SubTree ref {ref!r}")
        provided = dict(element.attributes)
        provided.pop("ref")
        input_declarations = {item.name: item for item in target.inputs}
        output_declarations = {item.name: item for item in target.outputs}
        expected = set(input_declarations) | set(output_declarations)
        unknown = set(provided) - expected
        missing = expected - set(provided)
        if unknown:
            raise BehaviorTreeXmlBindingError(
                f"{where}: SubTree {ref!r} at {path} has unknown mappings {sorted(unknown)}"
            )
        if missing:
            raise BehaviorTreeXmlBindingError(
                f"{where}: SubTree {ref!r} at {path} is missing mappings {sorted(missing)}"
            )
        compiled_inputs: list[tuple[str, InputBinding]] = []
        for declaration in target.inputs:
            port = PortSpec(
                declaration.name,
                declaration.value_type,
                required=True,
            )
            try:
                binding = compile_input_binding(port, provided[declaration.name])
            except Exception as exc:
                raise BehaviorTreeXmlBindingError(
                    f"{where}: SubTree {ref!r} at {path} input {declaration.name!r}: {exc}"
                ) from exc
            compiled_inputs.append((declaration.name, binding))
        compiled_outputs: list[tuple[str, OutputBinding]] = []
        for declaration in target.outputs:
            try:
                output_binding = parse_output_binding(provided[declaration.name])
            except Exception as exc:
                raise BehaviorTreeXmlBindingError(
                    f"{where}: SubTree {ref!r} at {path} output {declaration.name!r}: {exc}"
                ) from exc
            compiled_outputs.append((declaration.name, output_binding))
        return _XmlSubTreePlan(
            ref=ref,
            name=f"SubTree:{ref}",
            inputs=tuple(compiled_inputs),
            outputs=tuple(compiled_outputs),
            file=element.file,
            line=element.line,
            tree_id=tree_id,
            path=path,
        )


def load_behavior_tree_plan(
    path: str | PathLike[str],
    registry: NodeRegistry,
) -> _LoadedBehaviorTreePlan:
    """Read, parse, and statically validate one XML tree without creating nodes."""
    if not isinstance(registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("registry must be a NodeRegistry")
    if not registry.frozen:
        raise RegistryFrozenError(
            "node registry must be frozen before loading an XML behavior tree"
        )
    return _XmlLoader(registry).load(path)


def make_behavior_tree_factory(
    plan: _LoadedBehaviorTreePlan,
    registry: NodeRegistry,
) -> TreeFactory:
    """Create the fresh-instance TreeFactory for one immutable loaded XML plan."""
    if not isinstance(plan, _LoadedBehaviorTreePlan):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("plan must be a loaded behavior-tree XML plan")
    if not isinstance(registry, NodeRegistry):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("registry must be a NodeRegistry")
    root_plan = plan.definitions[plan.main]

    def factory(context: ExecutionContext, blackboard: Blackboard) -> Behaviour:
        return _build_xml_node(
            root_plan,
            definitions=plan.definitions,
            registry=registry,
            context=context,
            blackboard=blackboard,
            runtime_path=f"{plan.root_path}:{plan.main}",
        )

    return factory


def _build_xml_node(
    plan: _XmlPlanNode,
    *,
    definitions: Mapping[str, _XmlPlanNode],
    registry: NodeRegistry,
    context: ExecutionContext,
    blackboard: Blackboard,
    runtime_path: str,
    definitions_depth: int = 0,
) -> Behaviour:
    if isinstance(plan, _XmlSubTreePlan):
        if definitions_depth >= MAX_SUBTREE_EXPANSION_DEPTH:
            raise BehaviorTreeXmlLimitError(
                f"{runtime_path}: SubTree expansion depth exceeds {MAX_SUBTREE_EXPANSION_DEPTH}"
            )
        input_mappings: dict[str, BlackboardReference] = {}
        for name, binding in plan.inputs:
            if isinstance(binding, ConstantBinding):
                input_mappings[name] = blackboard.constant_reference(binding.value)
            else:
                input_mappings[name] = blackboard.reference(
                    binding.key,
                    shared=binding.shared,
                    read_only=True,
                    path=binding.path,
                )
        output_mappings = {
            name: blackboard.reference(binding.key, shared=binding.shared)
            for name, binding in plan.outputs
        }
        target = definitions[plan.ref]

        def referenced_tree(
            child_context: ExecutionContext,
            child_blackboard: Blackboard,
        ) -> Behaviour:
            return _build_xml_node(
                target,
                definitions=definitions,
                registry=registry,
                context=child_context,
                blackboard=child_blackboard,
                runtime_path=f"{runtime_path}/SubTree:{plan.ref}",
                definitions_depth=definitions_depth + 1,
            )

        return SubTree(
            plan.name,
            execution=context,
            tree_factory=referenced_tree,
            inputs=input_mappings,
            outputs=output_mappings,
        )

    children = tuple(
        _build_xml_node(
            child,
            definitions=definitions,
            registry=registry,
            context=context,
            blackboard=blackboard,
            runtime_path=f"{runtime_path}/{index}:{child.path}",
            definitions_depth=definitions_depth,
        )
        for index, child in enumerate(plan.children)
    )
    return registry._instantiate_values(
        plan.node_id,
        inputs=plan.inputs,
        outputs=plan.outputs,
        children=children,
        context=context,
        blackboard=blackboard,
        scope=context.current_scope,
        path=runtime_path,
    )
