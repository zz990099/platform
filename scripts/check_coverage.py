#!/usr/bin/env python3
"""Validate coverage.py JSON output against scoped and changed-line thresholds."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

HUNK_PATTERN = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class ScopePolicy:
    """Coverage thresholds and path patterns for one logical scope."""

    name: str
    include: tuple[str, ...]
    line_min: float
    branch_min: float
    required: bool


@dataclass(frozen=True)
class ScopeEvaluation:
    """Coverage measurements and failures for one scope."""

    name: str
    line_min: float
    branch_min: float
    line_percent: float
    branch_percent: float
    covered_lines: int
    statements: int
    covered_branches: int
    branches: int
    files: tuple[tuple[str, float, float], ...]
    errors: tuple[str, ...]

    def as_json(self) -> dict[str, object]:
        """Return a JSON-serializable representation."""
        return {
            "name": self.name,
            "line_min": self.line_min,
            "branch_min": self.branch_min,
            "line_percent": round(self.line_percent, 2),
            "branch_percent": round(self.branch_percent, 2),
            "covered_lines": self.covered_lines,
            "statements": self.statements,
            "covered_branches": self.covered_branches,
            "branches": self.branches,
            "files": [
                {
                    "path": path,
                    "line_percent": round(line_percent, 2),
                    "branch_percent": round(branch_percent, 2),
                }
                for path, line_percent, branch_percent in self.files
            ],
            "errors": list(self.errors),
        }


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage-json", type=Path, required=True)
    parser.add_argument(
        "--policy",
        type=Path,
        default=None,
        help="Coverage policy JSON (defaults to <root>/coverage-policy.json)",
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Git baseline for changed executable-line coverage",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON summary output path",
    )
    return parser.parse_args()


def normalize_path(raw_path: str, root: Path) -> str:
    """Normalize a coverage or git path to a POSIX path relative to root."""
    path = Path(raw_path)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()
    normalized = raw_path[2:] if raw_path.startswith("./") else raw_path
    return normalized.replace("\\", "/")


def matches_any(relative_path: str, patterns: tuple[str, ...]) -> bool:
    """Return whether a repo-relative path matches any policy glob."""
    return any(fnmatch.fnmatch(relative_path, pattern) for pattern in patterns)


def percentage(covered: int, total: int) -> float:
    """Return a percentage, treating no measured branches as complete."""
    if total == 0:
        return 0.0
    return covered * 100.0 / total


def branch_percentage(covered: int, total: int) -> float:
    """Return branch coverage, treating a branchless scope as complete."""
    if total == 0:
        return 100.0
    return covered * 100.0 / total


def require_object(value: object, label: str) -> dict[str, object]:
    """Require a JSON value to be an object and preserve value types."""
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return cast(dict[str, object], value)


def require_number(value: object, label: str) -> float:
    """Require a JSON number and reject booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    return float(value)


def load_policy(path: Path) -> tuple[list[ScopePolicy], tuple[str, ...], float]:
    """Load and validate a coverage policy document."""
    raw_payload: object = json.loads(path.read_text(encoding="utf-8"))
    payload = require_object(raw_payload, "coverage policy")
    if payload.get("schema_version") != 1:
        raise ValueError("coverage policy must be an object with schema_version=1")
    raw_scopes_value = payload.get("scopes")
    if not isinstance(raw_scopes_value, list) or not raw_scopes_value:
        raise ValueError("coverage policy requires a non-empty scopes list")

    scopes: list[ScopePolicy] = []
    for raw_scope_value in cast(list[object], raw_scopes_value):
        raw_scope = require_object(raw_scope_value, "coverage scope")
        include_value = raw_scope.get("include")
        if (
            not isinstance(include_value, list)
            or not include_value
            or not all(
                isinstance(pattern, str) and pattern
                for pattern in cast(list[object], include_value)
            )
        ):
            raise ValueError("every coverage scope requires non-empty string include globs")
        name = raw_scope.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("every coverage scope requires a non-empty name")
        required = raw_scope.get("required")
        if not isinstance(required, bool):
            raise ValueError("every coverage scope requires bool required")
        scopes.append(
            ScopePolicy(
                name=name,
                include=tuple(cast(list[str], include_value)),
                line_min=require_number(raw_scope.get("line_min"), "line_min"),
                branch_min=require_number(raw_scope.get("branch_min"), "branch_min"),
                required=required,
            )
        )

    changed_min = require_number(
        payload.get("changed_lines_min", 90.0),
        "changed_lines_min",
    )
    raw_exclude_value = payload.get("exclude", [])
    if not isinstance(raw_exclude_value, list) or not all(
        isinstance(pattern, str) and pattern for pattern in cast(list[object], raw_exclude_value)
    ):
        raise ValueError("coverage policy exclude must be a list of non-empty strings")
    exclude = tuple(cast(list[str], raw_exclude_value))
    return scopes, exclude, changed_min


