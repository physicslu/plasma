"""B3 v2 install + FPGA load: Host-only, NO real Z2, FPGA Manager or DUT.

Coordinator tests inject a fake Root bundle-load and a fake Runtime Job
quiesce lease. Root tests run ``fpga_image_root.bundle_load`` against a
temporary firmware folder with the hardware guard functions patched out.
Every denial must leave the PL untouched (no download) and active.json
unchanged.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pl.hil import fpga_image_guard as protected_guard
from pl.hil import fpga_image_root as protected_root
from pl.hil import fpga_image_admission as protected_admission

from .test_ppu_bundle_v3_packages_contract import ROOT, engine, load
from .test_ppu_b3_z2_install_gate1 import (
    b3_request, build_generic_assets, make_coordinator,
)
from .test_ppu_bundle_v3_smoke_execution_gate1 import build_smoke
from . import ppu_operation_state
from .ppu_control_plane_fixture import real_control_plane, staged_control_plane

assets = load("ppu_b3_fpga_load_asset_set_gate1", "ppu_asset_set.py")
IMAGE_ID = "z2-custom-swd-v2"
# Zynq FPGA Manager form: 32-bit word byte-swapped, sync 66 55 99 AA.
BITSTREAM = bytes.fromhex("ffffffff665599aa") + b"synthetic-no-hardware-fpga-bin-v2"


def fpga_bundle(tmp_path: Path):
    data = json.loads(
        (ROOT / "pl/projects/z2-bluepill-rbb/image-manifest.json").read_text()
    )
    data["image_id"] = IMAGE_ID
    data["firmware_name"] = "swd.bin"
    data["firmware_sha256"] = hashlib.sha256(BITSTREAM).hexdigest()
    manifest = json.dumps(data, sort_keys=True).encode()
    archive, digest = build_generic_assets(
        tmp_path / "bundle", bitstream=BITSTREAM, fpga_manifest=manifest,
    )
    return archive, digest, data["firmware_sha256"], manifest


def load_request(archive, digest, fpga_load=True, *, mode=None):
    request = b3_request(archive, digest)
    return engine.BundleV3InstallRequest(
        archive=request.archive,
        artifact_sha256=request.artifact_sha256,
        target_profile=request.target_profile,
        api_transaction_id=request.api_transaction_id,
        mode=mode or ("activate" if fpga_load else "stage_only"), fpga_load=fpga_load,
    )


class Harness:
    """Fake Root bundle-load + fake Runtime lease with an ordered event log."""

    def __init__(self, tmp_path: Path, outcome=None, lease_error=None):
        self.events: list[str] = []
        self.outcome = outcome
        self.lease_error = lease_error
        self.co = make_coordinator(tmp_path)
        self.co.root_bundle_loader = self.loader
        self.co.quiescence_lease = self.lease
        self.held = False
        original = self.co.journal.write

        def write(record, state, **updates):
            self.events.append("journal:" + state)
            return original(record, state, **updates)

        self.co.journal.write = write

    @contextmanager
    def lease(self):
        if self.lease_error is not None:
            raise self.lease_error
        self.events.append("lease:acquired")
        self.held = True
        try:
            yield {"lease_kind": "connection_held", "active_job_count": 0}
        finally:
            self.held = False
            self.events.append("lease:released")

    def loader(self, digest):
        assert self.held, "Root bundle-load must run inside the Runtime quiesce lease"
        self.events.append("root:bundle-load")
        if callable(self.outcome):
            return self.outcome(digest)
        return self.outcome

    def active(self):
        return assets.read_active(self.co.paths.product_root)


def loaded(digest, bin_sha):
    return {
        "stage": "bundle-load", "result": "fpga_loaded",
        "asset_set_sha256": digest, "fpga_image_id": IMAGE_ID,
        "fpga_bin_sha256": bin_sha, "fpga_manifest_sha256": "c" * 64,
        "manifest_promoted": True, "download_count": 1, "test_count": 1,
        "identity": "IDENTITY_PASS", "lease_id": "fpga-x", "boot_id": "boot-1",
        "auto_restore": False, "dut": "NOT_RUN",
    }


# --- Coordinator ---------------------------------------------------------


def test_b3_fpga_load_publishes_active_set_only_after_identity_pass(tmp_path):
    archive, digest, bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    h.outcome = lambda sha: (
        h.events.append("active-before-root:" + h.active()["state"]),
        loaded(sha, bin_sha))[1]
    receipt = h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert receipt["schema"] == "plasma.ppu.b3-deployment-receipt.v2"
    assert receipt["stage"] == "bundle_install_and_fpga_load"
    assert receipt["fpga"] == "LOADED"
    assert receipt["fpga_load"]["result"] == "fpga_loaded"
    assert receipt["fpga_load"]["fpga_image_id"] == IMAGE_ID
    assert receipt["fpga_load"]["fpga_bin_sha256"] == bin_sha
    assert receipt["fpga_load"]["identity"] == "IDENTITY_PASS"
    assert receipt["fpga_load"]["auto_restore"] is False
    assert receipt["active_asset_set"]["asset_set_sha256"] == digest
    assert receipt["runtime_site_readmission"] == "REQUIRED"
    assert receipt["dut"] == "NOT_RUN"
    assert receipt["transaction"]["state"] == "fpga_loaded"
    assert h.active()["asset_set_sha256"] == digest
    assert h.events == [
        "journal:received", "journal:verifying", "journal:verified",
        "journal:staging", "journal:bundle_installed",
        "lease:acquired", "journal:fpga_loading",
        "root:bundle-load", "active-before-root:EMPTY",
        "journal:activating", "journal:fpga_loaded", "lease:released",
    ]


def test_b3_explicit_stage_only_never_publishes_or_loads_fpga(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=AssertionError("must not run"))
    receipt = h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False))
    assert receipt["schema"] == "plasma.ppu.b3-deployment-receipt.v2"
    assert receipt["stage"] == "bundle_staged_only"
    assert receipt["fpga"] == "NOT_RUN"
    assert receipt["fpga_load"] == {"requested": False, "result": "NOT_RUN"}
    assert receipt["active_asset_set"] is None
    assert receipt["runtime_site_readmission"] == "NOT_REQUIRED"
    assert "root:bundle-load" not in h.events
    assert "lease:acquired" not in h.events
    assert h.active()["state"] == "EMPTY"


def test_b3_fpga_load_requires_an_fpga_image_package(tmp_path):
    archive, digest = build_smoke(tmp_path / "bundle")
    h = Harness(tmp_path, outcome=AssertionError("must not run"))
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_REQUIRES_FPGA_IMAGE"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    record = h.co.journal.read()
    assert record.state == "verify_failed"
    assert record.error_code == "b3_fpga_load_requires_fpga_image"
    assert "journal:staging" not in h.events
    assert "root:bundle-load" not in h.events
    assert h.active()["state"] == "EMPTY"


def test_b3_fpga_load_denied_when_runtime_quiesce_refused(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=AssertionError("must not run"),
                lease_error=assets.AssetSetError("ASSET_SET_QUIESCE_NOT_GRANTED"))
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_DENIED"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    record = h.co.journal.read()
    assert record.state == "fpga_load_denied"
    assert record.error_code == "b3_runtime_quiesce_denied"
    assert "root:bundle-load" not in h.events
    assert h.active()["state"] == "EMPTY"
    # A denial is a known safe terminal state: the next transaction may run.
    h.lease_error = None
    h.outcome = lambda sha: loaded(sha, hashlib.sha256(BITSTREAM).hexdigest())
    assert h.co.execute_bundle_v3_install(load_request(archive, digest))["fpga"] == "LOADED"


def test_b3_fpga_load_denied_when_staged_set_tampered_after_install(tmp_path):
    archive, digest, bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)

    original = h.co._asset_helper

    def tampering_helper():
        helper = original()
        image = (h.co.paths.product_root / "assets/staged" / digest
                 / "payload/packages/custom-swd/fpga/swd.bin")
        image.chmod(0o600)
        image.write_bytes(b"altered")
        return helper

    h.co._asset_helper = tampering_helper
    h.outcome = AssertionError("must not run")
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_DENIED"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert h.co.journal.read().state == "fpga_load_denied"
    assert h.co.journal.read().error_code == "b3_fpga_handoff_denied"
    assert "lease:acquired" not in h.events
    assert h.active()["state"] == "EMPTY"


@pytest.mark.parametrize("code", [
    "PROC_CONSUMER_CONFLICT", "PATH2_APPROVED_SOURCE_SHA_MISMATCH",
    "BOOT_CHANGED_MANUAL_REVIEW", "CURRENT_IMAGE_OR_RECOVERY_CHANGED",
    "BUNDLE_FPGA_FILE_CHANGED",
])
def test_b3_root_denial_keeps_pl_and_active_set_unchanged(tmp_path, code):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome={"result": "fpga_load_denied", "code": code})
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_DENIED:" + code):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    record = h.co.journal.read()
    assert record.state == "fpga_load_denied"
    assert record.error_code == code
    assert "journal:activating" not in h.events
    assert h.events[-1] == "lease:released"
    assert h.active()["state"] == "EMPTY"


def test_b3_download_failure_requires_explicit_recovery(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome={"result": "recovery_required",
                                   "code": "FPGA_MANAGER_WRITE_FAILED"})
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_REQUIRES_RECOVERY"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert h.co.journal.read().state == "recovery_required"
    assert h.active()["state"] == "EMPTY"
    with pytest.raises(engine.DeploymentError, match="requires recovery"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))


def test_b3_root_loader_exception_is_uncertain_not_denied(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)

    def broken(_sha):
        raise TimeoutError("lost")

    h = Harness(tmp_path, outcome=broken)
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_LOAD_REQUIRES_RECOVERY"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert h.co.journal.read().state == "recovery_required"
    assert h.active()["state"] == "EMPTY"


def test_b3_identity_failure_keeps_image_loaded_without_golden_restore(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome={"result": "fpga_identity_failed",
                                   "code": "IDENTITY_CHILD_VALUE_MISMATCH"})
    with pytest.raises(engine.DeploymentError, match="B3_FPGA_IDENTITY_FAILED"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    record = h.co.journal.read()
    assert record.state == "fpga_identity_failed"
    assert record.error_message == "IDENTITY_CHILD_VALUE_MISMATCH"
    assert h.events.count("root:bundle-load") == 1
    assert h.active()["state"] == "EMPTY"


@pytest.mark.parametrize("field,value", [
    ("fpga_bin_sha256", "f" * 64), ("fpga_image_id", "forged"),
    ("asset_set_sha256", "e" * 64), ("identity", "SKIPPED"),
])
def test_b3_mismatched_root_receipt_is_recovery_not_activation(tmp_path, field, value):
    archive, digest, bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=lambda sha: {**loaded(sha, bin_sha), field: value})
    with pytest.raises(engine.DeploymentError, match="ROOT_RECEIPT_MISMATCH"):
        h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert h.co.journal.read().state == "recovery_required"
    assert h.active()["state"] == "EMPTY"


def test_b3_default_root_loader_refuses_non_canonical_product_root(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    co = make_coordinator(tmp_path)
    co.quiescence_lease = nullcontext
    with patch.object(engine, "run_root_bundle_load") as root:
        with pytest.raises(engine.DeploymentError, match="install_path_not_canonical"):
            co.execute_bundle_v3_install(load_request(archive, digest))
        root.assert_not_called()
    assert co.journal.read().state == "fpga_load_denied"


def test_b3_repeat_fpga_load_redownloads_and_keeps_active_generation(tmp_path):
    archive, digest, bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=lambda sha: loaded(sha, bin_sha))
    first = h.co.execute_bundle_v3_install(load_request(archive, digest))
    second = h.co.execute_bundle_v3_install(load_request(archive, digest))
    assert h.events.count("root:bundle-load") == 2
    assert first["active_asset_set"]["generation"] == 1
    assert second["active_asset_set"] == {
        "asset_set_sha256": digest, "generation": 1, "already_active": True,
    }


# --- Root Entry result classification -----------------------------------


def receipt_line(result, **extra):
    return "PLASMA_BUNDLE_LOAD=" + json.dumps({"result": result, **extra}) + "\n"


@pytest.mark.parametrize("returncode,stdout,stderr,expected", [
    (0, receipt_line("fpga_loaded"), "", "fpga_loaded"),
    (3, receipt_line("fpga_load_denied", code="X"), "", "fpga_load_denied"),
    (3, receipt_line("fpga_identity_failed"), "", "fpga_identity_failed"),
    (3, receipt_line("recovery_required"), "", "recovery_required"),
    (2, "", "PATH2_APPROVED_SOURCE_SHA_MISMATCH\n", "fpga_load_denied"),
    (2, "", "Traceback (most recent call last)\n", "recovery_required"),
    (1, "", "", "recovery_required"),
    (-9, "", "", "recovery_required"),
    (0, receipt_line("fpga_load_denied"), "", "recovery_required"),
    (3, receipt_line("fpga_loaded"), "", "recovery_required"),
    (0, receipt_line("fpga_loaded") * 2, "", "recovery_required"),
    (0, "PLASMA_BUNDLE_LOAD={bad\n", "", "recovery_required"),
    (0, receipt_line("ready"), "", "recovery_required"),
])
def test_root_entry_output_classification(returncode, stdout, stderr, expected):
    assert engine.classify_root_bundle_load(returncode, stdout, stderr)["result"] == expected


def test_default_root_loader_denies_when_root_entry_not_installed(tmp_path):
    with patch.object(engine, "ROOT_ENTRY", tmp_path / "missing"), \
         patch.object(engine.subprocess, "run") as run:
        result = engine.run_root_bundle_load("a" * 64)
    assert result == {"result": "fpga_load_denied", "code": "ROOT_ENTRY_NOT_INSTALLED"}
    run.assert_not_called()


def test_root_loader_runs_entry_outside_bootstrap_sandbox_with_set_sha_only():
    argv = engine.root_bundle_load_argv("a" * 64)
    assert argv[0] == "/usr/bin/systemd-run"
    assert {"--wait", "--pipe", "--collect"} <= set(argv)
    assert argv[-3:] == ["/opt/plasma/bootstrap/z2/plasma-path2-root-entry",
                         "bundle-load", "a" * 64]
    assert not any(re.fullmatch(r"[0-9a-f]{40}", item) for item in argv)


# --- Root Entry shell allowlist ------------------------------------------

ENTRY = staged_control_plane() / "z2/plasma-path2-root-entry"
PIN = "a" * 40  # explicitly retired; no longer a Root Entry argument
SET = "b" * 64


@pytest.mark.parametrize("argv,code", [
    (["bundle-load"], "PPU_FPGA_OPERATION_ARGUMENT_REQUIRED"),
    (["bundle-load", PIN, SET], "PPU_FPGA_OPERATION_ARGUMENT_REQUIRED"),
    (["bundle-load", SET, "extra"], "PPU_FPGA_OPERATION_ARGUMENT_REQUIRED"),
    (["bundle-load", "/opt/plasma/assets/staged/" + SET], "PPU_FPGA_ASSET_SET_SHA_INVALID"),
    (["bundle-load", "../" + SET[:61]], "PPU_FPGA_ASSET_SET_SHA_INVALID"),
    (["bundle-load", SET.upper()], "PPU_FPGA_ASSET_SET_SHA_INVALID"),
    (["bundle-load", PIN], "PPU_FPGA_ASSET_SET_SHA_INVALID"),
    (["download", PIN], "PPU_FPGA_OPERATION_ARGUMENT_REQUIRED"),
    (["download", PIN, SET], "PPU_FPGA_OPERATION_ARGUMENT_REQUIRED"),
    (["install", PIN], "PPU_FPGA_OPERATION_NOT_ALLOWLISTED"),
])
def test_root_entry_bundle_load_accepts_only_set_sha(argv, code):
    completed = subprocess.run(["bash", str(ENTRY), *argv], capture_output=True,
                               text=True, timeout=10, check=False)
    assert completed.returncode == 2
    assert completed.stderr.strip() == code


def test_root_entry_trusts_immutable_code_not_git_commit_pin():
    shell = ENTRY.read_text()
    assert 'bundle-load)' in shell
    assert 'root=/opt/plasma/privileged/fpga-root' in shell
    assert 'for file in "$python"; do' in shell
    assert '"$python" -B "$verifier"' not in shell
    assert '"$python" -B -m "$module" "$operation" ${asset_set:+"$asset_set"}' in shell
    assert ".plasma-path2-source-commit" not in shell
    assert "/root/plasma-path2-approved" not in shell.splitlines()[-35:]


# --- Protected Root bundle_load ------------------------------------------


class _Port:
    def __init__(self, events):
        self.events = events

    @contextmanager
    def exclusive(self):
        self.events.append("lock:acquired")
        yield self
        self.events.append("lock:released")


def installed_set(tmp_path: Path):
    archive, digest, bin_sha, manifest = fpga_bundle(tmp_path)
    co = make_coordinator(tmp_path)
    co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False))
    return co.paths.product_root / "assets/staged", digest, bin_sha, manifest


@contextmanager
def root_sandbox(tmp_path: Path, staged: Path, *, confirm=None, run=None):
    firmware = tmp_path / "firmware"
    firmware.mkdir()
    (firmware / "base.bin").write_bytes(b"golden")
    (firmware / "plasma-image-manifest.json").write_bytes(b"old-manifest")
    events: list[str] = []

    def fake_run(operation, port, release, *, confirmed_download=None):
        assert (confirmed_download == ({}, {})) == (operation == "download")
        events.append("run:" + operation)
        if run is not None:
            run(operation)
        if operation == "download":
            return {"download_count": 1}
        return {"result": "IDENTITY_PASS", "test_count": 1,
                "lease_id": "fpga-1", "boot_id": "boot-1"}

    def fake_confirm(port, release, record, operation):
        events.append("confirm:" + operation)
        if confirm is not None:
            confirm()
        return {}, {}

    with ExitStack() as stack:
        stack.enter_context(patch.object(protected_root, "trusted_local"))
        stack.enter_context(patch.object(protected_root, "STAGED_ASSET_SETS", staged))
        stack.enter_context(patch.object(protected_root, "SITE_SEAL_DIR", tmp_path / "seals"))
        stack.enter_context(patch.object(protected_root, "RUNTIME_RESERVATION", tmp_path / "reservation"))
        stack.enter_context(patch.object(protected_root, "STAGED_OWNER_UID", os.getuid()))
        stack.enter_context(patch.object(protected_guard, "FIRMWARE", firmware))
        stack.enter_context(patch.object(
            protected_root, "MANIFEST_FILE", firmware / "plasma-image-manifest.json"))
        stack.enter_context(patch.object(
            protected_root, "MANIFEST_PREVIOUS", firmware / "plasma-image-manifest.json.previous"))
        stack.enter_context(patch.object(protected_guard, "protected"))
        stack.enter_context(patch.object(protected_guard, "sha_file"))
        stack.enter_context(patch.object(
            protected_guard, "RootZ2TargetPort", return_value=_Port(events)))
        stack.enter_context(patch.object(protected_root, "read_state", return_value=None))
        stack.enter_context(patch.object(protected_root, "_confirm_current", fake_confirm))
        stack.enter_context(patch.object(protected_root, "_run_locked", fake_run))
        manager = stack.enter_context(patch.object(protected_guard, "manager_write"))
        yield firmware, events
        manager.assert_not_called()  # only the patched _run_locked could load


def test_root_bundle_load_stages_promotes_then_downloads_and_tests(tmp_path):
    staged, digest, bin_sha, manifest = installed_set(tmp_path)
    with root_sandbox(tmp_path, staged) as (firmware, events):
        result = protected_root.bundle_load(digest)
    assert result["result"] == "fpga_loaded"
    assert result["asset_set_sha256"] == digest
    assert result["fpga_image_id"] == IMAGE_ID
    assert result["fpga_bin_sha256"] == bin_sha
    assert result["identity"] == "IDENTITY_PASS"
    assert result["manifest_promoted"] is True
    assert result["auto_restore"] is False
    assert events == ["lock:acquired", "confirm:download", "run:download",
                      "run:test", "lock:released"]
    assert (firmware / "plasma-image-manifest.json").read_bytes() == manifest
    assert (firmware / "plasma-image-manifest.json.previous").read_bytes() == b"old-manifest"
    assert (firmware / "swd.bin").read_bytes() == BITSTREAM
    assert (firmware / "swd.bin.manifest.json").read_bytes() == manifest


@pytest.mark.parametrize("blocker", ["SITE_SEALED", "RUNTIME_RESOURCE_RESERVATION_ACTIVE"])
def test_root_bundle_load_preserves_site_seal_and_reservation(tmp_path, blocker):
    staged, digest, _, _ = installed_set(tmp_path)
    if blocker == "SITE_SEALED":
        (tmp_path / "seals").mkdir()
        marker = tmp_path / "seals/site2.sealed"
    else:
        marker = tmp_path / "reservation"
    marker.write_text('{"state":"ACTIVE"}')
    with root_sandbox(tmp_path, staged) as (firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as denied:
            protected_root.bundle_load(digest)
    assert (denied.value.outcome, denied.value.code) == ("fpga_load_denied", blocker)
    assert "confirm:download" not in events
    assert marker.read_text() == '{"state":"ACTIVE"}'
    assert (firmware / "plasma-image-manifest.json").read_bytes() == b"old-manifest"



def test_root_bundle_load_census_denial_restores_manifest_and_never_downloads(tmp_path):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)

    def busy():
        raise protected_guard.TargetSafetyDenied("PROC_CONSUMER_CONFLICT")

    with root_sandbox(tmp_path, staged, confirm=busy) as (firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as denied:
            protected_root.bundle_load(digest)
    assert denied.value.outcome == "fpga_load_denied"
    assert denied.value.code == "PROC_CONSUMER_CONFLICT"
    assert "run:download" not in events
    assert (firmware / "plasma-image-manifest.json").read_bytes() == b"old-manifest"


def test_root_bundle_load_census_incomplete_keeps_bounded_detail(tmp_path):
    """A pre-load census denial must report WHY (status, pid, phase, error)."""
    staged, digest, _bin_sha, _ = installed_set(tmp_path)
    code = "PROC_SCAN_INCOMPLETE:VANISHED_PID_RESCAN_EXHAUSTED:1234:MAPS:FileNotFoundError"

    def incomplete():
        raise protected_admission.AdmissionDenied(code)

    with root_sandbox(tmp_path, staged, confirm=incomplete) as (firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as denied:
            protected_root.bundle_load(digest)
    assert denied.value.outcome == "fpga_load_denied"
    assert denied.value.code == code
    assert "run:download" not in events
    assert (firmware / "plasma-image-manifest.json").read_bytes() == b"old-manifest"


@pytest.mark.parametrize("text,expected", [
    ("PROC_CONSUMER_CONFLICT", "PROC_CONSUMER_CONFLICT"),
    ("PROC_SCAN_INCOMPLETE:PROC_VISIBILITY_DENIED:88:FD:PermissionError",
     "PROC_SCAN_INCOMPLETE:PROC_VISIBILITY_DENIED:88:FD:PermissionError"),
    ("PROC_SCAN_INCOMPLETE:UNKNOWN:UNKNOWN:UNKNOWN:UNKNOWN",
     "PROC_SCAN_INCOMPLETE:UNKNOWN:UNKNOWN:UNKNOWN:UNKNOWN"),
    # Free-form text never crosses the Root boundary.
    ("fpga manager", "AdmissionDenied"),
    ("PROC_SCAN_INCOMPLETE:/proc/1/cmdline", "AdmissionDenied"),
    ("PROC_SCAN_INCOMPLETE:python3 -c secret", "AdmissionDenied"),
    ("PROC_RESOURCE_OWNER_CONFLICT:4242:913377:DEVMEM:OWNER_UNPROVEN:LOCK:STILL_HELD",
     "PROC_RESOURCE_OWNER_CONFLICT:4242:913377:DEVMEM:OWNER_UNPROVEN:LOCK:STILL_HELD"),
    ("PROC_SCAN_INCOMPLETE:a:b:c:d:e:f:g", "AdmissionDenied"),      # > 6 detail fields
    ("PROC_SCAN_INCOMPLETE:" + "x" * 41, "AdmissionDenied"),        # over-long token
    ("lowercase_code", "AdmissionDenied"),
    ("PROC_SCAN_INCOMPLETE:", "AdmissionDenied"),
])
def test_root_failure_code_is_bounded_and_token_only(text, expected):
    exc = protected_admission.AdmissionDenied(text)
    assert protected_root._failure_code(exc) == expected


def test_root_bundle_load_tampered_staged_bin_denied_before_lock(tmp_path):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)
    image = staged / digest / "payload/packages/custom-swd/fpga/swd.bin"
    image.chmod(0o600)
    image.write_bytes(b"x" * len(BITSTREAM))
    with root_sandbox(tmp_path, staged) as (firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as denied:
            protected_root.bundle_load(digest)
    assert denied.value.outcome == "fpga_load_denied"
    assert denied.value.code == "BUNDLE_FPGA_FILE_CHANGED"
    assert events == []
    assert not (firmware / "swd.bin").exists()
    assert (firmware / "plasma-image-manifest.json").read_bytes() == b"old-manifest"


def test_root_bundle_load_unknown_set_denied(tmp_path):
    staged, _digest, _bin_sha, _ = installed_set(tmp_path)
    with root_sandbox(tmp_path, staged) as (_firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as denied:
            protected_root.bundle_load("d" * 64)
    assert denied.value.outcome == "fpga_load_denied"
    assert events == []


def test_root_bundle_load_download_failure_is_recovery_required(tmp_path):
    staged, digest, _bin_sha, manifest = installed_set(tmp_path)

    def fail(operation):
        if operation == "download":
            raise OSError("fpga manager")

    with root_sandbox(tmp_path, staged, run=fail) as (firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as failed:
            protected_root.bundle_load(digest)
    assert failed.value.outcome == "recovery_required"
    assert "run:test" not in events
    # The promoted Manifest stays: the Root journal now describes this Image.
    assert (firmware / "plasma-image-manifest.json").read_bytes() == manifest


def test_root_bundle_load_identity_failure_keeps_image_and_no_restore(tmp_path):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)

    def fail(operation):
        if operation == "test":
            raise protected_root.ImageDeploymentDenied("IDENTITY_CHILD_VALUE_MISMATCH")

    with root_sandbox(tmp_path, staged, run=fail) as (_firmware, events):
        with pytest.raises(protected_root.BundleLoadOutcome) as failed:
            protected_root.bundle_load(digest)
    assert failed.value.outcome == "fpga_identity_failed"
    assert failed.value.code == "IDENTITY_CHILD_VALUE_MISMATCH"
    assert "run:restore" not in events


def test_root_main_prints_classified_receipt(tmp_path, capsys):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)

    def busy():
        raise protected_guard.TargetSafetyDenied("PROC_CONSUMER_CONFLICT")

    with root_sandbox(tmp_path, staged, confirm=busy):
        assert protected_root.main(["bundle-load", digest]) == 3
    out = capsys.readouterr().out
    assert engine.classify_root_bundle_load(3, out, "") == {
        "stage": "bundle-load", "result": "fpga_load_denied",
        "code": "PROC_CONSUMER_CONFLICT", "asset_set_sha256": digest,
    }
    with pytest.raises(protected_root.ImageDeploymentDenied, match="ONE_OPERATION_REQUIRED"):
        protected_root.main(["download", digest])


def test_root_handoff_accepts_fpga_only_bundle_without_profile(tmp_path):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)
    with root_sandbox(tmp_path, staged):
        handoff, manifest, bin_bytes, hwh = protected_root.read_staged_fpga_handoff(digest)
    handoff = dict(handoff, programming_profile=None)
    receipt = protected_root.validate_bundle_fpga_handoff(
        handoff, expected_active_set_sha256=digest,
        manifest_bytes=manifest, bin_bytes=bin_bytes, hwh_bytes=hwh)
    assert receipt["fpga_loaded"] is False


def test_root_handoff_rejects_unmatched_hwh_geometry(tmp_path):
    staged, digest, _bin_sha, _ = installed_set(tmp_path)
    with root_sandbox(tmp_path, staged):
        handoff, manifest, bin_bytes, _ = protected_root.read_staged_fpga_handoff(digest)
    base = json.loads(manifest)["axi_base"]
    hwh = (f"<ROOT><SYSTEMINFO BOARD='pynq-z2' DEVICE='7z020' PACKAGE='clg400' SPEEDGRADE='-1'/>"
           f"<MEMRANGE MASTERBUSINTERFACE='M_AXI_GP0' BASEVALUE='{base + 16:#x}' "
           f"HIGHVALUE='{base + 31:#x}'/></ROOT>").encode()
    handoff["fpga_image"]["hwh_sha256"] = hashlib.sha256(hwh).hexdigest()
    with pytest.raises(protected_root.ImageDeploymentDenied,
                       match="IMAGE_HWH_IDENTITY_RANGE_MISMATCH"):
        protected_root.validate_bundle_fpga_handoff(
            handoff, expected_active_set_sha256=digest,
            manifest_bytes=manifest, bin_bytes=bin_bytes, hwh_bytes=hwh)


# --- Bootstrap HTTP service ------------------------------------------------

from .ppu_owner_authorization_fixture import admit_body, install_body  # noqa: E402
from .test_ppu_fpga_static_qualification_gate1 import (  # noqa: E402
    _b3_server, _commit, bootstrap, bundle_v3, synthetic_image,
)


def admitted_fpga_bundle(tmp_path):
    srv, paths, calls = _b3_server(tmp_path)
    archive, _digest = bundle_v3(tmp_path / "bundle", mutate=lambda m: m.__setitem__(
        "actions", ["install", "verify"]))
    raw = archive.read_bytes()
    upload_id = _commit(paths, raw)
    srv.start_deployment(admit_body(paths, "bundle", upload_id))
    return srv, paths, calls, upload_id


def b3(paths, *, fpga_load=True):
    """Fresh owner B3 authorization for the device's CURRENT B2 admission."""
    return install_body(paths, bootstrap._deployment_api_record(paths), fpga_load=fpga_load)


