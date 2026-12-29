#!/usr/bin/env bash
# Shared host-side helpers for the offline bundle. Callers enable strict shell mode.

BUNDLE_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export BUNDLE_ROOT
COMPOSE_COMMAND=(
  docker compose
  --env-file "${BUNDLE_ROOT}/.env"
  -f "${BUNDLE_ROOT}/compose.yaml"
)

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

compose() {
  "${COMPOSE_COMMAND[@]}" "$@"
}

env_value() {
  local key="$1"
  local file="${2:-${BUNDLE_ROOT}/.env}"
  [[ -f "${file}" ]] || return 1
  awk -v key="${key}" '
    BEGIN { found=0; value=""; bad=0 }
    {
      line=$0
      sub(/\r$/, "", line)
      if (line ~ /^[[:space:]]*#/ || line ~ /^[[:space:]]*$/) next
      pos=index(line, "=")
      if (pos <= 1) { bad=1; next }
      name=substr(line, 1, pos - 1)
      val=substr(line, pos + 1)
      if (name !~ /^[A-Za-z_][A-Za-z0-9_]*$/) { bad=1; next }
      sub(/^[[:space:]]+/, "", val)
      sub(/[[:space:]]+$/, "", val)
      if (length(val) >= 2) {
        first=substr(val, 1, 1)
        last=substr(val, length(val), 1)
        if ((first == "\"" && last == "\"") || (first == "\047" && last == "\047")) {
          val=substr(val, 2, length(val) - 2)
        }
      }
      if (name == key) { value=val; found=1 }
    }
    END {
      if (bad) exit 3
      if (!found) exit 2
      print value
    }
  ' "${file}"
}
