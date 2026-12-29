"""Run the delivered-site Playwright acceptance suite outside the container."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from tests.support.phase8_bundle import BundleAcceptanceError

ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = ROOT / "web"


def run_browser_acceptance(
    site_url: str,
    access_mode: str,
    *,
    report_path: Path,
    junit_path: Path,
    timeout_s: float = 300.0,
) -> dict[str, object]:
    """Run the package-external Playwright suite and return its JSON report."""
    if access_mode not in {"local", "lan"}:
        raise BundleAcceptanceError(f"unsupported access mode: {access_mode!r}")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "GATEWAY_URL": site_url,
            "PHASE8_ACCESS_MODE": access_mode,
            "PHASE8_E2E_REPORT": str(report_path),
            "PLAYWRIGHT_JUNIT_OUTPUT": str(junit_path),
        }
    )
    command = [
        "pnpm",
        "exec",
        "playwright",
        "test",
        "--config",
        "playwright.bundle.config.ts",
        "e2e-bundle/bundle-flow.spec.ts",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=WEB_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise BundleAcceptanceError(
            f"delivered-bundle Playwright suite exceeded {timeout_s:g}s"
        ) from exc
    if result.returncode != 0:
        detail = (result.stdout + "\n" + result.stderr).strip()
        if len(detail) > 8000:
            detail = detail[-8000:]
        raise BundleAcceptanceError(
            f"delivered-bundle Playwright suite exited {result.returncode}:\n{detail}"
        )
    if not report_path.is_file():
        raise BundleAcceptanceError("Playwright suite did not write its JSON report")
    raw: object = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise BundleAcceptanceError("Playwright report must be a JSON object")
    return dict(cast(Mapping[str, object], raw))


def compact_report(report: Mapping[str, object]) -> str:
    """Return deterministic compact JSON suitable for a JUnit property."""
    return json.dumps(dict(report), sort_keys=True, separators=(",", ":"))


__all__ = ["compact_report", "run_browser_acceptance"]