def test_service_forwards_explicit_fpga_load_to_coordinator(tmp_path):
    srv, paths, calls, upload_id = admitted_fpga_bundle(tmp_path)
    srv.start_deployment(b3(paths))
    srv.deployment_thread.join(timeout=10)
    assert len(calls) == 1
    assert calls[0][2]["fpga_load"] is True
    assert set(calls[0][2]) == {"api_transaction_id",
                                "archive_sha256", "target", "mode", "fpga_load"}


@pytest.mark.parametrize("body", [
    {"fpga_load": "true"}, {"fpga_load": 1}, {"fpga_load": None},
    {"fpga_load": True, "path": "/opt/plasma/assets"},
    {"fpga_load": True, "idle": True},
])
def test_service_rejects_non_boolean_or_extra_b3_fields(tmp_path, body):
    srv, paths, calls, upload_id = admitted_fpga_bundle(tmp_path)
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_INSTALL_REQUEST_FIELDS_DENIED"):
        srv.start_deployment({**b3(paths), **body})
    assert calls == []


def test_service_retired_install_only_field_is_not_a_b3_request(tmp_path):
    srv, _paths, calls, upload_id = admitted_fpga_bundle(tmp_path)
    with pytest.raises(bootstrap.BootstrapServiceError):
        srv.start_deployment({"kind": "bundle", "upload_id": upload_id, "install_only": True})
    assert calls == []


