#!/usr/bin/env bash
set -Eeuo pipefail

# Stable external Render Dashboard / Blueprint command. Single implementation in demo/tools.
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec bash "${repo_root}/demo/tools/render-build.sh" "$@"
