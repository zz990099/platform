"""Device Manager configuration, plugin loading, shared resources, and cleanup tests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, cast

import pytest
from google.protobuf import message

from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform_sdk import ActionSpec, GoalContext, Outcome
from device_devkit import (
    AdapterContext,
    DeviceAdapter,
    DeviceInstance,
    ResourceProvider,
)
from device_manager import (
    ADAPTER_PLUGIN_GROUP,
    RESOURCE_PLUGIN_GROUP,
    AdapterConfig,
    ConfigurationError,
    DeviceManager,
    DeviceManagerCloseError,
    DeviceManagerConfig,
    PluginError,
    ResourceCloseError,
    ResourceConfig,
    ResourceConflictError,
    ResourceContainerClosedError,
    ResourceNotFoundError,
    SharedResources,
    StartupError,
    load_device_manager_config,
    parse_device_manager_config,
    resolve_plugin,
)

pytestmark = pytest.mark.unit

ACTION_UID = "navigation/navigate"
NAVIGATE_METHOD = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name[
    "Navigate"
]
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    NAVIGATE_METHOD,
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)


class _TestInstance(DeviceInstance):
    """Minimal instance needed to type-check the Adapter's declared Action."""

    async def navigate(
        self,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        del context
        return Outcome.succeeded(navigation_pb2.NavigateResult(remaining_distance_m=0.0))


class _AdapterSettings(Protocol):
    transport: str
    discovery: str
    sink: list[str]
    log: list[str]


class _DiscoverySettings(Protocol):
    transport: str


def _new_created() -> list[tuple[str, str]]:
    return []


def _new_events() -> list[tuple[DeviceInstance, str, message.Message]]:
    return []


def _new_states() -> list[tuple[DeviceInstance, device_pb2.DeviceState]]:
    return []


def _new_callbacks() -> dict[int, Callable[[str], None]]:
    return {}


def _new_strings() -> list[str]:
    return []


@dataclass
class _RecordingHost:
    """Fake Core host boundary; this slice creates no Node or device entity."""

    created: list[tuple[str, str]] = field(default_factory=_new_created)
    events: list[tuple[DeviceInstance, str, message.Message]] = field(default_factory=_new_events)
    states: list[tuple[DeviceInstance, device_pb2.DeviceState]] = field(default_factory=_new_states)

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        self.created.append((adapter.config_name, device_id))
        return factory()

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        self.events.append((instance, uid, payload))

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        self.states.append((instance, state))


@dataclass
class _Bus:
    name: str
    log: list[str]
    callbacks: dict[int, Callable[[str], None]] = field(default_factory=_new_callbacks)
    next_token: int = 1
    closed: bool = False
    close_calls: int = 0

    def subscribe(self, callback: Callable[[str], None]) -> int:
        token = self.next_token
        self.next_token += 1
        self.callbacks[token] = callback
        return token

    def unsubscribe(self, token: int) -> None:
        self.callbacks.pop(token, None)

    def publish(self, payload: str) -> None:
        for callback in list(self.callbacks.values()):
            callback(payload)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        self.callbacks.clear()
        self.log.append(f"close:{self.name}")


@dataclass
class _Discovery:
    transport: _Bus
    log: list[str]
    callbacks: dict[int, Callable[[str], None]] = field(default_factory=_new_callbacks)
    decoded: list[str] = field(default_factory=_new_strings)
    next_token: int = 1
    transport_token: int | None = None
    closed: bool = False
    close_calls: int = 0

    def __post_init__(self) -> None:
        self.transport_token = self.transport.subscribe(self._decode)

    def _decode(self, payload: str) -> None:
        self.decoded.append(payload)
        for callback in list(self.callbacks.values()):
            callback(payload)

    def subscribe(self, callback: Callable[[str], None]) -> int:
        token = self.next_token
        self.next_token += 1
        self.callbacks[token] = callback
        return token

    def unsubscribe(self, token: int) -> None:
        self.callbacks.pop(token, None)

    def close(self) -> None:
        self.close_calls += 1
        if self.closed:
            return
        self.closed = True
        if self.transport_token is not None:
            self.transport.unsubscribe(self.transport_token)
        self.log.append("close:discovery")


class _TestAdapter(DeviceAdapter[SimpleNamespace]):
    """Test plugin that borrows shared resources and registers one Action."""

    def __init__(self, context: AdapterContext, config: SimpleNamespace) -> None:
        super().__init__(context, config)
        assert not hasattr(context.resources, "register")
        assert not hasattr(context.resources, "close")
        settings = cast(_AdapterSettings, config)
        self.transport = cast(_Bus, context.resources.get(settings.transport))
        self.discovery = cast(_Discovery, context.resources.get(settings.discovery))
        self.sink = settings.sink
        token = self.discovery.subscribe(self.sink.append)
        self._discovery_token = token
        self._log_ref = settings.log
        self._close_calls = 0
        self.closed = False
        self.register_action(ACTION_UID, NAVIGATE_SPEC, _TestInstance.navigate)

    @property
    def close_calls(self) -> int:
        return self._close_calls

    def close(self) -> None:
        self._close_calls += 1
        if self.closed:
            return
        self.closed = True
        self.discovery.unsubscribe(self._discovery_token)
        self._log_ref.append(f"close:adapter:{self.config_name}")


@dataclass
class _CloseRecorder:
    name: str
    log: list[str]
    fail: bool = False
    close_calls: int = 0

    def close(self) -> None:
        self.close_calls += 1
        self.log.append(self.name)
        if self.fail:
            raise RuntimeError(f"{self.name} close failed")


class _AsyncCloseRecorder:
    def __init__(self, name: str, log: list[str]) -> None:
        self.name = name
        self.log = log
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self.log.append(self.name)


class _NoCloseResource:
    pass


@dataclass
class _FakeEntryPoint:
    group: str
    name: str
    target: object
    value: str = "tests.plugins:target"
    load_error: Exception | None = None

    def load(self) -> object:
        if self.load_error is not None:
            raise self.load_error
        return self.target


def _install_entry_points(
    monkeypatch: pytest.MonkeyPatch,
    entries: dict[tuple[str, str], list[object]],
    *,
    load_errors: dict[tuple[str, str], Exception] | None = None,
) -> None:
    errors = load_errors or {}

    def fake_entry_points(
        *,
        group: str = "",
        name: str = "",
        **_kwargs: object,
    ) -> tuple[_FakeEntryPoint, ...]:
        targets = entries.get((group, name), [])
        return tuple(
            _FakeEntryPoint(
                group=group,
                name=name,
                target=target,
                load_error=errors.get((group, name)),
            )
            for target in targets
        )

    monkeypatch.setattr(metadata, "entry_points", fake_entry_points)


def _valid_raw_config() -> dict[str, object]:
    return {
        "resources": {
            "bus": {"type": "test_bus"},
            "discovery": {
                "type": "test_discovery",
                "config": {"transport": "bus"},
            },
        },
        "adapters": [
            {
                "name": "fleet_a",
                "type": "test_adapter",
                "config": {
                    "discovery": "discovery",
                    "transport": "bus",
                    "group": "a",
                },
            },
            {
                "name": "fleet_b",
                "type": "test_adapter",
                "config": {
                    "discovery": "discovery",
                    "transport": "bus",
                    "group": "b",
                },
            },
        ],
    }


def test_config_parses_ordered_resources_adapters_and_yaml(tmp_path: Path) -> None:
    """Configuration preserves order and uses the same parser for YAML files."""
    parsed = parse_device_manager_config(_valid_raw_config())
    assert [resource.name for resource in parsed.resources] == ["bus", "discovery"]
    assert parsed.resources[0] == ResourceConfig(
        name="bus",
        plugin="test_bus",
        settings={},
    )
    assert parsed.resources[1].settings == {"transport": "bus"}
    assert [adapter.name for adapter in parsed.adapters] == ["fleet_a", "fleet_b"]
    assert parsed.adapters[0].plugin == "test_adapter"
    assert parsed.adapters[0].settings["group"] == "a"

    path = tmp_path / "device-manager.yaml"
    path.write_text(
        """\
resources:
  bus:
    type: test_bus
  discovery:
    type: test_discovery
    config: {transport: bus}
adapters:
  - name: fleet_a
    type: test_adapter
    config: {discovery: discovery, transport: bus, group: a}
  - name: fleet_b
    type: test_adapter
    config: {discovery: discovery, transport: bus, group: b}
""",
        encoding="utf-8",
    )
    assert load_device_manager_config(path) == parsed


_INVALID_CONFIG_CASES: list[tuple[object, str]] = [
    ([], "must be a mapping"),
    ({"unknown": {}}, "unknown fields"),
    ({"resources": []}, "resources must be a mapping"),
    ({"resources": {"bus": {}}}, "type must be a non-empty string"),
    (
        {"resources": {"bus": {"type": " ", "config": {}}}},
        "type must be a non-empty string",
    ),
    (
        {"resources": {"bus": {"type": "test", "extra": 1}}},
        "unknown fields",
    ),
    (
        {"resources": {"bus": {"type": "test", "config": []}}},
        "config must be a mapping",
    ),
    ({"adapters": {}}, "adapters must be a list"),
    ({"adapters": [{}]}, "name must be a non-empty string"),
    (
        {"adapters": [{"name": "a", "type": " "}]},
        "type must be a non-empty string",
    ),
    (
        {"adapters": [{"name": "a", "type": "test", "extra": 1}]},
        "unknown fields",
    ),
    (
        {"adapters": [{"name": "a", "type": "test"}, {"name": "a", "type": "test"}]},
        "duplicated",
    ),
    (
        {
            "resources": {"same": {"type": "bus"}},
            "adapters": [{"name": "same", "type": "adapter"}],
        },
        "duplicated",
    ),
]


@pytest.mark.parametrize(("raw", "fragment"), _INVALID_CONFIG_CASES)
def test_config_validates_structure_and_unique_names(raw: object, fragment: str) -> None:
    """Invalid shapes and duplicate config names fail with concrete fields."""
    with pytest.raises(ConfigurationError, match=fragment):
        parse_device_manager_config(cast(Any, raw))


def test_config_rejects_non_string_keys_bad_yaml_and_missing_file(tmp_path: Path) -> None:
    """Malformed mappings/files are rejected at the single config boundary."""
    with pytest.raises(ConfigurationError, match="keys must be strings"):
        parse_device_manager_config(cast(Any, {1: {}}))

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("resources: [", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="invalid YAML"):
        load_device_manager_config(bad_yaml)

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        load_device_manager_config(list_yaml)

    duplicate_yaml = tmp_path / "duplicate.yaml"
    duplicate_yaml.write_text(
        "resources:\n  bus: {type: first}\n  bus: {type: second}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="duplicate key 'bus'"):
        load_device_manager_config(duplicate_yaml)

    with pytest.raises(ConfigurationError, match="cannot read config file"):
        load_device_manager_config(tmp_path / "missing.yaml")


def test_resolve_plugin_success_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entry point resolution handles success, missing, duplicate, load, and type errors."""

    def target() -> object:
        return object()

    _install_entry_points(monkeypatch, {(RESOURCE_PLUGIN_GROUP, "ok"): [target]})
    assert resolve_plugin(RESOURCE_PLUGIN_GROUP, "ok", config_name="bus") is target

    with pytest.raises(PluginError, match="missing plugin") as missing:
        resolve_plugin(RESOURCE_PLUGIN_GROUP, "absent", config_name="bus")
    assert missing.value.config_name == "bus"
    assert missing.value.group == RESOURCE_PLUGIN_GROUP
    assert missing.value.plugin_name == "absent"

    _install_entry_points(monkeypatch, {(ADAPTER_PLUGIN_GROUP, "dup"): [target, target]})
    with pytest.raises(PluginError, match="is ambiguous"):
        resolve_plugin(ADAPTER_PLUGIN_GROUP, "dup", config_name="fleet_a")

    _install_entry_points(
        monkeypatch,
        {(ADAPTER_PLUGIN_GROUP, "broken"): [target]},
        load_errors={(ADAPTER_PLUGIN_GROUP, "broken"): ImportError("missing module")},
    )
    with pytest.raises(PluginError, match="failed to load plugin") as load_error:
        resolve_plugin(ADAPTER_PLUGIN_GROUP, "broken", config_name="fleet_a")
    assert isinstance(load_error.value.__cause__, ImportError)

    _install_entry_points(monkeypatch, {(ADAPTER_PLUGIN_GROUP, "object"): [object()]})
    with pytest.raises(PluginError, match="did not load as a callable"):
        resolve_plugin(ADAPTER_PLUGIN_GROUP, "object", config_name="fleet_a")


@pytest.mark.asyncio
async def test_shared_resources_lookup_close_order_and_idempotence() -> None:
    """SharedResources owns unique objects and closes sync/async resources once."""
    resources = SharedResources()
    with pytest.raises(ResourceNotFoundError) as missing:
        resources.get("bus")
    assert missing.value.resource_name == "bus"

    with pytest.raises(ValueError, match="non-empty string"):
        resources.register(" ", object())

    log: list[str] = []
    first = _CloseRecorder("first", log)
    async_second = _AsyncCloseRecorder("second", log)
    stateless = _NoCloseResource()
    resources.register("first", first)
    resources.register("second", async_second)
    resources.register("stateless", stateless)
    assert resources.names == ("first", "second", "stateless")
    assert resources.get("first") is first
    assert resources.get("second") is async_second
    assert resources.get("stateless") is stateless
    with pytest.raises(ResourceConflictError, match="already registered"):
        resources.register("first", object())

    await resources.close()
    assert resources.is_closed
    assert first.close_calls == 1
    assert async_second.close_calls == 1
    assert log == ["second", "first"]
    await resources.close()
    assert first.close_calls == 1
    assert async_second.close_calls == 1
    with pytest.raises(ResourceContainerClosedError):
        resources.get("first")
    with pytest.raises(ResourceContainerClosedError):
        resources.register("later", object())


@pytest.mark.asyncio
async def test_shared_resources_continue_after_close_exception() -> None:
    """One close failure does not skip remaining resources or repeat close."""
    resources = SharedResources()
    log: list[str] = []
    failing = _CloseRecorder("failing", log, fail=True)
    healthy = _CloseRecorder("healthy", log)
    resources.register("healthy", healthy)
    resources.register("failing", failing)

    with pytest.raises(ResourceCloseError) as close_error:
        await resources.close()
    assert [(name, type(exc)) for name, exc in close_error.value.errors] == [
        ("failing", RuntimeError)
    ]
    assert log == ["failing", "healthy"]
    assert healthy.close_calls == 1
    assert failing.close_calls == 1
    await resources.close()
    assert failing.close_calls == 1


def _d05_config(
    sink_a: list[str],
    sink_b: list[str],
    log: list[str],
) -> DeviceManagerConfig:
    return DeviceManagerConfig(
        resources=(
            ResourceConfig(name="bus", plugin="test_bus", settings={}),
            ResourceConfig(
                name="discovery",
                plugin="test_discovery",
                settings={"transport": "bus"},
            ),
        ),
        adapters=(
            AdapterConfig(
                name="fleet_a",
                plugin="test_adapter",
                settings={
                    "discovery": "discovery",
                    "transport": "bus",
                    "sink": sink_a,
                    "log": log,
                },
            ),
            AdapterConfig(
                name="fleet_b",
                plugin="test_adapter",
                settings={
                    "discovery": "discovery",
                    "transport": "bus",
                    "sink": sink_b,
                    "log": log,
                },
            ),
        ),
    )


def _d05_plugins(
    init_counts: dict[str, int],
    log: list[str],
) -> dict[tuple[str, str], list[object]]:
    def bus_factory(
        _config: SimpleNamespace,
        resources: ResourceProvider,
    ) -> _Bus:
        assert not hasattr(resources, "register")
        assert not hasattr(resources, "close")
        init_counts["bus"] = init_counts.get("bus", 0) + 1
        return _Bus(name="bus", log=log)

    def discovery_factory(
        config: SimpleNamespace,
        resources: ResourceProvider,
    ) -> _Discovery:
        init_counts["discovery"] = init_counts.get("discovery", 0) + 1
        settings = cast(_DiscoverySettings, config)
        transport = cast(_Bus, resources.get(settings.transport))
        return _Discovery(transport=transport, log=log)

    return {
        (RESOURCE_PLUGIN_GROUP, "test_bus"): [bus_factory],
        (RESOURCE_PLUGIN_GROUP, "test_discovery"): [discovery_factory],
        (ADAPTER_PLUGIN_GROUP, "test_adapter"): [_TestAdapter],
    }


@pytest.mark.asyncio
async def test_d05_shared_resources_initialize_once_and_subsets_isolate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D05: shared bus/discovery created once; unregistering one subscriber keeps the other."""
    init_counts: dict[str, int] = {}
    log: list[str] = []
    sink_a: list[str] = []
    sink_b: list[str] = []
    entries = _d05_plugins(init_counts, log)
    _install_entry_points(monkeypatch, entries)
    host = _RecordingHost()

    manager = await DeviceManager.start(
        _d05_config(sink_a, sink_b, log),
        host=host,
    )
    assert init_counts == {"bus": 1, "discovery": 1}
    assert len(manager.adapters) == 2
    assert manager.host is host
    assert manager.config.resources[0].name == "bus"
    assert len(manager.declarations.entries) == 1
    assert manager.declarations.entries[0].uid == ACTION_UID
    bus = cast(_Bus, manager.resources.get("bus"))
    discovery = cast(_Discovery, manager.resources.get("discovery"))
    adapter_a = cast(_TestAdapter, manager.adapters[0])
    adapter_b = cast(_TestAdapter, manager.adapters[1])
    assert adapter_a.transport is bus
    assert adapter_b.transport is bus
    assert adapter_a.discovery is discovery
    assert adapter_b.discovery is discovery
    assert host.created == []
    assert host.events == []

    bus.publish("first")
    assert discovery.decoded == ["first"]
    assert sink_a == ["first"]
    assert sink_b == ["first"]

    adapter_a.close()
    bus.publish("second")
    assert discovery.decoded == ["first", "second"]
    assert sink_a == ["first"]
    assert sink_b == ["first", "second"]

    await manager.close()
    assert manager.is_closed
    assert bus.closed
    assert discovery.closed
    assert bus.close_calls == 1
    assert discovery.close_calls == 1
    assert adapter_a.close_calls == 2
    assert adapter_b.close_calls == 1
    assert log[-4:] == [
        "close:adapter:fleet_a",
        "close:adapter:fleet_b",
        "close:discovery",
        "close:bus",
    ]
    await manager.close()
    assert bus.close_calls == 1
    assert adapter_b.close_calls == 1


@pytest.mark.asyncio
async def test_manager_async_context_manager_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The async context manager closes the same idempotent lifecycle."""
    init_counts: dict[str, int] = {}
    log: list[str] = []
    sink_a: list[str] = []
    sink_b: list[str] = []
    _install_entry_points(monkeypatch, _d05_plugins(init_counts, log))
    manager = await DeviceManager.start(
        _d05_config(sink_a, sink_b, log),
        host=_RecordingHost(),
    )
    async with manager as entered:
        assert entered is manager
        assert not manager.is_closed
    assert manager.is_closed
    assert log[-1] == "close:bus"


@pytest.mark.asyncio
async def test_d06_missing_plugin_reports_config_name_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D06: missing resource/Adapter plugin includes config name and closes created objects."""
    log: list[str] = []

    def bus_factory(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("bus", log)

    _install_entry_points(
        monkeypatch,
        {(RESOURCE_PLUGIN_GROUP, "test_bus"): [bus_factory]},
    )
    config = DeviceManagerConfig(
        resources=(
            ResourceConfig("bus", "test_bus", {}),
            ResourceConfig("missing", "absent", {}),
        ),
        adapters=(),
    )
    with pytest.raises(
        PluginError,
        match=r"config 'missing'.*missing plugin 'absent'",
    ) as error:
        await DeviceManager.start(config, host=_RecordingHost())
    assert error.value.config_name == "missing"
    assert log == ["bus"]

    log.clear()
    _install_entry_points(
        monkeypatch,
        _d05_plugins({}, log),
    )
    adapter_config = DeviceManagerConfig(
        resources=(
            ResourceConfig("bus", "test_bus", {}),
            ResourceConfig("discovery", "test_discovery", {"transport": "bus"}),
        ),
        adapters=(
            AdapterConfig(
                "fleet_a",
                "test_adapter",
                {
                    "discovery": "discovery",
                    "transport": "bus",
                    "sink": [],
                    "log": log,
                },
            ),
            AdapterConfig("fleet_missing", "absent", {}),
        ),
    )
    with pytest.raises(
        PluginError,
        match=r"config 'fleet_missing'.*missing plugin 'absent'",
    ) as adapter_error:
        await DeviceManager.start(adapter_config, host=_RecordingHost())
    assert adapter_error.value.group == ADAPTER_PLUGIN_GROUP
    assert log == [
        "close:adapter:fleet_a",
        "close:discovery",
        "close:bus",
    ]


@pytest.mark.asyncio
async def test_d06_forward_resource_reference_fails_before_later_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D06: a resource referencing a later name fails with both names and no leak."""
    log: list[str] = []

    def earlier_factory(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("earlier", log)

    def forward_factory(
        config: SimpleNamespace,
        resources: ResourceProvider,
    ) -> object:
        settings = cast(_DiscoverySettings, config)
        return resources.get(settings.transport)

    def bus_factory(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        raise AssertionError("later bus must not be constructed")

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "earlier"): [earlier_factory],
            (RESOURCE_PLUGIN_GROUP, "forward"): [forward_factory],
            (RESOURCE_PLUGIN_GROUP, "bus"): [bus_factory],
        },
    )
    config = DeviceManagerConfig(
        resources=(
            ResourceConfig("earlier", "earlier", {}),
            ResourceConfig("discovery", "forward", {"transport": "bus"}),
            ResourceConfig("bus", "bus", {}),
        ),
        adapters=(),
    )
    with pytest.raises(
        StartupError,
        match=r"resource 'discovery'.*shared resource 'bus' is not available",
    ) as error:
        await DeviceManager.start(config, host=_RecordingHost())
    assert error.value.config_name == "discovery"
    assert isinstance(error.value.__cause__, ResourceNotFoundError)
    assert log == ["earlier"]


@pytest.mark.asyncio
async def test_d06_constructor_failures_roll_back_in_reverse_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D06: resource and Adapter constructor failures close every prior object once."""
    log: list[str] = []

    def good_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("good_resource", log)

    def broken_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> object:
        raise RuntimeError("resource boom")

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "good"): [good_resource],
            (RESOURCE_PLUGIN_GROUP, "broken"): [broken_resource],
        },
    )
    resource_config = DeviceManagerConfig(
        resources=(
            ResourceConfig("good", "good", {}),
            ResourceConfig("broken", "broken", {}),
        ),
        adapters=(),
    )
    with pytest.raises(
        StartupError,
        match=r"resource 'broken'.*resource boom",
    ) as resource_error:
        await DeviceManager.start(resource_config, host=_RecordingHost())
    assert resource_error.value.config_name == "broken"
    assert log == ["good_resource"]

    log.clear()
    init_counts: dict[str, int] = {}
    entries = _d05_plugins(init_counts, log)

    def broken_adapter(
        _context: AdapterContext,
        _config: SimpleNamespace,
    ) -> object:
        raise RuntimeError("adapter boom")

    entries[(ADAPTER_PLUGIN_GROUP, "broken_adapter")] = [broken_adapter]
    _install_entry_points(monkeypatch, entries)
    adapter_config = _d05_config([], [], log)
    adapter_config = DeviceManagerConfig(
        resources=adapter_config.resources,
        adapters=(
            adapter_config.adapters[0],
            AdapterConfig("fleet_broken", "broken_adapter", {}),
        ),
    )
    with pytest.raises(
        StartupError,
        match=r"Adapter 'fleet_broken'.*adapter boom",
    ) as adapter_error:
        await DeviceManager.start(adapter_config, host=_RecordingHost())
    assert adapter_error.value.config_name == "fleet_broken"
    assert log == [
        "close:adapter:fleet_a",
        "close:discovery",
        "close:bus",
    ]


