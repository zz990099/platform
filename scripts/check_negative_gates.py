#!/usr/bin/env python3
"""Prove that format, static-type, and import-boundary gates reject bad inputs."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPORT_CHECKER = ROOT / "scripts" / "check_import_boundaries.py"


def run(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a check and capture its output without using a shell."""
    return subprocess.run(
        command,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def verify_format_gate(temp_root: Path) -> None:
    """Confirm Ruff format rejects an unformatted Python file."""
    ruff_bin = Path(sys.executable).with_name("ruff")
    sample = temp_root / "format_negative.py"
    sample.write_text("value=1+2\n", encoding="utf-8")
    result = run([str(ruff_bin), "format", "--isolated", "--check", str(sample)], temp_root)
    if result.returncode == 0 or "would be reformatted" not in result.stdout + result.stderr:
        raise RuntimeError(
            f"E03 format negative was not rejected as expected:\n{result.stdout}\n{result.stderr}"
        )
    print("E03 format negative rejected as expected.")


def verify_type_gate(temp_root: Path) -> None:
    """Confirm Pyright strict rejects a return-type mismatch."""
    pyright_bin = Path(sys.executable).with_name("pyright")
    project_root = temp_root / "type_project"
    project_root.mkdir()
    source = project_root / "type_negative.py"
    source.write_text(
        "def wrong_return(value: int) -> str:\n    return value\n",
        encoding="utf-8",
    )
    config = project_root / "pyrightconfig.json"
    config.write_text(
        json.dumps(
            {
                "pythonVersion": "3.12",
                "typeCheckingMode": "strict",
                "include": ["type_negative.py"],
            }
        ),
        encoding="utf-8",
    )
    result = run(
        [str(pyright_bin), "--project", str(config)],
        project_root,
    )
    output = result.stdout + result.stderr
    if result.returncode == 0 or "type_negative.py" not in output:
        raise RuntimeError(f"E03 static-type negative was not rejected as expected:\n{output}")
    print("E03 static-type negative rejected as expected.")


def verify_import_gate(temp_root: Path) -> None:
    """Confirm the boundary checker rejects an SDK import of action utilities."""
    import_root = temp_root / "import_project"
    (import_root / "pyproject.toml").parent.mkdir(parents=True)
    (import_root / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["middleware/sdk"]\n',
        encoding="utf-8",
    )
    sdk_root = import_root / "middleware" / "sdk"
    sdk_root.mkdir(parents=True)
    (sdk_root / "pyproject.toml").write_text(
        '[project]\nname = "command-platform-sdk"\nversion = "0.1.0"\n\n'
        "[tool.hatch.build.targets.wheel]\n"
        'packages = ["src/command_platform_sdk"]\n',
        encoding="utf-8",
    )
    source = import_root / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad_import.py"
    source.parent.mkdir(parents=True)
    source.write_text("import command_platform_action_utils\n", encoding="utf-8")
    behavior_tree_source = (
        import_root / "middleware" / "sdk" / "src" / "command_platform_sdk" / "bad_bt.py"
    )
    behavior_tree_source.write_text(
        "import command_platform_behavior_tree\n",
        encoding="utf-8",
    )
    result = run(
        [
            sys.executable,
            str(IMPORT_CHECKER),
            "--root",
            str(import_root),
        ],
        temp_root,
    )
    output = result.stdout + result.stderr
    if (
        result.returncode == 0
        or "forbidden import root 'command_platform_action_utils'" not in output
        or "forbidden import root 'command_platform_behavior_tree'" not in output
    ):
        raise RuntimeError(f"E03 import-boundary negative was not rejected as expected:\n{output}")

    behavior_tree_root = temp_root / "behavior_tree_import_project"
    member = behavior_tree_root / "modules" / "common" / "behavior_tree"
    (behavior_tree_root / "pyproject.toml").parent.mkdir(parents=True)
    (behavior_tree_root / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["modules/common/behavior_tree"]\n',
        encoding="utf-8",
    )
    member.mkdir(parents=True)
    (member / "pyproject.toml").write_text(
        '[project]\nname = "command-platform-behavior-tree"\nversion = "0.1.0"\n\n'
        "[tool.hatch.build.targets.wheel]\n"
        'packages = ["src/command_platform_behavior_tree"]\n',
        encoding="utf-8",
    )
    bad_source = member / "src" / "command_platform_behavior_tree" / "bad.py"
    bad_source.parent.mkdir(parents=True)
    bad_source.write_text("import device_manager\n", encoding="utf-8")
    behavior_tree_result = run(
        [
            sys.executable,
            str(IMPORT_CHECKER),
            "--root",
            str(behavior_tree_root),
        ],
        temp_root,
    )
    behavior_tree_output = behavior_tree_result.stdout + behavior_tree_result.stderr
    if (
        behavior_tree_result.returncode == 0
        or "forbidden import root 'device_manager'" not in behavior_tree_output
    ):
        raise RuntimeError(
            "E03 behavior-tree import negative was not rejected as expected:\n"
            f"{behavior_tree_output}"
        )
    print("E03 import-boundary negatives for SDK and behavior tree were rejected as expected.")


def main() -> int:
    """Run all E03 negative samples and return the process exit status."""
    try:
        with tempfile.TemporaryDirectory(prefix="cp-negative-gates-") as temp_dir:
            temp_root = Path(temp_dir)
            verify_format_gate(temp_root)
            verify_type_gate(temp_root)
            verify_import_gate(temp_root)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("All negative quality gates were caught by their expected tools.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
