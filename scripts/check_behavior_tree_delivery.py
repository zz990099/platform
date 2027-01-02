#!/usr/bin/env python3
"""Verify the behavior-tree wheel and sdist in isolated clean environments."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from email.parser import Parser
from email.policy import compat32
from pathlib import Path
from typing import Literal, cast

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_contract_install import (  # noqa: E402
    EXPECTED_VERSION,
    FORBIDDEN_ARCHIVE_SUFFIXES,
    Artifact,
    archive_members,
    build_distributions,
    build_wheel_from_sdist,
    create_venv,
    find_one,
    git_source_identity,
    install_files,
    require_installed_workspace,
    require_mapping,
    require_pip_check,
    require_str,
    run_json_program,
    sha256_file,
    temporary_workspace,
)

DISTRIBUTION = "command-platform-behavior-tree"
ARTIFACT_PREFIX = "command_platform_behavior_tree"
IMPORT_ROOT = "command_platform_behavior_tree"
EXPECTED_DEPENDENCIES = {
    "command-platform-sdk": "==0.1.0",
    "protobuf": "==7.37.1",
    "py-trees": "==2.3.0",
}
REQUIRED_ARCHIVE_MEMBERS = (
    f"{IMPORT_ROOT}/__init__.py",
    f"{IMPORT_ROOT}/action.py",
    f"{IMPORT_ROOT}/blackboard.py",
    f"{IMPORT_ROOT}/binding.py",
    f"{IMPORT_ROOT}/context.py",
    f"{IMPORT_ROOT}/controls.py",
    f"{IMPORT_ROOT}/engine.py",
    f"{IMPORT_ROOT}/field_path.py",
    f"{IMPORT_ROOT}/lifecycle.py",
    f"{IMPORT_ROOT}/plugins.py",
    f"{IMPORT_ROOT}/ports.py",
    f"{IMPORT_ROOT}/py.typed",
    f"{IMPORT_ROOT}/registry.py",
    f"{IMPORT_ROOT}/runtime.py",
    f"{IMPORT_ROOT}/xml.py",
)
PROBE_PROGRAM = """\
import asyncio
import json
import platform
import sys
import tempfile
import uuid
from importlib.metadata import requires, version
from importlib.util import find_spec
from pathlib import Path

import google.protobuf as protobuf
import py_trees
import command_platform_sdk
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

import command_platform_behavior_tree as behavior_tree
from command_platform_sdk import ActionSpec, ServiceSpec
from command_platform_sdk.platform.contract.v1 import options_pb2


def site_relative(path: Path) -> str:
    parts = path.resolve().parts
    index = parts.index("site-packages")
    return "/".join(parts[index:])


assert version("command-platform-behavior-tree") == "0.1.0"
assert version("command-platform-sdk") == "0.1.0"
assert version("protobuf") == "7.37.1"
assert version("py_trees") == "2.3.0"
assert set(requires("command-platform-behavior-tree") or []) == {
    "command-platform-sdk==0.1.0",
    "protobuf==7.37.1",
    "py-trees==2.3.0",
}
for forbidden in (
    "command_platform",
    "command_platform_action_utils",
    "command_platform_runtime",
    "command_platform_spatial",
    "device_devkit",
    "device_manager",
    "mock_adapter",
    "resource_manager",
    "task_control",
    "task_devkit",
    "builtin_tasks",
    "web_gateway",
):
    assert find_spec(forbidden) is None, forbidden

