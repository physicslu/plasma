"""package.py OUTPUT_FOLDER: one archive of the Virtual Factory for Linux, Windows and macOS.

Built from the committed files with the functions of the common release builder, which
refuses links, caches and secrets. The same commit gives the same bytes."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

from virtual_factory import __version__

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CLIENT = "utilities/plasmactl/src/plasma_cli"
#: Folder or file of the repository -> its place in the package.
CONTENT = {f"{HERE.relative_to(ROOT).as_posix()}/{name}": place for name, place in (
    ("virtual_factory", "lib/virtual_factory"), ("examples", "examples"), ("README.md", "README.md"),
    ("virtual-factory", "virtual-factory"), ("virtual-factory.cmd", "virtual-factory.cmd"))} | {
    f"{CLIENT}/{name}": f"lib/plasma_cli/{name}" for name in ("__init__.py", "api.py")}


def git(*words: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *words], check=True, stdout=subprocess.PIPE).stdout


def build(output: Path) -> Path:
    spec = importlib.util.spec_from_file_location("product_release", ROOT / "scripts/product-release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    if git("status", "--porcelain", "--", *CONTENT):
        raise SystemExit("refused: files of the package are not committed")
    sha = git("rev-parse", "HEAD").decode().strip()
    name = f"plasma-virtual-factory-{release.release_id(__version__, sha)}"
    artifact = output / f"{name}.tar.gz"
    if artifact.exists():
        raise SystemExit(f"refused: {artifact} exists")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        stage, root = Path(folder, "stage"), Path(folder, "root")
        for source, place in CONTENT.items():
            for path in git("ls-tree", "-r", "--name-only", "HEAD", "--", source).decode().splitlines():
                target = stage / (place + path.removeprefix(source))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(git("show", f"HEAD:{path}"))
        guide = stage / "README.md"
        guide.write_bytes(guide.read_bytes().replace(
            b"](../../../", f"](https://github.com/physicslu/plasma/blob/{sha}/".encode()))
        (stage / "BUILD").write_text(sha + "\n")
        release._copy_payload(stage, root)
        release._write_sha256sums(root)
        for path in [root, *root.rglob("*")]:
            path.chmod(0o755 if path.is_dir() or path.name == "virtual-factory" else 0o644)
        release.RELEASE_ROOT = name                         # two versions can lie side by side
        release._build_tar_gz(root, artifact)
    release._write_archive_sidecar(artifact)
    return artifact


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(build(Path(sys.argv[1])))