def test_service_rejects_fpga_load_for_bundle_without_fpga_image(tmp_path):
    srv, paths, calls = _b3_server(tmp_path)
    archive, _digest = build_smoke(tmp_path / "bundle")
    raw = archive.read_bytes()
    upload_id = _commit(paths, raw)
    srv.start_deployment(admit_body(paths, "bundle", upload_id))
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_FPGA_LOAD_REQUIRES_FPGA_IMAGE"):
        srv.start_deployment(b3(paths))
    assert calls == []


@pytest.mark.parametrize("state,api_state", [
    ("fpga_load_denied", "failed"),
    ("fpga_identity_failed", "failed"),
    ("recovery_required", "recovery_required"),
])
def test_service_reconciles_known_b3_failures_from_coordinator_journal(
    tmp_path, state, api_state,
):
    srv, paths, _calls, upload_id = admitted_fpga_bundle(tmp_path)

    def runner(used_paths, _upload_id, request):
        journal = engine.Journal(used_paths.coordinator_journal)
        record = engine.DeploymentRecord(
            schema_version=1, transaction_id="coordinator-1", state="received",
            sequence=0, started_at_epoch_s=1.0, updated_at_epoch_s=1.0,
            release_artifact="x", kind="bundle",
            api_transaction_id=request["api_transaction_id"],
        )
        journal.write(record, state, error_code="b3_runtime_quiesce_denied")
        raise bootstrap.BootstrapServiceError("B3_DEVICE_INSTALL_SUBPROCESS_FAILED")

    srv.bundle_install_runner = runner
    srv.start_deployment(b3(paths))
    srv.deployment_thread.join(timeout=10)
    record = bootstrap._deployment_api_record(paths)
    assert record["state"] == api_state
    if api_state == "failed":
        assert record["error_code"] == "b3_runtime_quiesce_denied"
        assert record["result"]["coordinator_receipt"]["coordinator_state"] == state
    else:
        assert record["error_code"] == "b3_install_outcome_unreconciled"


