"""Independent trusted behavior-tree plugin fixture."""

from __future__ import annotations

from typing import cast

from google.protobuf import descriptor_pb2, descriptor_pool, message, message_factory
from py_trees.behaviour import Behaviour
from py_trees.behaviours import Success
from py_trees.common import Status

from command_platform_behavior_tree import (
    NodeBuildContext,
    NodeCategory,
    NodeRegistry,
    NodeSpec,
    PortDirection,
    PortNode,
    PortSpec,
    bind_publish_event,
)

__version__ = "0.1.0"
MOCK_EVENT_UID = "test/bt-plugin/mock_event"


def _mock_event_type() -> type[message.Message]:
    pool = descriptor_pool.Default()
    try:
        descriptor = pool.FindMessageTypeByName("example.bt_plugin.v1.MockEvent")
    except KeyError:
        file_proto = descriptor_pb2.FileDescriptorProto()
        file_proto.name = "example_bt_plugin_event.proto"
        file_proto.package = "example.bt_plugin.v1"
        file_proto.syntax = "proto3"
        message_proto = file_proto.message_type.add()
        message_proto.name = "MockEvent"
        fields = (
            ("source_id", 1, descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
            ("value", 2, descriptor_pb2.FieldDescriptorProto.TYPE_DOUBLE),
            ("sequence", 3, descriptor_pb2.FieldDescriptorProto.TYPE_UINT64),
        )
        for name, number, field_type in fields:
            field = message_proto.field.add()
            field.name = name
            field.number = number
            field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
            field.type = field_type
        pool.AddSerializedFile(file_proto.SerializeToString())
        descriptor = pool.FindMessageTypeByName("example.bt_plugin.v1.MockEvent")
    return message_factory.GetMessageClass(descriptor)


MockEvent = _mock_event_type()

registration_count = 0
instantiation_count = 0


class _ExampleEcho(PortNode):
    def execute(self) -> Status:
        value = cast(int, self.read_input("value"))
        self.write_output("result", value + 1)
        return Status.SUCCESS


def _echo_factory(build: NodeBuildContext) -> _ExampleEcho:
    global instantiation_count
    instantiation_count += 1
    return _ExampleEcho(build.spec.node_id, build)


def _success_factory(build: NodeBuildContext) -> Behaviour:
    global instantiation_count
    instantiation_count += 1
    return Success(name=build.spec.node_id)


def register_nodes(registry: NodeRegistry) -> None:
    """Publish node descriptions only; factories remain lazy."""
    global registration_count
    registration_count += 1
    registry.register(
        NodeSpec(
            "ExampleEcho",
            NodeCategory.ACTION,
            _echo_factory,
            ports=(
                PortSpec("value", int),
                PortSpec(
                    "result",
                    int,
                    direction=PortDirection.OUT,
                    required=True,
                ),
            ),
        ),
    )
    registry.register(
        NodeSpec(
            "ExampleSucceed",
            NodeCategory.ACTION,
            _success_factory,
        ),
    )
    registry.register(
        bind_publish_event(
            name="ExamplePublishMockEvent",
            uid=MOCK_EVENT_UID,
            message_type=MockEvent,
            inputs=("source_id", "value", "sequence"),
        )
    )
