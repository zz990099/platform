#!/usr/bin/env python3
"""Verify real behavior-tree plugins in isolated wheel and sdist environments."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import zipfile
from dataclasses import dataclass
from email.parser import Parser
from email.policy import compat32
from pathlib import Path
from typing import Literal, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_behavior_tree_delivery import collect_artifact  # noqa: E402
from scripts.check_contract_install import (  # noqa: E402
    EXPECTED_VERSION,
    FORBIDDEN_ARCHIVE_SUFFIXES,
    Artifact,
    archive_members,
    build_distributions,
    build_wheel_from_sdist,
    clean_environment,
    create_venv,
    find_one,
    git_source_identity,
    install_files,
    require_installed_workspace,
    require_int,
    require_list,
    require_mapping,
    require_pip_check,
    require_str,
    require_success,
    run,
    run_json_program,
    sha256_file,
    temporary_workspace,
    uninstall_distributions,
)

FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "bt_plugins"
BEHAVIOR_TREE_DISTRIBUTION = "command-platform-behavior-tree"
SDK_DISTRIBUTION = "command-platform-sdk"
COMMON_CONTRACTS_DISTRIBUTION = "command-platform-common-contracts"
DEVICE_CONTRACTS_DISTRIBUTION = "command-platform-device-contracts"
DEVICE_PLUGIN_DISTRIBUTION = "command-platform-device-bt-nodes"
DEVICE_PLUGIN_MODULE = "command_platform_device_bt_nodes"
RESOURCE_CONTRACTS_DISTRIBUTION = "command-platform-resource-contracts"
RESOURCE_PLUGIN_DISTRIBUTION = "command-platform-resource-bt-nodes"
RESOURCE_PLUGIN_MODULE = "command_platform_resource_bt_nodes"


@dataclass(frozen=True, slots=True)
class FixtureSpec:
    name: str
    distribution: str
    module: str
    entry_name: str
    entry_value: str


GOOD = FixtureSpec(
    "example_good",
    "command-platform-example-bt-plugin",
    "example_bt_plugin",
    "example_nodes",
    "example_bt_plugin:register_nodes",
)
BROKEN_IMPORT = FixtureSpec(
    "example_broken",
    "command-platform-example-broken-bt-plugin",
    "example_broken_bt_plugin",
    "broken_nodes",
    "example_broken_bt_plugin:register_nodes",
)
BROKEN_REGISTRATION = FixtureSpec(
    "example_registration_broken",
    "command-platform-example-registration-broken-bt-plugin",
    "example_registration_broken_bt_plugin",
    "registration_broken_nodes",
    "example_registration_broken_bt_plugin:register_nodes",
)
NODE_CONFLICT = FixtureSpec(
    "example_node_conflict",
    "command-platform-example-node-conflict-bt-plugin",
    "example_node_conflict_bt_plugin",
    "conflict_nodes",
    "example_node_conflict_bt_plugin:register_nodes",
)
DUPLICATE_ENTRY = FixtureSpec(
    "example_duplicate_entry",
    "command-platform-example-duplicate-entry-bt-plugin",
    "example_duplicate_entry_bt_plugin",
    "example_nodes",
    "example_duplicate_entry_bt_plugin:register_nodes",
)
FIXTURES = (GOOD, BROKEN_IMPORT, BROKEN_REGISTRATION, NODE_CONFLICT, DUPLICATE_ENTRY)
DEVICE_PLUGIN = FixtureSpec(
    "device_plugin",
    DEVICE_PLUGIN_DISTRIBUTION,
    DEVICE_PLUGIN_MODULE,
    "device",
    f"{DEVICE_PLUGIN_MODULE}:register_nodes",
)
RESOURCE_PLUGIN = FixtureSpec(
    "resource_plugin",
    RESOURCE_PLUGIN_DISTRIBUTION,
    RESOURCE_PLUGIN_MODULE,
    "resource",
    f"{RESOURCE_PLUGIN_MODULE}:register_nodes",
)

PLUGIN_PROBE = r"""
import asyncio
import json
import platform
import sys
import tempfile
import uuid
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import google.protobuf
import py_trees
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

import command_platform_behavior_tree as behavior_tree
import command_platform_sdk
from command_platform_behavior_tree import (
    BT_NODE_PLUGIN_GROUP,
    BtActionServer,
    CompletionDisposition,
    ExecutionContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
)
from command_platform_sdk import ActionSpec, Node
from command_platform_sdk.platform.contract.v1 import action_pb2, options_pb2

MODE = sys.argv[1]
CONTROL_NODES = {
    "Sequence",
    "Fallback",
    "IfThenElse",
    "ParallelAll",
    "ParallelAny",
    "RecoveryNode",
    "Inverter",
}
ACTION_TYPES = None


def site_relative(path):
    parts = Path(path).resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


def entry_points():
    entries = metadata.entry_points(group=BT_NODE_PLUGIN_GROUP)
    return [
        {
            "name": entry.name,
            "value": entry.value,
            "distribution": entry.dist.name if entry.dist is not None else "",
        }
        for entry in sorted(entries, key=lambda item: (item.name, item.value))
    ]


def action_types():
    global ACTION_TYPES
    if ACTION_TYPES is not None:
        return ACTION_TYPES
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "plugin_delivery_v1.proto"
    file_proto.package = "plugin.delivery.v1"
    file_proto.syntax = "proto3"
    file_proto.dependency.append(options_pb2.DESCRIPTOR.name)
    for name, field_name in (
        ("Goal", "token"),
        ("Feedback", "seen"),
        ("Result", "answer"),
    ):
        message_proto = file_proto.message_type.add()
        message_proto.name = name
        field = message_proto.field.add()
        field.name = field_name
        field.number = 1
        field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        field.type = descriptor_pb2.FieldDescriptorProto.TYPE_INT32
    service = file_proto.service.add()
    service.name = "PluginDelivery"
    method = service.method.add()
    method.name = "Run"
    method.input_type = ".plugin.delivery.v1.Goal"
    method.output_type = ".plugin.delivery.v1.Result"
    method_options = descriptor_pb2.MethodOptions()
    method_options.Extensions[options_pb2.action].feedback_type = (
        ".plugin.delivery.v1.Feedback"
    )
    method.options.CopyFrom(method_options)
    pool = descriptor_pool.Default()
    pool.AddSerializedFile(file_proto.SerializeToString())
    goal_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("plugin.delivery.v1.Goal")
    )
    feedback_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("plugin.delivery.v1.Feedback")
    )
    result_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("plugin.delivery.v1.Result")
    )
    service_type = pool.FindServiceByName("plugin.delivery.v1.PluginDelivery")
    spec = ActionSpec(
        service_type.methods_by_name["Run"],
        goal_type,
        feedback_type,
        result_type,
    )
    ACTION_TYPES = (spec, goal_type, result_type)
    return ACTION_TYPES


class FakePublisher:
    def __init__(self, uid):
        self.uid = uid
        self.payloads = []

    def put(self, payload):
        self.payloads.append(bytes(payload))

    def undeclare(self):
        return None


class FakeQueryable:
    def undeclare(self):
        return None


class FakeSession:
    def __init__(self):
        self.publishers = []
        self.queryables = []

    def is_closed(self):
        return False

    def declare_publisher(self, uid):
        publisher = FakePublisher(uid)
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(self, _uid, _handler, *, complete=False):
        assert complete
        queryable = FakeQueryable()
        self.queryables.append(queryable)
        return queryable


def async_callbacks(xml_path=None, *, result_type=None):
    async def on_goal(execution, goal):
        execution.blackboard.set("token", goal.token)
        if xml_path is not None:
            await execution.load_behavior_tree(xml_path)

    async def on_completion(execution, disposition):
        if result_type is None or disposition is not CompletionDisposition.SUCCEEDED:
            return None
        return result_type(answer=execution.blackboard.get("answer"))

    return on_goal, on_completion


async def write_xml(directory, name, value):
    path = Path(directory) / name
    path.write_text(
        '<BehaviorTrees version="1" main="Main">'
        '<BehaviorTree id="Main">'
        f'<ExampleEcho value="{value}" result="{{answer}}"/>'
        "</BehaviorTree>"
        "</BehaviorTrees>",
        encoding="utf-8",
    )
    return path


async def run_primary_servers():
    spec, goal_type, result_type = action_types()
    with tempfile.TemporaryDirectory() as directory:
        first_xml = await write_xml(directory, "first.xml", 41)
        second_xml = await write_xml(directory, "second.xml", 99)

        async def run_one(name, xml_path, token):
            session = FakeSession()
            async with Node(name, session) as node:
                on_goal, on_completion = async_callbacks(xml_path, result_type=result_type)
                server = BtActionServer(
                    node,
                    spec,
                    f"plugin/{name}",
                    on_goal,
                    on_completion,
                    tick_period_ms=1,
                )
                goal_id = uuid.uuid4()
                async with server:
                    reply = server.submit_goal(goal_id, goal_type(token=token))
                    assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
                    result = await asyncio.wait_for(
                        server.wait_for_result(goal_id),
                        timeout=5.0,
                    )
                assert result is not None
                assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
                assert result.HasField("result")
                decoded = result_type.FromString(result.result)
                return decoded.answer

        answers = list(
            await asyncio.gather(
            run_one("first", first_xml, 11),
            run_one("second", second_xml, 22),
            )
        )
    return answers