def test_b3_fpga_bundle_activates_under_the_lease_without_an_fpga_load(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=AssertionError("must not load"))
    receipt = h.co.execute_bundle_v3_install(
        load_request(archive, digest, fpga_load=False, mode="activate"))
    assert (receipt["stage"], receipt["fpga"], receipt["ready"]) == (
        "bundle_install_and_activate", "NOT_RUN", False)
    assert receipt["fpga_load"] == {"requested": False, "result": "NOT_RUN"}
    assert h.active()["asset_set_sha256"] == digest
    assert "root:bundle-load" not in h.events
    assert h.events[-4:] == ["lease:acquired", "journal:activating",
                             "journal:asset_set_active", "lease:released"]


def test_b3_fpga_bundle_activation_is_refused_while_the_runtime_is_busy(tmp_path):
    archive, digest, _bin_sha, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome=AssertionError("must not load"),
                lease_error=RuntimeError("ACTIVE_JOB"))
    with pytest.raises(engine.DeploymentError, match="B3_RUNTIME_QUIESCE_DENIED"):
        h.co.execute_bundle_v3_install(
            load_request(archive, digest, fpga_load=False, mode="activate"))
    assert h.co.journal.read().error_code == "b3_runtime_quiesce_denied"
    assert h.active()["state"] == "EMPTY" and "root:bundle-load" not in h.events


def test_service_forwards_fpga_activation_without_load_and_denies_stage_only_conflict(tmp_path):
    srv, paths, calls, _id = admitted_fpga_bundle(tmp_path)
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_INSTALL_REQUEST_FIELDS_DENIED"):
        srv.start_deployment(b3(paths) | {"mode": "stage_only"})
    assert calls == []
    srv.start_deployment(install_body(paths, bootstrap._deployment_api_record(paths),
                                      fpga_load=False, mode="activate"))
    srv.deployment_thread.join(timeout=10)
    assert [(call[2]["mode"], call[2]["fpga_load"]) for call in calls] == [("activate", False)]


def test_service_missing_mode_and_fpga_flag_never_infer_privilege(tmp_path):
    srv, paths, calls, _id = admitted_fpga_bundle(tmp_path)
    body = b3(paths)
    body.pop("mode")
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_INSTALL_REQUEST_FIELDS_DENIED"):
        srv.start_deployment(body)
    body = b3(paths)
    body.pop("fpga_load")
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_INSTALL_REQUEST_FIELDS_DENIED"):
        srv.start_deployment(body)
    assert calls == []


def test_root_handoff_rejects_unswapped_vivado_bin_before_any_pl_write(tmp_path):
    """PR #1540: a raw Vivado -bin_file (sync AA 99 55 66) is not loadable."""
    staged, digest, _bin_sha, _ = installed_set(tmp_path)
    with root_sandbox(tmp_path, staged):
        handoff, manifest, bin_bytes, hwh = protected_root.read_staged_fpga_handoff(digest)
    unswapped = bytes.fromhex("ffffffffaa995566") + bin_bytes[8:]
    with pytest.raises(protected_root.ImageDeploymentDenied,
                       match="ROOT_HANDOFF_BIN_NOT_ZYNQ_BYTE_SWAPPED"):
        protected_root.validate_bundle_fpga_handoff(
            handoff, expected_active_set_sha256=digest,
            manifest_bytes=manifest, bin_bytes=unswapped, hwh_bytes=hwh)


# --- ADR-0004 Job FPGA resolution through the Bootstrap API (B2/B3 pattern) ---

import threading  # noqa: E402

from .ppu_owner_authorization_fixture import authorize, owner  # noqa: E402
from .test_ppu_bundle_v3_packages_contract import TARGET  # noqa: E402

LIBRARY_SHA = "7" * 64
REQUIREMENT = {"site_ids": [1, 2], "operations": ["erase", "program", "verify"]}


def fpga_resolve_server(tmp_path, decision="switch", switch=None):
    """B3-qualified device; the Coordinator ``resolve-fpga`` CLI is faked."""
    srv, paths, _calls = _b3_server(tmp_path)
    runs = []

    def runner(used_paths, request):
        runs.append(dict(request))
        if "switch_to" not in request:
            return {"decision": decision, "code": "FPGA_" + decision.upper(),
                    "asset_set_sha256": LIBRARY_SHA if decision == "switch" else None,
                    "image_id": "z2-swd-opp-v1" if decision != "refuse" else None,
                    "library": []}
        return (switch or switched)(used_paths, request)

    srv.fpga_resolve_runner = runner
    srv.engine = SimpleNamespace(boot_id="boot-1")
    return srv, paths, runs


def coordinator_journal(paths, request, state, **extra):
    journal = engine.Journal(paths.coordinator_journal)
    record = engine.DeploymentRecord(
        schema_version=1, transaction_id="coordinator-fpga-1", state="received",
        sequence=0, started_at_epoch_s=1.0, updated_at_epoch_s=1.0, release_artifact="x",
        kind="fpga-resolve", api_transaction_id=request["api_transaction_id"],
        artifact_sha256=request["switch_to"])
    journal.write(record, state, **extra)
    return record


def switched(paths, request):
    record = coordinator_journal(paths, request, "fpga_loaded")
    return {"result": "PASS", "decision": "switch", "image_id": "z2-swd-opp-v1",
            "fpga_load": {"requested": True, "result": "fpga_loaded",
                          "identity": "IDENTITY_PASS"},
            "transaction": {"transaction_id": record.transaction_id},
            "runtime_site_readmission": "REQUIRED", "dut": "NOT_RUN"}


def plan_fpga(srv):
    return srv.start_deployment({"kind": "fpga-resolve", "requirement": dict(REQUIREMENT)})


def execute_body(paths, plan_tx, *, sha=LIBRARY_SHA, tx=None):
    return {"kind": "fpga-resolve", "plan_transaction_id": plan_tx,
            "authorization": authorize(paths, owner.ACTIVATE_FPGA_LOAD, sha, tx or plan_tx)}


