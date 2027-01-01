"""Entry-point plugin selection, atomic assembly, and lazy factory tests."""

from __future__ import annotations

# White-box tests intentionally exercise private source-scope and loading hooks.
# pyright: reportPrivateUsage=false
import asyncio
import uuid
from dataclasses import dataclass, field
from importlib import metadata
from types import SimpleNamespace
from typing import Any, cast

import pytest
from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success
from py_trees.common import Status

import command_platform_behavior_tree.plugins as plugin_module
from command_platform_behavior_tree import (
    BT_NODE_PLUGIN_GROUP,
    BehaviorTreePluginError,
    ExecutionContext,
    NodeBuildContext,
    NodeCategory,
    NodeRegistrationError,
    NodeRegistry,
    NodeSpec,
    PluginLoadError,
    PluginNotFoundError,
    PluginRegistrationError,
    PluginSelectionError,
    RegistryFrozenError,
    assemble_node_registry,
    register_control_nodes,
)

pytestmark = pytest.mark.unit

_CONTROL_NODE_IDS = frozenset(
    {
        "Sequence",
        "Fallback",
        "IfThenElse",
        "ParallelAll",
        "ParallelAny",
        "RecoveryNode",
        "Inverter",
    }
)


def _success_factory(_build: NodeBuildContext) -> Behaviour:
    return Success(name="success")


def _unused_registrar(_registry: NodeRegistry) -> None:
    return None


class _AsyncCallable:
    async def __call__(self, registry: NodeRegistry) -> None:
        del registry


@dataclass(slots=True)
class _FakeEntryPoint:
    name: str
    value: str
    target: object | None = None
    package: str = "fake-package"
    load_error: Exception | None = None
    load_calls: int = 0

    @property
    def dist(self) -> SimpleNamespace:
        return SimpleNamespace(name=self.package)

    def load(self) -> object:
        self.load_calls += 1
        if self.load_error is not None:
            raise self.load_error
        return self.target


@dataclass(slots=True)
class _Registrar:
    node_ids: tuple[str, ...]
    calls: int = 0
    factory_calls: int = 0
    types: tuple[tuple[str, object], ...] = field(default_factory=tuple)

    def factory(self, build: NodeBuildContext) -> Behaviour:
        self.factory_calls += 1
        return Success(name=build.spec.node_id)

    def __call__(self, registry: NodeRegistry) -> None:
        self.calls += 1
        for name, value_type in self.types:
            registry.register_type(name, value_type)
        for node_id in self.node_ids:
            registry.register(
                NodeSpec(node_id, NodeCategory.ACTION, self.factory),
            )


def _entry(
    name: str,
    registrar: object,
    *,
    package: str | None = None,
) -> _FakeEntryPoint:
    return _FakeEntryPoint(
        name=name,
        value=f"{package or 'fake_package'}.module:register_nodes",
        target=registrar,
        package=package or f"{name}-distribution",
    )


def _set_entries(
    monkeypatch: pytest.MonkeyPatch,
    entries: tuple[_FakeEntryPoint, ...],
) -> None:
    def fake_entry_points(*, group: str) -> tuple[_FakeEntryPoint, ...]:
        assert group == BT_NODE_PLUGIN_GROUP
        return entries

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)


def _assert_control_nodes(registry: NodeRegistry) -> None:
    assert registry.node_ids >= _CONTROL_NODE_IDS