async def run_event_xml():
    import example_bt_plugin

    spec, goal_type, result_type = action_types()
    with tempfile.TemporaryDirectory() as directory:
        xml_path = Path(directory) / "event.xml"
        xml_path.write_text(
            '<BehaviorTrees version="1" main="Main">'
            '<BehaviorTree id="Main">'
            "<Sequence>"
            '<ExampleEcho value="41" result="{answer}"/>'
            '<ExamplePublishMockEvent source_id="plugin" '
            'value="1.5" sequence="7"/>'
            "</Sequence>"
            "</BehaviorTree>"
            "</BehaviorTrees>",
            encoding="utf-8",
        )
        session = FakeSession()
        async with Node("event-server", session) as node:
            on_goal, on_completion = async_callbacks(xml_path, result_type=result_type)
            server = BtActionServer(
                node,
                spec,
                "plugin/event-server",
                on_goal,
                on_completion,
                tick_period_ms=1,
            )
            goal_id = uuid.uuid4()
            async with server:
                reply = server.submit_goal(goal_id, goal_type(token=23))
                assert reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED
                result = await asyncio.wait_for(
                    server.wait_for_result(goal_id),
                    timeout=5.0,
                )
            assert result is not None
            assert result.status == action_pb2.GOAL_STATUS_SUCCEEDED
            assert result.HasField("result")
            assert result_type.FromString(result.result).answer == 42
        event_publishers = [
            item
            for item in session.publishers
            if item.uid == example_bt_plugin.MOCK_EVENT_UID
        ]
        assert len(event_publishers) == 1
        publisher = event_publishers[0]
        assert len(publisher.payloads) == 1
        event = example_bt_plugin.MockEvent.FromString(publisher.payloads[0])
        assert event.source_id == "plugin"
        assert event.value == 1.5
        assert event.sequence == 7
        return {
            "publisher_count": len(event_publishers),
            "sequence": event.sequence,
            "source_id": event.source_id,
            "uid": example_bt_plugin.MOCK_EVENT_UID,
            "value": event.value,
        }


async def inspect_server_node_ids(*, bt_plugins=None, local_registry=None, token="inspect"):
    spec, goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    async with Node(token, session) as node:
        server = BtActionServer(
            node,
            spec,
            f"plugin/{token}",
            on_goal,
            on_completion,
            node_registry=local_registry,
            bt_plugins=bt_plugins,
        )
        node_ids = set(server.node_registry.node_ids)
        async with server:
            pass
    return node_ids


async def inspect_empty_uninstalled_server():
    spec, _goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    with tempfile.TemporaryDirectory() as directory:
        xml_path = await write_xml(directory, "missing-plugin.xml", 1)
        async with Node("uninstalled", session) as node:
            server = BtActionServer(
                node,
                spec,
                "plugin/uninstalled",
                on_goal,
                on_completion,
            )
            async with server:
                assert "ExampleEcho" not in server.node_registry.node_ids
                execution = ExecutionContext(
                    goal_id=uuid.uuid4(),
                    loop=asyncio.get_running_loop(),
                    node_registry=server.node_registry,
                )
                try:
                    await execution.load_behavior_tree(xml_path)
                except behavior_tree.BehaviorTreeXmlStructureError as exc:
                    assert "ExampleEcho" in str(exc)
                else:
                    raise AssertionError("uninstalled plugin node was recognized")


def assert_site_relative(origin):
    assert origin.startswith("site-packages/"), origin


def base_summary(checks, origins):
    for origin in origins.values():
        assert_site_relative(origin)
    return {
        "mode": MODE,
        "python_version": platform.python_version(),
        "entry_points": entry_points(),
        "module_origins": origins,
        "checks": checks,
    }


def verify_installed_versions():
    assert metadata.version("command-platform-behavior-tree") == "0.1.0"
    assert metadata.version("command-platform-sdk") == "0.1.0"
    assert metadata.version("protobuf") == "7.37.1"
    assert metadata.version("py_trees") == "2.3.0"
    assert metadata.version("command-platform-example-bt-plugin") == "0.1.0"


def check_isolation():
    for forbidden in (
        "device_manager",
        "device_devkit",
        "mock_adapter",
        "resource_manager",
        "task_control",
        "task_devkit",
        "builtin_tasks",
        "web_gateway",
        "inspection_server",
        "command_platform_action_utils",
        "command_platform_runtime",
        "command_platform_spatial",
    ):
        assert find_spec(forbidden) is None, forbidden


async def run_good():
    verify_installed_versions()
    check_isolation()
    entries = entry_points()
    assert entries == [
        {
            "name": "example_nodes",
            "value": "example_bt_plugin:register_nodes",
            "distribution": "command-platform-example-bt-plugin",
        }
    ], entries

    import example_bt_plugin

    assert example_bt_plugin.registration_count == 0
    assert example_bt_plugin.instantiation_count == 0
    default_registry = behavior_tree.assemble_node_registry()
    assert {
        "ExampleEcho",
        "ExampleSucceed",
        "ExamplePublishMockEvent",
    } <= default_registry.node_ids
    assert example_bt_plugin.registration_count == 1
    assert example_bt_plugin.instantiation_count == 0
    filtered_registry = behavior_tree.assemble_node_registry(
        bt_plugins=["example_nodes"]
    )
    assert filtered_registry.frozen
    assert filtered_registry is not default_registry
    assert example_bt_plugin.registration_count == 2

    local = NodeRegistry()

    def host_factory(build):
        return py_trees.behaviours.Success(name=build.spec.node_id)

    local.register(
        NodeSpec("HostOnly", NodeCategory.ACTION, host_factory),
        source="host-test",
    )
    local_registry = behavior_tree.assemble_node_registry(
        local_registry=local,
        bt_plugins=[],
    )
    assert local_registry.node_ids == CONTROL_NODES | {"HostOnly"}
    assert not local.frozen
    assert example_bt_plugin.registration_count == 2

    answers = await run_primary_servers()
    assert answers == [42, 100], answers
    assert example_bt_plugin.instantiation_count == 2
    assert example_bt_plugin.registration_count == 4
    event_publish = await run_event_xml()
    assert example_bt_plugin.instantiation_count == 3
    assert example_bt_plugin.registration_count == 5

    filtered_ids = await inspect_server_node_ids(
        bt_plugins=["example_nodes"],
        token="filtered-server",
    )
    assert {
        "ExampleEcho",
        "ExampleSucceed",
        "ExamplePublishMockEvent",
    } <= filtered_ids
    assert example_bt_plugin.registration_count == 6
    empty_ids = await inspect_server_node_ids(
        bt_plugins=[],
        token="empty-server",
    )
    assert empty_ids == CONTROL_NODES
    local_server_ids = await inspect_server_node_ids(
        bt_plugins=[],
        local_registry=local,
        token="local-server",
    )
    assert local_server_ids == CONTROL_NODES | {"HostOnly"}
    assert example_bt_plugin.instantiation_count == 3
    assert example_bt_plugin.registration_count == 6

    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        "py_trees": site_relative(py_trees.__file__),
        "google.protobuf": site_relative(google.protobuf.__file__),
        "example_bt_plugin": site_relative(example_bt_plugin.__file__),
    }
    summary = base_summary(
        {
            "default_discovery": True,
            "filtered_selection": True,
            "empty_selection": True,
            "explicit_local_registration": True,
            "independent_servers": True,
            "lazy_registration_and_factories": True,
            "xml_execution": True,
            "dependency_isolation": True,
        },
        origins,
    )
    summary["servers"] = {
        "answers": answers,
        "registrations": example_bt_plugin.registration_count,
        "instantiations": example_bt_plugin.instantiation_count,
    }
    summary["event_publish"] = event_publish
    return summary