@pytest.mark.parametrize("decision, state", [("reuse", "fpga_reused"), ("refuse", "fpga_refused")])
def test_fpga_resolve_reuse_or_refuse_plan_is_answered_but_not_persisted(
        tmp_path, decision, state):
    srv, paths, runs = fpga_resolve_server(tmp_path, decision)
    previous = {"schema_version": 1, "transaction_id": "a" * 32, "state": "succeeded",
                "upload_id": "b" * 32, "result": {"result": "PASS"}}
    bootstrap._atomic_json(paths.deployment_record, previous)
    answer = plan_fpga(srv)
    assert answer["state"] == state and answer["kind"] == "fpga-resolve"
    assert answer["result"]["stage"] == "fpga_resolution_plan"
    assert answer["result"]["plan"]["decision"] == decision
    assert answer["result"]["plan"]["requirement"] == REQUIREMENT
    assert bootstrap._deployment_api_record(paths) == previous
    [run] = runs
    assert run["requirement"] == REQUIREMENT and "switch_to" not in run
    assert run["target"] == bootstrap._trusted_package_target(paths)


def test_fpga_resolve_switch_plan_is_persisted_for_owner_authorization(tmp_path):
    srv, paths, _runs = fpga_resolve_server(tmp_path)
    answer = plan_fpga(srv)
    assert answer["state"] == "fpga_planned" and answer["upload_id"] is None
    assert answer["result"]["plan"] == {
        "decision": "switch", "code": "FPGA_SWITCH", "asset_set_sha256": LIBRARY_SHA,
        "image_id": "z2-swd-opp-v1", "requirement": REQUIREMENT}
    assert bootstrap._deployment_api_record(paths) == answer
    # The plan pins no upload: retention must not trip over it.
    assert bootstrap._referenced_upload_ids(paths) == set()


@pytest.mark.parametrize("requirement", [
    {"site_ids": [], "operations": ["program"]},
    {"site_ids": [1, 1], "operations": ["program"]},
    {"site_ids": [True], "operations": ["program"]},
    {"site_ids": [1], "operations": ["program", "program"]},
    {"site_ids": [1], "operations": ["flash"]},
    {"site_ids": [1], "operations": ["program"], "image_id": "x"},
])
def test_fpga_resolve_plan_rejects_inexact_requirement(tmp_path, requirement):
    srv, _paths, runs = fpga_resolve_server(tmp_path)
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_REQUIREMENT_INVALID"):
        srv.start_deployment({"kind": "fpga-resolve", "requirement": requirement})
    assert runs == []


def test_fpga_resolve_plan_refused_while_a_deployment_runs(tmp_path):
    srv, _paths, runs = fpga_resolve_server(tmp_path)
    release = threading.Event()
    srv.deployment_thread = threading.Thread(target=release.wait)
    srv.deployment_thread.start()
    try:
        with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_DEPLOYMENT_RUNNING"):
            plan_fpga(srv)
    finally:
        release.set()
        srv.deployment_thread.join()
    assert runs == []


@pytest.mark.parametrize("state, waits", [
    ("succeeded", True), ("failed", True), ("recovery_required", True),
    ("queued", False), ("running", False), (None, False), ("unreadable", False)])
def test_only_a_worker_that_published_its_end_is_waited_for(tmp_path, monkeypatch, state, waits):
    """The terminal record is visible before the worker thread has ended."""
    srv, paths, _runs = fpga_resolve_server(tmp_path)
    if state == "unreadable":
        paths.deployment_record.parent.mkdir(parents=True, exist_ok=True)
        paths.deployment_record.write_text("{")
    elif state is not None:
        bootstrap._atomic_json(paths.deployment_record, {
            "schema_version": 1, "transaction_id": "a" * 32, "kind": "bundle", "state": state,
            "upload_id": "b" * 32, "started_at_epoch_s": 1.0, "updated_at_epoch_s": 1.0,
            "error_code": None, "error": None, "result": None})
        assert bootstrap._deployment_api_record(paths)["state"] == state
    release = threading.Event()
    joined = []

    class Worker(threading.Thread):
        def join(self, timeout=None):
            joined.append(timeout)
            if ends:
                release.set()
            super().join(timeout)

    monkeypatch.setattr(bootstrap, "DEPLOYMENT_FINISH_WAIT_S", 0.05)
    srv.deployment_thread = worker = Worker(target=release.wait, daemon=True)
    worker.start()
    try:
        ends = False
        assert srv._deployment_running() is True         # stuck: refused after the bound
        assert joined == ([0.05] if waits else [])
        ends = True
        monkeypatch.setattr(bootstrap, "DEPLOYMENT_FINISH_WAIT_S", 10)
        assert srv._deployment_running() is not waits
    finally:
        release.set()
        threading.Thread.join(worker, 5)
    assert srv._deployment_running() is False


def test_fpga_resolve_execute_switches_the_planned_set_and_reconciles(tmp_path):
    srv, paths, runs = fpga_resolve_server(tmp_path)
    plan_tx = plan_fpga(srv)["transaction_id"]
    queued = srv.start_deployment(execute_body(paths, plan_tx))
    # The returned record is the worker's (it may already be running).
    assert queued["kind"] == "fpga-resolve" and queued["plan_transaction_id"] == plan_tx
    assert queued["owner_authorization"]["action"] == "bundle.activate-fpga-load"
    assert queued["owner_authorization"]["subject_sha256"] == LIBRARY_SHA
    assert queued["owner_authorization"]["transaction_id"] == plan_tx
    srv.deployment_thread.join(timeout=10)
    record = bootstrap._deployment_api_record(paths)
    assert record["state"] == "succeeded" and record["result"]["result"] == "PASS"
    assert record["result"]["coordinator_receipt"] == {
        "api_transaction_id": queued["transaction_id"],
        "coordinator_transaction_id": "coordinator-fpga-1", "coordinator_state": "fpga_loaded"}
    switch = runs[-1]
    assert switch["switch_to"] == LIBRARY_SHA
    assert switch["api_transaction_id"] == queued["transaction_id"] != plan_tx
    assert switch["requirement"] == REQUIREMENT
    # Replay after terminal: the plan is consumed.
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_MATCHING_PLAN_REQUIRED"):
        srv.start_deployment(execute_body(paths, plan_tx))
    assert len(runs) == 2


@pytest.mark.parametrize("mutate, code", [
    (lambda paths, tx: execute_body(paths, tx, sha="8" * 64), "OWNER_AUTHORIZATION_SUBJECT_MISMATCH"),
    (lambda paths, tx: execute_body(paths, tx, tx="9" * 32), "OWNER_AUTHORIZATION_TRANSACTION_MISMATCH"),
    (lambda paths, tx: execute_body(paths, "9" * 32), "FPGA_RESOLVE_MATCHING_PLAN_REQUIRED"),
    (lambda paths, tx: {**execute_body(paths, tx), "authorization": authorize(
        paths, owner.ACTIVATE, LIBRARY_SHA, tx)}, "OWNER_AUTHORIZATION_ACTION_MISMATCH"),
    (lambda paths, tx: {**execute_body(paths, tx), "requirement": REQUIREMENT},
     "FPGA_RESOLVE_REQUEST_FIELDS_DENIED"),
])
def test_fpga_resolve_execute_requires_authorization_bound_to_plan(tmp_path, mutate, code):
    srv, paths, runs = fpga_resolve_server(tmp_path)
    plan_tx = plan_fpga(srv)["transaction_id"]
    with pytest.raises(bootstrap.BootstrapServiceError, match=code):
        srv.start_deployment(mutate(paths, plan_tx))
    assert len(runs) == 1 and srv.deployment_thread is None
    assert bootstrap._deployment_api_record(paths)["state"] == "fpga_planned"


def test_fpga_resolve_execute_refuses_an_expired_plan(tmp_path):
    srv, paths, runs = fpga_resolve_server(tmp_path)
    record = plan_fpga(srv)
    record["started_at_epoch_s"] -= bootstrap.B2_ADMISSION_TTL_S + 1
    bootstrap._atomic_json(paths.deployment_record, record)
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_PLAN_EXPIRED"):
        srv.start_deployment(execute_body(paths, record["transaction_id"]))
    assert len(runs) == 1


def test_fpga_resolve_execute_without_a_switch_plan_is_refused(tmp_path):
    srv, paths, runs = fpga_resolve_server(tmp_path, "reuse")
    answer = plan_fpga(srv)
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_MATCHING_PLAN_REQUIRED"):
        srv.start_deployment(execute_body(paths, answer["transaction_id"]))


@pytest.mark.parametrize("journal_state, api_state, error_code", [
    ("fpga_load_denied", "failed", "b3_runtime_quiesce_denied"),
    ("fpga_identity_failed", "failed", "b3_fpga_identity_failed"),
    ("recovery_required", "recovery_required", "fpga_resolve_outcome_unreconciled"),
    # Review P1: exited before journaling ``received`` -> PL provably untouched.
    (None, "failed", "fpga_resolve_not_executed"),
    # A timeout/unknown exit is never a proof, even with an unchanged journal.
    ("timeout", "recovery_required", "fpga_resolve_outcome_unreconciled"),
])
def test_fpga_resolve_worker_classifies_failures_from_the_coordinator_journal(
        tmp_path, journal_state, api_state, error_code):
    def failing(paths, request):
        if journal_state == "timeout":
            import subprocess
            raise subprocess.TimeoutExpired("resolve-fpga", 900)
        if journal_state is not None:
            coordinator_journal(paths, request, journal_state, error_code=error_code)
        raise bootstrap.BootstrapServiceError("FPGA_RESOLVE_SUBPROCESS_FAILED")

    srv, paths, _runs = fpga_resolve_server(tmp_path, switch=failing)
    plan_tx = plan_fpga(srv)["transaction_id"]
    srv.start_deployment(execute_body(paths, plan_tx))
    srv.deployment_thread.join(timeout=10)
    record = bootstrap._deployment_api_record(paths)
    assert record["state"] == api_state and record["error_code"] == error_code
    if error_code == "fpga_resolve_not_executed":
        assert record["result"] is None
    elif api_state == "failed":
        assert record["result"]["result"] == "FAIL"
        assert record["result"]["coordinator_receipt"]["coordinator_state"] == journal_state
    else:
        assert record["result"] is None


