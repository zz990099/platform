#!/usr/bin/env python3
"""Check clean TS/Python generation and bidirectional Web Protobuf samples."""

from __future__ import annotations

import hashlib
import importlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import yaml
from google.protobuf import any_pb2, empty_pb2

import command_platform.web
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.web.v1 import gateway_pb2

ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "web"
GENERATED_ROOT = WEB_ROOT / "src" / "generated"
SAMPLES_ROOT = ROOT / "tests" / "fixtures" / "proto" / "web-samples"
EVENT_ARTIFACT_ROOT = WEB_ROOT / ".artifacts" / "stage2" / "phase4"
MAX_UINT64 = (1 << 64) - 1
ABOVE_JS_SAFE_INTEGER = (1 << 53) + 1


class ProtocolSampleError(RuntimeError):
    """Raised when generation or cross-language sample validation fails."""


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    label: str,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise ProtocolSampleError(f"{label} failed:\n{output.strip()}")
    return result


def snapshot_ts(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    if not root.is_dir():
        return snapshot
    for path in sorted(root.rglob("*.ts")):
        relative = path.relative_to(root).as_posix()
        snapshot[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def check_ts_generation(temporary_root: Path) -> dict[str, str]:
    generated = temporary_root / "ts-generation"
    run(
        [
            "buf",
            "generate",
            "--template",
            "buf.web.gen.yaml",
            "-o",
            str(generated),
        ],
        cwd=ROOT,
        label="Web Protobuf-ES generation",
    )
    fresh_root = generated / "web" / "src" / "generated"
    committed = snapshot_ts(GENERATED_ROOT)
    fresh = snapshot_ts(fresh_root)
    if committed != fresh:
        changed = sorted(
            path
            for path in committed.keys() | fresh.keys()
            if committed.get(path) != fresh.get(path)
        )
        raise ProtocolSampleError(
            "generated TypeScript is stale; run `buf generate --template buf.web.gen.yaml`:\n"
            + "\n".join(f" - {path}" for path in changed)
        )
    if not committed:
        raise ProtocolSampleError("no generated TypeScript files were discovered")
    return committed


def generate_sample_types(temporary_root: Path) -> Path:
    generated = temporary_root / "sample-types"
    template = {
        "version": "v2",
        "plugins": [
            {
                "protoc_builtin": "python",
                "protoc_path": str(ROOT / "scripts" / "protoc"),
                "out": "python",
            },
            {
                "local": str(WEB_ROOT / "node_modules" / ".bin" / "protoc-gen-es"),
                "out": "ts",
                "opt": ["target=ts"],
                "include_imports": True,
            },
        ],
    }
    template_path = temporary_root / "samples.gen.yaml"
    template_path.write_text(
        yaml.safe_dump(template, sort_keys=False),
        encoding="utf-8",
    )
    run(
        [
            "buf",
            "lint",
            str(SAMPLES_ROOT),
        ],
        cwd=ROOT,
        label="Web sample Protobuf lint",
    )
    run(
        [
            "buf",
            "generate",
            str(SAMPLES_ROOT),
            "--template",
            str(template_path),
            "-o",
            str(generated),
        ],
        cwd=ROOT,
        label="Web sample type generation",
    )
    return generated


def load_sample_module(generated: Path) -> ModuleType:
    python_root = generated / "python"
    sample_web_root = str(python_root / "command_platform" / "web")
    command_platform.web.__path__.append(sample_web_root)
    try:
        return importlib.import_module("command_platform.web.samples.v1.samples_pb2")
    finally:
        command_platform.web.__path__.remove(sample_web_root)


def write_bytes(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)


def write_python_samples(
    directory: Path,
    sample_module: ModuleType,
) -> None:
    samples = cast(Any, sample_module)
    boundary_type = samples.BoundarySamples
    empty_type = samples.Empty

    boundary_false = boundary_type(
        revision=ABOVE_JS_SAFE_INTEGER,
        accepted=False,
        local_id="map2",
        text="你好平台🌐",
        items=[],
    )
    boundary_false.payload.Pack(empty_type())
    assert boundary_false.HasField("accepted")
    assert boundary_false.accepted is False
    assert not boundary_false.HasField("label")
    write_bytes(directory / "boundary_false.bin", boundary_false.SerializeToString())

    boundary_unset = boundary_type(text="unset")
    assert not boundary_unset.HasField("accepted")
    assert boundary_unset.WhichOneof("selection") is None
    write_bytes(directory / "boundary_unset.bin", boundary_unset.SerializeToString())

    feedback = any_pb2.Any()
    feedback.Pack(empty_pb2.Empty())
    summary = task_pb2.TaskSummary(
        task_id="task-large",
        task_type="move_to",
        status=task_pb2.TASK_STATUS_RUNNING,
        revision=MAX_UINT64,
        feedback=feedback,
    )
    write_bytes(directory / "task_summary.bin", summary.SerializeToString())

    ready_payload = any_pb2.Any()
    ready_payload.Pack(empty_pb2.Empty())
    ready = gateway_pb2.GatewayEvent(
        event_type="ready",
        payload=ready_payload,
    )
    write_bytes(directory / "gateway_event_empty.bin", ready.SerializeToString())

    absent_payload = gateway_pb2.GatewayEvent(event_type="interaction.changed")
    assert not absent_payload.HasField("payload")
    write_bytes(directory / "gateway_event_absent.bin", absent_payload.SerializeToString())

    gateway_error = gateway_pb2.GatewayError(
        code="INVALID_REQUEST",
        message="请求无效",
        field="task_type",
    )
    assert not gateway_error.HasField("request_id")
    write_bytes(directory / "gateway_error.bin", gateway_error.SerializeToString())

    params = move_to_pb2.MoveToParams(
        device_id="UAV-001",
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id="map2",
                x=1.25,
                y=2.5,
                z=0.0,
            )
        ),
        speed_mps=1.5,
    )
    packed_params = any_pb2.Any()
    packed_params.Pack(params)
    submit = task_control_pb2.SubmitTaskRequest(
        request_id="request-sample",
        task_type="move_to",
        params=packed_params,
    )
    write_bytes(directory / "submit_request.bin", submit.SerializeToString())