async def run_uninstalled():
    assert entry_points() == []
    await inspect_empty_uninstalled_server()
    return base_summary(
        {
            "entry_points_removed": True,
            "new_server_rejects_removed_node": True,
        },
        {
            "command_platform_behavior_tree": site_relative(
                behavior_tree.__file__
            ),
            "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        },
    )


async def run_broken_import():
    entries = entry_points()
    assert [item["name"] for item in entries] == ["broken_nodes"]
    registry = behavior_tree.assemble_node_registry(bt_plugins=[])
    assert registry.node_ids == CONTROL_NODES
    assert "example_broken_bt_plugin" not in sys.modules
    empty_ids = await inspect_server_node_ids(
        bt_plugins=[],
        token="broken-empty",
    )
    assert empty_ids == CONTROL_NODES
    assert "example_broken_bt_plugin" not in sys.modules
    try:
        behavior_tree.assemble_node_registry()
    except behavior_tree.PluginLoadError as exc:
        message = str(exc)
        assert "broken_nodes" in message
        assert "command-platform-example-broken-bt-plugin" in message
        assert "broken plugin module must never be imported" in message
    else:
        raise AssertionError("default discovery accepted broken import")
    try:
        behavior_tree.assemble_node_registry(bt_plugins=["missing"])
    except behavior_tree.PluginNotFoundError as exc:
        assert "missing" in str(exc)
        assert "broken_nodes" in str(exc)
    else:
        raise AssertionError("missing entry was accepted")
    spec, goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    async with Node("broken-startup", session) as node:
        try:
            BtActionServer(
                node,
                spec,
                "plugin/broken-startup",
                on_goal,
                on_completion,
            )
        except behavior_tree.PluginLoadError as exc:
            assert "broken_nodes" in str(exc)
        else:
            raise AssertionError("server accepted broken default plugin import")
    assert session.publishers == []
    assert session.queryables == []
    return base_summary(
        {
            "unselected_import_skipped": True,
            "default_import_failure_sourced": True,
            "missing_entry_rejected": True,
            "server_startup_atomic": True,
        },
        {
            "command_platform_behavior_tree": site_relative(
                behavior_tree.__file__
            ),
            "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        },
    )


async def run_registration_broken():
    entries = entry_points()
    assert [item["name"] for item in entries] == ["registration_broken_nodes"]
    try:
        behavior_tree.assemble_node_registry(
            bt_plugins=["registration_broken_nodes"]
        )
    except behavior_tree.PluginRegistrationError as exc:
        message = str(exc)
        assert "registration_broken_nodes" in message
        assert "command-platform-example-registration-broken-bt-plugin" in message
        assert "synthetic registration failure" in message
    else:
        raise AssertionError("registration failure was accepted")
    import example_registration_broken_bt_plugin

    assert example_registration_broken_bt_plugin.registration_count == 1
    empty_ids = await inspect_server_node_ids(
        bt_plugins=[],
        token="registration-empty",
    )
    assert empty_ids == CONTROL_NODES
    spec, _goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    async with Node("registration-startup", session) as node:
        try:
            BtActionServer(
                node,
                spec,
                "plugin/registration-startup",
                on_goal,
                on_completion,
                bt_plugins=["registration_broken_nodes"],
            )
        except behavior_tree.PluginRegistrationError:
            pass
        else:
            raise AssertionError("server accepted failing registration")
    assert example_registration_broken_bt_plugin.registration_count == 2
    assert session.publishers == []
    assert session.queryables == []
    summary = base_summary(
        {
            "registration_failure_sourced": True,
            "partial_registration_discarded": True,
            "empty_selection_isolated": True,
            "server_startup_atomic": True,
        },
        {
            "command_platform_behavior_tree": site_relative(
                behavior_tree.__file__
            ),
            "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        },
    )
    summary["registrations_before_server"] = 1
    summary["registrations_after_server"] = (
        example_registration_broken_bt_plugin.registration_count
    )
    return summary


async def run_node_conflict():
    entries = entry_points()
    assert sorted(item["name"] for item in entries) == [
        "conflict_nodes",
        "example_nodes",
    ]
    selected = behavior_tree.assemble_node_registry(bt_plugins=["example_nodes"])
    assert "ExampleEcho" in selected.node_ids
    assert "example_node_conflict_bt_plugin" not in sys.modules
    try:
        behavior_tree.assemble_node_registry(
            bt_plugins=["example_nodes", "conflict_nodes"]
        )
    except behavior_tree.PluginRegistrationError as exc:
        message = str(exc)
        assert "ExampleEcho" in message
        assert "command-platform-example-bt-plugin" in message
        assert "command-platform-example-node-conflict-bt-plugin" in message
    else:
        raise AssertionError("duplicate node registration was accepted")
    spec, _goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    async with Node("node-conflict", session) as node:
        try:
            BtActionServer(
                node,
                spec,
                "plugin/node-conflict",
                on_goal,
                on_completion,
                bt_plugins=["example_nodes", "conflict_nodes"],
            )
        except behavior_tree.PluginRegistrationError:
            pass
        else:
            raise AssertionError("server accepted duplicate node label")
    assert session.publishers == []
    assert session.queryables == []
    return base_summary(
        {
            "unselected_conflict_not_imported": True,
            "duplicate_node_rejected_sourced": True,
            "server_startup_atomic": True,
        },
        {
            "command_platform_behavior_tree": site_relative(
                behavior_tree.__file__
            ),
            "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        },
    )


async def run_duplicate_entry():
    entries = entry_points()
    assert [item["name"] for item in entries] == ["example_nodes", "example_nodes"]
    assert "example_bt_plugin" not in sys.modules
    assert "example_duplicate_entry_bt_plugin" not in sys.modules
    empty = behavior_tree.assemble_node_registry(bt_plugins=[])
    assert empty.node_ids == CONTROL_NODES
    assert "example_bt_plugin" not in sys.modules
    try:
        behavior_tree.assemble_node_registry(bt_plugins=["example_nodes"])
    except behavior_tree.PluginSelectionError as exc:
        message = str(exc)
        assert "duplicate" in message
        assert "command-platform-example-bt-plugin" in message
        assert "command-platform-example-duplicate-entry-bt-plugin" in message
    else:
        raise AssertionError("duplicate selected entry was accepted")
    spec, _goal_type, _result_type = action_types()
    on_goal, on_completion = async_callbacks()
    session = FakeSession()
    async with Node("entry-conflict", session) as node:
        try:
            BtActionServer(
                node,
                spec,
                "plugin/entry-conflict",
                on_goal,
                on_completion,
            )
        except behavior_tree.PluginSelectionError:
            pass
        else:
            raise AssertionError("server accepted duplicate entry name")
    assert session.publishers == []
    assert session.queryables == []
    assert "example_bt_plugin" not in sys.modules
    assert "example_duplicate_entry_bt_plugin" not in sys.modules
    return base_summary(
        {
            "duplicate_entry_rejected_before_import": True,
            "empty_selection_isolated": True,
            "server_startup_atomic": True,
        },
        {
            "command_platform_behavior_tree": site_relative(
                behavior_tree.__file__
            ),
            "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        },
    )


RUNNERS = {
    "good": run_good,
    "uninstalled": run_uninstalled,
    "broken_import": run_broken_import,
    "registration_broken": run_registration_broken,
    "node_conflict": run_node_conflict,
    "duplicate_entry": run_duplicate_entry,
}
print(json.dumps(asyncio.run(RUNNERS[MODE]()), sort_keys=True))
"""

RESOURCE_PLUGIN_PROBE = r"""
import json
import platform
import sys
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import command_platform_behavior_tree as behavior_tree
import command_platform_sdk
from command_platform.common.v1 import task_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1 import bindings as resource_bindings

MODE = sys.argv[1]
if MODE == "installed":
    import command_platform_resource_bt_nodes as resource_bt_nodes
else:
    resource_bt_nodes = None


def site_relative(path):
    parts = Path(path).resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


assert metadata.version("command-platform-behavior-tree") == "0.1.0"
assert metadata.version("command-platform-sdk") == "0.1.0"
assert metadata.version("command-platform-common-contracts") == "0.1.0"
assert metadata.version("command-platform-resource-contracts") == "0.1.0"
for forbidden in (
    "builtin_tasks",
    "command_platform.devices",
    "command_platform.examples",
    "command_platform.tasks",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "inspection_server",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "web_gateway",
):
    assert module_absent(forbidden), forbidden

entries = [
    {
        "name": entry.name,
        "value": entry.value,
        "distribution": entry.dist.name if entry.dist is not None else "",
    }
    for entry in sorted(
        metadata.entry_points(group=behavior_tree.BT_NODE_PLUGIN_GROUP),
        key=lambda item: (item.name, item.value),
    )
]

if MODE == "installed":
    assert metadata.version("command-platform-resource-bt-nodes") == "0.1.0"
    assert entries == [
        {
            "name": "resource",
            "value": "command_platform_resource_bt_nodes:register_nodes",
            "distribution": "command-platform-resource-bt-nodes",
        }
    ], entries
    assert resource_bt_nodes.__version__ == "0.1.0"
    registry = behavior_tree.assemble_node_registry()
    assert registry.frozen
    assert "WithResource" in registry.node_ids
    spec = registry.get_node_spec("WithResource")
    assert spec.category is behavior_tree.NodeCategory.DECORATOR
    assert (spec.min_children, spec.max_children) == (1, 1)
    assert [(port.name, port.value_type, port.direction) for port in spec.ports] == [
        ("header", task_pb2.TaskHeader, behavior_tree.PortDirection.IN),
        ("resource_id", str, behavior_tree.PortDirection.IN),
    ]
    assert spec.dependencies == (
        behavior_tree.NODE_RUNTIME_DEPENDENCY,
        resource_bt_nodes.RESOURCE_SITE_ID_DEPENDENCY,
    )
    empty_registry = behavior_tree.assemble_node_registry(bt_plugins=[])
    assert "WithResource" not in empty_registry.node_ids
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        "command_platform_resource_bt_nodes": site_relative(resource_bt_nodes.__file__),
        "task_pb2": site_relative(task_pb2.__file__),
        "resource_pb2": site_relative(resource_pb2.__file__),
        "resource_bindings": site_relative(resource_bindings.__file__),
    }
    checks = {
        "default_discovery": True,
        "explicit_empty_selection": True,
        "decorator_shape": True,
        "fixed_dependencies": True,
        "no_domain_core": True,
        "unreferenced_registration_only": True,
    }
else:
    assert MODE == "uninstalled"
    assert entries == [], entries
    assert "WithResource" not in behavior_tree.assemble_node_registry().node_ids
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
    }
    checks = {
        "entry_point_removed": True,
        "new_registry_rejects_removed_node": True,
    }

print(
    json.dumps(
        {
            "mode": MODE,
            "python_version": platform.python_version(),
            "entry_points": entries,
            "module_origins": origins,
            "checks": checks,
        },
        sort_keys=True,
    )
)
"""

DEVICE_PLUGIN_PROBE = r"""
import asyncio
import json
import platform
import sys
import tempfile
import uuid
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import command_platform_behavior_tree as behavior_tree
import command_platform_sdk
from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import device_pb2, navigation_pb2
from command_platform.devices.v1.bindings import (
    DEVICE_STATE_UID,
    GET_LIMITS_SPEC,
    GET_LIMITS_UID,
    NAVIGATE_SPEC,
    NAVIGATE_UID,
)

MODE = sys.argv[1]
if MODE == "installed":
    import command_platform_device_bt_nodes as device_bt_nodes
else:
    device_bt_nodes = None


def site_relative(path):
    parts = Path(path).resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


class FakePublisher:
    def __init__(self):
        self.payloads = []

    def put(self, payload):
        self.payloads.append(bytes(payload))

    def undeclare(self):
        return None


class FakeQueryable:
    def undeclare(self):
        return None


class FakeSession:
    def __init__(self):
        self.publishers = []
        self.queryables = []

    def is_closed(self):
        return False

    def declare_publisher(self, _uid):
        publisher = FakePublisher()
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(self, _uid, _handler, *, complete=False):
        assert complete
        queryable = FakeQueryable()
        self.queryables.append(queryable)
        return queryable


async def inspect_servers():
    async def one(name):
        session = FakeSession()

        async def on_goal(_execution, _goal):
            return None

        async def on_completion(_execution, _disposition):
            return None

        async with command_platform_sdk.Node(name, session) as node:
            server = behavior_tree.BtActionServer(
                node,
                NAVIGATE_SPEC,
                f"device-plugin/{name}",
                on_goal,
                on_completion,
            )
            node_ids = sorted(server.node_registry.node_ids)
            async with server:
                pass
        return node_ids

    return [await one("device-first"), await one("device-second")]


assert metadata.version("command-platform-behavior-tree") == "0.1.0"
assert metadata.version("command-platform-sdk") == "0.1.0"
assert metadata.version("command-platform-common-contracts") == "0.1.0"
assert metadata.version("command-platform-device-contracts") == "0.1.0"
for forbidden in (
    "builtin_tasks",
    "command_platform.examples",
    "command_platform.inspection",
    "command_platform.resources",
    "command_platform.tasks",
    "command_platform_action_utils",
    "command_platform_resource_bt_nodes",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "inspection_server",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "web_gateway",
):
    assert module_absent(forbidden), forbidden

entries = [
    {
        "name": entry.name,
        "value": entry.value,
        "distribution": entry.dist.name if entry.dist is not None else "",
    }
    for entry in sorted(
        metadata.entry_points(group=behavior_tree.BT_NODE_PLUGIN_GROUP),
        key=lambda item: (item.name, item.value),
    )
]

if MODE == "installed":
    assert metadata.version("command-platform-device-bt-nodes") == "0.1.0"
    assert entries == [
        {
            "name": "device",
            "value": "command_platform_device_bt_nodes:register_nodes",
            "distribution": "command-platform-device-bt-nodes",
        }
    ], entries
    assert device_bt_nodes.__version__ == "0.1.0"
    registry = behavior_tree.assemble_node_registry()
    assert {"Navigate", "GetLimits", "WaitDeviceState"} <= registry.node_ids
    navigate = registry.get_node_spec("Navigate")
    assert navigate.category is behavior_tree.NodeCategory.ACTION
    assert [(port.name, port.value_type) for port in navigate.ports] == [
        ("header", task_pb2.TaskHeader),
        ("device_id", str),
        ("target", geometry_pb2.Position),
        ("speed_mps", float),
        ("feedback", navigation_pb2.NavigateFeedback),
        ("result", navigation_pb2.NavigateResult),
    ]
    limits = registry.get_node_spec("GetLimits")
    assert limits.category is behavior_tree.NodeCategory.SERVICE
    assert [(port.name, port.value_type) for port in limits.ports] == [
        ("device_id", str),
        ("response", navigation_pb2.GetLimitsReply),
    ]
    wait = registry.get_node_spec("WaitDeviceState")
    assert wait.category is behavior_tree.NodeCategory.EVENT
    assert [(port.name, port.value_type) for port in wait.ports] == [
        ("device_id", str),
        ("wait_timeout_ms", int),
        ("message", device_pb2.DeviceState),
    ]
    assert {navigate.ports[0].value_type} == {task_pb2.TaskHeader}
    assert {limits.ports[1].value_type} == {navigation_pb2.GetLimitsReply}
    assert {wait.ports[2].value_type} == {device_pb2.DeviceState}
    assert "WithResource" not in registry.node_ids
    empty_registry = behavior_tree.assemble_node_registry(bt_plugins=[])
    assert not {"Navigate", "GetLimits", "WaitDeviceState"} & empty_registry.node_ids
    servers = asyncio.run(inspect_servers())
    for node_ids in servers:
        assert {"Navigate", "GetLimits", "WaitDeviceState"} <= set(node_ids)
        assert "WithResource" not in node_ids
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        "command_platform_device_bt_nodes": site_relative(device_bt_nodes.__file__),
        "task_pb2": site_relative(task_pb2.__file__),
        "device_pb2": site_relative(device_pb2.__file__),
        "navigation_pb2": site_relative(navigation_pb2.__file__),
    }
    checks = {
        "default_discovery": True,
        "explicit_empty_selection": True,
        "descriptor_shapes": True,
        "two_servers_default_discovery": True,
        "no_domain_core": True,
    }
else:
    assert MODE == "uninstalled"
    assert entries == [], entries
    empty_registry = behavior_tree.assemble_node_registry(bt_plugins=[])
    assert not {"Navigate", "GetLimits", "WaitDeviceState"} & empty_registry.node_ids

    async def rejects_removed_navigate_xml():
        registry = behavior_tree.assemble_node_registry(bt_plugins=[])
        with tempfile.TemporaryDirectory() as directory:
            xml_path = Path(directory) / "removed-navigate.xml"
            xml_path.write_text(
                '<BehaviorTrees version="1" main="Main">'
                '<BehaviorTree id="Main"><Navigate '
                'header="{@header}" device_id="{@device_id}" '
                'target="{@target}" speed_mps="1.0"/></BehaviorTree>'
                "</BehaviorTrees>",
                encoding="utf-8",
            )
            execution = behavior_tree.ExecutionContext(
                goal_id=uuid.uuid4(),
                loop=asyncio.get_running_loop(),
                node_registry=registry,
            )
            try:
                await execution.load_behavior_tree(xml_path)
            except behavior_tree.BehaviorTreeXmlStructureError as exc:
                assert "Navigate" in str(exc)
            else:
                raise AssertionError("removed Navigate tag was recognized")

    asyncio.run(rejects_removed_navigate_xml())
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
    }
    checks = {
        "entry_point_removed": True,
        "new_registry_rejects_removed_nodes": True,
    }

print(
    json.dumps(
        {
            "mode": MODE,
            "python_version": platform.python_version(),
            "entry_points": entries,
            "module_origins": origins,
            "checks": checks,
        },
        sort_keys=True,
    )
)
"""

COMBINED_PLUGIN_PROBE = r"""
import asyncio
import json
import platform
import sys
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path

import command_platform_behavior_tree as behavior_tree
import command_platform_sdk
import command_platform_device_bt_nodes as device_bt_nodes
import command_platform_resource_bt_nodes as resource_bt_nodes
from command_platform.devices.v1.bindings import NAVIGATE_SPEC

MODE = sys.argv[1]
if MODE == "installed":
    import example_bt_plugin
else:
    example_bt_plugin = None


def site_relative(path):
    parts = Path(path).resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


def module_absent(name):
    try:
        return find_spec(name) is None
    except ModuleNotFoundError:
        return True


class FakePublisher:
    def __init__(self):
        self.payloads = []

    def put(self, payload):
        self.payloads.append(bytes(payload))

    def undeclare(self):
        return None


class FakeQueryable:
    def undeclare(self):
        return None


class FakeSession:
    def __init__(self):
        self.publishers = []
        self.queryables = []

    def is_closed(self):
        return False

    def declare_publisher(self, _uid):
        publisher = FakePublisher()
        self.publishers.append(publisher)
        return publisher

    def declare_queryable(self, _uid, _handler, *, complete=False):
        assert complete
        queryable = FakeQueryable()
        self.queryables.append(queryable)
        return queryable


async def server_node_ids(name, *, bt_plugins=None):
    session = FakeSession()

    async def on_goal(_execution, _goal):
        return None

    async def on_completion(_execution, _disposition):
        return None

    async with command_platform_sdk.Node(name, session) as node:
        server = behavior_tree.BtActionServer(
            node,
            NAVIGATE_SPEC,
            f"combined/{name}",
            on_goal,
            on_completion,
            bt_plugins=bt_plugins,
        )
        node_ids = sorted(server.node_registry.node_ids)
        async with server:
            pass
    return node_ids


for forbidden in (
    "builtin_tasks",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "inspection_server",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "web_gateway",
):
    assert module_absent(forbidden), forbidden

entries = [
    {
        "name": entry.name,
        "value": entry.value,
        "distribution": entry.dist.name if entry.dist is not None else "",
    }
    for entry in sorted(
        metadata.entry_points(group=behavior_tree.BT_NODE_PLUGIN_GROUP),
        key=lambda item: (item.name, item.value),
    )
]
official_entries = [
    {
        "name": "device",
        "value": "command_platform_device_bt_nodes:register_nodes",
        "distribution": "command-platform-device-bt-nodes",
    },
    {
        "name": "resource",
        "value": "command_platform_resource_bt_nodes:register_nodes",
        "distribution": "command-platform-resource-bt-nodes",
    },
]
external_entry = {
    "name": "example_nodes",
    "value": "example_bt_plugin:register_nodes",
    "distribution": "command-platform-example-bt-plugin",
}
assert metadata.version("command-platform-device-bt-nodes") == "0.1.0"
assert metadata.version("command-platform-resource-bt-nodes") == "0.1.0"
assert device_bt_nodes.__version__ == "0.1.0"
assert resource_bt_nodes.__version__ == "0.1.0"

if MODE == "installed":
    assert metadata.version("command-platform-example-bt-plugin") == "0.1.0"
    assert example_bt_plugin.__version__ == "0.1.0"
    assert entries == sorted(
        [*official_entries, external_entry],
        key=lambda item: (item["name"], item["value"]),
    ), entries
    first = asyncio.run(server_node_ids("combined-first"))
    second = asyncio.run(server_node_ids("combined-second"))
    assert first == second
    assert {
        "Navigate",
        "GetLimits",
        "WaitDeviceState",
        "WithResource",
        "ExampleEcho",
        "ExampleSucceed",
        "ExamplePublishMockEvent",
    } <= set(first)
    assert example_bt_plugin.instantiation_count == 0
    device_only = asyncio.run(server_node_ids("combined-device", bt_plugins=["device"]))
    assert {"Navigate", "GetLimits", "WaitDeviceState"} <= set(device_only)
    assert "WithResource" not in device_only
    assert "ExampleEcho" not in device_only
    resource_only = asyncio.run(
        server_node_ids("combined-resource", bt_plugins=["resource"])
    )
    assert "WithResource" in resource_only
    assert "Navigate" not in resource_only
    assert "ExampleEcho" not in resource_only
    external_only = asyncio.run(
        server_node_ids("combined-example", bt_plugins=["example_nodes"])
    )
    assert {"ExampleEcho", "ExampleSucceed", "ExamplePublishMockEvent"} <= set(
        external_only
    )
    assert "Navigate" not in external_only
    assert "WithResource" not in external_only
    empty = asyncio.run(server_node_ids("combined-empty", bt_plugins=[]))
    assert empty == sorted(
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
    assert example_bt_plugin.instantiation_count == 0
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        "command_platform_device_bt_nodes": site_relative(device_bt_nodes.__file__),
        "command_platform_resource_bt_nodes": site_relative(resource_bt_nodes.__file__),
        "example_bt_plugin": site_relative(example_bt_plugin.__file__),
    }
    checks = {
        "two_servers_default_discovery": True,
        "official_plugin_selection": True,
        "external_plugin_selection": True,
        "empty_selection": True,
        "no_eager_factory_instantiation": True,
        "no_domain_core": True,
    }
else:
    assert MODE == "uninstalled"
    assert entries == official_entries, entries
    assert module_absent("example_bt_plugin")
    registry = behavior_tree.assemble_node_registry()
    assert {"Navigate", "GetLimits", "WaitDeviceState", "WithResource"} <= registry.node_ids
    assert not {"ExampleEcho", "ExampleSucceed", "ExamplePublishMockEvent"} & registry.node_ids
    origins = {
        "command_platform_behavior_tree": site_relative(behavior_tree.__file__),
        "command_platform_sdk": site_relative(command_platform_sdk.__file__),
        "command_platform_device_bt_nodes": site_relative(device_bt_nodes.__file__),
        "command_platform_resource_bt_nodes": site_relative(resource_bt_nodes.__file__),
    }
    checks = {
        "external_entry_removed": True,
        "official_plugins_remain_discoverable": True,
        "new_registry_rejects_removed_external_nodes": True,
    }

print(
    json.dumps(
        {
            "mode": MODE,
            "python_version": platform.python_version(),
            "entry_points": entries,
            "module_origins": origins,
            "checks": checks,
        },
        sort_keys=True,
    )
)
"""


def parse_args() -> argparse.Namespace:
    """Parse artifact, report, and clean-source options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Reuse an existing directory containing the workspace distributions",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized plugin delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def validate_plugin_archive(
    path: Path,
    *,
    spec: FixtureSpec,
    kind: Literal["wheel", "sdist"],
) -> None:
    """Require the plugin package and entry-point metadata in one fixture archive."""
    members = archive_members(path, kind)
    required = f"{spec.module}/__init__.py"
    present = (
        required in members
        if kind == "wheel"
        else any(member.endswith(f"/src/{required}") for member in members)
    )
    if not present:
        raise RuntimeError(f"{path.name} is missing required member {required}")
    for member in members:
        normalized = member.replace("\\", "/").lower()
        if normalized.endswith(FORBIDDEN_ARCHIVE_SUFFIXES) or Path(normalized).name in {
            ".env",
            "id_rsa",
        }:
            raise RuntimeError(f"{path.name} contains forbidden member {member}")
    if kind != "wheel":
        return
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            metadata_names = [
                name
                for name in names
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            ]
            entry_names = [
                name
                for name in names
                if name.count("/") == 1 and name.endswith(".dist-info/entry_points.txt")
            ]
            metadata_name = find_one(metadata_names, f"METADATA in {path.name}")
            entry_name = find_one(entry_names, f"entry_points.txt in {path.name}")
            metadata_text = archive.read(metadata_name).decode("utf-8")
            entry_text = archive.read(entry_name).decode("utf-8")
    except (OSError, KeyError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"cannot inspect {path.name} metadata: {exc}") from exc
    message = Parser(policy=compat32).parsestr(metadata_text)
    if message.get("Name") != spec.distribution:
        raise RuntimeError(f"{path.name} has unexpected Name metadata")
    if message.get("Version") != EXPECTED_VERSION:
        raise RuntimeError(f"{path.name} has unexpected Version metadata")
    expected_line = f"{spec.entry_name} = {spec.entry_value}"
    if expected_line not in entry_text.splitlines():
        raise RuntimeError(f"{path.name} is missing entry point {expected_line!r}")


