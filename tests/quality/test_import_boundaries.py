"""Positive and negative coverage for workspace import-boundary checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_import_boundaries.py"
FORBIDDEN_SAMPLE = """\
import command_platform_utils
"""

pytestmark = pytest.mark.unit


def test_real_workspace_passes_boundary_check() -> None:
    """The checked-in workspace has no dependency-direction violations."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(ROOT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Import boundary checks passed" in result.stdout


def test_sdk_importing_utils_is_rejected(tmp_path: Path) -> None:
    """A negative sample proves the boundary checker catches reversals."""
    source_file = tmp_path / "sdk" / "src" / "command_platform_sdk" / "bad.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(FORBIDDEN_SAMPLE, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "forbidden import root 'command_platform_utils'" in result.stderr