@pytest.mark.asyncio
async def test_async_factories_and_wrong_adapter_results_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factories are synchronous and Adapter entry points must return DeviceAdapter."""

    class CustomAwaitable:
        def __await__(self) -> object:
            raise AssertionError("must not be awaited")

    async def async_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> object:
        return object()

    def awaitable_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> object:
        return CustomAwaitable()

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "async"): [async_resource],
            (RESOURCE_PLUGIN_GROUP, "awaitable"): [awaitable_resource],
        },
    )
    config = DeviceManagerConfig(
        resources=(ResourceConfig("bus", "async", {}),),
        adapters=(),
    )
    with pytest.raises(StartupError, match="must be synchronous"):
        await DeviceManager.start(config, host=_RecordingHost())
    awaitable_config = DeviceManagerConfig(
        resources=(ResourceConfig("bus", "awaitable", {}),),
        adapters=(),
    )
    with pytest.raises(StartupError, match="must be synchronous"):
        await DeviceManager.start(awaitable_config, host=_RecordingHost())

    def wrong_adapter(
        _context: AdapterContext,
        _config: SimpleNamespace,
    ) -> object:
        return object()

    _install_entry_points(
        monkeypatch,
        {(ADAPTER_PLUGIN_GROUP, "wrong"): [wrong_adapter]},
    )
    wrong_config = DeviceManagerConfig(
        resources=(),
        adapters=(AdapterConfig("fleet_a", "wrong", {}),),
    )
    with pytest.raises(StartupError, match="must return a DeviceAdapter"):
        await DeviceManager.start(wrong_config, host=_RecordingHost())


@pytest.mark.asyncio
async def test_adapter_config_name_mismatch_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adapter identity must match the configured config name."""

    def wrong_name_adapter(
        context: AdapterContext,
        _config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        class WrongNameAdapter(DeviceAdapter[SimpleNamespace]):
            @property
            def config_name(self) -> str:
                return "different_name"

        return WrongNameAdapter(context, SimpleNamespace())

    _install_entry_points(
        monkeypatch,
        {(ADAPTER_PLUGIN_GROUP, "wrong_name"): [wrong_name_adapter]},
    )
    config = DeviceManagerConfig(
        resources=(),
        adapters=(AdapterConfig("fleet_a", "wrong_name", {}),),
    )
    with pytest.raises(StartupError, match=r"config_name .* does not match"):
        await DeviceManager.start(config, host=_RecordingHost())


@pytest.mark.asyncio
async def test_empty_manager_and_adapter_without_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty configs are valid, and Adapters without close are simply skipped."""
    manager = await DeviceManager.start(
        DeviceManagerConfig(resources=(), adapters=()),
        host=_RecordingHost(),
    )
    assert manager.adapters == ()
    assert manager.resources.names == ()
    await manager.close()
    assert manager.is_closed

    class NoCloseAdapter(DeviceAdapter[SimpleNamespace]):
        pass

    def adapter_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        return NoCloseAdapter(context, config)

    _install_entry_points(
        monkeypatch,
        {(ADAPTER_PLUGIN_GROUP, "no_close"): [adapter_factory]},
    )
    manager = await DeviceManager.start(
        DeviceManagerConfig(
            resources=(),
            adapters=(AdapterConfig("fleet_a", "no_close", {}),),
        ),
        host=_RecordingHost(),
    )
    await manager.close()
    assert manager.is_closed


@pytest.mark.asyncio
async def test_close_continues_after_adapter_and_resource_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manager close attempts every object and reports all failures together."""
    log: list[str] = []

    def good_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("resource_ok", log)

    def bad_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("resource_bad", log, fail=True)

    class FailingAdapter(DeviceAdapter[SimpleNamespace]):
        def close(self) -> None:
            log.append("close:adapter_bad")
            raise RuntimeError("adapter close failed")

    class GoodAdapter(DeviceAdapter[SimpleNamespace]):
        async def close(self) -> None:
            log.append("close:adapter_ok")

    def adapter_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        if context.config_name == "fleet_bad":
            return FailingAdapter(context, config)
        return GoodAdapter(context, config)

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "good"): [good_resource],
            (RESOURCE_PLUGIN_GROUP, "bad"): [bad_resource],
            (ADAPTER_PLUGIN_GROUP, "test_adapter"): [adapter_factory],
        },
    )
    config = DeviceManagerConfig(
        resources=(
            ResourceConfig("resource_ok", "good", {}),
            ResourceConfig("resource_bad", "bad", {}),
        ),
        adapters=(
            AdapterConfig("fleet_ok", "test_adapter", {}),
            AdapterConfig("fleet_bad", "test_adapter", {}),
        ),
    )
    manager = await DeviceManager.start(config, host=_RecordingHost())
    with pytest.raises(DeviceManagerCloseError) as error:
        await manager.close()
    assert {(name, type(exc)) for name, exc in error.value.errors} == {
        ("fleet_bad", RuntimeError),
        ("resource_bad", RuntimeError),
    }
    assert log == [
        "close:adapter_bad",
        "close:adapter_ok",
        "resource_bad",
        "resource_ok",
    ]
    await manager.close()
    assert log.count("close:adapter_bad") == 1


