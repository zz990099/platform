#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/build_mock_image.sh --version VERSION [options]

Build the single linux/amd64 command-platform Mock runtime image from a clean
working tree.

Options:
  --version VERSION      Required public application version (for example 0.1.0)
  --zenohd PATH          zenohd v1.10.2 executable
  --output DIR           New output directory under .artifacts/phase8/ or .artifacts/stage2/
  --tag IMAGE[:TAG]      Docker image tag (default: command-platform-mock:<version>)
  --index-url URL        PyPI index used during image build (default: USTC mirror)
  -h, --help             Show this help
EOF
}

version=""
zenohd_bin="${ZENOHD_BIN:-}"
output=""
tag=""
pip_index_url="${PIP_INDEX_URL:-https://pypi.mirrors.ustc.edu.cn/simple}"
base_image="m.daocloud.io/docker.io/library/python:3.12.13-slim-bookworm"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      [[ $# -ge 2 ]] || { echo "--version requires a value" >&2; exit 2; }
      version="$2"
      shift 2
      ;;
    --zenohd)
      [[ $# -ge 2 ]] || { echo "--zenohd requires a value" >&2; exit 2; }
      zenohd_bin="$2"
      shift 2
      ;;
    --output)
      [[ $# -ge 2 ]] || { echo "--output requires a value" >&2; exit 2; }
      output="$2"
      shift 2
      ;;
    --tag)
      [[ $# -ge 2 ]] || { echo "--tag requires a value" >&2; exit 2; }
      tag="$2"
      shift 2
      ;;
    --index-url)
      [[ $# -ge 2 ]] || { echo "--index-url requires a value" >&2; exit 2; }
      pip_index_url="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "$version" ]]; then
  echo "--version is required" >&2
  exit 2
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"
cd "${repo_root}"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "build_mock_image: working tree must be clean" >&2
  exit 2
fi

for command_name in docker git pnpm python3 uv; do
  command -v "${command_name}" >/dev/null 2>&1 || {
    echo "build_mock_image: required command not found: ${command_name}" >&2
    exit 2
  }
done

if [[ -z "$zenohd_bin" ]]; then
  zenohd_bin="${repo_root}/.artifacts/toolchain/router-image/zenohd"
fi
if [[ "${zenohd_bin}" != /* ]]; then
  zenohd_bin="${repo_root}/${zenohd_bin}"
fi
if [[ ! -x "$zenohd_bin" ]]; then
  echo "build_mock_image: zenohd executable not found or not executable: ${zenohd_bin}" >&2
  exit 2
fi

if [[ -z "$output" ]]; then
  output="${repo_root}/.artifacts/phase8/image-build-${version}"
fi
if [[ "${output}" != /* ]]; then
  output="${repo_root}/${output}"
fi
case "${output}" in
  "${repo_root}/.artifacts/phase8/"* | "${repo_root}/.artifacts/stage2/"*) ;;
  *)
    echo "build_mock_image: --output must be under .artifacts/phase8/ or .artifacts/stage2/" >&2
    exit 2
    ;;
esac
if [[ -e "$output" ]]; then
  echo "build_mock_image: output path already exists: ${output}" >&2
  exit 2
fi
if [[ -z "$tag" ]]; then
  tag="command-platform-mock:${version}"
fi

context="${output}/context"
mkdir -p \
  "${context}/wheels" \
  "${context}/web" \
  "${context}/config" \
  "${context}/bin" \
  "${context}/router"

all_wheels="${output}/all-wheels"
uv build --all-packages --wheel --out-dir "${all_wheels}"
uv run --locked python scripts/check_site_packages.py \
  --roots-file "${repo_root}/deploy/mock/roots.toml" \
  --dist-dir "${all_wheels}" \
  --workspace-root "${repo_root}" \
  --deploy-dir "${repo_root}/deploy/mock" \
  --output-dir "${context}/wheels" \
  --report "${output}/site-selection.json"

mapfile -t selected_packages < <(
  python3 - "${output}/site-selection.json" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for item in report["closure"]:
    print(item["name"])
PY
)
if [[ "${#selected_packages[@]}" -eq 0 ]]; then
  echo "build_mock_image: site selection produced no packages" >&2
  exit 1
fi
export_package_args=()
for package in "${selected_packages[@]}"; do
  export_package_args+=(--package "${package}")
done
uv export \
  --locked \
  "${export_package_args[@]}" \
  --no-dev \
  --no-emit-workspace \
  --format requirements-txt \
  --output-file "${context}/requirements.txt"

(
  cd "${repo_root}/web"
  pnpm install --frozen-lockfile
  pnpm run build
)

cp -R "${repo_root}/web/dist/." "${context}/web/"
cp "${repo_root}/deploy/mock/Dockerfile" "${context}/Dockerfile"
cp "${repo_root}/deploy/mock/.dockerignore" "${context}/.dockerignore"
cp "${repo_root}/deploy/mock/supervisord.conf" "${context}/supervisord.conf"
find "${repo_root}/deploy/mock/bin" -maxdepth 1 -type f -exec cp {} "${context}/bin/" \;
cp "${repo_root}/deploy/mock/config/"* "${context}/config/"
cp "${repo_root}/configs/frames.yaml" "${context}/config/frames.yaml"
cp "$zenohd_bin" "${context}/router/zenohd"
chmod 0755 "${context}/router/zenohd" "${context}/bin/wait-for-port"

router_version="$("${context}/router/zenohd" --version)"
if [[ "${router_version}" != "zenohd v1.10.2"* ]]; then
  echo "build_mock_image: expected zenohd v1.10.2, got: ${router_version}" >&2
  exit 1
fi

commit="$(git rev-parse HEAD)"
docker build \
  --platform linux/amd64 \
  --build-arg "VERSION=${version}" \
  --build-arg "VCS_REF=${commit}" \
  --build-arg "PIP_INDEX_URL=${pip_index_url}" \
  --tag "${tag}" \
  "${context}"

image_id="$(docker image inspect --format '{{.Id}}' "${tag}")"
image_platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "${tag}")"
base_digest="$(docker image inspect --format '{{index .RepoDigests 0}}' "${base_image}")"
python_version="$(docker run --rm --entrypoint /opt/platform/venv/bin/python "${tag}" --version)"
supervisor_version="$(docker run --rm --entrypoint /usr/bin/supervisord "${tag}" --version)"

python3 - \
  "${output}/image.json" \
  "${tag}" \
  "${image_id}" \
  "${image_platform}" \
  "${version}" \
  "${commit}" \
  "${base_image}" \
  "${base_digest}" \
  "${router_version}" \
  "${python_version}" \
  "${supervisor_version}" \
  "${pip_index_url}" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

manifest_path = Path(sys.argv[1])
context = manifest_path.parent / "context"
wheels = sorted((context / "wheels").glob("*.whl"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


payload = {
    "schema_version": 1,
    "version": sys.argv[5],
    "source_commit": sys.argv[6],
    "image_ref": sys.argv[2],
    "image_id": sys.argv[3],
    "platform": sys.argv[4],
    "base_image": sys.argv[7],
    "base_digest": sys.argv[8],
    "router_version": sys.argv[9],
    "python_version": sys.argv[10],
    "supervisor_version": sys.argv[11],
    "pypi_index_url": sys.argv[12],
    "requirements_sha256": sha256(context / "requirements.txt"),
    "site_selection_sha256": sha256(manifest_path.parent / "site-selection.json"),
    "wheels": {wheel.name: sha256(wheel) for wheel in wheels},
    "web_files": {
        path.relative_to(context / "web").as_posix(): sha256(path)
        for path in sorted((context / "web").rglob("*"))
        if path.is_file()
    },
}
manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY

echo "Built ${tag} (${image_id})"
echo "Manifest: ${output}/image.json"
