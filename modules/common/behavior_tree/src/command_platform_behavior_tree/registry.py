"""Immutable node/type registry and fresh-instance behavior-tree factories."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Protocol, cast

from py_trees.behaviour import Behaviour

from command_platform_behavior_tree.blackboard import Blackboard
from command_platform_behavior_tree.context import ExecutionContext, TreeFactory
from command_platform_behavior_tree.lifecycle import Scope
from command_platform_behavior_tree.ports import (
    PortBindings,
    PortDirection,
    PortSpec,
    port_type_descriptor,
    validate_port_bindings,
    validate_port_declarations,
    validate_port_type,
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BUILTIN_TYPES: tuple[tuple[str, object], ...] = (
    ("bool", bool),
    ("int", int),
    ("float", float),
    ("str", str),
    ("bytes", bytes),
)


class NodeRegistryError(RuntimeError):
    """Base error for registry, specification, and construction failures."""


class NodeSpecError(NodeRegistryError):
    """Raised when a NodeSpec declaration is invalid."""


class NodeRegistrationError(NodeRegistryError):
    """Raised when two nodes use one registry label."""


class TypeRegistrationError(NodeRegistryError):
    """Raised when a type name or Protobuf descriptor is already registered."""


class RegistryFrozenError(NodeRegistryError):
    """Raised when a frozen registry is modified or used before freezing."""


class UnknownNodeError(NodeRegistryError):
    """Raised when a plan names an unregistered node."""


class NodePlanError(NodeRegistryError):
    """Raised when a node plan violates structure or binding constraints."""


class NodeCreationError(NodeRegistryError):
    """Raised when a registered factory cannot create one valid node."""


class NodeCategory(Enum):
    """Coarse behavior-tree node category used by NodeSpec."""

    ACTION = "ACTION"
    SERVICE = "SERVICE"
    EVENT = "EVENT"
    CONDITION = "CONDITION"
    CONTROL = "CONTROL"
    DECORATOR = "DECORATOR"


def _require_identifier(value: object, *, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise NodePlanError(f"{label} must be an identifier")
    return value


def _require_source(
    value: object,
    error_type: type[NodeRegistryError],
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise error_type("source must be a non-empty string")
    return value


def _is_async_callable(callback: object) -> bool:
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def _empty_mapping() -> dict[str, object]:
    return {}


class NodeFactory(Protocol):
    """Synchronous factory receiving one fresh build context."""

    def __call__(self, build: NodeBuildContext, /) -> Behaviour: ...


@dataclass(frozen=True, slots=True)
class NodeSpec:
    """Immutable registered node declaration."""

    node_id: str
    category: NodeCategory
    factory: NodeFactory
    ports: tuple[PortSpec, ...] = ()
    min_children: int = 0
    max_children: int | None = 0
    dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if _IDENTIFIER.fullmatch(self.node_id) is None:
            raise NodeSpecError("node_id must be an identifier")
        if not isinstance(self.category, NodeCategory):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise NodeSpecError("category must be NodeCategory")
        if not callable(self.factory) or _is_async_callable(self.factory):
            raise NodeSpecError("node factory must be a synchronous callable")
        for label, value in (
            ("min_children", self.min_children),
            ("max_children", self.max_children),
        ):
            if value is None and label == "max_children":
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise NodeSpecError(f"{label} must be a non-negative integer")
        if self.max_children is not None and self.max_children < self.min_children:
            raise NodeSpecError("max_children must be greater than or equal to min_children")
        bounds = (self.min_children, self.max_children)
        if self.category in {
            NodeCategory.ACTION,
            NodeCategory.SERVICE,
            NodeCategory.EVENT,
            NodeCategory.CONDITION,
        } and bounds != (0, 0):
            raise NodeSpecError(f"{self.category.value} nodes cannot have children")
        if self.category is NodeCategory.DECORATOR and bounds != (1, 1):
            raise NodeSpecError("decorator nodes require exactly one child")

        validated_ports = validate_port_declarations(self.ports)
        object.__setattr__(self, "ports", validated_ports)
        dependencies = tuple(self.dependencies)
        seen: set[str] = set()
        for name in dependencies:
            if _IDENTIFIER.fullmatch(name) is None:
                raise NodeSpecError("dependency names must be identifiers")
            if name in seen:
                raise NodeSpecError(f"duplicate dependency name {name!r}")
            seen.add(name)
        object.__setattr__(self, "dependencies", dependencies)

    @property
    def inputs(self) -> tuple[PortSpec, ...]:
        """Return only declared input ports."""
        return tuple(port for port in self.ports if port.direction is PortDirection.IN)

    @property
    def outputs(self) -> tuple[PortSpec, ...]:
        """Return only declared output ports."""
        return tuple(port for port in self.ports if port.direction is PortDirection.OUT)


@dataclass(frozen=True, slots=True)
class NodeBuildContext:
    """One fresh node's explicit construction environment."""

    spec: NodeSpec
    execution: ExecutionContext
    scope: Scope
    blackboard: Blackboard
    ports: PortBindings
    dependencies: Mapping[str, object]
    children: tuple[Behaviour, ...]