@pytest.mark.asyncio
async def test_startup_cleanup_failure_is_added_to_primary_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup failure during rollback is retained with the startup failure."""
    log: list[str] = []

    def failing_close_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("resource_good", log, fail=True)

    def broken_resource(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> object:
        raise RuntimeError("broken resource")

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "good"): [failing_close_resource],
            (RESOURCE_PLUGIN_GROUP, "broken"): [broken_resource],
        },
    )
    config = DeviceManagerConfig(
        resources=(
            ResourceConfig("resource_good", "good", {}),
            ResourceConfig("resource_broken", "broken", {}),
        ),
        adapters=(),
    )
    with pytest.raises(StartupError, match="cleanup failed") as error:
        await DeviceManager.start(config, host=_RecordingHost())
    assert error.value.config_name == "resource_broken"
    assert [name for name, _ in error.value.cleanup_errors] == ["resource_good"]


@pytest.mark.asyncio
async def test_adapter_start_hooks_support_sync_and_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All Adapter declarations are collected before sync/async start hooks run."""
    events: list[str] = []

    class SyncStartedAdapter(DeviceAdapter[SimpleNamespace]):
        def start(self) -> None:
            events.append("sync-start")

    class AsyncStartedAdapter(DeviceAdapter[SimpleNamespace]):
        async def start(self) -> None:
            events.append("async-start")

    created: list[DeviceAdapter[SimpleNamespace]] = []

    def sync_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        adapter = SyncStartedAdapter(context, config)
        events.append("sync-constructed")
        created.append(adapter)
        return adapter

    def async_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        adapter = AsyncStartedAdapter(context, config)
        events.append("async-constructed")
        created.append(adapter)
        return adapter

    _install_entry_points(
        monkeypatch,
        {
            (ADAPTER_PLUGIN_GROUP, "sync"): [sync_factory],
            (ADAPTER_PLUGIN_GROUP, "async"): [async_factory],
        },
    )

    async def startup_hook(
        declarations: Any,
        adapters: tuple[DeviceAdapter[Any], ...],
    ) -> None:
        events.append(f"hook:{len(declarations.entries)}:{len(adapters)}")

    manager = await DeviceManager.start(
        DeviceManagerConfig(
            resources=(),
            adapters=(
                AdapterConfig("fleet_a", "sync", {}),
                AdapterConfig("fleet_b", "async", {}),
            ),
        ),
        host=_RecordingHost(),
        startup_hook=startup_hook,
    )
    assert events == [
        "sync-constructed",
        "async-constructed",
        "hook:0:2",
        "sync-start",
        "async-start",
    ]
    assert len(created) == 2
    await manager.close()


