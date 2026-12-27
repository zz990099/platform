#!/usr/bin/env python3
"""Install SDK and contracts wheels into an isolated environment and import them."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VALIDATION_PROGRAM = """\
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import command_platform_sdk
from command_platform.contracts.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import (
    ActionSpec,
    LiveRouter,
    Node,
    Service,
    ServiceCallError,
    ServiceClient,
    ServiceProtocolError,
    ServiceRejectedError,
    ServiceSpec,
    ServiceTimeoutError,
    ServiceUnavailableError,
    action_endpoints,
    validate_uid,
)
from command_platform_sdk.platform.contract.v1 import options_pb2

assert version("command-platform-sdk") == "0.1.0"
assert version("command-platform-contracts") == "0.1.0"
assert "site-packages" in Path(command_platform_sdk.__file__).parts
assert "site-packages" in Path(compute_pb2.__file__).parts
assert Node.__module__ == "command_platform_sdk.node"
assert LiveRouter.__module__ == "command_platform_sdk.live"
assert Service.__module__ == "command_platform_sdk.service"
assert ServiceClient.__module__ == "command_platform_sdk.service"
assert issubclass(ServiceRejectedError, ServiceCallError)
assert issubclass(ServiceTimeoutError, ServiceCallError)
assert issubclass(ServiceUnavailableError, ServiceCallError)
assert issubclass(ServiceProtocolError, ServiceCallError)
assert validate_uid("wheel/check") == "wheel/check"
assert action_endpoints("wheel/check").get_result == "wheel/check/get_result"
contracts_spec = find_spec("command_platform")
assert contracts_spec is not None
assert contracts_spec.submodule_search_locations is not None
contracts_root = Path(next(iter(contracts_spec.submodule_search_locations)))
assert (contracts_root / "py.typed").is_file()

compute_method = (
    compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
)
action_spec: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    compute_method,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)
assert action_spec.contract == "command_platform.contracts.v1.Calculator.Compute"

ping_method = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
ping_spec: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    ping_method,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
assert ping_spec.contract == "command_platform.contracts.v1.Calculator.Ping"

telemetry = telemetry_pb2.Telemetry(source_id="wheel-check", value=1.5, sequence=2)
assert telemetry_pb2.Telemetry.FromString(telemetry.SerializeToString()) == telemetry
assert options_pb2.action.number == 51001
print("Isolated SDK/contracts wheel install and binding check passed.")
"""


def parse_args() -> argparse.Namespace:
    """Parse an optional pre-built wheel directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        default=None,
        help="Directory containing command_platform_sdk and command_platform_contracts wheels",
    )
    return parser.parse_args()


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one command and return its captured output."""
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def require_success(result: subprocess.CompletedProcess[str], label: str) -> None:
    """Raise a concise error when an isolated install step fails."""
    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(f"{label} failed:\n{output.strip()}")


def find_wheel(wheel_dir: Path, stem: str) -> Path:
    """Return one built wheel matching a distribution stem."""
    matches = sorted(wheel_dir.glob(f"{stem}-*.whl"))
    if len(matches) != 1:
        raise RuntimeError(
            f"expected one wheel matching {stem}-*.whl in {wheel_dir}, found {len(matches)}"
        )
    return matches[0]


def build_wheels(wheel_dir: Path) -> None:
    """Build SDK and contracts wheels without relying on pre-existing artifacts."""
    for source in ("sdk", "contracts"):
        result = run(
            ["uv", "build", source, "--wheel", "--out-dir", str(wheel_dir)],
            cwd=ROOT,
        )
        require_success(result, f"uv build {source}")


def main() -> int:
    """Verify wheels install and import without workspace paths on sys.path."""
    args = parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="cp-contract-install-") as temp_dir:
            temporary_root = Path(temp_dir)
            wheel_dir = (
                args.wheel_dir.expanduser().resolve()
                if args.wheel_dir is not None
                else temporary_root / "wheels"
            )
            wheel_dir.mkdir(parents=True, exist_ok=True)
            if args.wheel_dir is None:
                build_wheels(wheel_dir)
            sdk_wheel = find_wheel(wheel_dir, "command_platform_sdk")
            contracts_wheel = find_wheel(wheel_dir, "command_platform_contracts")

            venv_dir = temporary_root / "venv"
            result = run(
                ["uv", "venv", "--python", sys.executable, str(venv_dir)],
                cwd=temporary_root,
            )
            require_success(result, "uv venv")
            venv_python = venv_dir / "bin" / "python"

            result = run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(venv_python),
                    str(sdk_wheel),
                    str(contracts_wheel),
                ],
                cwd=temporary_root,
            )
            require_success(result, "uv pip install contract wheels")

            clean_env = os.environ.copy()
            clean_env.pop("PYTHONPATH", None)
            clean_env.pop("VIRTUAL_ENV", None)
            result = run(
                [str(venv_python), "-I", "-c", VALIDATION_PROGRAM],
                cwd=temporary_root,
                env=clean_env,
            )
            require_success(result, "isolated wheel validation")
            print((result.stdout or "").strip())
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
