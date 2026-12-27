"""Helpers for invoking the real coverage gate from tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK_COVERAGE = ROOT / "scripts" / "check_coverage.py"
SITECUSTOMIZE_DIR = ROOT / "tests" / "support"


def coverage_summary(
    *,
    covered_lines: int,
    statements: int,
    covered_branches: int,
    branches: int,
) -> dict[str, object]:
    """Build the summary object expected by coverage.py JSON."""
    return {
        "covered_lines": covered_lines,
        "num_statements": statements,
        "percent_covered": covered_lines * 100.0 / max(statements, 1),
        "percent_covered_display": str(round(covered_lines * 100.0 / max(statements, 1))),
        "missing_lines": statements - covered_lines,
        "excluded_lines": 0,
        "num_branches": branches,
        "covered_branches": covered_branches,
        "percent_branches_covered": covered_branches * 100.0 / max(branches, 1),
        "percent_branches_covered_display": str(round(covered_branches * 100.0 / max(branches, 1))),
    }


def write_policy(
    path: Path,
    scopes: list[dict[str, object]],
    *,
    exclude: list[str] | None = None,
) -> None:
    """Write a minimal coverage policy for one test."""
    payload: dict[str, object] = {
        "schema_version": 1,
        "scopes": scopes,
        "changed_lines_min": 90.0,
    }
    if exclude is not None:
        payload["exclude"] = exclude
    path.write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )


def run_coverage_check(
    *,
    root: Path,
    coverage_json: Path,
    policy: Path,
    base_ref: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke the real coverage gate and capture its result."""
    command = [
        sys.executable,
        str(CHECK_COVERAGE),
        "--root",
        str(root),
        "--coverage-json",
        str(coverage_json),
        "--policy",
        str(policy),
    ]
    if base_ref is not None:
        command.extend(["--base-ref", base_ref])
    return subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
