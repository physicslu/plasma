#!/usr/bin/env python3
"""Build a Programmer Package (#2052, P5): one released Programmer, its licence
texts and its complete source in one ZIP.

The released bytes go in unchanged: nothing is compiled or packed again, so every
identity that the PPU and the Controller compare stays the same. The same inputs
give the same ZIP; its SHA-256 is pinned in ``plasma_manager.programmer_identity``,
and a Controller takes no other file.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import runpy
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "plasma.programmer-package.v1"
ENGINE = "release/plasma-openocd-engine.json"
#: For each Programmer a commit whose CI built or proved exactly the released bytes from
#: this source. A new released Programmer needs a new one here and a new pin in PACKAGES.
SOURCE_COMMIT = {
    "native-programmer": "7d0db57f29db343e10ee7de77f5d4099d9e00576",
    "openocd-engine": "7c7279bf64a67e9d157f2a1a31c3ef601fdac491",
}
#: What built each Programmer, besides software/native.
BUILD_FILES = {
    "native-programmer": ("scripts/ppu-runtime.py",),
    "openocd-engine": (
        ENGINE, "release/plasma-openocd-engine-artifacts.json", "scripts/build-plasma-openocd.sh",
        "scripts/ci/inject-plasma-openocd5088-native.py", "scripts/package-plasma-openocd.sh",
        "scripts/openocd-runtime.py", "scripts/z2/plasma_swd_site_admission.py",
        "data/ic-support/target/plasma_stm32f103xl.cfg"),
}
LICENSES = {
    "native-programmer": ("GPL-2.0.txt", "LGPL-2.1.txt", "GPL-3.0.txt", "NOTICE-native-programmer.txt"),
    "openocd-engine": ("GPL-2.0.txt", "NOTICE-openocd-engine.txt"),
}


def committed(root: Path, commit: str, *paths: str) -> dict[str, bytes]:
    """The files of one commit, whatever the checkout holds now."""
    def git(*args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(["git", "-C", str(root), *args], check=True, input=data,
                              stdout=subprocess.PIPE).stdout
    found = {}
    for line in git("ls-tree", "-rz", commit, "--", *paths).split(b"\0")[:-1]:
        (mode, _kind, blob), name = line.partition(b"\t")[0].split(), line.partition(b"\t")[2]
        if mode in (b"100644", b"100755"):
            found[name.decode()] = blob
    raw, position = git("cat-file", "--batch", data=b"\n".join(found.values()) + b"\n"), 0
    for name in found:
        end = raw.index(b"\n", position)
        size = int(raw[position:end].split()[2])
        found[name], position = raw[end + 1:end + 1 + size], end + size + 2
    missing = [path for path in paths if path != "." and not any(
        name == path or name.startswith(path + "/") for name in found)]
    if missing or not found:
        raise SystemExit(f"{root} at {commit} has no {', '.join(missing) or 'files'}")
    return found


def released() -> dict:
    return runpy.run_path(str(
        ROOT / "controller/manager/src/plasma_manager/programmer_identity.py"))


def build(component: str, payload: Path, upstream: Path | None = None) -> bytes:
    identity = released()["TRUSTED"][component][0]
    raw = payload.read_bytes()
    digest, built_from = hashlib.sha256(raw).hexdigest(), {"plasma": SOURCE_COMMIT[component]}
    source = {f"source/plasma/{name}": data for name, data in committed(
        ROOT, SOURCE_COMMIT[component], "software/native", *BUILD_FILES[component]).items()}
    if component == "native-programmer":
        expected = identity["executable_sha256"]
    else:
        pins = json.loads((ROOT / "release/plasma-openocd-engine-artifacts.json").read_bytes())
        expected = pins["artifacts"]["armv7l"]["artifact_sha256"]
        pinned = json.loads((ROOT / ENGINE).read_bytes())["upstream"]
        if upstream is None:
            raise SystemExit("openocd-engine needs --upstream, a repository of OpenOCD with jimtcl")
        for name, tree, want in (("openocd", upstream, pinned["commit"]),
                                 ("jimtcl", upstream / "jimtcl", pinned["submodules"]["jimtcl"])):
            built_from[name] = want
            source |= {f"source/{name}/{path}": data
                       for path, data in committed(tree, want, ".").items()}
    if digest != expected:
        raise SystemExit(f"{payload.name} is not the released {component} ({digest})")
    members = {
        f"payload/{payload.name}": raw,
        **{f"licenses/{name}": (ROOT / "release/licenses" / name).read_bytes()
           for name in LICENSES[component]},
        **source,
    }
    members["programmer-package.json"] = (json.dumps({
        "schema": SCHEMA, "component": component, "platform": "linux-armv7", "identity": identity,
        "payload": {"path": f"payload/{payload.name}", "size": len(raw), "sha256": digest},
        "source_commits": built_from,
    }, indent=2, sort_keys=True) + "\n").encode()
    return zip_bytes(members)


def zip_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "x") as archive:
        for name in sorted(members):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system, entry.external_attr = 3, 0o100644 << 16
            entry.compress_type = (zipfile.ZIP_STORED if name.endswith(".tar.gz")
                                   else zipfile.ZIP_DEFLATED)
            archive.writestr(entry, members[name], compresslevel=9)
    return buffer.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("component", choices=sorted(BUILD_FILES))
    parser.add_argument("--payload", type=Path, required=True,
                        help="the released plasma-stm32f1 or plasma-openocd-*-linux-armv7l.tar.gz")
    parser.add_argument("--upstream", type=Path, help="OpenOCD repository with jimtcl, holding the pinned commits")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check-pin", action="store_true",
                        help="refuse a result that the Controller of this commit would not take")
    args = parser.parse_args(argv)
    raw = build(args.component, args.payload, args.upstream)
    found = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    if args.check_pin:
        pins = released()["PACKAGES"]
        if found != pins[args.component]:
            print(f"{args.component}: built {found}, pinned {pins[args.component]}", file=sys.stderr)
            return 1
    with args.output.open("xb") as stream:
        stream.write(raw)
    print(json.dumps({"component": args.component, **found}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
