"""Integration coverage for the isolated Router pytest fixture."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.router import RouterEndpoint

ROOT = Path(__file__).resolve().parents[2]
ROUTER_CHECK = ROOT / "scripts" / "check_router_runtime.py"

pytestmark = pytest.mark.integration


def test_isolated_router_round_trip(isolated_router: RouterEndpoint) -> None:
    """The fixture owns a Router that carries a real client-to-client sample."""
    result = subprocess.run(
        [
            sys.executable,
            str(ROUTER_CHECK),
            "--endpoint",
            isolated_router.endpoint,
            "--timeout",
            "10",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Router runtime check passed" in result.stdout