def build_fixture(spec: FixtureSpec, temporary_root: Path) -> tuple[Path, Path]:
    """Copy one fixture outside the repository and build its wheel and sdist."""
    source = temporary_root / "fixture-sources" / spec.name
    out_dir = temporary_root / "fixture-dist" / spec.name
    shutil.copytree(FIXTURE_ROOT / spec.name, source)
    out_dir.mkdir(parents=True, exist_ok=True)
    result = run(
        [
            "uv",
            "build",
            "--python",
            sys.executable,
            "--wheel",
            "--sdist",
            "--out-dir",
            str(out_dir),
            str(source),
        ],
        cwd=temporary_root,
        env=clean_environment(),
    )
    require_success(result, f"build fixture {spec.name}")
    wheel = find_one(sorted(out_dir.glob("*.whl")), f"{spec.name} wheel")
    sdist = find_one(sorted(out_dir.glob("*.tar.gz")), f"{spec.name} sdist")
    validate_plugin_archive(wheel, spec=spec, kind="wheel")
    validate_plugin_archive(sdist, spec=spec, kind="sdist")
    return wheel, sdist


def validate_probe_summary(
    summary: dict[str, object],
    *,
    mode: str,
    expected_entries: list[tuple[str, str, str]],
) -> None:
    """Validate one isolated plugin probe before adding it to the report."""
    if require_str(summary.get("mode"), f"{mode} mode") != mode:
        raise RuntimeError(f"{mode} probe reported an unexpected mode")
    require_str(summary.get("python_version"), f"{mode} python_version")
    entries = require_list(summary.get("entry_points"), f"{mode} entry_points")
    actual_entries: list[tuple[str, str, str]] = []
    for index, raw_entry in enumerate(entries):
        entry = require_mapping(raw_entry, f"{mode} entry {index}")
        actual_entries.append(
            (
                require_str(entry.get("name"), f"{mode} entry {index} name"),
                require_str(entry.get("value"), f"{mode} entry {index} value"),
                require_str(
                    entry.get("distribution"),
                    f"{mode} entry {index} distribution",
                ),
            )
        )
    if sorted(actual_entries) != sorted(expected_entries):
        raise RuntimeError(
            f"{mode} entry points are {actual_entries!r}, expected {sorted(expected_entries)!r}"
        )
    origins = require_mapping(summary.get("module_origins"), f"{mode} module_origins")
    if not origins:
        raise RuntimeError(f"{mode} module_origins must not be empty")
    for name, raw_origin in origins.items():
        origin = require_str(raw_origin, f"{mode} module origin {name}")
        if not origin.startswith("site-packages/"):
            raise RuntimeError(f"{mode} module {name} did not import from site-packages")
    checks = require_mapping(summary.get("checks"), f"{mode} checks")
    if not checks:
        raise RuntimeError(f"{mode} checks must not be empty")
    for name, value in checks.items():
        if value is not True:
            raise RuntimeError(f"{mode} check {name!r} did not pass")
    if mode == "good":
        servers = require_mapping(summary.get("servers"), "good servers")
        answers = require_list(servers.get("answers"), "good server answers")
        if answers != [42, 100]:
            raise RuntimeError(f"good server answers are {answers!r}")
        if require_int(servers.get("registrations"), "good registrations") != 6:
            raise RuntimeError("good plugin registration count is not six")
        if require_int(servers.get("instantiations"), "good instantiations") != 3:
            raise RuntimeError("good plugin instantiation count is not three")
        event_publish = require_mapping(
            summary.get("event_publish"),
            "good event_publish",
        )
        if (
            event_publish.get("uid") != "test/bt-plugin/mock_event"
            or event_publish.get("source_id") != "plugin"
            or event_publish.get("value") != 1.5
            or event_publish.get("sequence") != 7
            or event_publish.get("publisher_count") != 1
        ):
            raise RuntimeError(f"good event publish evidence is {event_publish!r}")
    if mode == "registration_broken" and (
        require_int(
            summary.get("registrations_before_server"),
            "registrations_before_server",
        )
        != 1
        or require_int(
            summary.get("registrations_after_server"),
            "registrations_after_server",
        )
        != 2
    ):
        raise RuntimeError("broken registrar must run once per attempted assembly")


