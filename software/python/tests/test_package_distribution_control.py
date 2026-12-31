"""CI uploads no install package; the repository is public (#2098)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
PACKAGING = ("ppu-release", "z2-ps-release", "plasma-openocd-engine", "control-station-runtime",
             "windows-control-station-installer", "macos-control-station-installer")
# Reports, and components that a later run takes over (tracked in #2098).
NOT_AN_INSTALL_PACKAGE = re.compile(
    r"^plasma-(ppu-acceptance|component-v1|ppu-runtime-pr-candidate|merged-validation|candidate-inspection|"
    r"console-component-evidence|controller-component-evidence|controller-wheel|catalog-pr-candidate|"
    r"openocd-qualification)")


@pytest.mark.parametrize("name", PACKAGING)
def test_no_packaging_workflow_uploads_an_install_package(name: str) -> None:
    workflow = yaml.safe_load((ROOT / f".github/workflows/{name}.yml").read_text())
    uploads = [step["with"]["name"] for job in workflow["jobs"].values() for step in job.get("steps", ())
               if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert [item for item in uploads if not NOT_AN_INSTALL_PACKAGE.match(item)] == []


def test_files_for_a_later_job_are_bound_to_the_run() -> None:
    for action in ("save", "restore"):
        text = (ROOT / f".github/actions/run-files-{action}/action.yml").read_text()
        assert "run-files-v1-${{ github.run_id }}-${{ inputs.name }}-${{ github.run_attempt }}" in text
    assert "fail-on-cache-miss: true" in text
