"""E05 subprocess coverage collection fault-injection tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.support.coverage_gate import (
    SITECUSTOMIZE_DIR,
    run_coverage_check,
    write_policy,
)

pytestmark = pytest.mark.fault


def test_e05_missing_server_then_full_subprocess_collection(tmp_path: Path) -> None:
    """Subprocess collection starts incomplete and passes after both sentinels run."""
    project = tmp_path / "coverage-project"
    combined_dir = tmp_path / "combined-coverage"
    project.mkdir()
    combined_dir.mkdir()

    for role in ("client", "server"):
        (project / f"{role}_target.py").write_text(
            "from __future__ import annotations\n"
            "\n"
            f"def {role}_sentinel(flag: bool) -> str:\n"
            "    if flag:\n"
            f'        return "{role}-hit"\n'
            f'    return "{role}-fallback"\n'
            "\n"
            f'assert {role}_sentinel(True) == "{role}-hit"\n'
            f'assert {role}_sentinel(False) == "{role}-fallback"\n',
            encoding="utf-8",
        )

    (project / "entry.py").write_text(
        "from __future__ import annotations\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "role = sys.argv[1]\n"
        'target = Path(__file__).with_name(f"{role}_target.py")\n'
        "subprocess.run([sys.executable, str(target)], check=True)\n",
        encoding="utf-8",
    )
    coveragerc = project / ".coveragerc"
    coveragerc.write_text(
        "[run]\nbranch = True\nparallel = True\n",
        encoding="utf-8",
    )
    policy = tmp_path / "policy.json"
    write_policy(
        policy,
        [
            {
                "name": "client",
                "include": ["client_target.py"],
                "line_min": 100.0,
                "branch_min": 100.0,
                "required": True,
            },
            {
                "name": "server",
                "include": ["server_target.py"],
                "line_min": 100.0,
                "branch_min": 100.0,
                "required": True,
            },
        ],
    )

    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(SITECUSTOMIZE_DIR)
        if not existing_pythonpath
        else f"{SITECUSTOMIZE_DIR}{os.pathsep}{existing_pythonpath}"
    )
    env["COVERAGE_PROCESS_START"] = str(coveragerc)
    combined_data = combined_dir / ".coverage"
    coverage_json = project / "coverage.json"

    def collect_role(role: str) -> Path:
        role_data = tmp_path / f"coverage-{role}"
        role_data.mkdir(exist_ok=True)
        role_env = env.copy()
        role_env["COVERAGE_FILE"] = str(role_data / ".coverage")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "run",
                "--parallel-mode",
                "entry.py",
                role,
            ],
            cwd=project,
            env=role_env,
            check=True,
        )
        return role_data

    def combine_and_report(role_dirs: list[Path]) -> None:
        combined_env = env.copy()
        combined_env["COVERAGE_FILE"] = str(combined_data)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "combine",
                "--keep",
                *(str(path) for path in role_dirs),
            ],
            cwd=project,
            env=combined_env,
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "json",
                "-o",
                str(coverage_json),
            ],
            cwd=project,
            env=combined_env,
            check=True,
        )

    client_data = collect_role("client")
    combine_and_report([client_data])
    incomplete = run_coverage_check(
        root=project,
        coverage_json=coverage_json,
        policy=policy,
    )
    assert incomplete.returncode == 1
    assert "scope 'server' has no measured statements" in incomplete.stderr

    server_data = collect_role("server")
    combine_and_report([client_data, server_data])
    complete = run_coverage_check(
        root=project,
        coverage_json=coverage_json,
        policy=policy,
    )
    assert complete.returncode == 0, complete.stderr

    payload: dict[str, Any] = json.loads(coverage_json.read_text(encoding="utf-8"))
    files: dict[str, Any] = payload["files"]
    for role in ("client", "server"):
        matching = [
            entry for path, entry in files.items() if Path(path).name == f"{role}_target.py"
        ]
        assert len(matching) == 1
        executed = set(matching[0]["executed_lines"])
        source_lines = (project / f"{role}_target.py").read_text(encoding="utf-8").splitlines()
        sentinel_line = next(
            index for index, line in enumerate(source_lines, start=1) if f'return "{role}-' in line
        )
        assert sentinel_line in executed