package_root = Path(behavior_tree.__file__).resolve().parent
assert "site-packages" in package_root.parts
assert (package_root / "py.typed").is_file()
assert behavior_tree.BtActionServer.__name__ == "BtActionServer"
assert behavior_tree.ActionNode.__name__ == "ActionNode"
assert behavior_tree.bind_action.__name__ == "bind_action"
assert behavior_tree.bind_service.__name__ == "bind_service"
assert behavior_tree.bind_wait_event.__name__ == "bind_wait_event"
assert behavior_tree.bind_publish_event.__name__ == "bind_publish_event"
assert behavior_tree.ContractBindingError.__name__ == "ContractBindingError"
assert behavior_tree.NodeRuntime.__name__ == "NodeRuntime"
assert behavior_tree.NodeRuntimeError.__name__ == "NodeRuntimeError"
assert behavior_tree.NODE_RUNTIME_DEPENDENCY == "node_runtime"
assert behavior_tree.BlackboardReference.__name__ == "BlackboardReference"
assert behavior_tree.BlackboardPathError.__name__ == "BlackboardPathError"
assert behavior_tree.BlackboardAliasError.__name__ == "BlackboardAliasError"
assert behavior_tree.BlackboardReadOnlyError.__name__ == "BlackboardReadOnlyError"
assert behavior_tree.PortSpec.__name__ == "PortSpec"
assert behavior_tree.NodeRegistry.__name__ == "NodeRegistry"
assert behavior_tree.NodePlan.__name__ == "NodePlan"
assert behavior_tree.Sequence.__name__ == "Sequence"
assert behavior_tree.Fallback.__name__ == "Fallback"
assert behavior_tree.IfThenElse.__name__ == "IfThenElse"
assert behavior_tree.ParallelAll.__name__ == "ParallelAll"
assert behavior_tree.ParallelAny.__name__ == "ParallelAny"
assert behavior_tree.RecoveryNode.__name__ == "RecoveryNode"
assert behavior_tree.Inverter.__name__ == "Inverter"
assert behavior_tree.SubTree.__name__ == "SubTree"
assert behavior_tree.BehaviorTreeXmlError.__name__ == "BehaviorTreeXmlError"
assert behavior_tree.BT_NODE_PLUGIN_GROUP == "command_platform.bt_nodes"
assert behavior_tree.assemble_node_registry.__name__ == "assemble_node_registry"
assert behavior_tree.CompletionDisposition.CANCELED.value == "CANCELED"
for entry in sys.path:
    assert not entry.replace("\\\\", "/").endswith("/modules/common/behavior_tree/src")