@dataclass(frozen=True, slots=True)
class NodePlan:
    """Immutable programmatic plan consumed by a frozen NodeRegistry."""

    node_id: str
    inputs: Mapping[str, object] = field(default_factory=_empty_mapping)
    outputs: Mapping[str, object] = field(default_factory=_empty_mapping)
    children: tuple[NodePlan, ...] = ()

    def __post_init__(self) -> None:
        _require_identifier(self.node_id, label="plan node_id")
        if not isinstance(self.inputs, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise NodePlanError("plan inputs must be a mapping")
        if not isinstance(self.outputs, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise NodePlanError("plan outputs must be a mapping")
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))
        object.__setattr__(self, "outputs", MappingProxyType(dict(self.outputs)))
        children = tuple(self.children)
        if any(not isinstance(cast(object, child), NodePlan) for child in children):
            raise NodePlanError("plan children must be NodePlan instances")
        object.__setattr__(self, "children", children)


@dataclass(frozen=True, slots=True)
class _CompiledNode:
    plan: NodePlan
    spec: NodeSpec
    children: tuple[_CompiledNode, ...]


class NodeRegistry:
    """Mutable assembly registry that freezes into a read-only tree factory source."""

    def __init__(self) -> None:
        self._nodes: dict[str, NodeSpec] = {}
        self._node_sources: dict[str, str] = {}
        self._types: dict[str, object] = {}
        self._type_sources: dict[str, str] = {}
        self._descriptor_owners: dict[tuple[str, str], str] = {}
        self._source_stack: list[str] = []
        builtin_source = "built-in"
        for name, value_type in _BUILTIN_TYPES:
            self._types[name] = value_type
            self._type_sources[name] = builtin_source
        self._frozen = False

    @property
    def frozen(self) -> bool:
        """Return whether node and type registration has been sealed."""
        return self._frozen

    @property
    def node_ids(self) -> frozenset[str]:
        """Return an immutable snapshot of registered node labels."""
        return frozenset(self._nodes)

    @property
    def type_names(self) -> frozenset[str]:
        """Return an immutable snapshot of registered type short names."""
        return frozenset(self._types)

    def _require_mutable(self) -> None:
        if self._frozen:
            raise RegistryFrozenError("node registry is frozen")

    def register(self, spec: NodeSpec, *, source: str | None = None) -> None:
        """Register one immutable node specification with source diagnostics."""
        self._require_mutable()
        if not isinstance(spec, NodeSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise NodeRegistrationError("register requires a NodeSpec")
        source_value: object = (
            self._source_stack[-1]
            if source is None and self._source_stack
            else "<explicit>"
            if source is None
            else source
        )
        source_name = _require_source(source_value, NodeRegistrationError)
        existing_source = self._node_sources.get(spec.node_id)
        if existing_source is not None:
            raise NodeRegistrationError(
                f"node {spec.node_id!r} from {source_name!r} conflicts with "
                f"existing registration from {existing_source!r}"
            )
        self._nodes[spec.node_id] = spec
        self._node_sources[spec.node_id] = source_name

    def register_type(
        self,
        name: str,
        value_type: object,
        *,
        source: str | None = None,
    ) -> None:
        """Register one explicit short type name and Protobuf descriptor owner."""
        self._require_mutable()
        if _IDENTIFIER.fullmatch(name) is None:
            raise TypeRegistrationError("type short name must be an identifier")
        source_value: object = (
            self._source_stack[-1]
            if source is None and self._source_stack
            else "<explicit>"
            if source is None
            else source
        )
        source_name = _require_source(source_value, TypeRegistrationError)
        try:
            validate_port_type(value_type)
        except Exception as exc:
            raise TypeRegistrationError(str(exc)) from exc
        existing_source = self._type_sources.get(name)
        if existing_source is not None:
            raise TypeRegistrationError(
                f"type name {name!r} from {source_name!r} conflicts with "
                f"existing registration from {existing_source!r}"
            )
        descriptor = port_type_descriptor(value_type)
        if descriptor is not None:
            existing_owner = self._descriptor_owners.get(descriptor)
            if existing_owner is not None:
                raise TypeRegistrationError(
                    f"Protobuf descriptor {descriptor[1]!r} for type {name!r} "
                    f"is already registered as {existing_owner!r}"
                )
            self._descriptor_owners[descriptor] = name
        self._types[name] = value_type
        self._type_sources[name] = source_name

    def resolve_type(self, name: str) -> object:
        """Resolve one registered short type name."""
        if name not in self._types:
            raise TypeRegistrationError(f"unknown registered type {name!r}")
        return self._types[name]

    def get_node_spec(self, node_id: str) -> NodeSpec:
        """Return one registered immutable node spec."""
        spec = self._nodes.get(node_id)
        if spec is None:
            raise UnknownNodeError(f"unknown registered node {node_id!r}")
        return spec

    def node_source(self, node_id: str) -> str | None:
        """Return the registration source for one node label."""
        return self._node_sources.get(node_id)

    @contextmanager
    def _registration_source(self, source: str) -> Generator[None, None, None]:
        """Apply one diagnostic source to registrations that omit an explicit one."""
        self._require_mutable()
        source_name = _require_source(source, NodeRegistrationError)
        self._source_stack.append(source_name)
        try:
            yield
        finally:
            popped = self._source_stack.pop()
            if popped != source_name:
                raise RuntimeError("node registration source stack was modified out of order")

    def _mutable_copy(self) -> NodeRegistry:
        """Return an unfrozen independent copy for atomic plugin assembly."""
        copied = NodeRegistry()
        copied._nodes = dict(self._nodes)
        copied._node_sources = dict(self._node_sources)
        copied._types = dict(self._types)
        copied._type_sources = dict(self._type_sources)
        copied._descriptor_owners = dict(self._descriptor_owners)
        copied._source_stack = []
        copied._frozen = False
        return copied

    def freeze(self) -> None:
        """Seal registration after server assembly; repeated calls are harmless."""
        self._frozen = True

    def _compile_plan(
        self,
        plan: NodePlan,
        *,
        path: str,
        active: set[int],
    ) -> _CompiledNode:
        if not isinstance(plan, NodePlan):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise NodePlanError(f"{path}: expected NodePlan")
        marker = id(plan)
        if marker in active:
            raise NodePlanError(f"{path}: recursive NodePlan reference")
        spec = self.get_node_spec(plan.node_id)
        child_count = len(plan.children)
        if child_count < spec.min_children or (
            spec.max_children is not None and child_count > spec.max_children
        ):
            upper = "unbounded" if spec.max_children is None else str(spec.max_children)
            raise NodePlanError(
                f"{path} ({spec.node_id}): {child_count} children, "
                f"expected {spec.min_children}..{upper}"
            )
        validate_port_bindings(spec.ports, plan.inputs, plan.outputs)
        active.add(marker)
        try:
            compiled_children = tuple(
                self._compile_plan(
                    child,
                    path=f"{path}/{index}:{child.node_id}",
                    active=active,
                )
                for index, child in enumerate(plan.children)
            )
        finally:
            active.remove(marker)
        return _CompiledNode(plan=plan, spec=spec, children=compiled_children)

    def make_tree_factory(self, plan: NodePlan) -> TreeFactory:
        """Compile a frozen registry plan into a fresh-instance TreeFactory."""
        if not self._frozen:
            raise RegistryFrozenError("node registry must be frozen before creating a tree factory")
        compiled = self._compile_plan(plan, path="root", active=set())

        def factory(context: ExecutionContext, blackboard: Blackboard) -> Behaviour:
            return self._instantiate(
                compiled,
                context=context,
                blackboard=blackboard,
                scope=context.current_scope,
                path="root",
            )

        return factory

    def _instantiate(
        self,
        compiled: _CompiledNode,
        *,
        context: ExecutionContext,
        blackboard: Blackboard,
        scope: Scope,
        path: str,
    ) -> Behaviour:
        spec = compiled.spec
        plan = compiled.plan
        children = tuple(
            self._instantiate(
                child,
                context=context,
                blackboard=blackboard,
                scope=scope,
                path=f"{path}/{index}:{child.spec.node_id}",
            )
            for index, child in enumerate(compiled.children)
        )
        return self._instantiate_spec(
            spec,
            inputs=plan.inputs,
            outputs=plan.outputs,
            children=children,
            context=context,
            blackboard=blackboard,
            scope=scope,
            path=path,
        )

    def _instantiate_values(
        self,
        node_id: str,
        *,
        inputs: Mapping[str, object] | None = None,
        outputs: Mapping[str, object] | None = None,
        children: tuple[Behaviour, ...] = (),
        context: ExecutionContext,
        blackboard: Blackboard,
        scope: Scope,
        path: str,
    ) -> Behaviour:
        """Build one node from already-validated runtime values for XML factories."""
        spec = self.get_node_spec(node_id)
        child_count = len(children)
        if child_count < spec.min_children or (
            spec.max_children is not None and child_count > spec.max_children
        ):
            upper = "unbounded" if spec.max_children is None else str(spec.max_children)
            raise NodePlanError(
                f"{path} ({spec.node_id}): {child_count} children, "
                f"expected {spec.min_children}..{upper}"
            )
        validate_port_bindings(spec.ports, inputs, outputs)
        return self._instantiate_spec(
            spec,
            inputs={} if inputs is None else inputs,
            outputs={} if outputs is None else outputs,
            children=children,
            context=context,
            blackboard=blackboard,
            scope=scope,
            path=path,
        )

    def _instantiate_spec(
        self,
        spec: NodeSpec,
        *,
        inputs: Mapping[str, object],
        outputs: Mapping[str, object],
        children: tuple[Behaviour, ...],
        context: ExecutionContext,
        blackboard: Blackboard,
        scope: Scope,
        path: str,
    ) -> Behaviour:
        dependencies: dict[str, object] = {}
        for name in spec.dependencies:
            if name not in context.dependencies:
                raise NodeCreationError(
                    f"{path} ({spec.node_id}): missing execution dependency {name!r}"
                )
            dependencies[name] = context.dependencies[name]
        ports = PortBindings(
            spec.ports,
            blackboard,
            inputs=inputs,
            outputs=outputs,
        )
        build = NodeBuildContext(
            spec=spec,
            execution=context,
            scope=scope,
            blackboard=blackboard,
            ports=ports,
            dependencies=MappingProxyType(dependencies),
            children=children,
        )
        try:
            unchecked_factory = cast(Callable[[NodeBuildContext], object], spec.factory)
            raw = unchecked_factory(build)
        except NodeCreationError:
            raise
        except Exception as exc:
            raise NodeCreationError(f"{path} ({spec.node_id}): node factory failed: {exc}") from exc
        if inspect.iscoroutine(raw):
            raw.close()
            raise NodeCreationError(
                f"{path} ({spec.node_id}): node factory must return synchronously"
            )
        if inspect.isawaitable(raw):
            raise NodeCreationError(
                f"{path} ({spec.node_id}): node factory must return synchronously"
            )
        if not isinstance(raw, Behaviour):
            raise NodeCreationError(
                f"{path} ({spec.node_id}): node factory must return a Behaviour"
            )
        return raw
