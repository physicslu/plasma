"""Host-only privilege-source closure qualification; no root, Z2 or FPGA."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
from pathlib import Path

import pytest

from .test_ppu_bundle_v3_packages_contract import ROOT
from .ppu_control_plane_fixture import staged_control_plane

spec = importlib.util.spec_from_file_location(
    "ppu_privileged_source_test", staged_control_plane() / "ppu_privileged_source.py")
assert spec and spec.loader
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)


def fixture(tmp_path, monkeypatch):
    root = tmp_path / "trusted-fpga-code"
    root.mkdir(mode=0o700)
    checksums = {}
    for rel in sorted(source.CODE_FILES):
        src = ROOT / rel
        target = root / rel
        directory = root
        for part in Path(rel).parts[:-1]:
            directory /= part
            directory.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(src, target)
        target.chmod(0o644)
        checksums[rel] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = root / source.MANIFEST
    manifest.write_text(json.dumps({
        "schema": source.SCHEMA, "files": checksums,
    }, sort_keys=True), encoding="utf-8")
    manifest.chmod(0o600)
    # Test confinement: real CLI NEVER overrides the root ownership/ancestor
    # checks, and always requires euid=0; these fixtures are not privileged.
    monkeypatch.setattr(source, "_parent_chain",
                        lambda path, uid: source._trusted(path, uid=uid, directory=True))
    return root


def check(root):
    return source.verify_source(root, expected_uid=os.getuid())


def test_privileged_source_exact_closure_verifies_without_execute(tmp_path, monkeypatch):
    root = fixture(tmp_path, monkeypatch)
    evidence = check(root)
    assert evidence["status"] == "VERIFIED_NOT_EXECUTED"
    assert evidence["source_commit_pin"] == "RETIRED"
    assert evidence["code_files"] == len(source.CODE_FILES)
    assert evidence["fpga_loaded"] is False


@pytest.mark.parametrize("attack,code", [
    ("alter_file", "PRIVILEGED_CODE_HASH_MISMATCH"),
    ("replace_symlink", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
    ("unlisted_py", "PRIVILEGED_CODE_EXTRA_FILE_DENIED"),
    ("unlisted_pyc", "PRIVILEGED_CODE_EXTRA_FILE_DENIED"),
    ("world_writable", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
    ("manifest_missing", "PRIVILEGED_CODE_MANIFEST_MISSING"),
    ("manifest_extra", "PRIVILEGED_CODE_MANIFEST_INVALID"),
    ("symlink_subdir", "PRIVILEGED_CODE_OWNERSHIP_DENIED"),
])
def test_privileged_source_denies_mutation(tmp_path, monkeypatch, attack, code):
    root = fixture(tmp_path, monkeypatch)
    source_file = root / "pl/hil/fpga_image_root.py"
    if attack == "alter_file":
        source_file.write_bytes(b"modified")
    elif attack == "replace_symlink":
        source_file.unlink()
        source_file.symlink_to(ROOT / "pl/hil/fpga_image_root.py")
    elif attack == "unlisted_py":
        unexpected = root / "pl/hil/unreviewed.py"
        unexpected.write_text("print('attack')")
        unexpected.chmod(0o644)
    elif attack == "unlisted_pyc":
        unexpected = root / "pl/hil/__pycache__.pyc"
        unexpected.write_bytes(b"bytecode")
        unexpected.chmod(0o644)
    elif attack == "world_writable":
        source_file.chmod(0o666)
    elif attack == "manifest_missing":
        (root / source.MANIFEST).unlink()
    elif attack == "manifest_extra":
        file = root / source.MANIFEST
        data = json.loads(file.read_text())
        data["files"]["pl/hil/surprise.py"] = "b" * 64
        file.write_text(json.dumps(data))
    elif attack == "symlink_subdir":
        (root / "pl/hil").rename(root / "pl/hil-real")
        (root / "pl/hil").symlink_to(root / "pl/hil-real", target_is_directory=True)
    with pytest.raises((source.PrivilegedSourceDenied, OSError), match=code):
        check(root)


def test_privileged_source_cli_denies_parameters_and_unprivileged(monkeypatch, capsys):
    assert source.main(["/tmp/unsafe"]) == 2
    monkeypatch.setattr(source.os, "geteuid", lambda: 1000)
    assert source.main([]) == 2
    assert "PRIVILEGED_CODE_ROOT_REQUIRED" in capsys.readouterr().err


def _installer_fixture(tmp_path, monkeypatch):
    factory = tmp_path / "factory"
    factory.mkdir(mode=0o700)
    files = list(source.CODE_FILES) + ["ppu_privileged_source.py"]
    for rel in files:
        src = ROOT / (("ps/root/" + rel) if rel == "ppu_privileged_source.py" else rel)
        dst = factory / rel
        directory = factory
        for part in Path(rel).parts[:-1]:
            directory /= part
            directory.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(src, dst)
        dst.chmod(0o644)
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_source_install_test",
        staged_control_plane() / "ppu-privileged-source-install.py",
    )
    assert spec and spec.loader
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    monkeypatch.setattr(installer, "_verifier", lambda _: source)
    monkeypatch.setattr(source, "_parent_chain",
                        lambda path, uid: source._trusted(path, uid=uid, directory=True))
    return installer, factory, tmp_path / "privileged/fpga-root"


def test_privileged_source_explicit_provision_no_hardware(tmp_path, monkeypatch):
    installer, factory, destination = _installer_fixture(tmp_path, monkeypatch)
    outcome = installer.provision(factory, destination, _test_uid=os.getuid())
    assert outcome["result"] == "PROVISIONED_NOT_EXECUTED"
    assert check(destination)["status"] == "VERIFIED_NOT_EXECUTED"
    assert outcome["fpga_loaded"] is False
    with pytest.raises(installer.ProvisionDenied, match="ALREADY_INSTALLED"):
        installer.provision(factory, destination, _test_uid=os.getuid())



def _offline_upgrade_fixture(tmp_path, monkeypatch):
    from contextlib import nullcontext
    installer, factory, destination = _installer_fixture(tmp_path, monkeypatch)
    installer.provision(factory, destination, _test_uid=os.getuid())
    old = source.verify_source(destination, expected_uid=os.getuid())
    journal = tmp_path / "state" / "fpga-deployment-state.json"
    journal.parent.mkdir(mode=0o700)
    journal.parent.chmod(0o700)
    journal.write_text(json.dumps({
        "status": "IMAGE", "boot_id": "boot-verified-1234"
    }), encoding="utf-8")
    journal.chmod(0o600)
    boot = tmp_path / "boot"
    boot.write_text("boot-verified-1234\n")
    manager = tmp_path / "manager-state"
    manager.write_text("operating\n")
    monkeypatch.setattr(installer, "JOURNAL", journal)
    monkeypatch.setattr(installer, "BOOT_ID", boot)
    monkeypatch.setattr(installer, "FPGA_MANAGER", manager)
    monkeypatch.setattr(installer, "_quiescent", lambda: None)
    monkeypatch.setattr(installer, "_maintenance_locks", lambda _uid: nullcontext())
    # New Root code, same known-good Manifest schema and exact source inventory.
    candidate = factory / "pl/hil/fpga_image_admission.py"
    candidate.write_text(candidate.read_text() + "\n# host-only candidate v2\n")
    return installer, factory, destination, journal, old["code_manifest_sha256"]


def test_root_upgrade_is_offline_atomic_with_retained_rollback(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    before = journal.read_bytes()
    result = installer.upgrade(
        factory, destination, expected_current_manifest_sha256=old_sha,
        _test_uid=os.getuid())
    assert result["result"] == "UPGRADED_NOT_EXECUTED"
    assert result["previous_manifest_sha256"] == old_sha
    assert result["current_manifest_sha256"] != old_sha
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == result["current_manifest_sha256"]
    assert source.verify_source(
        destination.with_name(destination.name + ".previous"),
        expected_uid=os.getuid())["code_manifest_sha256"] == old_sha
    assert journal.read_bytes() == before
    assert result["dut"] == "NOT_RUN" and result["fpga_reloaded"] is False
    assert result["service_restarted"] is False


def test_root_upgrade_rejects_stale_source_without_modification(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    with pytest.raises(installer.ProvisionDenied, match="STALE_SOURCE"):
        installer.upgrade(
            factory, destination, expected_current_manifest_sha256="0"*64,
            _test_uid=os.getuid())
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha
    assert not destination.with_name(destination.name + ".previous").exists()


def test_root_upgrade_rejects_changed_boot_or_manager(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    journal.write_text(json.dumps({"status": "IMAGE", "boot_id": "wrong-boot"}))
    with pytest.raises(installer.ProvisionDenied, match="IMAGE_UNVERIFIED"):
        installer.upgrade(
            factory, destination, expected_current_manifest_sha256=old_sha,
            _test_uid=os.getuid())
    assert not destination.with_name(destination.name + ".previous").exists()


@pytest.mark.parametrize("status,manager,allowed", [
    ("RECOVERY", "operating", True),
    ("UNKNOWN", "write init error: 0xffffffea", True),
    ("UNKNOWN", "operating", True),
    ("UNKNOWN", "write init", False),
    ("DOWNLOAD_IN_FLIGHT", "operating", False),
    ("RECOVERY", "write init error: 0xffffffea", False),
])
def test_root_upgrade_held_state_fingerprint_policy(tmp_path, monkeypatch, status, manager, allowed):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    state = json.loads(journal.read_text())
    journal.write_text(json.dumps({**state, "status": status}))
    installer.FPGA_MANAGER.write_text(manager + "\n")
    if allowed:
        result = installer.upgrade(factory, destination,
                                   expected_current_manifest_sha256=old_sha,
                                   _test_uid=os.getuid())
        assert result["fpga_reloaded"] is False
    else:
        with pytest.raises(installer.ProvisionDenied, match="IMAGE_UNVERIFIED"):
            installer.upgrade(factory, destination,
                              expected_current_manifest_sha256=old_sha,
                              _test_uid=os.getuid())
        assert not destination.with_name(destination.name + ".previous").exists()


def test_root_upgrade_requires_quiescence(tmp_path, monkeypatch):
    from types import SimpleNamespace
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    monkeypatch.undo()  # prove the production checker, not the injected no-op
    # Load a distinct module for isolated direct quiescence test.
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_quiescence_test", staged_control_plane() / "ppu-privileged-source-install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def running(argv, **kwargs):
        if argv[0] == "/bin/systemctl":
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\nActiveState=active\nSubState=running\n"))
        return SimpleNamespace(returncode=1, stdout="")
    monkeypatch.setattr(module.subprocess, "run", running)
    with pytest.raises(module.ProvisionDenied, match="SERVICE_NOT_QUIESCENT"):
        module._quiescent()


def test_root_upgrade_requires_no_admission_or_openocd(tmp_path, monkeypatch):
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_owners_test", staged_control_plane() / "ppu-privileged-source-install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    records = tmp_path / "admissions"
    records.mkdir()
    monkeypatch.setattr(module, "ADMISSIONS", records)
    def stopped(argv, **kwargs):
        if argv[0] == "/bin/systemctl":
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"))
        return SimpleNamespace(returncode=1, stdout="")
    monkeypatch.setattr(module.subprocess, "run", stopped)
    module._quiescent()
    for protocol in ("swd", "iic"):
        for site in (1, 2):
            record = records / f"{protocol}-site{site}-admission"
            record.touch()
            with pytest.raises(module.ProvisionDenied, match="ADMISSION_OWNER_PRESENT"):
                module._quiescent()
            record.unlink()
            module._quiescent()
    def openocd(argv, **kwargs):
        if argv[0] == "/usr/bin/pgrep":
            return SimpleNamespace(returncode=0, stdout=b"1234")
        return stopped(argv, **kwargs)
    monkeypatch.setattr(module.subprocess, "run", openocd)
    with pytest.raises(module.ProvisionDenied, match="OPENOCD_PRESENT"):
        module._quiescent()


def test_root_rollback_restores_verified_old_code_and_preserves_journal(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    new = installer.upgrade(
        factory, destination, expected_current_manifest_sha256=old_sha,
        _test_uid=os.getuid())
    before = journal.read_bytes()
    result = installer.rollback(
        factory, destination, expected_backup_manifest_sha256=old_sha,
        _test_uid=os.getuid())
    assert result["result"] == "ROLLED_BACK_NOT_EXECUTED"
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha
    assert journal.read_bytes() == before
    rejected = destination.with_name(destination.name + ".rejected")
    assert source.verify_source(rejected, expected_uid=os.getuid())[
        "code_manifest_sha256"] == new["current_manifest_sha256"]
    assert result["dut"] == "NOT_RUN"


def test_root_rollback_recovers_interrupted_directory_swap(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    installer.upgrade(factory, destination,
                      expected_current_manifest_sha256=old_sha,
                      _test_uid=os.getuid())
    destination.rename(destination.with_name(destination.name + ".next"))
    result = installer.rollback(
        factory, destination, expected_backup_manifest_sha256=old_sha,
        _test_uid=os.getuid())
    assert result["result"] == "ROLLED_BACK_NOT_EXECUTED"
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha


def test_root_upgrade_rejects_untrusted_factory_file_and_preserves_old(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    candidate = factory / "pl/hil/fpga_image_admission.py"
    candidate.unlink()
    candidate.symlink_to(ROOT / "pl/hil/fpga_image_admission.py")
    with pytest.raises(installer.ProvisionDenied, match="SYMLINK_DENIED"):
        installer.upgrade(
            factory, destination, expected_current_manifest_sha256=old_sha,
            _test_uid=os.getuid())
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha



def test_root_upgrade_no_change_cleans_unactivated_stage(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    same = factory / "pl/hil/fpga_image_admission.py"
    shutil.copyfile(ROOT / "pl/hil/fpga_image_admission.py", same)
    with pytest.raises(installer.ProvisionDenied, match="PRIVILEGED_UPGRADE_NO_CHANGE"):
        installer.upgrade(
            factory, destination, expected_current_manifest_sha256=old_sha,
            _test_uid=os.getuid())
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha
    assert not destination.with_name(destination.name + ".next").exists()
    assert not destination.with_name(destination.name + ".previous").exists()


def test_root_upgrade_postverify_failure_restores_old_source(tmp_path, monkeypatch):
    installer, factory, destination, journal, old_sha = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    original = installer._held_image_fingerprint
    observed = {"calls": 0}
    def fault(uid):
        observed["calls"] += 1
        return original(uid) if observed["calls"] == 1 else "0" * 64
    monkeypatch.setattr(installer, "_held_image_fingerprint", fault)
    with pytest.raises(installer.ProvisionDenied, match="POSTVERIFY_FAILED"):
        installer.upgrade(
            factory, destination, expected_current_manifest_sha256=old_sha,
            _test_uid=os.getuid())
    assert source.verify_source(destination, expected_uid=os.getuid())[
        "code_manifest_sha256"] == old_sha
    assert not destination.with_name(destination.name + ".previous").exists()
    # Failed new source is quarantined, not silently activated.
    assert destination.with_name(destination.name + ".next").is_dir()


def test_root_upgrade_lock_is_exclusive_and_fail_closed(tmp_path, monkeypatch):
    from contextlib import ExitStack
    installer, _, _, _, _ = _offline_upgrade_fixture(tmp_path, monkeypatch)
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    monkeypatch.setattr(installer, "GLOBAL_LOCK", owner / "supervisor.lock")
    monkeypatch.setattr(installer, "RELOAD_FENCE", tmp_path / "reload.lock")
    # Test the real _maintenance_locks() while keeping host-only paths.
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_lock_test", staged_control_plane() / "ppu-privileged-source-install.py")
    lock_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lock_mod)
    monkeypatch.setattr(lock_mod, "GLOBAL_LOCK", owner / "supervisor.lock")
    monkeypatch.setattr(lock_mod, "RELOAD_FENCE", tmp_path / "reload.lock")
    with lock_mod._maintenance_locks(os.getuid()):
        with pytest.raises(lock_mod.ProvisionDenied, match="OWNER_BUSY"):
            with lock_mod._maintenance_locks(os.getuid()):
                pytest.fail("second maintenance lock must never be acquired")
    # First holder released both FDs: next verified acquire is allowed.
    with lock_mod._maintenance_locks(os.getuid()):
        pass



def test_privileged_source_provision_denies_untrusted_input(tmp_path, monkeypatch):
    installer, factory, destination = _installer_fixture(tmp_path, monkeypatch)
    (factory / "pl/hil/fpga_image_root.py").unlink()
    (factory / "pl/hil/fpga_image_root.py").symlink_to(ROOT / "pl/hil/fpga_image_root.py")
    with pytest.raises(installer.ProvisionDenied, match="SYMLINK_DENIED"):
        installer.provision(factory, destination, _test_uid=os.getuid())
    assert not destination.exists()


# --- Rotating backup: consecutive upgrades, failure and interruption ---------

def _bump(factory, tag):
    candidate = factory / "pl/hil/fpga_image_admission.py"
    candidate.write_text(candidate.read_text() + "\n# host-only candidate %s\n" % tag)


def _sha(root):
    return source.verify_source(root, expected_uid=os.getuid())["code_manifest_sha256"]


def _siblings(destination, *suffixes):
    return [destination.with_name(destination.name + s) for s in suffixes]


def test_root_upgrade_rotates_backup_over_consecutive_versions(tmp_path, monkeypatch):
    installer, factory, destination, journal, v1 = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    previous, = _siblings(destination, ".previous")
    history = [v1]
    for tag in ("v3", "v4", "v5"):
        result = installer.upgrade(
            factory, destination, expected_current_manifest_sha256=history[-1],
            _test_uid=os.getuid())
        assert result["result"] == "UPGRADED_NOT_EXECUTED"
        assert result["previous_manifest_sha256"] == history[-1]
        assert _sha(previous) == history[-1]  # backup = tree running before
        assert _sha(destination) == result["current_manifest_sha256"]
        assert result["retired_backup_manifest_sha256"] == (
            history[-2] if len(history) > 1 else None)
        history.append(result["current_manifest_sha256"])
        _bump(factory, tag)
    assert len(set(history)) == 4
    leftovers = _siblings(destination, ".next", ".retired", ".transaction.json")
    assert not any(x.exists() for x in leftovers)


def test_root_upgrade_failure_restores_active_and_previous_backup(tmp_path, monkeypatch):
    installer, factory, destination, journal, v1 = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    v2 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v1,
                           _test_uid=os.getuid())["current_manifest_sha256"]
    _bump(factory, "v3")
    original = installer._held_image_fingerprint
    calls = {"n": 0}
    def fault(uid):
        calls["n"] += 1
        return original(uid) if calls["n"] == 1 else "0" * 64
    monkeypatch.setattr(installer, "_held_image_fingerprint", fault)
    with pytest.raises(installer.ProvisionDenied, match="POSTVERIFY_FAILED"):
        installer.upgrade(factory, destination,
                          expected_current_manifest_sha256=v2,
                          _test_uid=os.getuid())
    previous, staged, retired, txn = _siblings(
        destination, ".previous", ".next", ".retired", ".transaction.json")
    assert _sha(destination) == v2 and _sha(previous) == v1
    assert staged.is_dir() and not retired.exists() and not txn.exists()
    # A quarantined `.next` is not a pending recovery: retry succeeds.
    monkeypatch.setattr(installer, "_held_image_fingerprint", original)
    v3 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v2,
                           _test_uid=os.getuid())
    assert _sha(previous) == v2 and _sha(destination) == v3["current_manifest_sha256"]


@pytest.mark.parametrize("step", [
    "prepared", "backup_retired", "current_backed_up", "candidate_active",
    "committed"])
def test_root_upgrade_interruption_recovers_on_next_run(tmp_path, monkeypatch, step):
    installer, factory, destination, journal, v1 = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    v2 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v1,
                           _test_uid=os.getuid())["current_manifest_sha256"]
    _bump(factory, "v3")
    def power_loss(at):
        if at == step:
            raise installer._Interrupted(at)
    with pytest.raises(installer._Interrupted):
        installer.upgrade(factory, destination,
                          expected_current_manifest_sha256=v2,
                          _test_uid=os.getuid(), _fault=power_loss)
    previous, staged, retired, txn = _siblings(
        destination, ".previous", ".next", ".retired", ".transaction.json")
    assert txn.exists()  # durable record of the in-flight transaction
    before = journal.read_bytes()
    if step == "committed":
        # New tree was verified and committed: roll forward.
        v3 = _sha(destination)
        assert v3 not in (v1, v2)
        _bump(factory, "v4")
        result = installer.upgrade(factory, destination,
                                   expected_current_manifest_sha256=v3,
                                   _test_uid=os.getuid())
        assert result["recovered"]["recovered"] == "ROLLED_FORWARD"
        assert _sha(previous) == v3
    else:
        # Not confirmed: roll back to V2 active with V1 backup, then retry.
        result = installer.upgrade(factory, destination,
                                   expected_current_manifest_sha256=v2,
                                   _test_uid=os.getuid())
        assert result["recovered"] == {"recovered": "ROLLED_BACK",
                                       "current_manifest_sha256": v2}
        assert result["retired_backup_manifest_sha256"] == v1
        assert _sha(previous) == v2
    assert _sha(destination) == result["current_manifest_sha256"]
    assert not any(x.exists() for x in (staged, retired, txn))
    assert journal.read_bytes() == before


def test_root_rollback_after_interruption_and_repeated(tmp_path, monkeypatch):
    installer, factory, destination, journal, v1 = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    v2 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v1,
                           _test_uid=os.getuid())["current_manifest_sha256"]
    _bump(factory, "v3")
    def power_loss(at):
        if at == "candidate_active":
            raise installer._Interrupted(at)
    with pytest.raises(installer._Interrupted):
        installer.upgrade(factory, destination,
                          expected_current_manifest_sha256=v2,
                          _test_uid=os.getuid(), _fault=power_loss)
    # Rollback to the tree that was running before the interrupted upgrade.
    result = installer.rollback(factory, destination,
                                expected_backup_manifest_sha256=v2,
                                _test_uid=os.getuid())
    assert result["result"] == "ROLLED_BACK_NOT_EXECUTED"
    assert _sha(destination) == v2
    assert _sha(destination.with_name(destination.name + ".previous")) == v1
    # Ordinary rollback twice in a row: an older `.rejected` does not block.
    installer.rollback(factory, destination,
                       expected_backup_manifest_sha256=v1, _test_uid=os.getuid())
    assert _sha(destination) == v1
    v3 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v1,
                           _test_uid=os.getuid())["current_manifest_sha256"]
    installer.rollback(factory, destination,
                       expected_backup_manifest_sha256=v1, _test_uid=os.getuid())
    assert _sha(destination) == v1
    assert _sha(destination.with_name(destination.name + ".rejected")) == v3


def test_root_upgrade_interrupted_rollback_missing_active_recovers(tmp_path, monkeypatch):
    installer, factory, destination, journal, v1 = _offline_upgrade_fixture(
        tmp_path, monkeypatch)
    v2 = installer.upgrade(factory, destination,
                           expected_current_manifest_sha256=v1,
                           _test_uid=os.getuid())["current_manifest_sha256"]
    rejected = destination.with_name(destination.name + ".rejected")
    rejected.mkdir(mode=0o700)  # stale tree from an earlier rollback
    destination.rename(destination.with_name(destination.name + ".next"))
    installer.rollback(factory, destination,
                       expected_backup_manifest_sha256=v1, _test_uid=os.getuid())
    assert _sha(destination) == v1


def test_factory_provisions_complete_root_target_and_entry_without_fpga(tmp_path, monkeypatch):
    installer, factory, destination = _installer_fixture(tmp_path, monkeypatch)
    entry_source = factory / "z2/plasma-path2-root-entry"
    entry_source.parent.mkdir()
    shutil.copyfile(staged_control_plane() / "z2/plasma-path2-root-entry", entry_source)
    entry_source.chmod(0o755)
    kwargs = dict(factory_root=factory, destination=destination,
                  state_dir=tmp_path / "state",
                  entry=tmp_path / "libexec" / "root-entry",
                  target=tmp_path / "etc" / "target.json", _test_uid=os.getuid())
    first = installer.provision_factory("pynq-z2", **kwargs)
    assert first["result"] == "PROVISIONED_NOT_EXECUTED"
    assert first["fpga_loaded"] is False and first["dut"] == "NOT_RUN"
    assert first == installer.provision_factory("pynq-z2", **kwargs)
    assert json.loads(kwargs["target"].read_text()) == {
        "platform": "linux-armv7", "board": "pynq-z2", "fpga_part": "xc7z020clg400-1"}
    assert kwargs["target"].stat().st_mode & 0o777 == 0o600
    assert kwargs["entry"].read_bytes() == entry_source.read_bytes()
    assert kwargs["entry"].stat().st_mode & 0o777 == 0o755
    for path in (kwargs["entry"], kwargs["target"]):
        assert path.parent.stat().st_mode & 0o022 == 0
    kwargs["entry"].parent.chmod(0o775)
    with pytest.raises(installer.ProvisionDenied, match="SOURCE_UNTRUSTED"):
        installer.provision_factory("pynq-z2", **kwargs)
    assert kwargs["entry"].parent.stat().st_mode & 0o777 == 0o775
    kwargs["entry"].parent.chmod(0o755)
    assert kwargs["state_dir"].stat().st_mode & 0o777 == 0o700
    assert list(kwargs["state_dir"].iterdir()) == []
    kwargs["target"].write_text("{}")
    with pytest.raises(installer.ProvisionDenied, match="EXISTING_FILE_CONFLICT"):
        installer.provision_factory("pynq-z2", **kwargs)
    assert kwargs["target"].read_text() == "{}"
    with pytest.raises(installer.ProvisionDenied, match="BOARD_OR_ROOT_DENIED"):
        installer.provision_factory("unknown", **kwargs)


# ------------------------------------------------ DEP-A07 maintenance closure

class FakeSystemd:
    """Host-only model of the installed unit graph (no real systemctl)."""
    REQUIRES = {"plasma-web.service": ("plasma-server.service",
                                       "plasma-runtime-activation.service"),
                "plasma-runtime-activation.service": ("plasma-server.service",)}
    PART_OF = {"plasma-runtime-activation.service": "plasma-web.service"}
    WEB_EXEC = ("{ path=/opt/plasma/python/3.12.13/bin/python3 ; argv[]=/opt/plasma/python/"
                "3.12.13/bin/python3 /opt/plasma/current/ppu/ppu.pyz gateway --host "
                "192.168.2.99 --port 18080 ; }")

    def __init__(self, active, *, files=None, broken=()):
        self.active = set(active)
        self.files = files or {}
        self.broken = set(broken)
        self.calls = []

    def _stop(self, unit):
        self.active.discard(unit)
        for other, needs in self.REQUIRES.items():
            if unit in needs and other in self.active:
                self._stop(other)
        for other, owner in self.PART_OF.items():
            if owner == unit and other in self.active:
                self._stop(other)

    def _start(self, unit):
        if self.files.get(unit) == "masked" or unit in self.broken:
            return False
        if not all(self._start(dep) for dep in self.REQUIRES.get(unit, ())):
            return False
        self.active.add(unit)
        return True

    def __call__(self, argv, **_kw):
        from types import SimpleNamespace
        assert argv[0] == "/bin/systemctl"
        verb, unit = argv[1], argv[-1]
        if verb == "show":
            state = "active" if unit in self.active else (
                "failed" if unit in self.broken else "inactive")
            text = (f"LoadState=loaded\nActiveState={state}\nSubState=x\n"
                    f"UnitFileState={self.files.get(unit, 'enabled')}\nResult=success\n"
                    f"ExecStart={self.WEB_EXEC if unit == 'plasma-web.service' else ''}\n")
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        self.calls.append((verb, unit))
        if verb == "stop":
            self._stop(unit)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        ok = self._start(unit)
        return SimpleNamespace(returncode=0 if ok else 1, stdout="",
                               stderr="" if ok else f"Job for {unit} failed.")


ALL_UNITS = ("plasma-bootstrap.service", "plasma-package-control.service",
             "plasma-site-worker.service", "plasma-server.service",
             "plasma-runtime-activation.service", "plasma-web.service")


def _maintenance(monkeypatch, systemd, *, root_error=None, ready_error=None):
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_source_install_maint", staged_control_plane() / "ppu-privileged-source-install.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    seen = {}

    def root_operation(**kwargs):
        # The protected function still runs only when everything is down.
        seen["active_during_root"] = set(systemd.active)
        seen["kwargs"] = kwargs
        if root_error:
            raise installer.ProvisionDenied(root_error)
        return {"result": "UPGRADED_NOT_EXECUTED"}
    monkeypatch.setattr(installer, "upgrade", root_operation)
    monkeypatch.setattr(installer, "rollback", root_operation)
    probes = []

    def ready(exec_start):
        probes.append(exec_start)
        if ready_error:
            raise installer.ProvisionDenied(ready_error)
        return {"gateway": "alive", "execution": "ready"}
    receipt = installer.maintain("upgrade", "a" * 64, run=systemd, gateway_ready=ready,
                                 log=lambda _line: None)
    return installer, receipt, seen, probes


def test_maintenance_restores_gateway_stopped_by_requires_and_verifies_ready(monkeypatch):
    field = FakeSystemd(ALL_UNITS)
    field._stop("plasma-server.service")  # field finding: Requires= took the Gateway down
    assert not field.active & {"plasma-web.service", "plasma-runtime-activation.service"}
    systemd = FakeSystemd(ALL_UNITS)
    _i, receipt, seen, probes = _maintenance(monkeypatch, systemd)
    assert seen["active_during_root"] == set()
    assert seen["kwargs"] == {"expected_current_manifest_sha256": "a" * 64}
    assert receipt["result"] == "MAINTENANCE_SERVICES_RESTORED"
    assert systemd.active == set(ALL_UNITS)
    starts = [unit for verb, unit in systemd.calls if verb == "start"]
    assert starts == list(ALL_UNITS)
    assert starts.index("plasma-server.service") < starts.index("plasma-web.service")
    stops = [unit for verb, unit in systemd.calls if verb == "stop"]
    assert stops[0] == "plasma-web.service" and stops[-1] == "plasma-bootstrap.service"
    assert "--host 192.168.2.99 --port 18080" in probes[0]
    assert receipt["gateway_readiness"]["execution"] == "ready"
    assert receipt["pre_state"]["plasma-web.service"] == "active"
    assert receipt["fpga_loaded"] is False and receipt["dut"] == "NOT_RUN"


def test_maintenance_does_not_start_intentionally_stopped_or_masked_units(monkeypatch):
    before = {"plasma-bootstrap.service", "plasma-site-worker.service", "plasma-server.service"}
    systemd = FakeSystemd(before, files={"plasma-package-control.service": "disabled",
                                         "plasma-web.service": "masked"})
    _i, receipt, _seen, probes = _maintenance(monkeypatch, systemd)
    assert receipt["result"] == "MAINTENANCE_SERVICES_RESTORED"
    assert systemd.active == before
    assert probes == [] and receipt["gateway_readiness"] is None
    assert not any(verb == "start" and unit in ("plasma-web.service",
                                                "plasma-package-control.service")
                   for verb, unit in systemd.calls)


def test_maintenance_reports_first_startup_failure_without_masking_it(monkeypatch):
    systemd = FakeSystemd(ALL_UNITS)
    systemd.broken.add("plasma-server.service")
    _i, receipt, _seen, probes = _maintenance(monkeypatch, systemd)
    assert receipt["result"] == "MAINTENANCE_FAILED"
    failure = receipt["startup_failures"][0]
    assert failure["unit"] == "plasma-server.service" and failure["active_state"] == "failed"
    assert "failed" in failure["stderr"]
    assert "plasma-web.service" in receipt["not_attempted"]
    assert probes == []


def test_maintenance_returns_services_after_root_refusal_and_reports_it(monkeypatch):
    systemd = FakeSystemd(ALL_UNITS)
    _i, receipt, _seen, _probes = _maintenance(
        monkeypatch, systemd, root_error="PRIVILEGED_UPGRADE_CURRENT_SHA_MISMATCH")
    assert receipt["result"] == "MAINTENANCE_FAILED"
    assert "CURRENT_SHA_MISMATCH" in receipt["root_error"] and receipt["root_receipt"] is None
    assert systemd.active == set(ALL_UNITS)


def test_maintenance_gateway_not_ready_is_failure(monkeypatch):
    systemd = FakeSystemd(ALL_UNITS)
    _i, receipt, _seen, _probes = _maintenance(
        monkeypatch, systemd, ready_error="MAINTENANCE_GATEWAY_NOT_READY:HTTP 503")
    assert receipt["result"] == "MAINTENANCE_FAILED"
    assert receipt["startup_failures"] == [
        {"unit": "plasma-web.service", "readiness": "MAINTENANCE_GATEWAY_NOT_READY:HTTP 503"}]


def test_maintenance_cli_is_root_only_fixed_shape(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "ppu_privileged_source_install_cli", staged_control_plane() / "ppu-privileged-source-install.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    monkeypatch.setattr(installer, "maintain", lambda *a, **k: pytest.fail("must not run"))
    monkeypatch.setattr(installer.os, "geteuid", lambda: 1000)
    assert installer.main(["maintain", "upgrade", "a" * 64]) == 2
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    for argv in (["maintain", "deploy", "a" * 64], ["maintain", "upgrade", "x"],
                 ["maintain", "upgrade", "a" * 64, "--start-all"]):
        assert installer.main(argv) == 2
    assert "ROOT_ONLY_FIXED_COMMAND" in capsys.readouterr().err
