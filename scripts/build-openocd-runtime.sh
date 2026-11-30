#!/usr/bin/env bash
# Reproducible, relocatable OpenOCD engine build (Gate 1 #1584).
#
# Source identity lives in release/openocd.json (a Git-blob-locked Catalog
# evidence input, unchanged); every other engine build input lives in
# release/openocd-engine-build.json: source commit,
# digest-pinned base image, apt packages, prefix, configure flags, CFLAGS and
# the PLASMA source-locked extra scripts (plasma_ prefix, e.g.
# target/plasma_stm32f103xl.cfg). The
# build date is the OpenOCD source commit date, the build directory and prefix
# are constants, and the resolved toolchain (dpkg list) is recorded, so the
# same inputs give the same artifact SHA-256. The artifact is content-addressed
# (engine_id) and relocatable: OpenOCD finds its scripts relative to the
# executable, and callers pass -s explicitly.
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 OUTPUT_DIR ARCHITECTURE" >&2
  exit 2
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
output="$1"
architecture="$2"
metadata="$repo_root/release/openocd.json"
build_inputs="$repo_root/release/openocd-engine-build.json"

case "$architecture" in
  x86_64) platform_name="linux/amd64" ;;
  armv7l) platform_name="linux/arm/v7" ;;
  *)
    echo "unsupported architecture: $architecture" >&2
    exit 2
    ;;
esac

# Inputs as shell-safe JSON values; validated before any build step.
eval "$(python3 - "$metadata" "$architecture" "$build_inputs" <<'PY'
import json, re, shlex, sys
meta = json.load(open(sys.argv[1], encoding="utf-8"))
arch = sys.argv[2]
env = json.load(open(sys.argv[3], encoding="utf-8"))["build_environment"]
expected = f"{meta['version']}-{meta['source_commit'][:12]}"
if meta["runtime_id"] != expected:
    sys.exit(f"release/openocd.json runtime_id mismatch: {meta['runtime_id']} != {expected}")
image = env["images"][arch]
if not re.fullmatch(r"docker\.io/[a-z0-9./_-]+@sha256:[0-9a-f]{64}", image):
    sys.exit(f"base image must be digest-pinned: {image}")
for rel in env["extra_scripts"]:
    if rel.startswith("/") or ".." in rel.split("/"):
        sys.exit(f"unsafe extra script path: {rel}")
values = {
    "version": meta["version"], "source_repository": meta["source_repository"],
    "source_commit": meta["source_commit"], "image": image,
    "apt_packages": " ".join(env["apt_packages"]), "prefix": env["prefix"],
    "configure_flags": " ".join(env["configure_flags"]), "cflags": env["cflags"],
    "extra_scripts": json.dumps(env["extra_scripts"], sort_keys=True),
}
for key, value in values.items():
    print(f"{key}={shlex.quote(value)}")
PY
)"

rm -rf "$output"
mkdir -p "$output"

docker run --rm \
  --platform "$platform_name" \
  --volume "$repo_root:/repo:ro" \
  --volume "$output:/out" \
  --env OPENOCD_VERSION="$version" \
  --env OPENOCD_SOURCE_REPOSITORY="$source_repository" \
  --env OPENOCD_SOURCE_COMMIT="$source_commit" \
  --env OPENOCD_ARCHITECTURE="$architecture" \
  --env OPENOCD_IMAGE="$image" \
  --env OPENOCD_APT_PACKAGES="$apt_packages" \
  --env OPENOCD_PREFIX="$prefix" \
  --env OPENOCD_CONFIGURE_FLAGS="$configure_flags" \
  --env OPENOCD_CFLAGS="$cflags" \
  --env OPENOCD_EXTRA_SCRIPTS="$extra_scripts" \
  --env TZ=UTC --env LC_ALL=C \
  "$image" \
  bash -euxo pipefail -c '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    # shellcheck disable=SC2086
    apt-get install -y --no-install-recommends $OPENOCD_APT_PACKAGES
    # The resolved toolchain is part of the recorded build inputs.
    dpkg-query -W -f="\${Package} \${Version} \${Architecture}\n" | LC_ALL=C sort > /tmp/toolchain.txt

    prefix="$OPENOCD_PREFIX"
    src=/build/openocd
    mkdir -p "$src"
    cd "$src"
    git init -q
    git remote add origin "$OPENOCD_SOURCE_REPOSITORY"
    git fetch --depth 1 origin "$OPENOCD_SOURCE_COMMIT"
    git checkout --detach FETCH_HEAD
    test "$(git rev-parse HEAD)" = "$OPENOCD_SOURCE_COMMIT"
    git submodule update --init --depth 1 jimtcl

    export SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"
    build_date="$(date -u -d "@$SOURCE_DATE_EPOCH" +%F-%R)"

    ./bootstrap nosubmodule
    # shellcheck disable=SC2086
    ./configure --prefix="$prefix" $OPENOCD_CONFIGURE_FLAGS CFLAGS="$OPENOCD_CFLAGS"
    # Build date = source commit date (not the wall clock). Patch only the
    # generated, untracked Makefile so the pinned source tree stays clean
    # (no "-dirty" version suffix).
    test "$(grep -c "date +%F-%R" Makefile)" = 1
    sed -i "s|\`date +%F-%R\`|$build_date|" Makefile
    ! grep -q "date +%F-%R" Makefile
    test -z "$(git status --porcelain --untracked-files=no)"
    make -j2
    make install
    strip --strip-unneeded "$prefix/bin/openocd"
    python3 - "$prefix/share/openocd/scripts" <<PY