@pytest.mark.asyncio
async def test_partial_cleanup_methods_are_ordered_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime can stop Adapters, close Node, then release resources exactly once."""
    log: list[str] = []

    def resource_factory(
        _config: SimpleNamespace,
        _resources: ResourceProvider,
    ) -> _CloseRecorder:
        return _CloseRecorder("resource", log)

    class CleanAdapter(DeviceAdapter[SimpleNamespace]):
        def close(self) -> None:
            log.append("adapter")

    def adapter_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        return CleanAdapter(context, config)

    _install_entry_points(
        monkeypatch,
        {
            (RESOURCE_PLUGIN_GROUP, "resource"): [resource_factory],
            (ADAPTER_PLUGIN_GROUP, "adapter"): [adapter_factory],
        },
    )
    manager = await DeviceManager.start(
        DeviceManagerConfig(
            resources=(ResourceConfig("resource", "resource", {}),),
            adapters=(AdapterConfig("fleet_a", "adapter", {}),),
        ),
        host=_RecordingHost(),
    )
    await manager.stop_adapters()
    await manager.stop_adapters()
    assert log == ["adapter"]
    assert manager.is_closed
    assert manager.resources.get("resource") is not None

    log.append("node")
    await manager.close_resources()
    await manager.close_resources()
    await manager.close()
    assert log == ["adapter", "node", "resource"]


@pytest.mark.asyncio
async def test_adapter_start_failure_rolls_back_started_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start failure reports the Adapter name and closes already-started objects."""
    log: list[str] = []

    class StartedAdapter(DeviceAdapter[SimpleNamespace]):
        def start(self) -> None:
            log.append("started")

        def close(self) -> None:
            log.append("closed")

    class FailingStartAdapter(DeviceAdapter[SimpleNamespace]):
        async def start(self) -> None:
            raise RuntimeError("start boom")

    def started_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        return StartedAdapter(context, config)

    def failing_factory(
        context: AdapterContext,
        config: SimpleNamespace,
    ) -> DeviceAdapter[SimpleNamespace]:
        return FailingStartAdapter(context, config)

    _install_entry_points(
        monkeypatch,
        {
            (ADAPTER_PLUGIN_GROUP, "started"): [started_factory],
            (ADAPTER_PLUGIN_GROUP, "failing"): [failing_factory],
        },
    )
    config = DeviceManagerConfig(
        resources=(),
        adapters=(
            AdapterConfig("fleet_a", "started", {}),
            AdapterConfig("fleet_b", "failing", {}),
        ),
    )
    with pytest.raises(StartupError, match=r"Adapter 'fleet_b'.*failed to start") as error:
        await DeviceManager.start(config, host=_RecordingHost())
    assert error.value.config_name == "fleet_b"
    assert log == ["started", "closed"]
