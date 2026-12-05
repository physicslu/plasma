#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python_dir="${repo_root}/software/python"
web_dir="${repo_root}/controller/web"

printf '[render-build] Installing Plasma Python runtime dependencies\n'
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
python "${repo_root}/controller/utilities/install/control-station-wheelhouse.py" stage-source \
  --project "${python_dir}" --output "${stage}/source"
python -m pip install --disable-pip-version-check --force-reinstall "${stage}/source[controller]"
rm -rf -- "$stage"
trap - EXIT

printf '[render-build] Installing locked Web build dependencies\n'
npm run install:ci --prefix "${web_dir}"

printf '[render-build] Building source-tree-independent Control Station Console/BFF runtime\n'
npm run build:product --prefix "${web_dir}"
test -f "${web_dir}/dist/standalone/server.js"

# Build-time trusted Publisher; runtime never imports engineering sources.
catalog_dir="${web_dir}/dist/product-catalog"
mkdir -p "${catalog_dir}"
candidate="$(mktemp -d "${catalog_dir}/.publish.XXXXXX")"
trap 'rm -rf -- "$candidate"' EXIT
python "${repo_root}/controller/packaging/tools/control-station-runtime.py" publish-catalog \
  --output "${candidate}/product.sqlite3" > "${candidate}/product-revision.json"
mv -f "${candidate}/product.sqlite3" "${catalog_dir}/product.sqlite3"
mv -f "${candidate}/product-revision.json" "${catalog_dir}/product-revision.json"
printf '[render-build] Render Control Station runtime is ready\n'
