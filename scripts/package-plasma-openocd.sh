#!/usr/bin/env bash
# Package a sealed Unified PLASMA OpenOCD Engine compile (ADR-0011) without recompiling.
#
#   scripts/package-plasma-openocd.sh COMPILE_DIR OUTPUT_DIR [package-engine options]
#
# This runs openocd-runtime.py package-engine inside the digest-pinned x86_64
# build image, so the archive's gzip bytes come from that image's zlib and not
# from the host's. The engine is written to OUTPUT_DIR/engine and its identity
# to OUTPUT_DIR/package.json. Packaging never feeds the compile identity: this
# script is a separate file from scripts/build-plasma-openocd.sh, so editing it
# never forces a rebuild. Override files used for repack acceptance go in
# $PLASMA_PACKAGE_EXTRA_DIR (mounted at /extra).
set -euo pipefail
[[ $# -ge 2 ]] || { echo "usage: $0 COMPILE_DIR OUTPUT_DIR [options]" >&2; exit 2; }
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
compile="$(realpath "$1")"
out="$(realpath -m "$2")"
shift 2
mkdir -p "$out"
extra="$(realpath "${PLASMA_PACKAGE_EXTRA_DIR:-$out}")"
image="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["compile"]["images"]["x86_64"])' \
  "$repo_root/release/plasma-openocd-engine.json")"

docker run --rm -i --platform linux/amd64 \
  --volume "$repo_root:/repo:ro" --volume "$compile:/compile:ro" \
  --volume "$extra:/extra:ro" --volume "$out:/out" \
  --env HOST_OWNER="$(id -u):$(id -g)" --env TZ=UTC --env LC_ALL=C \
  "$image" bash -euo pipefail -s -- "$@" <<'PACKAGE'
trap 'chown -R "$HOST_OWNER" /out' EXIT
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends python3 >/dev/null
python3 /repo/scripts/openocd-runtime.py package-engine --compile /compile \
  --inputs /repo/release/plasma-openocd-engine.json --output-dir /out/engine "$@" > /out/package.json
cat /out/package.json
PACKAGE