def build_bound_action():
    file_proto = descriptor_pb2.FileDescriptorProto(
        name="delivery/probe/action.proto",
        package="delivery.probe.v1",
        syntax="proto3",
        dependency=["command_platform_sdk/platform/contract/v1/options.proto"],
    )
    goal = file_proto.message_type.add()
    goal.name = "ProbeGoal"
    field = goal.field.add()
    field.name = "value"
    field.number = 1
    field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    field.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING
    for name in ("ProbeFeedback", "ProbeResult"):
        message_proto = file_proto.message_type.add()
        message_proto.name = name
        value = message_proto.field.add()
        value.name = "value"
        value.number = 1
        value.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        value.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING
    service = file_proto.service.add()
    service.name = "ProbeActions"
    method = service.method.add()
    method.name = "Run"
    method.input_type = ".delivery.probe.v1.ProbeGoal"
    method.output_type = ".delivery.probe.v1.ProbeResult"
    method.options.Extensions[options_pb2.action].feedback_type = (
        ".delivery.probe.v1.ProbeFeedback"
    )
    service_api = file_proto.service.add()
    service_api.name = "ProbeServices"
    service_method = service_api.method.add()
    service_method.name = "Call"
    service_method.input_type = ".delivery.probe.v1.ProbeGoal"
    service_method.output_type = ".delivery.probe.v1.ProbeResult"
    descriptor_pool.Default().Add(file_proto)
    method_descriptor = descriptor_pool.Default().FindServiceByName(
        "delivery.probe.v1.ProbeActions"
    ).methods_by_name["Run"]
    goal_class = message_factory.GetMessageClass(
        descriptor_pool.Default().FindMessageTypeByName("delivery.probe.v1.ProbeGoal")
    )
    feedback_class = message_factory.GetMessageClass(
        descriptor_pool.Default().FindMessageTypeByName(
            "delivery.probe.v1.ProbeFeedback"
        )
    )
    result_class = message_factory.GetMessageClass(
        descriptor_pool.Default().FindMessageTypeByName("delivery.probe.v1.ProbeResult")
    )
    service_method_descriptor = descriptor_pool.Default().FindServiceByName(
        "delivery.probe.v1.ProbeServices"
    ).methods_by_name["Call"]
    action_spec = ActionSpec(method_descriptor, goal_class, feedback_class, result_class)
    action_node_spec = behavior_tree.bind_action(
        name="BoundProbe",
        uid="delivery/probe/action",
        spec=action_spec,
        inputs={"value": "value"},
        outputs={"feedback": "progress", "result": "outcome"},
    )
    assert action_node_spec.category is behavior_tree.NodeCategory.ACTION
    assert tuple(port.name for port in action_node_spec.inputs) == ("value",)
    assert tuple(port.name for port in action_node_spec.outputs) == ("progress", "outcome")
    assert action_node_spec.dependencies == ("node",)
    service_spec = ServiceSpec(
        service_method_descriptor,
        goal_class,
        result_class,
    )
    service_node_spec = behavior_tree.bind_service(
        name="BoundService",
        uid="delivery/probe/service",
        spec=service_spec,
        inputs={"value": "value"},
        outputs={"response": "response"},
        is_success=lambda reply: reply.value == "ok",
        timeout_s=1.0,
    )
    assert service_node_spec.category is behavior_tree.NodeCategory.SERVICE
    assert tuple(port.name for port in service_node_spec.inputs) == ("value",)
    assert tuple(port.name for port in service_node_spec.outputs) == ("response",)
    assert service_node_spec.dependencies == (behavior_tree.NODE_RUNTIME_DEPENDENCY,)
    publish_node_spec = behavior_tree.bind_publish_event(
        name="PublishProbe",
        uid="delivery/probe/event",
        message_type=result_class,
        inputs={"value": "value"},
    )
    assert publish_node_spec.category is behavior_tree.NodeCategory.EVENT
    assert tuple(port.name for port in publish_node_spec.inputs) == ("value",)
    assert publish_node_spec.outputs == ()
    assert publish_node_spec.dependencies == (
        behavior_tree.NODE_RUNTIME_DEPENDENCY,
    )
    wait_node_spec = behavior_tree.bind_wait_event(
        name="WaitProbe",
        uid="delivery/probe/event",
        message_type=result_class,
        inputs=[behavior_tree.PortSpec("expected", str)],
        filter=lambda message, inputs: message.value == inputs["expected"],
    )
    assert wait_node_spec.category is behavior_tree.NodeCategory.EVENT
    assert tuple(port.name for port in wait_node_spec.inputs) == (
        "expected",
        "wait_timeout_ms",
    )
    assert tuple(port.name for port in wait_node_spec.outputs) == ("message",)
    assert wait_node_spec.dependencies == ("node",)
    return (
        action_node_spec,
        service_node_spec,
        publish_node_spec,
        wait_node_spec,
        result_class,
    )


