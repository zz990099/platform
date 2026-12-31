"""E04 coverage-gate, changed-line, and missing-report tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.coverage_gate import (
    CHECK_COVERAGE,
    ROOT,
    coverage_summary,
    run_coverage_check,
    write_policy,
)

pytestmark = pytest.mark.unit


def test_e04_high_line_low_branch_coverage_fails_branch_gate(tmp_path: Path) -> None:
    """A line-covered scope still fails when a conditional branch is missing."""
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "version": "7.18.0",
                    "branch_coverage": True,
                },
                "files": {
                    "demo.py": {
                        "executed_lines": [1, 2, 3, 4],
                        "missing_lines": [],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=4,
                            statements=4,
                            covered_branches=1,
                            branches=2,
                        ),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "demo",
                "include": ["demo.py"],
                "line_min": 90.0,
                "branch_min": 85.0,
                "required": True,
            }
        ],
    )

    result = run_coverage_check(
        root=tmp_path,
        coverage_json=coverage_json,
        policy=policy,
    )
    assert result.returncode == 1
    assert "scope 'demo' branch coverage 50.00% is below 85.00%" in result.stderr
    assert "demo.py: line 100.00%, branch 50.00%" in result.stdout


def test_line_only_coverage_report_fails_branch_mode_gate(tmp_path: Path) -> None:
    """A report generated without branch tracking cannot pass the branch policy."""
    coverage_json = tmp_path / "line-only.json"
    coverage_json.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "version": "7.18.0",
                    "branch_coverage": False,
                },
                "files": {
                    "demo.py": {
                        "executed_lines": [1, 2, 3, 4],
                        "missing_lines": [],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=4,
                            statements=4,
                            covered_branches=0,
                            branches=0,
                        ),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "demo",
                "include": ["demo.py"],
                "line_min": 90.0,
                "branch_min": 85.0,
                "required": True,
            }
        ],
    )

    result = run_coverage_check(
        root=tmp_path,
        coverage_json=coverage_json,
        policy=policy,
    )
    assert result.returncode == 1
    assert "coverage JSON must be generated with branch coverage enabled" in result.stderr


def test_changed_lines_gate_fails_below_threshold(tmp_path: Path) -> None:
    """Changed executable lines are measured independently from scope totals."""
    project = tmp_path / "git-project"
    module = project / "middleware" / "sdk" / "src" / "command_platform_sdk" / "module.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "def baseline() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(
        ["git", "add", "middleware/sdk/src/command_platform_sdk/module.py"],
        cwd=project,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "baseline",
        ],
        cwd=project,
        check=True,
    )
    module.write_text(
        "def baseline() -> int:\n"
        "    return 1\n"
        "\n"
        "def added(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 1\n"
        "    return 2\n",
        encoding="utf-8",
    )

    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "version": "7.18.0",
                    "branch_coverage": True,
                },
                "files": {
                    "middleware/sdk/src/command_platform_sdk/module.py": {
                        "executed_lines": [1, 2, 4, 5, 6],
                        "missing_lines": [7],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=5,
                            statements=6,
                            covered_branches=0,
                            branches=0,
                        ),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "sdk",
                "include": ["middleware/sdk/src/command_platform_sdk/*"],
                "line_min": 0.0,
                "branch_min": 0.0,
                "required": True,
            }
        ],
    )

    result = subprocess.run(
        [
            sys.executable,
            str(CHECK_COVERAGE),
            "--root",
            str(project),
            "--coverage-json",
            str(coverage_json),
            "--policy",
            str(policy),
            "--base-ref",
            "HEAD",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "changed executable lines coverage 75.00% is below 90.00%" in result.stderr
    assert "missing changed lines [7]" in result.stdout


def test_pure_file_move_is_measured_as_changed_executable_lines(tmp_path: Path) -> None:
    """Rename detection cannot turn a source move into a zero-input change gate."""
    project = tmp_path / "git-project"
    old_path = project / "legacy" / "module.py"
    old_path.parent.mkdir(parents=True)
    old_path.write_text("VALUE = 1\nOTHER = 2\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(
        ["git", "add", "legacy/module.py"],
        cwd=project,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "baseline",
        ],
        cwd=project,
        check=True,
    )

    new_path = project / "middleware" / "sdk" / "src" / "command_platform_sdk" / "module.py"
    new_path.parent.mkdir(parents=True)
    old_path.rename(new_path)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)

    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "version": "7.18.0",
                    "branch_coverage": True,
                },
                "files": {
                    "middleware/sdk/src/command_platform_sdk/module.py": {
                        "executed_lines": [],
                        "missing_lines": [1, 2],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=0,
                            statements=2,
                            covered_branches=0,
                            branches=0,
                        ),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "sdk",
                "include": ["middleware/sdk/src/command_platform_sdk/*"],
                "line_min": 0.0,
                "branch_min": 0.0,
                "required": True,
            }
        ],
    )

    result = subprocess.run(
        [
            sys.executable,
            str(CHECK_COVERAGE),
            "--root",
            str(project),
            "--coverage-json",
            str(coverage_json),
            "--policy",
            str(policy),
            "--base-ref",
            "HEAD",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "changed executable lines coverage 0.00% is below 90.00%" in result.stderr
    assert "Changed executable lines: 0/2" in result.stdout


def test_missing_or_empty_coverage_report_fails(tmp_path: Path) -> None:
    """A missing or empty coverage report is never accepted as passing."""
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "demo",
                "include": ["demo.py"],
                "line_min": 90.0,
                "branch_min": 85.0,
                "required": True,
            }
        ],
    )

    missing = run_coverage_check(
        root=tmp_path,
        coverage_json=tmp_path / "missing.json",
        policy=policy,
    )
    assert missing.returncode == 1
    assert "Coverage check failed:" in missing.stderr

    empty_report = tmp_path / "empty.json"
    empty_report.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "branch_coverage": True,
                },
                "files": {},
            }
        ),
        encoding="utf-8",
    )
    empty = run_coverage_check(
        root=tmp_path,
        coverage_json=empty_report,
        policy=policy,
    )
    assert empty.returncode == 1
    assert "coverage JSON contains no measured files" in empty.stderr


def test_generated_pb2_is_excluded_from_scope_and_changed_lines(tmp_path: Path) -> None:
    """Standard generated files are omitted from scope and changed-line gates."""
    project = tmp_path / "git-project"
    source_root = project / "middleware" / "sdk" / "src" / "command_platform_sdk"
    source_root.mkdir(parents=True)
    generated = source_root / "contract_pb2.py"
    handwritten = source_root / "module.py"
    generated.write_text("VALUE = 1\n", encoding="utf-8")
    handwritten.write_text("def value() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(
        [
            "git",
            "add",
            "middleware/sdk/src/command_platform_sdk/contract_pb2.py",
            "middleware/sdk/src/command_platform_sdk/module.py",
        ],
        cwd=project,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "baseline",
        ],
        cwd=project,
        check=True,
    )
    generated.write_text("VALUE = 1\nVALUE += 1\n", encoding="utf-8")

    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(
            {
                "meta": {
                    "format": 3,
                    "version": "7.18.0",
                    "branch_coverage": True,
                },
                "files": {
                    "middleware/sdk/src/command_platform_sdk/module.py": {
                        "executed_lines": [1, 2],
                        "missing_lines": [],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=2,
                            statements=2,
                            covered_branches=0,
                            branches=0,
                        ),
                    },
                    "middleware/sdk/src/command_platform_sdk/contract_pb2.py": {
                        "executed_lines": [],
                        "missing_lines": [1, 2],
                        "excluded_lines": [],
                        "summary": coverage_summary(
                            covered_lines=0,
                            statements=2,
                            covered_branches=0,
                            branches=0,
                        ),
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "sdk",
                "include": ["middleware/sdk/src/command_platform_sdk/*"],
                "line_min": 100.0,
                "branch_min": 100.0,
                "required": True,
            }
        ],
        exclude=["**/*_pb2.py"],
    )

    result = subprocess.run(
        [
            sys.executable,
            str(CHECK_COVERAGE),
            "--root",
            str(project),
            "--coverage-json",
            str(coverage_json),
            "--policy",
            str(policy),
            "--base-ref",
            "HEAD",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Changed executable lines: 0/0" in result.stdout