def run_probe(
    python: Path,
    *,
    mode: str,
    temporary_root: Path,
    expected_entries: list[tuple[str, str, str]],
) -> dict[str, object]:
    """Run one isolated Python probe and validate its public summary."""
    summary = run_json_program(
        python,
        PLUGIN_PROBE,
        cwd=temporary_root,
        label=f"{mode} plugin probe",
        arguments=(mode,),
    )
    validate_probe_summary(
        summary,
        mode=mode,
        expected_entries=expected_entries,
    )
    return summary


def validate_resource_probe_summary(
    summary: dict[str, object],
    *,
    mode: str,
) -> None:
    """Validate isolated official resource-plugin discovery and core isolation."""
    if mode not in {"installed", "uninstalled"}:
        raise RuntimeError(f"unexpected resource plugin probe mode {mode!r}")
    if require_str(summary.get("mode"), "resource plugin mode") != mode:
        raise RuntimeError("resource plugin probe reported an unexpected mode")
    require_str(summary.get("python_version"), "resource plugin python_version")
    entries = require_list(summary.get("entry_points"), "resource plugin entry_points")
    actual_entries: list[tuple[str, str, str]] = []
    for index, raw_entry in enumerate(entries):
        entry = require_mapping(raw_entry, f"resource entry {index}")
        actual_entries.append(
            (
                require_str(entry.get("name"), f"resource entry {index} name"),
                require_str(entry.get("value"), f"resource entry {index} value"),
                require_str(
                    entry.get("distribution"),
                    f"resource entry {index} distribution",
                ),
            )
        )
    expected_entries = (
        [
            (
                "resource",
                "command_platform_resource_bt_nodes:register_nodes",
                RESOURCE_PLUGIN_DISTRIBUTION,
            )
        ]
        if mode == "installed"
        else []
    )
    if sorted(actual_entries) != sorted(expected_entries):
        raise RuntimeError(
            f"resource plugin entries are {actual_entries!r}, expected {expected_entries!r}"
        )
    origins = require_mapping(summary.get("module_origins"), "resource plugin origins")
    if "command_platform_resource_bt_nodes" in origins and mode != "installed":
        raise RuntimeError("uninstalled resource plugin still reported a module origin")
    for name, raw_origin in origins.items():
        origin = require_str(raw_origin, f"resource module origin {name}")
        if not origin.startswith("site-packages/"):
            raise RuntimeError(f"resource module {name} did not import from site-packages")
    if mode == "installed" and "command_platform_resource_bt_nodes" not in origins:
        raise RuntimeError("installed resource plugin omitted its module origin")
    checks = require_mapping(summary.get("checks"), "resource plugin checks")
    if not checks or any(value is not True for value in checks.values()):
        raise RuntimeError("resource plugin probe checks were incomplete")