def load_coverage_file_entries(coverage_path: Path, root: Path) -> dict[str, dict[str, Any]]:
    """Load coverage JSON file entries keyed by normalized repository path."""
    raw_payload: object = json.loads(coverage_path.read_text(encoding="utf-8"))
    payload = require_object(raw_payload, "coverage JSON")
    raw_files_value = payload.get("files")
    if not isinstance(raw_files_value, dict) or not raw_files_value:
        raise ValueError("coverage JSON contains no measured files")
    raw_meta_value = payload.get("meta")
    if (
        not isinstance(raw_meta_value, dict)
        or cast(dict[str, object], raw_meta_value).get("branch_coverage") is not True
    ):
        raise ValueError("coverage JSON must be generated with branch coverage enabled")
    raw_files = cast(dict[object, object], raw_files_value)

    entries: dict[str, dict[str, Any]] = {}
    for raw_path, raw_entry in raw_files.items():
        if not isinstance(raw_path, str) or not isinstance(raw_entry, dict):
            raise ValueError("coverage JSON file entries must be objects")
        entries[normalize_path(raw_path, root)] = cast(dict[str, Any], raw_entry)
    return entries


def evaluate_scope(
    policy: ScopePolicy,
    coverage_entries: dict[str, dict[str, Any]],
    exclude: tuple[str, ...],
) -> ScopeEvaluation:
    """Measure one scope and produce threshold failures."""
    matched = [
        (path, entry)
        for path, entry in sorted(coverage_entries.items())
        if matches_any(path, policy.include) and not matches_any(path, exclude)
    ]
    covered_lines = 0
    statements = 0
    covered_branches = 0
    branches = 0
    file_stats: list[tuple[str, float, float]] = []

    for path, entry in matched:
        summary = cast(dict[str, Any], entry["summary"])
        file_covered_lines = int(summary["covered_lines"])
        file_statements = int(summary["num_statements"])
        file_covered_branches = int(summary["covered_branches"])
        file_branches = int(summary["num_branches"])
        covered_lines += file_covered_lines
        statements += file_statements
        covered_branches += file_covered_branches
        branches += file_branches
        file_stats.append(
            (
                path,
                percentage(file_covered_lines, file_statements),
                branch_percentage(file_covered_branches, file_branches),
            )
        )

    line_pct = percentage(covered_lines, statements)
    branch_pct = branch_percentage(covered_branches, branches)
    errors: list[str] = []
    if policy.required and (not matched or statements == 0):
        errors.append(
            f"scope '{policy.name}' has no measured statements; "
            "missing or zero-test data is not accepted"
        )
    elif matched and statements > 0:
        if line_pct < policy.line_min:
            errors.append(
                f"scope '{policy.name}' line coverage {line_pct:.2f}% "
                f"is below {policy.line_min:.2f}%"
            )
        if branch_pct < policy.branch_min:
            errors.append(
                f"scope '{policy.name}' branch coverage {branch_pct:.2f}% "
                f"is below {policy.branch_min:.2f}%"
            )

    return ScopeEvaluation(
        name=policy.name,
        line_min=policy.line_min,
        branch_min=policy.branch_min,
        line_percent=line_pct,
        branch_percent=branch_pct,
        covered_lines=covered_lines,
        statements=statements,
        covered_branches=covered_branches,
        branches=branches,
        files=tuple(file_stats),
        errors=tuple(errors),
    )


