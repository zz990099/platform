#!/usr/bin/env python3
"""Run Buf lint, generated-file consistency, breaking, and Action option checks."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED_ROOTS = (
    Path("sdk/src/command_platform_sdk/platform"),
    Path("contracts/src/command_platform"),
    Path("adapters/mock/src/mock_adapter/contracts"),
)
CORE_BASELINE_PATHS = ("buf.yaml", "sdk/proto", "contracts/proto")
OPTIONAL_MODULE_PATHS = ("adapters/mock/proto",)
PROTO_MODULE_PATHS = ("sdk/proto", "contracts/proto", "adapters/mock/proto")
FIXED_BASELINE = ROOT / "tests" / "fixtures" / "proto" / "phase1-initial"
ACTION_OPTION_CHECK = ROOT / "scripts" / "check_action_options.py"


def parse_args() -> argparse.Namespace:
    """Parse an optional base commit or baseline directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base",
        nargs="?",
        default=None,
        help="Base Git commit/tag or prepared proto workspace directory",
    )
    return parser.parse_args()


def run(
    command: list[str],
    *,
    cwd: Path = ROOT,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run one command and return its captured output."""
    return subprocess.run(
        command,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def require_success(result: subprocess.CompletedProcess[str], label: str) -> None:
    """Raise a concise error when a required command fails."""
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(f"{label} failed:\n{output.strip()}")


def is_proto_workspace(path: Path) -> bool:
    """Return whether a directory contains the repository proto workspace."""
    return all((path / relative).exists() for relative in CORE_BASELINE_PATHS)


def git_has_proto_workspace(ref: str) -> bool:
    """Return whether a Git revision contains the proto workspace paths."""
    for relative in CORE_BASELINE_PATHS:
        result = run(
            ["git", "cat-file", "-e", f"{ref}:{relative}"],
            check=False,
        )
        if result.returncode != 0:
            return False
    return True


def export_git_baseline(ref: str, destination: Path) -> Path:
    """Export only the baseline proto workspace from one Git revision."""
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / "baseline.tar"
    archive_paths: list[str] = list(CORE_BASELINE_PATHS)
    for optional_path in OPTIONAL_MODULE_PATHS:
        result = run(
            ["git", "cat-file", "-e", f"{ref}:{optional_path}"],
            check=False,
        )
        if result.returncode == 0:
            archive_paths.append(optional_path)
    result = subprocess.run(
        ["git", "archive", "--format=tar", ref, "--", *archive_paths],
        cwd=ROOT,
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git archive {ref} failed:\n{result.stderr.decode('utf-8', errors='replace').strip()}"
        )
    archive.write_bytes(result.stdout)
    try:
        with tarfile.open(archive, mode="r") as tar:
            tar.extractall(destination, filter="data")
    finally:
        archive.unlink(missing_ok=True)
    return destination


def resolve_baseline(base_argument: str | None, temporary_root: Path) -> Path:
    """Resolve a prepared baseline directory or export it from Git."""
    configured_dir = os.environ.get("BASE_PROTO_DIR")
    if configured_dir:
        directory = Path(configured_dir).expanduser().resolve()
        if not is_proto_workspace(directory):
            raise RuntimeError(
                "BASE_PROTO_DIR must contain buf.yaml, sdk/proto, and contracts/proto"
            )
        return directory

    requested = base_argument or os.environ.get("BASE_REF") or None
    if requested is not None:
        path = Path(requested).expanduser()
        if path.is_dir():
            resolved = path.resolve()
            if not is_proto_workspace(resolved):
                raise RuntimeError(f"baseline directory lacks proto workspace files: {resolved}")
            return resolved

    git_ref = requested or "origin/main"
    existence = run(["git", "rev-parse", "--verify", git_ref], check=False)
    if existence.returncode != 0:
        if requested is not None:
            raise RuntimeError(f"base ref or baseline directory does not exist: {requested}")
    elif git_has_proto_workspace(git_ref):
        return export_git_baseline(git_ref, temporary_root / "baseline")

    if is_proto_workspace(FIXED_BASELINE):
        print(f"Base contains no proto workspace; using fixed baseline {FIXED_BASELINE}")
        return FIXED_BASELINE
    raise RuntimeError(
        "no proto workspace in the base revision and no fixed baseline fixture is available"
    )


def generated_snapshot(root: Path) -> dict[str, str]:
    """Hash every standard generated Python and stub file under one root."""
    snapshot: dict[str, str] = {}
    for generated_relative_root in GENERATED_ROOTS:
        generated_root = root / generated_relative_root
        for pattern in ("**/*_pb2.py", "**/*_pb2.pyi"):
            for path in sorted(generated_root.glob(pattern)):
                if not path.is_file():
                    continue
                relative = path.relative_to(root)
                snapshot[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def check_generated_consistency(temporary_root: Path) -> None:
    """Generate into a temporary tree and compare exact file contents."""
    workspace_snapshot = generated_snapshot(ROOT)
    generated_root = temporary_root / "generated"
    generated_root.mkdir()
    result = run(
        ["buf", "generate", "-o", str(generated_root)],
        check=False,
    )
    require_success(result, "buf generate")

    temporary_snapshot: dict[str, str] = {}
    for relative in workspace_snapshot:
        generated_path = generated_root / relative
        if generated_path.is_file():
            temporary_snapshot[relative] = hashlib.sha256(generated_path.read_bytes()).hexdigest()

    # Also discover newly generated files absent from the working tree.
    for suffix in ("*_pb2.py", "*_pb2.pyi"):
        for generated_path in generated_root.rglob(suffix):
            relative = generated_path.relative_to(generated_root).as_posix()
            temporary_snapshot[relative] = hashlib.sha256(generated_path.read_bytes()).hexdigest()

    if workspace_snapshot != temporary_snapshot:
        changed = sorted(
            {
                path
                for path in workspace_snapshot.keys() | temporary_snapshot.keys()
                if workspace_snapshot.get(path) != temporary_snapshot.get(path)
            }
        )
        raise RuntimeError(
            "generated Protobuf files are stale; run `buf generate` and commit the result:\n"
            + "\n".join(f" - {path}" for path in changed)
        )


def main() -> int:
    """Run all protobuf contract checks and return the process exit code."""
    args = parse_args()
    try:
        lint = run(["buf", "lint"], check=False)
        require_success(lint, "buf lint")
        print("Buf lint passed.")

        with tempfile.TemporaryDirectory(prefix="cp-proto-check-") as temp_dir:
            temporary_root = Path(temp_dir)
            check_generated_consistency(temporary_root)
            print("Generated Python and pyi files match Buf output.")

            baseline_dir = resolve_baseline(args.base, temporary_root)
            compared: list[str] = []
            skipped: list[str] = []
            for module_path in PROTO_MODULE_PATHS:
                if not (Path(".") / module_path).is_dir():
                    continue
                baseline_module = baseline_dir / module_path
                if not baseline_module.is_dir():
                    skipped.append(module_path)
                    continue
                breaking = run(
                    ["buf", "breaking", module_path, "--against", str(baseline_module)],
                    check=False,
                )
                require_success(breaking, f"buf breaking for {module_path}")
                compared.append(module_path)
            print("Buf breaking passed for " + ", ".join(compared) + f" against {baseline_dir}.")
            if skipped:
                print(
                    "Buf breaking skipped new module(s) absent from baseline: "
                    + ", ".join(skipped)
                    + "."
                )

            baseline_image = temporary_root / "baseline.binpb"
            current_image = temporary_root / "current.binpb"
            for source, output, label in (
                (baseline_dir, baseline_image, "baseline descriptor"),
                (Path("."), current_image, "current descriptor"),
            ):
                result = run(
                    [
                        "buf",
                        "build",
                        str(source),
                        "--as-file-descriptor-set",
                        "-o",
                        str(output),
                    ],
                    check=False,
                )
                require_success(result, label)

            option_check = run(
                [
                    sys.executable,
                    str(ACTION_OPTION_CHECK),
                    "--baseline",
                    str(baseline_image),
                    "--current",
                    str(current_image),
                ],
                check=False,
            )
            require_success(option_check, "Action option compatibility check")
            print((option_check.stdout or "").strip())
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