def run_resource_probe(
    python: Path,
    *,
    mode: str,
    temporary_root: Path,
) -> dict[str, object]:
    """Run one isolated official resource-plugin probe."""
    summary = run_json_program(
        python,
        RESOURCE_PLUGIN_PROBE,
        cwd=temporary_root,
        label=f"{mode} resource plugin probe",
        arguments=(mode,),
    )
    validate_resource_probe_summary(summary, mode=mode)
    return summary


def _validate_plugin_matrix_summary(
    summary: dict[str, object],
    *,
    mode: str,
    expected_entries: list[tuple[str, str, str]],
    label: str,
) -> None:
    if mode not in {"installed", "uninstalled"}:
        raise RuntimeError(f"unexpected {label} probe mode {mode!r}")
    if require_str(summary.get("mode"), f"{label} mode") != mode:
        raise RuntimeError(f"{label} probe reported an unexpected mode")
    require_str(summary.get("python_version"), f"{label} python_version")
    raw_entries = require_list(summary.get("entry_points"), f"{label} entry_points")
    actual_entries: list[tuple[str, str, str]] = []
    for index, raw_entry in enumerate(raw_entries):
        entry = require_mapping(raw_entry, f"{label} entry {index}")
        actual_entries.append(
            (
                require_str(entry.get("name"), f"{label} entry {index} name"),
                require_str(entry.get("value"), f"{label} entry {index} value"),
                require_str(
                    entry.get("distribution"),
                    f"{label} entry {index} distribution",
                ),
            )
        )
    if sorted(actual_entries) != sorted(expected_entries):
        raise RuntimeError(f"{label} entries are {actual_entries!r}, expected {expected_entries!r}")
    origins = require_mapping(summary.get("module_origins"), f"{label} origins")
    if not origins:
        raise RuntimeError(f"{label} module origins must not be empty")
    for name, raw_origin in origins.items():
        origin = require_str(raw_origin, f"{label} module origin {name}")
        if not origin.startswith("site-packages/"):
            raise RuntimeError(f"{label} module {name} did not import from site-packages")
    checks = require_mapping(summary.get("checks"), f"{label} checks")
    if not checks or any(value is not True for value in checks.values()):
        raise RuntimeError(f"{label} probe checks were incomplete")


def validate_device_probe_summary(
    summary: dict[str, object],
    *,
    mode: str,
) -> None:
    """Validate official device-plugin discovery, shapes, and two-server isolation."""
    expected = (
        [
            (
                "device",
                "command_platform_device_bt_nodes:register_nodes",
                DEVICE_PLUGIN_DISTRIBUTION,
            )
        ]
        if mode == "installed"
        else []
    )
    _validate_plugin_matrix_summary(
        summary,
        mode=mode,
        expected_entries=expected,
        label="device plugin",
    )
    origins = require_mapping(summary.get("module_origins"), "device plugin origins")
    if mode == "uninstalled" and DEVICE_PLUGIN_MODULE in origins:
        raise RuntimeError("uninstalled device plugin still reported a module origin")
    if mode == "installed" and DEVICE_PLUGIN_MODULE not in origins:
        raise RuntimeError("installed device plugin omitted its module origin")


def validate_combined_probe_summary(
    summary: dict[str, object],
    *,
    mode: str,
) -> None:
    """Validate both official plugins plus the third-party Event/custom plugin."""
    official = [
        (
            "device",
            "command_platform_device_bt_nodes:register_nodes",
            DEVICE_PLUGIN_DISTRIBUTION,
        ),
        (
            "resource",
            "command_platform_resource_bt_nodes:register_nodes",
            RESOURCE_PLUGIN_DISTRIBUTION,
        ),
    ]
    expected = (
        [
            *official,
            (
                GOOD.entry_name,
                GOOD.entry_value,
                GOOD.distribution,
            ),
        ]
        if mode == "installed"
        else official
    )
    _validate_plugin_matrix_summary(
        summary,
        mode=mode,
        expected_entries=expected,
        label="combined plugin",
    )
    origins = require_mapping(summary.get("module_origins"), "combined plugin origins")
    if mode == "uninstalled" and "example_bt_plugin" in origins:
        raise RuntimeError("uninstalled external plugin still reported a module origin")


def run_official_probe(
    python: Path,
    *,
    program: str,
    mode: str,
    temporary_root: Path,
    label: str,
    validator: str,
) -> dict[str, object]:
    """Run and validate one official plugin-matrix probe."""
    summary = run_json_program(
        python,
        program,
        cwd=temporary_root,
        label=f"{mode} {label} probe",
        arguments=(mode,),
    )
    if validator == "device":
        validate_device_probe_summary(summary, mode=mode)
    elif validator == "combined":
        validate_combined_probe_summary(summary, mode=mode)
    else:
        raise RuntimeError(f"unknown official probe validator {validator!r}")
    return summary


def install_base(
    python: Path,
    *,
    behavior_tree_wheel: Artifact,
    sdk_wheel: Path,
    extra_wheels: list[Path],
    dist_dir: Path,
    temporary_root: Path,
    label: str,
) -> None:
    """Install the public host wheel plus explicitly selected fixture wheels."""
    install_files(
        python,
        [behavior_tree_wheel.path, sdk_wheel, *extra_wheels],
        cwd=temporary_root,
        label=label,
        find_links=dist_dir,
    )


def artifact_record(artifact: Artifact) -> dict[str, object]:
    """Return one path-free artifact record."""
    return {
        "name": artifact.name,
        "kind": artifact.kind,
        "sha256": artifact.sha256,
    }


def path_artifact(path: Path, kind: Literal["wheel", "sdist"]) -> Artifact:
    """Create one path-free artifact record for an auxiliary wheel or sdist."""
    return Artifact(
        name=path.name,
        kind=kind,
        path=path,
        sha256=sha256_file(path),
    )


