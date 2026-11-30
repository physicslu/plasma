#!/usr/bin/env bash
# Compile the Unified PLASMA OpenOCD Engine binary (ADR-0011) for one architecture.
#
#   scripts/build-plasma-openocd.sh OUTPUT_DIR ARCHITECTURE   (x86_64 | armv7l)
#
# Produces OUTPUT_DIR/compile.json plus OUTPUT_DIR/prefix: the stripped binary and
# the untouched upstream scripts. This stage covers only the binary compile inputs.
# Its identity is build_inputs_sha256 (computed below before any build), and that
# identity is also the cache key. Packaging the extension CFG and the Admission
# script is a separate step (openocd-runtime.py package-engine), so changing
# either one repackages the engine and never recompiles it.
# Host-only: never opens /dev/mem, FPGA, a Site or a DUT. The plasma_swd init
# probes below must be *denied*.
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 OUTPUT_DIR ARCHITECTURE" >&2
  exit 2
fi
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
output="$(realpath -m "$1")"
architecture="$2"
case "$architecture" in
  x86_64) platform_name="linux/amd64" ;;
  armv7l) platform_name="linux/arm/v7" ;;
  *) echo "unsupported architecture: $architecture" >&2; exit 2 ;;
esac

rm -rf "$output"
mkdir -p "$output"
python3 "$repo_root/scripts/openocd-runtime.py" engine-inputs \
  --inputs "$repo_root/release/plasma-openocd-engine.json" \
  --architecture "$architecture" --output "$output/build-inputs.json" >/dev/null

eval "$(python3 - "$output/build-inputs.json" <<'PY'
import json, shlex, sys
b = json.load(open(sys.argv[1], encoding="utf-8"))["build_inputs"]
values = {
    "image": b["image"], "repository": b["upstream"]["repository"],
    "commit": b["upstream"]["commit"], "jimtcl": b["upstream"]["submodules"]["jimtcl"],
    "apt_packages": " ".join(b["apt_packages"]), "prefix": b["prefix"],
    "configure_flags": " ".join(b["configure_flags"]), "cflags": b["cflags"],
    "inject_script": b["native_driver"]["inject_script"],
}
for key, value in values.items():
    print(f"{key}={shlex.quote(value)}")
PY
)"

docker run --rm -i \
  --platform "$platform_name" \
  --volume "$repo_root:/repo:ro" \
  --volume "$output:/out" \
  --env OPENOCD_REPOSITORY="$repository" --env OPENOCD_COMMIT="$commit" \
  --env OPENOCD_JIMTCL="$jimtcl" --env OPENOCD_APT_PACKAGES="$apt_packages" \
  --env OPENOCD_PREFIX="$prefix" --env OPENOCD_CONFIGURE_FLAGS="$configure_flags" \
  --env OPENOCD_CFLAGS="$cflags" --env OPENOCD_INJECT="$inject_script" \
  --env HOST_OWNER="$(id -u):$(id -g)" \
  --env TZ=UTC --env LC_ALL=C \
  "$image" bash -euxo pipefail -s <<'CONTAINER'
trap 'chown -R "$HOST_OWNER" /out' EXIT
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends $OPENOCD_APT_PACKAGES
dpkg-query -W -f='${Package} ${Version} ${Architecture}\n' | LC_ALL=C sort > /out/toolchain.txt

# Deterministic build path (matches -ffile-prefix-map in cflags).
src=/build/openocd
mkdir -p "$src"
cd "$src"
git init -q
git remote add origin "$OPENOCD_REPOSITORY"
git fetch -q --depth 1 origin "$OPENOCD_COMMIT"
git checkout -q --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = "$OPENOCD_COMMIT"
test "$(git ls-tree HEAD jimtcl | awk '{print $3}')" = "$OPENOCD_JIMTCL"
git submodule update --init --depth 1 jimtcl
test "$(git -C jimtcl rev-parse HEAD)" = "$OPENOCD_JIMTCL"

# PLASMA native driver integration (fail-closed, clean pinned tree only).
python3 "/repo/$OPENOCD_INJECT" --openocd "$src" --plasma /repo | tee /out/inject.log
git diff --binary > /out/integration.patch
git status --porcelain --untracked-files=all > /out/integration-status.txt
cp src/flash/nor/drivers.c /out/flash-drivers.c