def run_typescript_samples(
    sample_root: Path,
    *,
    generated: Path,
) -> None:
    env = os.environ.copy()
    env["WEB_PROTOCOL_SAMPLES_ROOT"] = str(sample_root)
    env["WEB_PROTOCOL_SAMPLE_TYPES_ROOT"] = str(generated)
    run(
        [
            "pnpm",
            "exec",
            "vitest",
            "run",
            "src/protocol/webProtocolSamples.test.ts",
        ],
        cwd=WEB_ROOT,
        env=env,
        label="TypeScript Web protocol samples",
    )


def verify_typescript_samples(
    directory: Path,
    sample_module: ModuleType,
) -> None:
    samples = cast(Any, sample_module)
    boundary_type = samples.BoundarySamples

    boundary_false = boundary_type.FromString((directory / "boundary_false.bin").read_bytes())
    assert boundary_false.revision == ABOVE_JS_SAFE_INTEGER
    assert boundary_false.HasField("accepted")
    assert boundary_false.accepted is False
    assert not boundary_false.HasField("label")
    assert boundary_false.WhichOneof("selection") == "local_id"
    assert boundary_false.local_id == "map2"
    assert boundary_false.text == "你好平台🌐"
    assert list(boundary_false.items) == []
    assert boundary_false.HasField("payload")
    assert boundary_false.payload.TypeName() == "command_platform.web.samples.v1.Empty"
    assert boundary_false.payload.value == b""

    boundary_unset = boundary_type.FromString((directory / "boundary_unset.bin").read_bytes())
    assert not boundary_unset.HasField("accepted")
    assert not boundary_unset.HasField("label")
    assert boundary_unset.WhichOneof("selection") is None
    assert not boundary_unset.HasField("payload")

    summary = task_pb2.TaskSummary.FromString((directory / "task_summary.bin").read_bytes())
    assert summary.revision == MAX_UINT64
    assert summary.task_id == "task-大整数"
    assert summary.status == task_pb2.TASK_STATUS_RUNNING
    assert summary.HasField("feedback")
    assert summary.feedback.TypeName() == "google.protobuf.Empty"
    assert summary.feedback.value == b""

    event = gateway_pb2.GatewayEvent.FromString((directory / "gateway_event.bin").read_bytes())
    assert event.event_type == "interaction.changed"
    assert event.HasField("payload")
    assert event.payload.TypeName() == "command_platform.web.v1.GatewayError"
    error = gateway_pb2.GatewayError.FromString(event.payload.value)
    assert error.code == "INVALID_REQUEST"
    assert error.message == "请求无效"
    assert error.HasField("field")
    assert error.field == "task_type"
    assert not error.HasField("request_id")


def main() -> int:
    EVENT_ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="web-protocol-samples-",
        dir=EVENT_ARTIFACT_ROOT,
    ) as temporary_root_name:
        temporary_root = Path(temporary_root_name)
        generated_snapshot = check_ts_generation(temporary_root)
        generated_samples = generate_sample_types(temporary_root)
        sample_module = load_sample_module(generated_samples)
        python_dir = temporary_root / "python-samples"
        typescript_dir = temporary_root / "typescript-samples"
        write_python_samples(python_dir, sample_module)
        run_typescript_samples(
            temporary_root,
            generated=generated_samples,
        )
        verify_typescript_samples(typescript_dir, sample_module)

    print(
        "Web protocol samples passed: "
        f"{len(generated_snapshot)} generated TS files, "
        "Python -> TypeScript and TypeScript -> Python boundary values/presence verified."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ProtocolSampleError, AssertionError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