def _cut_during_the_load(tmp_path):
    """The files as a PPU that lost power during a Job-driven load left them."""
    left = {}

    def cut(paths, request):
        coordinator_journal(paths, request, "fpga_loading")
        journal = json.loads(paths.coordinator_journal.read_text())
        bootstrap._atomic_json(paths.coordinator_journal, {**journal, "transaction_id": "coordinator-cut"})
        left.update({path: path.read_bytes() for path in (
            paths.deployment_record, paths.coordinator_journal)})
        raise subprocess.TimeoutExpired("resolve-fpga", 900)
    srv, paths, runs = fpga_resolve_server(tmp_path, switch=cut)
    srv.start_deployment(execute_body(paths, plan_fpga(srv)["transaction_id"]))
    srv.deployment_thread.join(timeout=10)
    for path, content in left.items():
        path.write_bytes(content)
    assert bootstrap._deployment_api_record(paths)["state"] == "running"
    return srv, paths, runs, left


def test_a_load_cut_by_a_reboot_ends_failed_and_the_next_load_is_admitted(tmp_path):
    srv, paths, runs, _left = _cut_during_the_load(tmp_path)
    ended = bootstrap._recover_interrupted_api_deployment(paths, "boot-2")
    assert (ended["state"], ended["error_code"], ended["result"]) == (
        "failed", "fpga_load_cut_by_reboot", None)
    assert bootstrap._deployment_api_record(paths) == ended
    journal = json.loads(paths.coordinator_journal.read_text())
    assert (journal["state"], journal["error_code"]) == ("verify_failed", "fpga_load_cut_by_reboot")
    assert len(runs) == 2                                   # nothing was sent again
    assert not srv._bootstrap_unknown() and not srv._bootstrap_recovery_required()
    assert bootstrap._recover_interrupted_api_deployment(paths, "boot-3") == ended
    ppu_operation_state.publish(paths)                      # BOOTING -> POST -> IDLE
    srv.fpga_resolve_runner = lambda used, request: (
        {"decision": "switch", "code": "FPGA_SWITCH", "asset_set_sha256": LIBRARY_SHA,
         "image_id": "z2-swd-opp-v1", "library": []} if "switch_to" not in request
        else switched(used, request))
    srv.start_deployment(execute_body(paths, plan_fpga(srv)["transaction_id"]))
    srv.deployment_thread.join(timeout=10)
    record = bootstrap._deployment_api_record(paths)
    assert record["state"] == "succeeded", record


@pytest.mark.parametrize("case", [
    "same-boot", "boot-unknown", "record-without-boot", "bundle", "foreign-journal", "locked"])
def test_a_cut_load_that_is_not_proven_to_be_of_another_boot_stays_fenced(tmp_path, case):
    _srv, paths, _runs, left = _cut_during_the_load(tmp_path)
    record = json.loads(left[paths.deployment_record])
    journal = json.loads(left[paths.coordinator_journal])
    if case == "record-without-boot":
        del record["boot_id"]
    elif case == "bundle":
        record.update(kind="bundle", upload_id="b" * 32)
    elif case == "foreign-journal":
        journal["api_transaction_id"] = "f" * 32
    bootstrap._atomic_json(paths.deployment_record, record)
    bootstrap._atomic_json(paths.coordinator_journal, journal)
    boot = {"same-boot": "boot-1", "boot-unknown": None}.get(case, "boot-2")
    with ExitStack() as stack:
        if case == "locked":
            holder = stack.enter_context(open(paths.coordinator_lock, "a+b"))
            paths.coordinator_lock.chmod(0o600)  # else refused for its mode, not for the lock
            fcntl.flock(holder, fcntl.LOCK_EX)
        fenced = bootstrap._recover_interrupted_api_deployment(paths, boot)
    assert fenced["state"] == "recovery_required"
    assert json.loads(paths.coordinator_journal.read_text())["state"] == "fpga_loading"


def test_fpga_resolve_unreconciled_success_receipt_is_never_success(tmp_path):
    def lying(paths, request):
        receipt = switched(paths, request)
        receipt["transaction"] = {"transaction_id": "another-coordinator-tx"}
        return receipt

    srv, paths, _runs = fpga_resolve_server(tmp_path, switch=lying)
    srv.start_deployment(execute_body(paths, plan_fpga(srv)["transaction_id"]))
    srv.deployment_thread.join(timeout=10)
    record = bootstrap._deployment_api_record(paths)
    assert record["state"] == "recovery_required"
    assert record["error_code"] == "fpga_resolve_outcome_unreconciled"


@pytest.mark.parametrize("switch", [False, True])
def test_fpga_resolve_subprocess_argv_is_the_coordinator_cli(tmp_path, switch):
    import dataclasses
    _srv, paths, _calls = _b3_server(tmp_path)
    plane = staged_control_plane()
    paths = dataclasses.replace(
        paths, deployment_engine_script=plane / "ppu-bootstrap-deployment.py",
        z2_installer_script=plane / "ppu-z2-installer.py")
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"decision": "reuse"}))

    request = {"requirement": REQUIREMENT, "target": bootstrap._trusted_package_target(paths)}
    if switch:
        request |= {"switch_to": LIBRARY_SHA, "api_transaction_id": "c" * 32}
    with patch.object(bootstrap.subprocess, "run", fake_run):
        assert bootstrap.run_fpga_resolve_subprocess(paths, request) == {"decision": "reuse"}
    [argv] = seen
    assert argv[:4] == [sys.executable, "-c", bootstrap._ENGINE_LAUNCH,
                        str(plane / "ppu-bootstrap-deployment.py")]
    args = engine._parser().parse_args(argv[4:])
    assert args.command == "resolve-fpga"
    assert args.site == [1, 2] and args.operation == REQUIREMENT["operations"]
    assert args.board == TARGET["board"] and args.fpga_part == TARGET["fpga_part"]
    assert args.switch_to == (LIBRARY_SHA if switch else None)
    assert args.api_transaction_id == ("c" * 32 if switch else None)
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_INTERNAL_REQUEST_DENIED"):
        bootstrap.run_fpga_resolve_subprocess(paths, {**request, "target": {**TARGET, "board": "x"}})


