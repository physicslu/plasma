#!/usr/bin/env bash
# RAO-3A-2: fixed legacy entrypoint, same-checkout implementation.
set -Eeuo pipefail
script_path="$(readlink -f "${BASH_SOURCE[0]}")"
repo="$(cd "$(dirname "$script_path")/.." && pwd)"
exec bash "$repo/tools/engineering/diagnostics/plasma-codex-z2-readiness-inner.sh" "$@"