def main() -> int:
    """Build or reuse artifacts and verify real isolated plugin installation."""
    args = parse_args()
    try:
        source_identity = git_source_identity(require_clean=bool(args.require_clean))
        with temporary_workspace() as temp_dir:
            temporary_root = Path(temp_dir)
            if args.dist_dir is None:
                dist_dir = temporary_root / "workspace-dist"
                build_distributions(dist_dir)
            else:
                dist_dir = cast(Path, args.dist_dir).expanduser().resolve()
            behavior_tree_wheel = collect_artifact(dist_dir, kind="wheel")
            sdk_wheel = find_one(
                sorted(dist_dir.glob(f"command_platform_sdk-{EXPECTED_VERSION}-*.whl")),
                f"{SDK_DISTRIBUTION} wheel in {dist_dir}",
            )

            fixture_wheels: dict[str, Path] = {}
            fixture_sdists: dict[str, Path] = {}
            for spec in FIXTURES:
                fixture_wheel, fixture_sdist = build_fixture(spec, temporary_root)
                fixture_wheels[spec.name] = fixture_wheel
                fixture_sdists[spec.name] = fixture_sdist
            rebuilt_good = build_wheel_from_sdist(
                fixture_sdists[GOOD.name],
                out_dir=temporary_root / "rebuilt" / GOOD.name,
                cwd=temporary_root,
            )
            validate_plugin_archive(rebuilt_good, spec=GOOD, kind="wheel")

            wheel_python = create_venv(temporary_root / "venv-wheel")
            install_base(
                wheel_python,
                behavior_tree_wheel=behavior_tree_wheel,
                sdk_wheel=sdk_wheel,
                extra_wheels=[fixture_wheels[GOOD.name]],
                dist_dir=dist_dir,
                temporary_root=temporary_root,
                label="install wheel plugin environment",
            )
            require_installed_workspace(
                wheel_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    GOOD.distribution,
                ),
                cwd=temporary_root,
                label="wheel plugin environment",
            )
            require_pip_check(
                wheel_python,
                cwd=temporary_root,
                label="wheel plugin environment pip check",
            )
            good_entries = [
                (GOOD.entry_name, GOOD.entry_value, GOOD.distribution),
            ]
            wheel_probe = run_probe(
                wheel_python,
                mode="good",
                temporary_root=temporary_root,
                expected_entries=good_entries,
            )
            uninstall_distributions(
                wheel_python,
                [GOOD.distribution],
                cwd=temporary_root,
                label="uninstall wheel plugin",
            )
            require_pip_check(
                wheel_python,
                cwd=temporary_root,
                label="uninstalled plugin environment pip check",
            )
            uninstalled_probe = run_probe(
                wheel_python,
                mode="uninstalled",
                temporary_root=temporary_root,
                expected_entries=[],
            )

            sdist_python = create_venv(temporary_root / "venv-sdist")
            install_base(
                sdist_python,
                behavior_tree_wheel=behavior_tree_wheel,
                sdk_wheel=sdk_wheel,
                extra_wheels=[rebuilt_good],
                dist_dir=dist_dir,
                temporary_root=temporary_root,
                label="install sdist-rebuilt plugin environment",
            )
            require_installed_workspace(
                sdist_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    GOOD.distribution,
                ),
                cwd=temporary_root,
                label="sdist-rebuilt plugin environment",
            )
            require_pip_check(
                sdist_python,
                cwd=temporary_root,
                label="sdist-rebuilt plugin environment pip check",
            )
            sdist_probe = run_probe(
                sdist_python,
                mode="good",
                temporary_root=temporary_root,
                expected_entries=good_entries,
            )

            common_contracts_wheel = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_common_contracts-{EXPECTED_VERSION}-*.whl")
                ),
                f"{COMMON_CONTRACTS_DISTRIBUTION} wheel in {dist_dir}",
            )
            device_contracts_wheel = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_device_contracts-{EXPECTED_VERSION}-*.whl")
                ),
                f"{DEVICE_CONTRACTS_DISTRIBUTION} wheel in {dist_dir}",
            )
            resource_contracts_wheel = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_resource_contracts-{EXPECTED_VERSION}-*.whl")
                ),
                f"{RESOURCE_CONTRACTS_DISTRIBUTION} wheel in {dist_dir}",
            )
            resource_plugin_wheel = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_resource_bt_nodes-{EXPECTED_VERSION}-*.whl")
                ),
                f"{RESOURCE_PLUGIN_DISTRIBUTION} wheel in {dist_dir}",
            )
            resource_plugin_sdist = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_resource_bt_nodes-{EXPECTED_VERSION}.tar.gz")
                ),
                f"{RESOURCE_PLUGIN_DISTRIBUTION} sdist in {dist_dir}",
            )
            validate_plugin_archive(resource_plugin_wheel, spec=RESOURCE_PLUGIN, kind="wheel")
            validate_plugin_archive(resource_plugin_sdist, spec=RESOURCE_PLUGIN, kind="sdist")
            rebuilt_resource_plugin = build_wheel_from_sdist(
                resource_plugin_sdist,
                out_dir=temporary_root / "rebuilt" / RESOURCE_PLUGIN.name,
                cwd=temporary_root,
            )
            validate_plugin_archive(
                rebuilt_resource_plugin,
                spec=RESOURCE_PLUGIN,
                kind="wheel",
            )
            device_plugin_wheel = find_one(
                sorted(dist_dir.glob(f"command_platform_device_bt_nodes-{EXPECTED_VERSION}-*.whl")),
                f"{DEVICE_PLUGIN_DISTRIBUTION} wheel in {dist_dir}",
            )
            device_plugin_sdist = find_one(
                sorted(
                    dist_dir.glob(f"command_platform_device_bt_nodes-{EXPECTED_VERSION}.tar.gz")
                ),
                f"{DEVICE_PLUGIN_DISTRIBUTION} sdist in {dist_dir}",
            )
            validate_plugin_archive(device_plugin_wheel, spec=DEVICE_PLUGIN, kind="wheel")
            validate_plugin_archive(device_plugin_sdist, spec=DEVICE_PLUGIN, kind="sdist")
            rebuilt_device_plugin = build_wheel_from_sdist(
                device_plugin_sdist,
                out_dir=temporary_root / "rebuilt" / DEVICE_PLUGIN.name,
                cwd=temporary_root,
            )
            validate_plugin_archive(
                rebuilt_device_plugin,
                spec=DEVICE_PLUGIN,
                kind="wheel",
            )

            resource_wheel_python = create_venv(temporary_root / "venv-resource-wheel")
            resource_base_artifacts = [
                behavior_tree_wheel.path,
                sdk_wheel,
                common_contracts_wheel,
                resource_contracts_wheel,
            ]
            install_files(
                resource_wheel_python,
                [*resource_base_artifacts, resource_plugin_wheel],
                cwd=temporary_root,
                label="install official resource plugin wheel environment",
                find_links=dist_dir,
            )
            require_installed_workspace(
                resource_wheel_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    COMMON_CONTRACTS_DISTRIBUTION,
                    RESOURCE_CONTRACTS_DISTRIBUTION,
                    RESOURCE_PLUGIN_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="official resource plugin wheel environment",
            )
            require_pip_check(
                resource_wheel_python,
                cwd=temporary_root,
                label="official resource plugin wheel environment pip check",
            )
            resource_wheel_probe = run_resource_probe(
                resource_wheel_python,
                mode="installed",
                temporary_root=temporary_root,
            )
            uninstall_distributions(
                resource_wheel_python,
                [RESOURCE_PLUGIN_DISTRIBUTION],
                cwd=temporary_root,
                label="uninstall official resource plugin wheel",
            )
            require_pip_check(
                resource_wheel_python,
                cwd=temporary_root,
                label="uninstalled official resource plugin environment pip check",
            )
            resource_uninstalled_probe = run_resource_probe(
                resource_wheel_python,
                mode="uninstalled",
                temporary_root=temporary_root,
            )

            resource_sdist_python = create_venv(temporary_root / "venv-resource-sdist")
            install_files(
                resource_sdist_python,
                [*resource_base_artifacts, rebuilt_resource_plugin],
                cwd=temporary_root,
                label="install official resource plugin sdist-rebuilt environment",
                find_links=dist_dir,
            )
            require_installed_workspace(
                resource_sdist_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    COMMON_CONTRACTS_DISTRIBUTION,
                    RESOURCE_CONTRACTS_DISTRIBUTION,
                    RESOURCE_PLUGIN_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="official resource plugin sdist-rebuilt environment",
            )
            require_pip_check(
                resource_sdist_python,
                cwd=temporary_root,
                label="official resource plugin sdist-rebuilt environment pip check",
            )
            resource_sdist_probe = run_resource_probe(
                resource_sdist_python,
                mode="installed",
                temporary_root=temporary_root,
            )

            device_wheel_python = create_venv(temporary_root / "venv-device-wheel")
            device_base_artifacts = [
                behavior_tree_wheel.path,
                sdk_wheel,
                common_contracts_wheel,
                device_contracts_wheel,
            ]
            install_files(
                device_wheel_python,
                [*device_base_artifacts, device_plugin_wheel],
                cwd=temporary_root,
                label="install official device plugin wheel environment",
                find_links=dist_dir,
            )
            require_installed_workspace(
                device_wheel_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    COMMON_CONTRACTS_DISTRIBUTION,
                    DEVICE_CONTRACTS_DISTRIBUTION,
                    DEVICE_PLUGIN_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="official device plugin wheel environment",
            )
            require_pip_check(
                device_wheel_python,
                cwd=temporary_root,
                label="official device plugin wheel environment pip check",
            )
            device_wheel_probe = run_official_probe(
                device_wheel_python,
                program=DEVICE_PLUGIN_PROBE,
                mode="installed",
                temporary_root=temporary_root,
                label="official device",
                validator="device",
            )
            uninstall_distributions(
                device_wheel_python,
                [DEVICE_PLUGIN_DISTRIBUTION],
                cwd=temporary_root,
                label="uninstall official device plugin wheel",
            )
            require_pip_check(
                device_wheel_python,
                cwd=temporary_root,
                label="uninstalled official device plugin environment pip check",
            )
            device_uninstalled_probe = run_official_probe(
                device_wheel_python,
                program=DEVICE_PLUGIN_PROBE,
                mode="uninstalled",
                temporary_root=temporary_root,
                label="uninstalled official device",
                validator="device",
            )

            device_sdist_python = create_venv(temporary_root / "venv-device-sdist")
            install_files(
                device_sdist_python,
                [*device_base_artifacts, rebuilt_device_plugin],
                cwd=temporary_root,
                label="install official device plugin sdist-rebuilt environment",
                find_links=dist_dir,
            )
            require_installed_workspace(
                device_sdist_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    COMMON_CONTRACTS_DISTRIBUTION,
                    DEVICE_CONTRACTS_DISTRIBUTION,
                    DEVICE_PLUGIN_DISTRIBUTION,
                ),
                cwd=temporary_root,
                label="official device plugin sdist-rebuilt environment",
            )
            require_pip_check(
                device_sdist_python,
                cwd=temporary_root,
                label="official device plugin sdist-rebuilt environment pip check",
            )
            device_sdist_probe = run_official_probe(
                device_sdist_python,
                program=DEVICE_PLUGIN_PROBE,
                mode="installed",
                temporary_root=temporary_root,
                label="official device sdist-rebuilt",
                validator="device",
            )

            combined_python = create_venv(temporary_root / "venv-combined")
            combined_artifacts = [
                behavior_tree_wheel.path,
                sdk_wheel,
                common_contracts_wheel,
                device_contracts_wheel,
                resource_contracts_wheel,
                device_plugin_wheel,
                resource_plugin_wheel,
                fixture_wheels[GOOD.name],
            ]
            install_files(
                combined_python,
                combined_artifacts,
                cwd=temporary_root,
                label="install combined official and external plugin environment",
                find_links=dist_dir,
            )
            require_installed_workspace(
                combined_python,
                (
                    BEHAVIOR_TREE_DISTRIBUTION,
                    SDK_DISTRIBUTION,
                    COMMON_CONTRACTS_DISTRIBUTION,
                    DEVICE_CONTRACTS_DISTRIBUTION,
                    RESOURCE_CONTRACTS_DISTRIBUTION,
                    DEVICE_PLUGIN_DISTRIBUTION,
                    RESOURCE_PLUGIN_DISTRIBUTION,
                    GOOD.distribution,
                ),
                cwd=temporary_root,
                label="combined plugin environment",
            )
            require_pip_check(
                combined_python,
                cwd=temporary_root,
                label="combined plugin environment pip check",
            )
            combined_probe = run_official_probe(
                combined_python,
                program=COMBINED_PLUGIN_PROBE,
                mode="installed",
                temporary_root=temporary_root,
                label="combined installed",
                validator="combined",
            )
            uninstall_distributions(
                combined_python,
                [GOOD.distribution],
                cwd=temporary_root,
                label="uninstall external plugin from combined environment",
            )
            require_pip_check(
                combined_python,
                cwd=temporary_root,
                label="combined environment after external uninstall pip check",
            )
            combined_uninstalled_probe = run_official_probe(
                combined_python,
                program=COMBINED_PLUGIN_PROBE,
                mode="uninstalled",
                temporary_root=temporary_root,
                label="combined external-uninstalled",
                validator="combined",
            )

            negative_python = create_venv(temporary_root / "venv-negative")
            install_base(
                negative_python,
                behavior_tree_wheel=behavior_tree_wheel,
                sdk_wheel=sdk_wheel,
                extra_wheels=[],
                dist_dir=dist_dir,
                temporary_root=temporary_root,
                label="install negative plugin base environment",
            )
            require_installed_workspace(
                negative_python,
                (BEHAVIOR_TREE_DISTRIBUTION, SDK_DISTRIBUTION),
                cwd=temporary_root,
                label="negative plugin base environment",
            )
            require_pip_check(
                negative_python,
                cwd=temporary_root,
                label="negative plugin base environment pip check",
            )
            bt_only_probe = run_probe(
                negative_python,
                mode="uninstalled",
                temporary_root=temporary_root,
                expected_entries=[],
            )

            negative_probes: dict[str, dict[str, object]] = {}

            def run_negative(
                mode: str,
                specs: tuple[FixtureSpec, ...],
                expected_entries: list[tuple[str, str, str]],
            ) -> None:
                wheels = [fixture_wheels[spec.name] for spec in specs]
                install_files(
                    negative_python,
                    wheels,
                    cwd=temporary_root,
                    label=f"install {mode} plugin fixtures",
                    find_links=dist_dir,
                )
                require_pip_check(
                    negative_python,
                    cwd=temporary_root,
                    label=f"{mode} plugin environment pip check",
                )
                negative_probes[mode] = run_probe(
                    negative_python,
                    mode=mode,
                    temporary_root=temporary_root,
                    expected_entries=expected_entries,
                )
                uninstall_distributions(
                    negative_python,
                    [spec.distribution for spec in specs],
                    cwd=temporary_root,
                    label=f"uninstall {mode} plugin fixtures",
                )

            run_negative(
                "broken_import",
                (BROKEN_IMPORT,),
                [(BROKEN_IMPORT.entry_name, BROKEN_IMPORT.entry_value, BROKEN_IMPORT.distribution)],
            )
            run_negative(
                "registration_broken",
                (BROKEN_REGISTRATION,),
                [
                    (
                        BROKEN_REGISTRATION.entry_name,
                        BROKEN_REGISTRATION.entry_value,
                        BROKEN_REGISTRATION.distribution,
                    )
                ],
            )
            run_negative(
                "node_conflict",
                (GOOD, NODE_CONFLICT),
                [
                    (GOOD.entry_name, GOOD.entry_value, GOOD.distribution),
                    (
                        NODE_CONFLICT.entry_name,
                        NODE_CONFLICT.entry_value,
                        NODE_CONFLICT.distribution,
                    ),
                ],
            )
            run_negative(
                "duplicate_entry",
                (GOOD, DUPLICATE_ENTRY),
                [
                    (GOOD.entry_name, GOOD.entry_value, GOOD.distribution),
                    (
                        DUPLICATE_ENTRY.entry_name,
                        DUPLICATE_ENTRY.entry_value,
                        DUPLICATE_ENTRY.distribution,
                    ),
                ],
            )

            artifacts = [
                artifact_record(behavior_tree_wheel),
                artifact_record(path_artifact(sdk_wheel, "wheel")),
                artifact_record(path_artifact(fixture_wheels[GOOD.name], "wheel")),
                artifact_record(path_artifact(fixture_sdists[GOOD.name], "sdist")),
                artifact_record(path_artifact(rebuilt_good, "wheel")),
                artifact_record(path_artifact(common_contracts_wheel, "wheel")),
                artifact_record(path_artifact(device_contracts_wheel, "wheel")),
                artifact_record(path_artifact(resource_contracts_wheel, "wheel")),
                artifact_record(path_artifact(device_plugin_wheel, "wheel")),
                artifact_record(path_artifact(device_plugin_sdist, "sdist")),
                artifact_record(path_artifact(rebuilt_device_plugin, "wheel")),
                artifact_record(path_artifact(resource_plugin_wheel, "wheel")),
                artifact_record(path_artifact(resource_plugin_sdist, "sdist")),
                artifact_record(path_artifact(rebuilt_resource_plugin, "wheel")),
            ]
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "artifacts": artifacts,
                "fixture_wheels": {
                    spec.name: artifact_record(path_artifact(fixture_wheels[spec.name], "wheel"))
                    for spec in FIXTURES
                },
                "fixture_sdists": {
                    spec.name: artifact_record(path_artifact(fixture_sdists[spec.name], "sdist"))
                    for spec in FIXTURES
                },
                "probes": {
                    "bt_only": bt_only_probe,
                    "wheel": wheel_probe,
                    "uninstalled": uninstalled_probe,
                    "sdist_rebuilt_wheel": sdist_probe,
                    "resource_wheel": resource_wheel_probe,
                    "resource_uninstalled": resource_uninstalled_probe,
                    "resource_sdist_rebuilt_wheel": resource_sdist_probe,
                    "device_wheel": device_wheel_probe,
                    "device_uninstalled": device_uninstalled_probe,
                    "device_sdist_rebuilt_wheel": device_sdist_probe,
                    "combined_installed": combined_probe,
                    "combined_external_uninstalled": combined_uninstalled_probe,
                    **negative_probes,
                },
                "official_device_plugin": {
                    "wheel": artifact_record(path_artifact(device_plugin_wheel, "wheel")),
                    "sdist": artifact_record(path_artifact(device_plugin_sdist, "sdist")),
                    "rebuilt_wheel": artifact_record(path_artifact(rebuilt_device_plugin, "wheel")),
                    "contract_wheels": {
                        COMMON_CONTRACTS_DISTRIBUTION: artifact_record(
                            path_artifact(common_contracts_wheel, "wheel")
                        ),
                        DEVICE_CONTRACTS_DISTRIBUTION: artifact_record(
                            path_artifact(device_contracts_wheel, "wheel")
                        ),
                    },
                },
                "official_resource_plugin": {
                    "wheel": artifact_record(path_artifact(resource_plugin_wheel, "wheel")),
                    "sdist": artifact_record(path_artifact(resource_plugin_sdist, "sdist")),
                    "rebuilt_wheel": artifact_record(
                        path_artifact(rebuilt_resource_plugin, "wheel")
                    ),
                    "contract_wheels": {
                        COMMON_CONTRACTS_DISTRIBUTION: artifact_record(
                            path_artifact(common_contracts_wheel, "wheel")
                        ),
                        RESOURCE_CONTRACTS_DISTRIBUTION: artifact_record(
                            path_artifact(resource_contracts_wheel, "wheel")
                        ),
                    },
                },
                "checks": {
                    "real_fixture_wheels_and_sdists_built": True,
                    "isolated_wheel_install": True,
                    "isolated_sdist_rebuilt_install": True,
                    "two_servers_default_discovery": True,
                    "filtered_empty_and_explicit_selection": True,
                    "lazy_factory_instantiation": True,
                    "uninstall_removes_discovery": True,
                    "negative_failures_atomic_and_sourced": True,
                    "official_resource_wheel_and_sdist_isolated": True,
                    "official_resource_entry_point_discovered": True,
                    "official_resource_no_domain_core_install": True,
                    "bt_only_group_verified": True,
                    "official_device_wheel_and_sdist_isolated": True,
                    "official_device_two_servers_default_discovery": True,
                    "combined_official_and_external_matrix": True,
                    "combined_external_uninstall_preserves_official": True,
                },
            }
            if args.report is not None:
                report_path = cast(Path, args.report).expanduser()
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            print(
                "Behavior-tree plugin delivery check passed: isolated wheel and "
                "sdist-rebuilt installation, discovery, selection, lazy factories, "
                "official device/resource plugins, third-party Event/custom nodes, "
                "uninstall, and atomic failure cases verified."
            )
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
