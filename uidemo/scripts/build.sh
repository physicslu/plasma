#!/usr/bin/env bash
# Single entry point for fresh CI, Cloudflare and local static builds.
set -euo pipefail
cd "$(dirname "$0")/.."
uidemo="$PWD"
repo="$(cd .. && pwd)"
commit="$(git -C "$repo" rev-parse HEAD)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT

# Cloudflare may skip its automatic install. Use the committed lockfile.
echo '[uidemo] Installing locked frontend dependencies'
npm ci --include=dev

# Build-side only: reuse the existing canonical Product publisher.
# Never use a live database, a previous public snapshot or a fixture.
echo '[uidemo] Publishing public Catalog from current Git HEAD'
python -m venv "$tmp/venv"
py="$tmp/venv/bin/python"
"$py" -m pip install -e "$repo/software/python[dev]"
"$py" "$repo/controller/packaging/tools/control-station-runtime.py" publish-catalog --repo-root "$repo" --output "$tmp/product.sqlite3" > "$tmp/product-revision.json"
"$py" "$uidemo/tools/publish_catalog.py" "$tmp/product.sqlite3" "$tmp/product-revision.json" "$tmp/catalog" --commit "$commit"
# Replace only generated demo data, after the publisher verified exact parity.
rm -rf -- "$uidemo/public/catalog"
mv -- "$tmp/catalog" "$uidemo/public/catalog"
node scripts/check-catalog.mjs

echo '[uidemo] Building verified static website'
node scripts/prepare-ui.mjs
./node_modules/.bin/tsc --noEmit
./node_modules/.bin/vite build