async def exercise() -> None:
    (
        bound_action,
        bound_service,
        bound_publish_event,
        bound_wait_event,
        service_result_class,
    ) = build_bound_action()
    context = behavior_tree.ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    child_scope = context.scope.create_child()
    child_board = context.blackboard.for_scope(child_scope)
    context.blackboard.set_shared("shared", {"value": 1})
    child_board.bind_alias(
        "readonly",
        context.blackboard.reference("shared", shared=True, read_only=True),
    )
    assert child_board.get("readonly") == {"value": 1}
    try:
        child_board.set("readonly", {"value": 2})
    except behavior_tree.BlackboardReadOnlyError:
        pass
    else:
        raise AssertionError("read-only alias accepted a write")

    registry = behavior_tree.NodeRegistry()
    assert registry.resolve_type("int") is int
    behavior_tree.register_control_nodes(registry)

    def port_factory(build):
        assert build.ports.read_input("value") == 7
        return py_trees.behaviours.Success(name=build.spec.node_id)

    registry.register(
        behavior_tree.NodeSpec(
            "PortCheck",
            behavior_tree.NodeCategory.ACTION,
            port_factory,
            ports=(behavior_tree.PortSpec("value", int),),
        )
    )
    registry.register(bound_action)
    registry.register(bound_service)
    registry.register(bound_publish_event)
    registry.register(bound_wait_event)
    registry.freeze()
    registry_factory = registry.make_tree_factory(
        behavior_tree.NodePlan(
            "Sequence",
            children=(
                behavior_tree.NodePlan("PortCheck", inputs={"value": "7"}),
            ),
        )
    )
    registry_context = behavior_tree.ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    registry_engine = registry_context.create_engine(registry_factory)
    assert registry_engine.tick() is py_trees.common.Status.RUNNING
    assert registry_engine.tick() is py_trees.common.Status.SUCCESS
    registry_engine.stop()

    class ServiceClientProbe:
        async def call(self, request, *, timeout):
            assert request.value == "delivery"
            assert timeout == 1.0
            return service_result_class(value="ok")

    published = []

    class PublisherProbe:
        def publish(self, message):
            published.append(service_result_class(value=message.value))

    class ServiceRuntimeProbe:
        def service_client(self, uid, spec):
            assert uid == "delivery/probe/service"
            assert spec.contract == "delivery.probe.v1.ProbeServices.Call"
            return ServiceClientProbe()

        def publisher(self, uid, message_type):
            assert uid == "delivery/probe/event"
            assert message_type is service_result_class
            return PublisherProbe()

    runtime_probe = ServiceRuntimeProbe()

    service_context = behavior_tree.ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies={
            behavior_tree.NODE_RUNTIME_DEPENDENCY: runtime_probe,
        },
    )
    service_context.blackboard.set_shared("value", "delivery")
    service_factory = registry.make_tree_factory(
        behavior_tree.NodePlan(
            "BoundService",
            inputs={"value": behavior_tree.ReferenceBinding("value", shared=True)},
            outputs={
                "response": behavior_tree.OutputBinding("response", shared=True),
            },
        )
    )
    service_engine = service_context.create_engine(service_factory)
    service_status = py_trees.common.Status.RUNNING
    for _ in range(20):
        service_status = service_engine.tick()
        if service_status is not py_trees.common.Status.RUNNING:
            break
        await asyncio.sleep(0)
    assert service_status is py_trees.common.Status.SUCCESS
    assert service_context.blackboard.get_shared("response") == service_result_class(
        value="ok"
    )
    service_engine.stop()

    publish_context = behavior_tree.ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
        dependencies={
            behavior_tree.NODE_RUNTIME_DEPENDENCY: runtime_probe,
        },
    )
    publish_context.blackboard.set_shared("value", "delivery-event")
    publish_engine = publish_context.create_engine(
        registry.make_tree_factory(
            behavior_tree.NodePlan(
                "PublishProbe",
                inputs={
                    "value": behavior_tree.ReferenceBinding("value", shared=True),
                },
            )
        )
    )
    assert publish_engine.tick() is py_trees.common.Status.SUCCESS
    assert published == [service_result_class(value="delivery-event")]
    publish_engine.stop()

    with tempfile.TemporaryDirectory() as temporary_directory:
        xml_path = Path(temporary_directory) / "tree.xml"
        xml_path.write_text(
            '<BehaviorTrees version="1" main="Main">'
            '<BehaviorTree id="Main"><Sequence>'
            '<PortCheck value="7"/>'
            "</Sequence></BehaviorTree></BehaviorTrees>",
            encoding="utf-8",
        )
        xml_context = behavior_tree.ExecutionContext(
            goal_id=uuid.uuid4(),
            loop=asyncio.get_running_loop(),
            node_registry=registry,
        )
        xml_engine = await xml_context.load_behavior_tree(xml_path)
        assert xml_engine.tick() is py_trees.common.Status.RUNNING
        assert xml_engine.tick() is py_trees.common.Status.SUCCESS
        xml_engine.stop()

    leaf = py_trees.behaviours.Success(name="leaf")
    root = behavior_tree.Sequence(name="root", execution=context, children=[leaf])
    engine = context.create_engine(lambda _context, _blackboard: root)
    assert engine.tick() is py_trees.common.Status.RUNNING
    assert engine.tick() is py_trees.common.Status.SUCCESS
    engine.stop()


