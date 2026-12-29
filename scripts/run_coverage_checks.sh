#!/usr/bin/env bash
set -euo pipefail

base_ref="${1:-}"
out="${COVERAGE_OUT_DIR:-$PWD/.artifacts/phase1/coverage}"
mkdir -p "$out"

python3 - "$out" <<'PY'
from pathlib import Path
import sys

out_dir = Path(sys.argv[1])
for pattern in (
    ".coverage*",
    "coverage.json",
    "coverage.xml",
    "coverage-summary.json",
    "tests.xml",
):
    for data_file in out_dir.glob(pattern):
        if data_file.is_file() or data_file.is_symlink():
            data_file.unlink()
PY

export PYTHONPATH="$PWD/tests/support"
export COVERAGE_PROCESS_START="$PWD/.coveragerc"
export COVERAGE_FILE="$out/.coverage"

uv run --locked coverage run --parallel-mode -m pytest \
  -m "(unit or contract or integration or fault) and not phase7_soak and not phase8_acceptance" \
  --junitxml="$out/tests.xml"
uv run --locked coverage combine
uv run --locked coverage json -o "$out/coverage.json"
uv run --locked coverage xml -o "$out/coverage.xml"

coverage_args=(
  --coverage-json "$out/coverage.json"
  --output "$out/coverage-summary.json"
)
if [[ -n "$base_ref" ]]; then
  coverage_args+=(--base-ref "$base_ref")
fi
uv run --locked python scripts/check_coverage.py "${coverage_args[@]}"