def test_default_explicit_empty_selection_and_local_registry_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default discovers all, explicit filters, empty skips, and local input stays unchanged."""
    first = _Registrar(("FirstPlugin",))
    second = _Registrar(("SecondPlugin",))
    entry_b = _entry("zeta", second, package="zeta-package")
    entry_a = _entry("alpha", first, package="alpha-package")
    _set_entries(monkeypatch, (entry_b, entry_a))

    registry = assemble_node_registry()
    _assert_control_nodes(registry)
    assert {"FirstPlugin", "SecondPlugin"} <= registry.node_ids
    assert registry.frozen
    assert first.calls == 1
    assert second.calls == 1
    assert first.factory_calls == 0
    assert second.factory_calls == 0
    assert registry.node_source("FirstPlugin") == (
        "entry point 'alpha' from package 'alpha-package' (alpha-package.module:register_nodes)"
    )

    local = NodeRegistry()
    local.register(
        NodeSpec(
            "Local",
            NodeCategory.ACTION,
            _success_factory,
        ),
        source="local-host",
    )
    assert not local.frozen
    assert local.node_ids == frozenset({"Local"})
    selected = assemble_node_registry(
        local_registry=local,
        bt_plugins=["zeta"],
    )
    _assert_control_nodes(selected)
    assert {"Local", "SecondPlugin"} <= selected.node_ids
    assert "FirstPlugin" not in selected.node_ids
    assert selected.node_source("Local") == "local-host"
    assert selected is not local
    assert not local.frozen
    assert local.node_ids == frozenset({"Local"})

    empty = assemble_node_registry(
        local_registry=local,
        bt_plugins=[],
    )
    _assert_control_nodes(empty)
    assert empty.node_ids == _CONTROL_NODE_IDS | {"Local"}
    assert "FirstPlugin" not in empty.node_ids
    assert "SecondPlugin" not in empty.node_ids

    local.freeze()
    frozen_source = assemble_node_registry(local_registry=local, bt_plugins=[])
    assert frozen_source is not local
    assert frozen_source.frozen
    assert local.frozen
    assert local.node_ids == frozenset({"Local"})


def test_selection_rejects_missing_duplicate_and_invalid_forms_before_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selection validation completes before any selected entry is imported."""
    loaded = _Registrar(("Loaded",))
    good = _entry("good", loaded)
    duplicate_left = _entry("duplicate", _Registrar(("Left",)), package="left-package")
    duplicate_right = _entry(
        "duplicate",
        _Registrar(("Right",)),
        package="right-package",
    )
    _set_entries(monkeypatch, (good, duplicate_left, duplicate_right))

    with pytest.raises(PluginSelectionError, match="duplicate selected"):
        assemble_node_registry()
    assert good.load_calls == 0
    assert duplicate_left.load_calls == 0
    assert duplicate_right.load_calls == 0

    with pytest.raises(PluginSelectionError, match="duplicate selected"):
        assemble_node_registry(bt_plugins=["duplicate"])
    assert duplicate_left.load_calls == 0
    assert duplicate_right.load_calls == 0

    with pytest.raises(PluginNotFoundError, match="not installed"):
        assemble_node_registry(bt_plugins=["good", "missing"])
    assert good.load_calls == 0

    with pytest.raises(PluginSelectionError, match="more than once"):
        assemble_node_registry(bt_plugins=["good", "good"])
    assert good.load_calls == 0

    for invalid in ("good", {"good": True}, {"good"}):
        with pytest.raises(TypeError, match="bt_plugins"):
            assemble_node_registry(bt_plugins=cast(Any, invalid))
    with pytest.raises(ValueError, match="non-empty strings"):
        assemble_node_registry(bt_plugins=[""])
    with pytest.raises(ValueError, match="non-empty strings"):
        assemble_node_registry(bt_plugins=[cast(Any, 1)])

    selected = assemble_node_registry(bt_plugins=["good"])
    assert "Loaded" in selected.node_ids
    assert good.load_calls == 1
    assert duplicate_left.load_calls == 0
    assert duplicate_right.load_calls == 0