asyncio.run(exercise())
print(
    json.dumps(
        {
            "module_origins": {
                "command_platform_behavior_tree": site_relative(
                    Path(behavior_tree.__file__)
                ),
                "command_platform_sdk": site_relative(Path(command_platform_sdk.__file__)),
                "py_trees": site_relative(Path(py_trees.__file__)),
                "protobuf": site_relative(Path(protobuf.__file__)),
            },
            "python_version": platform.python_version(),
            "versions": {
                "command-platform-behavior-tree": version(
                    "command-platform-behavior-tree"
                ),
                "command-platform-sdk": version("command-platform-sdk"),
                "protobuf": version("protobuf"),
                "py_trees": version("py_trees"),
            },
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
        help="Reuse an existing directory containing the behavior-tree wheel and sdist",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path for a sanitized behavior-tree delivery manifest",
    )
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="Require a clean Git worktree before validating the candidate",
    )
    return parser.parse_args()


def validate_archive(
    path: Path,
    *,
    kind: Literal["wheel", "sdist"],
) -> None:
    """Require public package members and reject sensitive archive entries."""
    members = archive_members(path, kind)
    for required in REQUIRED_ARCHIVE_MEMBERS:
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
            raise RuntimeError(f"{path.name} contains forbidden sensitive member {member}")


def validate_wheel_metadata(path: Path) -> None:
    """Require the exact frozen runtime dependency set and package version."""
    try:
        with zipfile.ZipFile(path) as archive:
            metadata_members = sorted(
                name
                for name in archive.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            )
            if len(metadata_members) != 1:
                raise RuntimeError(f"{path.name} must contain exactly one dist-info METADATA")
            raw_metadata = archive.read(metadata_members[0])
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"cannot read {path.name} metadata: {exc}") from exc
    message = Parser(policy=compat32).parsestr(raw_metadata.decode("utf-8"))
    if message.get("Name") != DISTRIBUTION:
        raise RuntimeError(f"{path.name} has unexpected Name metadata")
    if message.get("Version") != EXPECTED_VERSION:
        raise RuntimeError(f"{path.name} has unexpected Version metadata")
    raw_requirements = message.get_all("Requires-Dist", [])
    requirements = [Requirement(raw) for raw in raw_requirements]
    actual = {
        str(canonicalize_name(requirement.name)): str(requirement.specifier)
        for requirement in requirements
    }
    if actual != EXPECTED_DEPENDENCIES:
        raise RuntimeError(
            f"{path.name} dependencies are {actual!r}, expected {EXPECTED_DEPENDENCIES!r}"
        )


def collect_artifact(
    dist_dir: Path,
    *,
    kind: Literal["wheel", "sdist"],
) -> Artifact:
    """Find, validate, and hash the single requested behavior-tree artifact."""
    if kind == "wheel":
        path = find_one(
            sorted(dist_dir.glob(f"{ARTIFACT_PREFIX}-{EXPECTED_VERSION}-*.whl")),
            f"{DISTRIBUTION} wheel in {dist_dir}",
        )
    else:
        path = find_one(
            sorted(dist_dir.glob(f"{ARTIFACT_PREFIX}-{EXPECTED_VERSION}.tar.gz")),
            f"{DISTRIBUTION} sdist in {dist_dir}",
        )
    validate_archive(path, kind=kind)
    if kind == "wheel":
        validate_wheel_metadata(path)
    return Artifact(name=path.name, kind=kind, path=path, sha256=sha256_file(path))


