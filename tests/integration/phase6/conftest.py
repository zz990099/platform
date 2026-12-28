"""Shared build fixture for P6-08 real-site browser tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WEB_ROOT = ROOT / "web"


@pytest.fixture(scope="session")
def built_web() -> Path:
    """Build the locked Web workspace once and return the production index."""
    result = subprocess.run(
        ["pnpm", "run", "build"],
        cwd=WEB_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Web production build failed with status {result.returncode}:\n"
            f"{result.stdout}\n{result.stderr}"
        )
    index = WEB_ROOT / "dist" / "index.html"
    if not index.is_file():
        raise RuntimeError(f"Web production build did not create {index}")
    return index
