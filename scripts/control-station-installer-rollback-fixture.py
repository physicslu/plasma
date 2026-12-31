#!/usr/bin/env python3
"""Build a disposable native failure fixture; never publish it as a product installer."""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAULT = "PLASMA_ROLLBACK_TEST_AFTER_PREPARE"


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError("rollback fixture injection point changed")
    return text.replace(old, new)


def inject_pkg_failure(text: str) -> str:
    # Exercise the real activation rollback after the pointer changed, before
    # a candidate service can mutate shared Catalog/registry data.
    point = 'set_current "$RELEASE_ROOT"\n'
    return _replace_once(text, point, point + f'fail "{FAULT}"\n')


def inject_msi_failure(text: str) -> str:
    # A deferred checked error executes after the actual local venv preparation
    # but before SCM starts the candidate. Windows Installer owns rollback.
    point = '    <InstallExecuteSequence>'
    text = _replace_once(text, point,
        '    <CustomAction Id="InjectAcceptanceFailure" Directory="PlasmaVersion" '
        'ExeCommand="&quot;[PlasmaVersion]host-runtime\\python\\python.exe&quot; -I -B -c '
        '&quot;raise SystemExit(&apos;' + FAULT + '&apos;)&quot;" '
        'Execute="deferred" Impersonate="no" Return="check" />\n' + point)
    point = '<Custom Action="PrepareManagerVenv" Before="StartServices" Condition="NOT REMOVE" />'
    return _replace_once(text, point,
        '<Custom Action="PrepareManagerVenv" Before="InjectAcceptanceFailure" Condition="NOT REMOVE" />\n'
        '      <Custom Action="InjectAcceptanceFailure" Before="StartServices" Condition="NOT REMOVE" />')


def _load(name: str):
    spec = importlib.util.spec_from_file_location("rollback_fixture_builder", ROOT / "controller" / "packaging" / "tools" / name)
    if spec is None or spec.loader is None:
        raise RuntimeError("installer builder unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-artifact", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--winsw-exe", type=Path)
    parser.add_argument("--python-runtime-dir", type=Path)
    parser.add_argument("--node-runtime-dir", type=Path)
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or not os.environ.get("RUNNER_TEMP"):
        parser.error("rollback fixture is restricted to disposable GitHub Actions runners")
    output = args.output_dir.resolve()
    if output != Path(os.environ["RUNNER_TEMP"]).resolve() / "controller-rollback-fixture":
        parser.error("rollback fixture must use its dedicated non-published output directory")
    if output.exists():
        parser.error("rollback fixture directory already exists")
    if not all((args.python_runtime_dir, args.node_runtime_dir)):
        parser.error("the fixture requires the locked Python and Node.js")
    if sys.platform == "darwin":
        builder = _load("macos-control-station-pkg.py")
        stage = builder._stage_scripts

        def stage_failure(**kwargs):
            stage(**kwargs)
            path = kwargs["scripts_dir"] / "postinstall"
            path.write_text(inject_pkg_failure(path.read_text(encoding="utf-8")), encoding="utf-8")

        builder._stage_scripts = stage_failure
        artifact = builder.build_pkg(repo_root=ROOT, release_artifact=args.release_artifact, output_dir=output,
                                    python_runtime_dir=args.python_runtime_dir,
                                    node_runtime_dir=args.node_runtime_dir)
    elif sys.platform == "win32":
        if not args.winsw_exe:
            parser.error("Windows fixture requires the pinned WinSW")
        builder = _load("windows-control-station-msi.py")
        generate = builder.generate_wix_source

        def generate_failure(**kwargs):
            generate(**kwargs)
            path = kwargs["output_path"]
            path.write_text(inject_msi_failure(path.read_text(encoding="utf-8")), encoding="utf-8")

        builder.generate_wix_source = generate_failure
        artifact = builder.build_msi(repo_root=ROOT, release_artifact=args.release_artifact,
                                    output_dir=output, winsw_exe=args.winsw_exe,
                                    python_runtime_dir=args.python_runtime_dir,
                                    node_runtime_dir=args.node_runtime_dir)
    else:
        parser.error("native rollback fixture requires macOS or Windows")
    print(f"NON-PUBLISHABLE failure fixture: {artifact}", flush=True)


if __name__ == "__main__":
    main()