# Deterministic build timestamp: upstream derives PKGBLDDATE from SOURCE_DATE_EPOCH.
export SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"
./bootstrap nosubmodule
./configure --prefix="$OPENOCD_PREFIX" $OPENOCD_CONFIGURE_FLAGS CFLAGS="$OPENOCD_CFLAGS"
grep -q 'SOURCE_DATE_EPOCH' Makefile
make -j"$(nproc)"
make install
strip --strip-unneeded "$OPENOCD_PREFIX/bin/openocd"

# Official scripts are installed byte-for-byte, with nothing added or removed.
python3 - "$OPENOCD_PREFIX/share/openocd/scripts" "$src/tcl" <<'PY' > /out/upstream-integrity.json
import filecmp, hashlib, json, os, sys
installed, upstream = sys.argv[1], sys.argv[2]
def files(root):
    return {os.path.relpath(os.path.join(d, n), root) for d, _, ns in os.walk(root) for n in ns}
have, want = files(installed), files(upstream)
problems = [f"unexpected non-upstream script: {r}" for r in sorted(have - want)]
problems += [f"upstream script missing: {r}" for r in sorted(want - have)]
problems += [f"upstream script modified: {r}" for r in sorted(have & want)
             if not filecmp.cmp(os.path.join(installed, r), os.path.join(upstream, r), shallow=False)]
if problems:
    sys.exit("UPSTREAM_INTEGRITY_FAILED\n" + "\n".join(problems[:50]))
digest = hashlib.sha256()
for rel in sorted(want):
    digest.update(rel.encode() + b"\0" + open(os.path.join(upstream, rel), "rb").read())
print(json.dumps({"upstream_scripts": len(want), "upstream_scripts_sha256": digest.hexdigest()},
                 sort_keys=True))
PY

bin="$OPENOCD_PREFIX/bin/openocd"
scripts="$OPENOCD_PREFIX/share/openocd/scripts"
"$bin" --version > /out/version.txt 2>&1
"$bin" -s "$scripts" -c 'adapter list' -c shutdown > /out/adapter-list.txt 2>&1
"$bin" -s "$scripts" -c 'echo "PLASMA_TARGET_TYPES=[target types]"' -c shutdown > /out/target-types.txt 2>&1
ldd "$bin" | sed -E 's/\s*\(0x[0-9a-fA-F]+\)//' > /out/ldd.txt
! grep -q "not found" /out/ldd.txt
"$bin" -s "$scripts" -c 'adapter driver dummy' -c shutdown > /out/dummy.txt 2>&1

# Host safety: plasma_swd is selectable but never initializes off a Z2 Site.
test ! -e /dev/mem
"$bin" -s "$scripts" -c 'adapter driver plasma_swd' -c 'transport select swd' -c shutdown \
  > /out/plasma-swd-select.txt 2>&1
set +e
"$bin" -s "$scripts" -c 'adapter driver plasma_swd' -c 'transport select swd' -c init -c shutdown \
  > /out/plasma-swd-unowned-init.txt 2>&1
unowned=$?
"$bin" -s "$scripts" -c 'adapter driver plasma_swd' -c 'plasma_swd site 1' -c 'transport select swd' \
  -c init -c shutdown > /out/plasma-swd-site1-init.txt 2>&1
site1=$?
set -e
test "$unowned" -ne 0 && grep -q PS_OWNER_SITE_NOT_SELECTED /out/plasma-swd-unowned-init.txt
test "$site1" -ne 0 && grep -Eq 'PS_OWNER_(SITE_LOCK_UNAVAILABLE|PL_IMAGE_NOT_LOADED|ROOT_REQUIRED|DEVMEM_OPEN_FAILED)' \
  /out/plasma-swd-site1-init.txt

mkdir -p /out/prefix
cp -a "$OPENOCD_PREFIX/." /out/prefix/
CONTAINER

python3 "$repo_root/scripts/openocd-runtime.py" seal-compile \
  --directory "$output" --architecture "$architecture"