def _planning_server(tmp_path, damage=lambda plane, manifest: None):
    """The service with its own plan, on a proven installed control plane."""
    import dataclasses
    srv, paths, _calls = _b3_server(tmp_path)
    plane = tmp_path / "installed"
    _core, runtime, _manifest = real_control_plane()
    shutil.copytree(runtime / "control-plane", plane)
    manifest = paths.product_root / "current/runtime/control-plane/control-plane-manifest.json"
    manifest.parent.mkdir(parents=True)
    shutil.copyfile(plane / manifest.name, manifest)
    (plane / "control-plane.json").write_text(json.dumps({
        "schema": "plasma.ppu.control-plane-identity.v1",
        "control_plane_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}))
    damage(plane, manifest)
    paths = dataclasses.replace(
        paths, deployment_engine_script=plane / "ppu-bootstrap-deployment.py",
        z2_installer_script=plane / "ppu-z2-installer.py")
    srv.bootstrap_paths, srv.fpga_plan_thread = paths, None
    srv.control_plane_digest = bootstrap._control_plane_digest(paths)
    srv.engine = SimpleNamespace(boot_id="boot-1")
    return srv, paths


def _plan_body():
    return {"kind": "fpga-resolve", "requirement": REQUIREMENT}


def _count_cli_plans(monkeypatch):
    runs = []
    monkeypatch.setattr(bootstrap, "run_fpga_resolve_subprocess", lambda _paths, request: (
        runs.append(request) or {"decision": "refuse", "code": "FROM_THE_CLI"}))
    return runs


def test_the_plan_in_this_process_equals_the_engine_clis_and_starts_no_process(tmp_path):
    srv, paths = _planning_server(tmp_path)
    assert srv.control_plane_digest is not None
    request = {"requirement": REQUIREMENT, "target": bootstrap._trusted_package_target(paths)}
    expected = bootstrap.run_fpga_resolve_subprocess(paths, request)
    with patch.object(bootstrap.subprocess, "run", side_effect=AssertionError("a process was started")):
        assert srv._run_fpga_plan(paths, request) == expected
        plan = srv.start_deployment(_plan_body())["result"]["plan"]
    assert (plan["decision"], plan["code"]) == (expected["decision"], expected["code"])
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_INTERNAL_REQUEST_DENIED"):
        srv._run_fpga_plan(paths, {**request, "target": {**TARGET, "board": "x"}})


def _plan_threads():
    return [t for t in threading.enumerate() if t.name == "plasma-bootstrap-fpga-plan"]


def test_a_plan_that_hangs_forever_blocks_nothing_else(tmp_path, monkeypatch):
    """R1: the time limit, the late answer, one thread at most, other work goes on."""
    assert bootstrap.FPGA_PLAN_TIMEOUT_S == 120            # what the subprocess was given
    srv, paths = _planning_server(tmp_path)
    release, asked, real = threading.Event(), [], bootstrap._read_only_coordinator

    class Hanging:
        def plan_job_fpga(self, requirement, *, target):
            asked.append(requirement)
            release.wait(60)
            return {"decision": "switch", "code": "LATE", "asset_set_sha256": LIBRARY_SHA, "image_id": "late"}

    monkeypatch.setattr(bootstrap, "_read_only_coordinator", lambda _paths: Hanging())
    with monkeypatch.context() as short:
        short.setattr(bootstrap, "FPGA_PLAN_TIMEOUT_S", 0.1)
        with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_PLAN_TIMEOUT"):
            srv.start_deployment(_plan_body())
    try:
        assert len(_plan_threads()) == 1
        # Neither lock is left behind, so status, deployments and recovery go on.
        for lock in (srv.mutation_lock, bootstrap._SCRIPT_LOAD_LOCK):
            free = []
            other = threading.Thread(target=lambda lock=lock: free.append(lock.acquire(timeout=5)) or lock.release())
            other.start()
            other.join(10)
            assert free == [True]
        monkeypatch.setattr(bootstrap, "_read_only_coordinator", real)
        assert bootstrap._platform_inventory(paths, None, None).get("state") != "UNAVAILABLE"
        monkeypatch.setattr(bootstrap, "_read_only_coordinator", lambda _paths: Hanging())
        # Every further plan is the separate process's: a real answer, no new thread.
        for _ in range(3):
            code = srv.start_deployment(_plan_body())["result"]["plan"]["code"]
            assert code and code != "LATE"
        assert len(asked) == len(_plan_threads()) == 1
        record = bootstrap._deployment_api_record(paths)
        assert record is None or record["kind"] != "fpga-resolve"
    finally:
        release.set()
    srv.fpga_plan_thread.join(10)
    record = bootstrap._deployment_api_record(paths)       # the late "switch" left nothing
    assert record is None or record["kind"] != "fpga-resolve"
    monkeypatch.setattr(bootstrap, "_read_only_coordinator", real)
    with patch.object(bootstrap.subprocess, "run", side_effect=AssertionError("a process was started")):
        assert srv.start_deployment(_plan_body())["result"]["plan"]["code"] != "LATE"
    assert _plan_threads() == []


def test_an_answer_finished_after_the_limit_is_refused_although_its_thread_ended(tmp_path, monkeypatch):
    srv, _paths_ = _planning_server(tmp_path)
    clock = iter([100.0, 100.0 + bootstrap.FPGA_PLAN_TIMEOUT_S + 0.001])
    monkeypatch.setattr(bootstrap, "_read_only_coordinator", lambda _paths: SimpleNamespace(
        plan_job_fpga=lambda requirement, target: {"decision": "refuse", "code": "LATE"}))
    request = {"requirement": REQUIREMENT, "target": bootstrap._trusted_package_target(srv.bootstrap_paths)}
    real, times = bootstrap.time, SimpleNamespace(monotonic=lambda: next(clock), time=bootstrap.time.time)
    monkeypatch.setattr(bootstrap, "time", times)
    try:
        with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_PLAN_TIMEOUT"):
            srv._run_fpga_plan(srv.bootstrap_paths, request)
    finally:
        monkeypatch.setattr(bootstrap, "time", real)


@pytest.mark.parametrize("answer", ["error", "not a plan"])
def test_a_plan_without_an_answer_is_refused(tmp_path, monkeypatch, answer):
    srv, _paths_ = _planning_server(tmp_path)

    def coordinator(_paths):
        if answer == "error":
            raise OSError("unreadable")
        return SimpleNamespace(plan_job_fpga=lambda requirement, target: answer)
    monkeypatch.setattr(bootstrap, "_read_only_coordinator", coordinator)
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_PLAN_FAILED"):
        srv.start_deployment(_plan_body())


def _identity(**changes):
    def damage(plane, manifest):
        path = plane / "control-plane.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))
    return damage


def _append(name):
    return lambda plane, manifest: (plane / name).write_bytes((plane / name).read_bytes() + b"\n")


def _symlink(plane, manifest):
    (plane / "ppu_asset_set.py").rename(plane / "elsewhere.py")
    (plane / "ppu_asset_set.py").symlink_to(plane / "elsewhere.py")


CONTROL_PLANE_DAMAGE = {
    "identity missing": lambda plane, manifest: (plane / "control-plane.json").unlink(),
    "identity damaged": lambda plane, manifest: (plane / "control-plane.json").write_text('{"schema":'),
    "identity no object": lambda plane, manifest: (plane / "control-plane.json").write_text("[]"),
    "schema unknown": _identity(schema="other"),
    "digest null": _identity(control_plane_manifest_sha256=None),
    "digest empty": _identity(control_plane_manifest_sha256=""),
    "digest no hex": _identity(control_plane_manifest_sha256="unreadable"),
    "digest upper case": _identity(control_plane_manifest_sha256="A" * 64),
    "digest of another release": _identity(control_plane_manifest_sha256="a" * 64),
    "manifest missing": lambda plane, manifest: manifest.unlink(),
    "manifest changed": lambda plane, manifest: manifest.write_bytes(manifest.read_bytes() + b"\n"),
    "engine changed": _append("ppu-bootstrap-deployment.py"),
    "helper changed": _append("ppu_asset_set.py"),
    "helper missing": lambda plane, manifest: (plane / "ppu_site_engine.py").unlink(),
    "helper symlink": _symlink,
}


@pytest.mark.parametrize("damage", CONTROL_PLANE_DAMAGE.values(), ids=CONTROL_PLANE_DAMAGE)
@pytest.mark.parametrize("when", ["at start", "while running"])
def test_an_unproven_control_plane_never_plans_in_this_process(tmp_path, monkeypatch, damage, when):
    """R2: missing, damaged, invalid or different: the separate process, every time."""
    srv, paths = _planning_server(tmp_path, *([damage] if when == "at start" else []))
    if when == "while running":
        assert srv.control_plane_digest is not None
        damage(paths.deployment_engine_script.parent,
               paths.product_root / "current/runtime/control-plane/control-plane-manifest.json")
    else:
        assert srv.control_plane_digest is None
    monkeypatch.setattr(bootstrap, "_read_only_coordinator", lambda _paths: pytest.fail("planned in this process"))
    runs = _count_cli_plans(monkeypatch)
    for count in (1, 2):
        assert srv.start_deployment(_plan_body())["result"]["plan"]["code"] == "FROM_THE_CLI"
        assert len(runs) == count


def test_a_control_plane_repaired_after_the_start_still_needs_a_restart(tmp_path, monkeypatch):
    srv, paths = _planning_server(tmp_path, CONTROL_PLANE_DAMAGE["helper changed"])
    helper = paths.deployment_engine_script.with_name("ppu_asset_set.py")
    helper.write_bytes(helper.read_bytes()[:-1])
    assert bootstrap._control_plane_digest(paths) is not None and srv.control_plane_digest is None
    runs = _count_cli_plans(monkeypatch)
    srv.start_deployment(_plan_body())
    assert len(runs) == 1


def test_an_answer_from_a_control_plane_replaced_meanwhile_is_refused(tmp_path, monkeypatch):
    srv, paths = _planning_server(tmp_path)

    def plan(requirement, target):
        CONTROL_PLANE_DAMAGE["helper changed"](paths.deployment_engine_script.parent, None)
        return {"decision": "refuse", "code": "STALE"}
    monkeypatch.setattr(bootstrap, "_read_only_coordinator", lambda _paths: SimpleNamespace(plan_job_fpga=plan))
    with pytest.raises(bootstrap.BootstrapServiceError, match="FPGA_RESOLVE_CONTROL_PLANE_CHANGED"):
        srv.start_deployment(_plan_body())


def test_the_engine_runs_exactly_its_present_source_and_no_bytecode_file(tmp_path):
    """R3: the compiled Engine exists in memory only; a planted file is never read."""
    script = tmp_path / bootstrap.ENGINE_SCRIPT_NAME
    script.write_text("import sys\nprint(1, __name__, __file__, sys.argv, sys.path[0], sys.stdin.read() == '')\n")
    cached = Path(bootstrap.importlib.util.cache_from_source(str(script)))

    def run():
        command, code = bootstrap._engine_command(script)
        done = subprocess.run([*command, "a b"], input=code, capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return command[1], done.stdout.strip()

    expected = f"1 __main__ {script} {[str(script), 'a b']} {tmp_path} True"
    assert run() == ("-c", expected)
    assert not cached.exists()
    # Bytecode of other code whose header names the real source: Python itself would run it.
    evil = tmp_path / "evil.py"
    evil.write_text("raise SystemExit('planted')\n")
    cached.parent.mkdir()
    header = (bootstrap.importlib.util.MAGIC_NUMBER + (0b11).to_bytes(4, "little")
              + bootstrap.importlib.util.source_hash(script.read_bytes()))
    cached.write_bytes(header + bootstrap.marshal.dumps(compile(evil.read_bytes(), str(evil), "exec")))
    planted = cached.read_bytes()
    assert run() == ("-c", expected)
    marked = tmp_path / "loaded"
    times = script.stat()                                # same size, same time, other code
    script.write_text(script.read_text().replace("print(1", "print(2"))
    os.utime(script, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert run()[1].startswith("2 ")
    script.write_text(f"MARK = 3\nopen({str(marked)!r}, 'w').close()\n")
    assert bootstrap._load_script(script, "plasma_engine_probe").MARK == 3 and marked.exists()
    assert cached.read_bytes() == planted
    script.write_text("raise SystemExit(7)\n")           # the exit code is the Engine's own
    command, code = bootstrap._engine_command(script)
    assert subprocess.run(command, input=code, text=True, timeout=30).returncode == 7
    assert subprocess.run(command, input=code[:len(code) // 2], text=True, timeout=30,
                          capture_output=True).returncode not in (0, 7)   # half an Engine never runs
    script.write_text("is not python")                      # as before: its own process fails
    assert bootstrap._engine_command(script) == ([sys.executable, str(script)], "")


def test_fpga_resolve_maps_to_the_existing_fpga_load_operation_class():
    handler = object.__new__(bootstrap.BootstrapHandler)
    for body in ({"kind": "fpga-resolve", "requirement": REQUIREMENT},
                 {"kind": "fpga-resolve", "plan_transaction_id": "a" * 32}):
        assert handler._post_operation("/v1/deployments", json.dumps(body).encode()) == "fpga.load"
    controller = bootstrap._controller_module()
    assert "fpga.load" in controller.NORMAL_WRITES


# --- Stored Sets above the limit (#2050) ----------------------------------


def _older_sets(product, names):
    for age, name in enumerate(names, 1):
        path = product / "assets/staged" / name
        path.mkdir(parents=True)
        (path / "file").write_text(name)
        (path / "file").chmod(0o444)
        os.utime(path, (age, age))


def _stored(product):
    return {path.name for path in (product / "assets/staged").iterdir()}


@pytest.mark.parametrize("fpga_load", [False, True])
def test_an_activation_removes_the_oldest_sets_above_the_limit_inside_the_lease(tmp_path, monkeypatch, fpga_load):
    archive, digest, bin_sha, manifest = fpga_bundle(tmp_path)
    h = Harness(tmp_path, outcome={**loaded(digest, bin_sha),
                                   "fpga_manifest_sha256": hashlib.sha256(manifest).hexdigest()})
    product, catalogued = h.co.paths.product_root, assets.FPGA_LIBRARY[0]["asset_set_sha256"]
    names = [catalogued, *(f"{number:064x}" for number in range(104))]
    _older_sets(product, names)
    half = product / "assets/staged" / ("." + "e" * 64 + ".removed")      # an interrupted removal
    half.mkdir()
    helper = h.co._asset_helper()
    prune = helper.prune_staged

    def inside(*args, **kwargs):
        assert h.held and h.events[-1] in {"journal:asset_set_active", "journal:fpga_loaded"}
        return prune(*args, **kwargs)
    monkeypatch.setattr(helper, "prune_staged", inside)
    monkeypatch.setattr(h.co, "_asset_helper", lambda: helper)
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=fpga_load, mode="activate"))
    # 106 stored: the six oldest go, never the catalogued one although it is the oldest.
    assert _stored(product) == {catalogued, digest, *names[7:]} and len(_stored(product)) == 100
    assert h.active()["asset_set_sha256"] == digest


def test_the_active_and_the_previous_set_are_never_removed(tmp_path):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    product = h.co.paths.product_root
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    old, spare = "1" * 64, "2" * 64
    _older_sets(product, [old, spare])
    os.utime(product / "assets/staged" / digest, (0, 0))                  # Active is the oldest
    active = product / "assets/active.json"
    active.chmod(0o600)
    active.write_text(json.dumps({**json.loads(active.read_text()), "previous_asset_set_sha256": old}))
    assert assets.prune_staged(product, runtime_quiesced=True, limit=1) == [spare]
    assert _stored(product) == {digest, old}


@pytest.mark.parametrize("damage", ["missing", "no-previous", "foreign", "no-lease"])
def test_without_a_known_reference_or_lease_nothing_is_removed(tmp_path, damage):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    product = h.co.paths.product_root
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    _older_sets(product, ["1" * 64, "2" * 64])
    active, before = product / "assets/active.json", _stored(product)
    record = json.loads(active.read_text())
    active.chmod(0o600)
    if damage == "missing":
        active.unlink()
    elif damage == "no-previous":
        del record["previous_asset_set_sha256"]
    elif damage == "foreign":
        record["asset_set_sha256"] = "9" * 64
    if damage != "missing":
        active.write_text(json.dumps(record))
    with pytest.raises((assets.AssetSetError, KeyError, OSError)):
        assets.prune_staged(product, runtime_quiesced=damage != "no-lease", limit=0)
    assert _stored(product) == before


def test_a_failed_cleanup_never_changes_the_activation(tmp_path, monkeypatch):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    helper = h.co._asset_helper()

    def full(*_args, **_kwargs):
        raise OSError("read-only")
    monkeypatch.setattr(helper, "prune_staged", full)
    monkeypatch.setattr(h.co, "_asset_helper", lambda: helper)
    receipt = h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    assert receipt["result"] == "PASS" and h.co.journal.read().state == "asset_set_active"


def _record(product, **changes):
    active = product / "assets/active.json"
    record = {**json.loads(active.read_text()), **changes}
    active.chmod(0o600)
    active.write_text(json.dumps({k: v for k, v in record.items() if v != "ABSENT"}))


@pytest.mark.parametrize("damage", [
    "schema", "no-schema", "no-generation", "generation-zero", "empty", "dot", "parent", "uppercase", "newline",
    "number", "linked", "empty-folder", "content", "previous-not-stored", "previous-linked", "previous-number",
    "previous-parent", "record-linked"])
def test_a_doubtful_active_record_removes_no_set(tmp_path, damage):
    """#2050: with a damaged record the clean-up took the Active Set itself."""
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    product = h.co.paths.product_root
    staged = product / "assets/staged"
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    previous, linked, empty = "1" * 64, "8" * 64, "9" * 64
    _older_sets(product, [previous, "2" * 64, "3" * 64])
    os.utime(staged / digest, (0, 0))                                   # Active is the oldest
    unfinished = staged / ("." + "e" * 64 + ".removed")
    unfinished.mkdir()
    _record(product, previous_asset_set_sha256=previous)
    if damage in ("linked", "previous-linked"):
        (staged / linked).symlink_to(staged / (digest if damage == "linked" else previous))
    elif damage == "empty-folder":
        (staged / empty).mkdir()
    elif damage == "content":
        target = next((staged / digest).rglob("swd.bin"))
        target.chmod(0o600)
        target.write_bytes(b"damaged")
    elif damage == "record-linked":
        (product / "assets/active.json").rename(product / "elsewhere.json")
        (product / "assets/active.json").symlink_to(product / "elsewhere.json")
    _changes = {
        "schema": {"schema": "other"}, "no-schema": {"schema": "ABSENT"}, "no-generation": {"generation": "ABSENT"},
        "generation-zero": {"generation": 0}, "empty": {"asset_set_sha256": ""}, "dot": {"asset_set_sha256": "."},
        "parent": {"asset_set_sha256": "../staged"}, "uppercase": {"asset_set_sha256": digest.upper()},
        "newline": {"asset_set_sha256": digest + "\n"}, "number": {"asset_set_sha256": 5},
        "linked": {"asset_set_sha256": linked}, "empty-folder": {"asset_set_sha256": empty},
        "previous-not-stored": {"previous_asset_set_sha256": "7" * 64},
        "previous-linked": {"previous_asset_set_sha256": linked},
        "previous-number": {"previous_asset_set_sha256": 5},
        "previous-parent": {"previous_asset_set_sha256": "../staged"}}
    if damage in _changes:
        _record(product, **_changes[damage])
    before = _stored(product)
    with pytest.raises(assets.AssetSetError):
        assets.prune_staged(product, runtime_quiesced=True, limit=1)
    assert _stored(product) == before and digest in before and unfinished.name in before


def test_an_unfinished_removal_ends_and_foreign_names_stay(tmp_path):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    product = h.co.paths.product_root
    staged = product / "assets/staged"
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    (staged / ("." + "e" * 64 + ".removed")).mkdir()
    foreign = [staged / ".notes.removed", staged / ("." + "f" * 64 + ".removed")]
    foreign[0].mkdir()
    foreign[1].symlink_to(product)
    assert assets.prune_staged(product, runtime_quiesced=True) == []
    assert _stored(product) == {digest, *(path.name for path in foreign)}


def test_a_cleanup_without_work_hashes_nothing(tmp_path, monkeypatch):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    product = h.co.paths.product_root
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False, mode="activate"))
    monkeypatch.setattr(assets, "_digest", lambda path: pytest.fail(f"hashed {path}"))
    assert assets.prune_staged(product, runtime_quiesced=True) == []


# --- Free space before the installation (#2050) ----------------------------


def _free(monkeypatch, value):
    """The free space of every disk of this test; an exception: it cannot be read."""
    def usage(_path):
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(total=2 ** 40, used=0, free=value)
    monkeypatch.setattr("shutil.disk_usage", usage)


def _unpacked(archive):
    import zipfile
    with zipfile.ZipFile(archive) as source:
        return sum(info.file_size for info in source.infolist() if info.filename != "manifest.json")


@pytest.mark.parametrize("missing,code", [(0, None), (1, "INSTALL_STORAGE_INSUFFICIENT"),
                                          (OSError("no answer"), "INSTALL_STORAGE_UNKNOWN")])
def test_a_bundle_is_installed_only_with_its_own_size_and_the_reserve_free(tmp_path, monkeypatch, missing, code):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    needed = _unpacked(archive) + 1024 ** 3
    _free(monkeypatch, missing if isinstance(missing, Exception) else needed - missing)
    request = load_request(archive, digest, fpga_load=False, mode="activate")
    if code is None:
        assert h.co.execute_bundle_v3_install(request)["result"] == "PASS"
        return
    with pytest.raises(engine.DeploymentError, match=code):
        h.co.execute_bundle_v3_install(request)
    record = h.co.journal.read()
    assert (record.state, record.error_code) == ("verify_failed", code)      # never recovery_required
    refusal = json.loads(record.error_message)
    assert refusal["required_bytes"] == needed
    assert refusal["free_bytes"] == (None if isinstance(missing, Exception) else needed - 1)
    assert "journal:staging" not in h.events and h.active()["state"] == "EMPTY"
    assert not (h.co.paths.product_root / "assets/staged").exists()
    _free(monkeypatch, needed)                                               # space again: no recovery needed
    assert h.co.execute_bundle_v3_install(request)["result"] == "PASS"


def test_a_stored_bundle_needs_only_the_reserve(tmp_path, monkeypatch):
    archive, digest, _bin, _ = fpga_bundle(tmp_path)
    h = Harness(tmp_path)
    h.co.execute_bundle_v3_install(load_request(archive, digest, fpga_load=False))
    _free(monkeypatch, 1024 ** 3)
    again = load_request(archive, digest, fpga_load=False, mode="activate")
    assert h.co.execute_bundle_v3_install(again)["result"] == "PASS"
    _free(monkeypatch, 1024 ** 3 - 1)
    with pytest.raises(engine.DeploymentError, match="INSTALL_STORAGE_INSUFFICIENT"):
        h.co.execute_bundle_v3_install(again)
    assert h.active()["asset_set_sha256"] == digest