def test_invalid_discovered_entries_and_metadata_failure_are_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed discovery records and metadata errors fail with plugin diagnostics."""
    invalid_name = _FakeEntryPoint(
        name="",
        value="module:register",
        target=_unused_registrar,
    )
    _set_entries(monkeypatch, (invalid_name,))
    with pytest.raises(PluginSelectionError, match="invalid name or value"):
        assemble_node_registry()

    invalid_value = _FakeEntryPoint(
        name="valid",
        value="",
        target=_unused_registrar,
    )
    _set_entries(monkeypatch, (invalid_value,))
    with pytest.raises(PluginSelectionError, match="invalid name or value"):
        assemble_node_registry()

    def failing_entry_points(*, group: str) -> tuple[object, ...]:
        assert group == BT_NODE_PLUGIN_GROUP
        raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(metadata, "entry_points", failing_entry_points)
    with pytest.raises(PluginSelectionError, match="metadata unavailable"):
        assemble_node_registry()


@pytest.mark.asyncio
async def test_plugin_import_and_registrar_failures_are_sourced_and_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any selected plugin failure rejects the whole temporary registry."""
    load_failure = _entry(
        "load_failure",
        None,
        package="load-failure-package",
    )
    load_failure.load_error = ImportError("missing dependency")
    _set_entries(monkeypatch, (load_failure,))
    with pytest.raises(PluginLoadError) as load_error:
        assemble_node_registry()
    assert "entry point 'load_failure'" in str(load_error.value)
    assert "load-failure-package" in str(load_error.value)
    assert "missing dependency" in str(load_error.value)

    for invalid_target in (object(), _AsyncCallable()):
        entry = _entry("invalid", invalid_target)
        _set_entries(monkeypatch, (entry,))
        with pytest.raises(PluginRegistrationError, match="synchronous callable"):
            assemble_node_registry()

    async def async_registrar(_registry: NodeRegistry) -> None:
        return None

    _set_entries(monkeypatch, (_entry("async", async_registrar),))
    with pytest.raises(PluginRegistrationError, match="synchronous callable"):
        assemble_node_registry()

    async def returned_coroutine() -> None:
        return None

    coroutine = returned_coroutine()

    def returns_coroutine(_registry: NodeRegistry) -> object:
        return coroutine

    _set_entries(monkeypatch, (_entry("returns_coroutine", returns_coroutine),))
    with pytest.raises(PluginRegistrationError, match="return None synchronously"):
        assemble_node_registry()
    assert coroutine.cr_frame is None

    def returns_value(_registry: NodeRegistry) -> object:
        return 3

    _set_entries(monkeypatch, (_entry("returns_value", returns_value),))
    with pytest.raises(PluginRegistrationError, match="must return None"):
        assemble_node_registry()

    def partial_then_fail(registry: NodeRegistry) -> None:
        registry.register(
            NodeSpec(
                "Partial",
                NodeCategory.ACTION,
                _success_factory,
            )
        )
        raise RuntimeError("registration exploded")

    local = NodeRegistry()
    local.register(
        NodeSpec(
            "Local",
            NodeCategory.ACTION,
            _success_factory,
        ),
        source="local",
    )
    _set_entries(monkeypatch, (_entry("partial", partial_then_fail),))
    with pytest.raises(PluginRegistrationError, match="registration exploded"):
        assemble_node_registry(local_registry=local)
    assert local.node_ids == frozenset({"Local"})
    assert not local.frozen
    assert local.node_source("Local") == "local"
    assert issubclass(PluginLoadError, BehaviorTreePluginError)