def git_added_lines(root: Path, base_ref: str) -> dict[str, set[int]]:
    """Return added line numbers per path from the base ref to the worktree."""
    result = subprocess.run(
        [
            "git",
            "diff",
            "--no-renames",
            "--unified=0",
            "--no-color",
            "--diff-filter=AMR",
            base_ref,
            "--",
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git diff failed for {base_ref}")

    added: dict[str, set[int]] = defaultdict(set)
    current_file: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
            continue
        match = HUNK_PATTERN.match(line)
        if match is None or current_file is None:
            continue
        start = int(match.group(1))
        count = int(match.group(2) or "1")
        if count > 0:
            added[current_file].update(range(start, start + count))
    return dict(added)


def evaluate_changed_lines(
    root: Path,
    base_ref: str,
    scopes: list[ScopePolicy],
    exclude: tuple[str, ...],
    coverage_entries: dict[str, dict[str, Any]],
    minimum: float,
) -> tuple[dict[str, object], list[str]]:
    """Measure coverage of executable lines added or modified since base_ref."""
    patterns = tuple(pattern for scope in scopes for pattern in scope.include)
    changed_by_file = git_added_lines(root, base_ref)
    covered = 0
    total = 0
    file_details: list[dict[str, object]] = []
    errors: list[str] = []

    for raw_path, added_lines in sorted(changed_by_file.items()):
        relative_path = normalize_path(raw_path, root)
        if (
            not matches_any(relative_path, patterns)
            or matches_any(relative_path, exclude)
            or not relative_path.endswith(".py")
        ):
            continue
        entry = coverage_entries.get(relative_path)
        if entry is None:
            if (root / relative_path).exists():
                total += len(added_lines)
                errors.append(f"changed production file has no coverage record: {relative_path}")
                file_details.append(
                    {
                        "path": relative_path,
                        "covered": 0,
                        "total": len(added_lines),
                        "missing_lines": sorted(added_lines),
                    }
                )
            continue

        executed = {int(line) for line in entry.get("executed_lines", [])}
        missing = {int(line) for line in entry.get("missing_lines", [])}
        executable = executed | missing
        changed_executable = sorted(added_lines & executable)
        if not changed_executable:
            continue
        changed_covered = sorted(set(changed_executable) & executed)
        changed_missing = sorted(set(changed_executable) - executed)
        covered += len(changed_covered)
        total += len(changed_executable)
        file_details.append(
            {
                "path": relative_path,
                "covered": len(changed_covered),
                "total": len(changed_executable),
                "missing_lines": changed_missing,
            }
        )

    percent = 100.0 if total == 0 else covered * 100.0 / total
    if total > 0 and percent < minimum:
        errors.append(f"changed executable lines coverage {percent:.2f}% is below {minimum:.2f}%")
    return (
        {
            "base_ref": base_ref,
            "minimum": minimum,
            "covered": covered,
            "total": total,
            "percent": round(percent, 2),
            "files": file_details,
        },
        errors,
    )


def main() -> int:
    """Run all coverage checks and return a process exit status."""
    args = parse_args()
    root = args.root.resolve()
    coverage_path = args.coverage_json.resolve()
    policy_path = (
        args.policy.resolve()
        if args.policy is not None
        else (root / "coverage-policy.json").resolve()
    )

    try:
        scopes, exclude, changed_min = load_policy(policy_path)
        coverage_entries = load_coverage_file_entries(coverage_path, root)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"Coverage check failed: {exc}", file=sys.stderr)
        return 1

    evaluations = [evaluate_scope(scope, coverage_entries, exclude) for scope in scopes]
    errors: list[str] = []
    for policy, evaluation in zip(scopes, evaluations, strict=True):
        if not policy.required and not evaluation.files:
            print(f"Scope {evaluation.name}: not present (optional)")
            continue
        print(
            f"Scope {evaluation.name}: line {evaluation.line_percent:.2f}% "
            f"(min {evaluation.line_min:.2f}%), branch {evaluation.branch_percent:.2f}% "
            f"(min {evaluation.branch_min:.2f}%), statements={evaluation.statements}, "
            f"branches={evaluation.branches}, files={len(evaluation.files)}"
        )
        for path, line_pct, branch_pct in evaluation.files:
            print(f"  {path}: line {line_pct:.2f}%, branch {branch_pct:.2f}%")
        errors.extend(evaluation.errors)

    changed_summary: dict[str, object] | None = None
    if args.base_ref:
        try:
            changed_summary, changed_errors = evaluate_changed_lines(
                root,
                args.base_ref,
                scopes,
                exclude,
                coverage_entries,
                changed_min,
            )
        except (OSError, RuntimeError) as exc:
            errors.append(f"changed-lines check could not run: {exc}")
        else:
            errors.extend(changed_errors)
            print(
                "Changed executable lines: "
                f"{changed_summary['covered']}/{changed_summary['total']} "
                f"({changed_summary['percent']:.2f}%, min {changed_min:.2f}%)"
            )
            for detail in cast(list[dict[str, object]], changed_summary["files"]):
                missing_lines = cast(list[int], detail["missing_lines"])
                if missing_lines:
                    print(f"  {detail['path']}: missing changed lines {missing_lines}")

    passed = not errors
    summary = {
        "schema_version": 1,
        "passed": passed,
        "exclude": list(exclude),
        "scopes": [evaluation.as_json() for evaluation in evaluations],
        "changed_lines": changed_summary,
        "errors": errors,
    }
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if errors:
        print("Coverage checks failed:", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1
    print("Coverage checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