import json, os, shutil, sys
for rel, source in sorted(json.loads(os.environ["OPENOCD_EXTRA_SCRIPTS"]).items()):
    destination = os.path.join(sys.argv[1], rel)
    shutil.copyfile(os.path.join("/repo", source), destination)
    os.chmod(destination, 0o644)
PY

    # Upstream integrity: every installed upstream script equals the pinned
    # commit tcl/ file byte for byte, every upstream file is present, and
    # PLASMA extensions are plasma_-prefixed and never shadow an upstream file.
    python3 - "$prefix/share/openocd/scripts" "$src/tcl" <<PY > /tmp/upstream-integrity.json
import filecmp, hashlib, json, os, sys
installed, upstream = sys.argv[1], sys.argv[2]
extras = set(json.loads(os.environ["OPENOCD_EXTRA_SCRIPTS"]))
def files(root):
    return {os.path.relpath(os.path.join(d, n), root) for d, _, ns in os.walk(root) for n in ns}
have, want = files(installed), files(upstream)
problems = []
for rel in sorted(extras):
    if not os.path.basename(rel).startswith("plasma_"):
        problems.append(f"extension without plasma_ prefix: {rel}")
    if rel in want:
        problems.append(f"extension shadows upstream: {rel}")
for rel in sorted(have - extras):
    if rel not in want:
        problems.append(f"unexpected non-upstream script: {rel}")
    elif not filecmp.cmp(os.path.join(installed, rel), os.path.join(upstream, rel), shallow=False):
        problems.append(f"upstream script modified: {rel}")
missing = sorted(want - have)
problems += [f"upstream script missing: {rel}" for rel in missing]
if problems:
    sys.exit("UPSTREAM_INTEGRITY_FAILED\n" + "\n".join(problems[:50]))
digest = hashlib.sha256()
for rel in sorted(want):
    digest.update(rel.encode() + b"\0" + open(os.path.join(upstream, rel), "rb").read())
print(json.dumps({"upstream_scripts": len(want), "plasma_extensions": sorted(extras),
                  "upstream_scripts_sha256": digest.hexdigest()}, sort_keys=True))
PY
    cat /tmp/upstream-integrity.json

    "$prefix/bin/openocd" --version
    test -d "$prefix/share/openocd/scripts/target"
    test -d "$prefix/share/openocd/scripts/interface"
    ldd "$prefix/bin/openocd" | tee /tmp/openocd-ldd.txt
    ! grep -q "not found" /tmp/openocd-ldd.txt
    "$prefix/bin/openocd" \
      -s "$prefix/share/openocd/scripts" \
      -c "adapter driver dummy" \
      -c "shutdown"
    "$prefix/bin/openocd" -c "adapter list" -c "shutdown" 2>&1 \
      | tee /tmp/openocd-adapters.txt
    grep -Eq "(^|[[:space:]])linuxgpiod([[:space:]]|$)" /tmp/openocd-adapters.txt
    grep -q "libgpiod.so" /tmp/openocd-ldd.txt

    python3 - <<PY > /tmp/build-inputs.json
import hashlib, json, os
def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()
extra = json.loads(os.environ["OPENOCD_EXTRA_SCRIPTS"])
print(json.dumps({
    "source_repository": os.environ["OPENOCD_SOURCE_REPOSITORY"],
    "source_commit": os.environ["OPENOCD_SOURCE_COMMIT"],
    "source_date_epoch": int(os.environ["SOURCE_DATE_EPOCH"]),
    "architecture": os.environ["OPENOCD_ARCHITECTURE"],
    "base_image": os.environ["OPENOCD_IMAGE"],
    "apt_packages": os.environ["OPENOCD_APT_PACKAGES"].split(),
    "toolchain_sha256": sha("/tmp/toolchain.txt"),
    "prefix": os.environ["OPENOCD_PREFIX"],
    "configure_flags": os.environ["OPENOCD_CONFIGURE_FLAGS"].split(),
    "cflags": os.environ["OPENOCD_CFLAGS"],
    "recipe_sha256": sha("/repo/scripts/build-openocd-runtime.sh"),
    "build_inputs_file_sha256": sha("/repo/release/openocd-engine-build.json"),
    "extra_scripts": {rel: sha(os.path.join("/repo", src)) for rel, src in sorted(extra.items())},
    "upstream_scripts_sha256": json.load(open("/tmp/upstream-integrity.json"))["upstream_scripts_sha256"],
}, sort_keys=True))
PY
    cp /tmp/toolchain.txt /out/build-toolchain.txt

    python3 /repo/scripts/openocd-runtime.py build \
      --prefix "$prefix" \
      --output-dir /out \
      --version "$OPENOCD_VERSION" \
      --source-commit "$OPENOCD_SOURCE_COMMIT" \
      --architecture "$OPENOCD_ARCHITECTURE" \
      --build-inputs /tmp/build-inputs.json
  '

shopt -s nullglob
artifacts=("$output"/plasma-openocd-*.tar.gz)
[[ ${#artifacts[@]} -eq 1 ]] || { echo "expected exactly one OpenOCD artifact in $output" >&2; exit 2; }
artifact="${artifacts[0]}"
test -f "$artifact.sha256"
python3 "$repo_root/scripts/openocd-runtime.py" verify "$artifact" --sidecar "$artifact.sha256"