def test_plugin_node_type_and_builtin_conflicts_are_rejected_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Node/type collisions preserve source diagnostics and never overwrite entries."""
    local = NodeRegistry()
    local.register(
        NodeSpec(
            "Conflict",
            NodeCategory.ACTION,
            _success_factory,
        ),
        source="local-registration",
    )

    def duplicate_node(registry: NodeRegistry) -> None:
        registry.register(
            NodeSpec(
                "Conflict",
                NodeCategory.ACTION,
                _success_factory,
            )
        )

    conflict_entry = _entry("duplicate_node", duplicate_node, package="conflict-package")
    _set_entries(monkeypatch, (conflict_entry,))
    with pytest.raises(PluginRegistrationError) as duplicate_error:
        assemble_node_registry(local_registry=local)
    text = str(duplicate_error.value)
    assert "conflict-package" in text
    assert "local-registration" in text
    assert "Conflict" in text
    assert local.node_ids == frozenset({"Conflict"})

    def duplicate_type(registry: NodeRegistry) -> None:
        registry.register_type("int", str)

    _set_entries(monkeypatch, (_entry("duplicate_type", duplicate_type),))
    with pytest.raises(PluginRegistrationError, match="type name 'int'"):
        assemble_node_registry()

    def duplicate_builtin(registry: NodeRegistry) -> None:
        registry.register(
            NodeSpec(
                "Sequence",
                NodeCategory.CONTROL,
                _success_factory,
                min_children=0,
                max_children=None,
            )
        )

    _set_entries(monkeypatch, (_entry("builtin_collision", duplicate_builtin),))
    with pytest.raises(PluginRegistrationError, match="built-in-controls"):
        assemble_node_registry()

    two_conflicts = (
        _entry(
            "first",
            _Registrar(("SharedPluginNode",)),
            package="first-package",
        ),
        _entry(
            "second",
            _Registrar(("SharedPluginNode",)),
            package="second-package",
        ),
    )
    _set_entries(monkeypatch, two_conflicts)
    with pytest.raises(PluginRegistrationError, match="first-package"):
        assemble_node_registry()

    custom = NodeRegistry()
    custom.register(
        NodeSpec(
            "Sequence",
            NodeCategory.CONTROL,
            _success_factory,
            min_children=0,
            max_children=None,
        ),
        source="local-override",
    )
    _set_entries(monkeypatch, ())
    with pytest.raises(NodeRegistrationError, match="built-in control 'Sequence'"):
        assemble_node_registry(local_registry=custom)
    assert custom.node_ids == frozenset({"Sequence"})

    already_built_in = NodeRegistry()
    register_control_nodes(already_built_in)
    _set_entries(monkeypatch, ())
    assembled = assemble_node_registry(
        local_registry=already_built_in,
        bt_plugins=[],
    )
    _assert_control_nodes(assembled)
    assert assembled is not already_built_in
    assert not already_built_in.frozen


@pytest.mark.asyncio
async def test_plugin_factories_stay_lazy_until_xml_uses_registered_node(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registration publishes descriptions only; XML construction invokes a fresh factory."""
    registrar = _Registrar(("LazyPlugin",))
    entry = _entry("lazy", registrar, package="lazy-plugin")
    _set_entries(monkeypatch, (entry,))

    first = assemble_node_registry()
    second = assemble_node_registry()
    assert first is not second
    assert "LazyPlugin" in first.node_ids
    assert "LazyPlugin" in second.node_ids
    assert registrar.calls == 2
    assert registrar.factory_calls == 0

    xml_path = tmp_path / "plugin.xml"
    xml_path.write_text(
        '<BehaviorTrees version="1" main="M">'
        '<BehaviorTree id="M"><LazyPlugin/></BehaviorTree></BehaviorTrees>',
        encoding="utf-8",
    )
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        node_registry=first,
    )
    engine = await context.load_behavior_tree(xml_path)
    assert registrar.factory_calls == 1
    assert engine.tick() is Status.SUCCESS
    assert registrar.factory_calls == 1
    engine.stop()


def test_frozen_registry_rejects_selected_plugin_load_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The private loading hook refuses a frozen target even with a selected plugin."""
    entry = _entry("frozen", _Registrar(("FrozenPlugin",)))
    _set_entries(monkeypatch, (entry,))
    registry = NodeRegistry()
    register_control_nodes(registry)
    registry.freeze()
    selected = plugin_module._select_entries((entry,), ["frozen"])
    with pytest.raises(RegistryFrozenError, match="frozen"):
        plugin_module._load_selected_plugins(registry, selected)
    assert registry.node_ids == _CONTROL_NODE_IDS