def validate_probe(summary: dict[str, object], *, label: str) -> None:
    """Validate the installed metadata and site-packages origins."""
    versions = require_mapping(summary.get("versions"), f"{label} versions")
    expected_versions = {
        DISTRIBUTION: EXPECTED_VERSION,
        "command-platform-sdk": "0.1.0",
        "protobuf": "7.37.1",
        "py_trees": "2.3.0",
    }
    if versions != expected_versions:
        raise RuntimeError(f"{label} versions are {versions!r}, expected {expected_versions!r}")
    origins = require_mapping(summary.get("module_origins"), f"{label} module origins")
    expected_origins = {IMPORT_ROOT, "command_platform_sdk", "py_trees", "protobuf"}
    if set(origins) != expected_origins:
        raise RuntimeError(
            f"{label} module origins are {sorted(origins)!r}, expected {sorted(expected_origins)!r}"
        )
    for name, raw_origin in origins.items():
        origin = require_str(raw_origin, f"{label} module origin {name}")
        if not origin.startswith("site-packages/"):
            raise RuntimeError(f"{label} module {name} did not import from site-packages")
    require_str(summary.get("python_version"), f"{label} python_version")


def run_install_probe(
    artifact: Path,
    *,
    dependency_artifacts: list[Path],
    label: str,
    temporary_root: Path,
) -> dict[str, object]:
    """Install one artifact into an empty environment and exercise the package."""
    python = create_venv(temporary_root / f"{label}-venv")
    install_files(
        python,
        [artifact, *dependency_artifacts],
        cwd=temporary_root,
        label=f"{label} isolated install",
    )
    require_installed_workspace(
        python,
        (DISTRIBUTION, "command-platform-sdk"),
        cwd=temporary_root,
        label=f"{label} workspace closure",
    )
    require_pip_check(
        python,
        cwd=temporary_root,
        label=f"{label} pip check",
    )
    summary = run_json_program(
        python,
        PROBE_PROGRAM,
        cwd=temporary_root,
        label=f"{label} installed package probe",
    )
    validate_probe(summary, label=label)
    return summary


def main() -> int:
    """Build or reuse candidate artifacts and verify both delivery formats."""
    args = parse_args()
    try:
        source_identity = git_source_identity(require_clean=bool(args.require_clean))
        with temporary_workspace() as temp_dir:
            temporary_root = Path(temp_dir)
            if args.dist_dir is None:
                dist_dir = temporary_root / "dist"
                build_distributions(dist_dir)
            else:
                dist_dir = cast(Path, args.dist_dir).expanduser().resolve()
            wheel = collect_artifact(dist_dir, kind="wheel")
            sdist = collect_artifact(dist_dir, kind="sdist")
            sdist_wheel = build_wheel_from_sdist(
                sdist.path,
                out_dir=temporary_root / "sdist-rebuilt",
                cwd=temporary_root,
            )
            validate_wheel_metadata(sdist_wheel)
            sdk_wheel = find_one(
                sorted(dist_dir.glob(f"command_platform_sdk-{EXPECTED_VERSION}-*.whl")),
                f"command-platform-sdk wheel in {dist_dir}",
            )
            wheel_probe = run_install_probe(
                wheel.path,
                dependency_artifacts=[sdk_wheel],
                label="wheel",
                temporary_root=temporary_root,
            )
            sdist_probe = run_install_probe(
                sdist_wheel,
                dependency_artifacts=[sdk_wheel],
                label="sdist-rebuilt",
                temporary_root=temporary_root,
            )
            report: dict[str, object] = {
                "schema_version": 1,
                "source": source_identity,
                "artifacts": [
                    {
                        "name": artifact.name,
                        "kind": artifact.kind,
                        "sha256": artifact.sha256,
                    }
                    for artifact in (wheel, sdist)
                ],
                "rebuilt_sdist_wheel": {
                    "name": sdist_wheel.name,
                    "sha256": sha256_file(sdist_wheel),
                },
                "runtime_dependency_artifacts": [
                    {
                        "name": sdk_wheel.name,
                        "sha256": sha256_file(sdk_wheel),
                    }
                ],
                "probes": {
                    "wheel": wheel_probe,
                    "sdist_rebuilt_wheel": sdist_probe,
                },
                "checks": {
                    "wheel_installed_outside_repository": True,
                    "sdist_rebuilt_and_installed_outside_repository": True,
                    "exact_dependency_metadata": True,
                    "no_business_workspace_packages": True,
                    "api_import_and_tick": True,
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
                "Behavior-tree delivery check passed: wheel and sdist-rebuilt wheel "
                "installed in isolated environments with exact dependencies and no Core."
            )
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
