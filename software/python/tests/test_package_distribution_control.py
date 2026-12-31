"""Install packages leave CI only encrypted; the repository is public (#2098)."""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tools/ci/seal-packages.sh"
PACKAGING = ("ppu-release", "z2-ps-release", "plasma-openocd-engine", "control-station-runtime",
             "windows-control-station-installer", "macos-control-station-installer")
# Reports, and components that a later run takes over (their own step in #2098).
STILL_PLAIN = re.compile(
    r"^plasma-(ppu-acceptance|component-v1|ppu-runtime-pr-candidate|merged-validation|candidate-inspection|"
    r"console-component-evidence|controller-component-evidence|controller-wheel|catalog-pr-candidate|"
    r"openocd-qualification)")


def seal(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *map(str, args)], text=True, capture_output=True, env={"PATH": "/usr/bin:/bin"})


@pytest.fixture
def keys(tmp_path: Path) -> tuple[Path, Path]:
    key, certificate = tmp_path / "key.pem", tmp_path / "certificate.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test", "-days", "1",
                    "-keyout", key, "-out", certificate], check=True, capture_output=True)
    return key, certificate


@pytest.fixture
def packages(tmp_path: Path) -> Path:
    directory = tmp_path / "packages"
    directory.mkdir()
    (directory / "kit-0.2.1+a.tar.gz").write_bytes(b"PLASMA package" * 100_000)
    (directory / "kit-0.2.1+a.tar.gz.sha256").write_text("x\n")
    return directory


def test_sealed_package_opens_to_the_same_bytes(tmp_path: Path, keys, packages: Path) -> None:
    key, certificate = keys
    done = seal("seal", packages, tmp_path / "sealed", certificate)
    assert done.returncode == 0, done.stderr
    kit = (packages / "kit-0.2.1+a.tar.gz").read_bytes()
    assert hashlib.sha256(kit).hexdigest() in done.stdout
    assert all(b"PLASMA package" not in path.read_bytes() for path in (tmp_path / "sealed").glob("*.cms"))
    assert seal("open", tmp_path / "sealed", tmp_path / "open", key).returncode == 0
    assert {p.name: p.read_bytes() for p in (tmp_path / "open").iterdir()} == {p.name: p.read_bytes() for p in packages.iterdir()}


def test_without_certificate_nothing_is_written(tmp_path: Path, packages: Path) -> None:
    done = seal("seal", packages, tmp_path / "sealed", tmp_path / "missing.pem")
    assert done.returncode == 0 and "nothing is uploaded" in done.stdout
    assert not (tmp_path / "sealed").exists()


def test_a_wrong_checksum_or_key_opens_nothing(tmp_path: Path, keys, packages: Path) -> None:
    key, certificate = keys
    seal("seal", packages, tmp_path / "sealed", certificate)
    other = tmp_path / "other.pem"
    subprocess.run(["openssl", "genrsa", "-out", other, "2048"], check=True, capture_output=True)
    assert seal("open", tmp_path / "sealed", tmp_path / "a", other).returncode != 0
    sums = tmp_path / "sealed/SHA256SUMS"
    sums.write_text(re.sub(r"^.{64}", "0" * 64, sums.read_text()))
    assert seal("open", tmp_path / "sealed", tmp_path / "b", key).returncode != 0
    assert not any((tmp_path / "b").iterdir())


@pytest.mark.parametrize("name", PACKAGING)
def test_no_packaging_workflow_uploads_a_plain_package(name: str) -> None:
    workflow = yaml.safe_load((ROOT / f".github/workflows/{name}.yml").read_text())
    plain = [step["with"]["name"] for job in workflow["jobs"].values() for step in job.get("steps", ())
             if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert [item for item in plain if not STILL_PLAIN.match(item)] == []


def test_archive_and_other_jobs_take_files_from_the_same_run() -> None:
    for action in ("save", "restore"):
        text = (ROOT / f".github/actions/run-files-{action}/action.yml").read_text()
        assert "run-files-v1-${{ github.run_id }}-${{ inputs.name }}-${{ github.run_attempt }}" in text
    assert "fail-on-cache-miss: true" in text
