"""U2: the Runtime deployment transaction selects the Kit-pinned Unified engine.

Host-only acceptance (ADR-0011 / Unified OpenOCD design §13 C1-C6): real v3
engines installed by ``openocd-runtime.py``; the real coordinator, control
plane and ``ppu_site_engine`` (loaded from the verified release); a fake
Runtime activation. Nothing here touches systemd, Z2, FPGA or a DUT.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

from .test_ppu_bootstrap_deployment import _paths, _request, deployment
from .test_ppu_full_copy_deployment import FullCopyInstaller, _seed_device, _tree
from .unified_engine_fixture import (  # noqa: F401  (pytest fixture)
    ROOT, RUNTIME, fake_engine_host, install_generic, install_legacy_native, install_unified,
)

sys.path.insert(0, str(ROOT / "scripts"))
import ppu_site_engine as engine  # noqa: E402


def _engine_base(tmp_path: Path) -> Path:
    return _paths(tmp_path).product_root / "programming-engines" / "openocd"


def _record(tmp_path: Path) -> Path:
    return _paths(tmp_path).config_root / "site-worker-engine.json"


def _coordinator(tmp_path: Path, installer, tx: str = "tx-u2"):
    counter = iter([100.0 + i for i in range(80)])
    installer.install_root = _paths(tmp_path).bootstrap_install_root
    installer.snapshot_root = _paths(tmp_path).control_plane_snapshots
    return deployment.DeploymentCoordinator(
        paths=_paths(tmp_path), installer=installer, clock=lambda: next(counter),
        transaction_id_factory=lambda: tx,
        runtime_restart_quiesce=lambda: installer.calls.append("quiesce"),
        engine_require_root=False)


def _deploy(tmp_path: Path, engine_id: str | None, installer=None, tx: str = "tx-u2"):
    installer = installer or FullCopyInstaller()
    request = _request(tmp_path)
    request = deployment.DeploymentRequest(**{**request.__dict__, "openocd_engine_id": engine_id})
    return _coordinator(tmp_path, installer, tx).execute(request), installer


def _device(tmp_path: Path, *, legacy_khz: int = 4000) -> dict:
    """Z2-like device: legacy Native engine selected (the live pre-U2 state)."""
    _seed_device(tmp_path)
    legacy = install_legacy_native(_engine_base(tmp_path), adapter_khz=legacy_khz)
    _record(tmp_path).unlink()
    engine.select(legacy["engine_id"], record=_record(tmp_path), base=_engine_base(tmp_path),
                  require_root=False)
    return legacy


def _journal(tmp_path: Path) -> dict:
    return json.loads(_paths(tmp_path).journal.read_text())


def _engine_journal(tmp_path: Path) -> dict:
    return json.loads(_paths(tmp_path).engine_selection_journal.read_text())


# ---------------------------------------------------------------- C3 fresh install


def test_fresh_install_without_any_engine_selects_the_kit_engine(tmp_path, fake_engine_host):
    _seed_device(tmp_path)
    _record(tmp_path).unlink()                       # no engine was ever installed by hand
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    assert unified["reused"] is False
    result, installer = _deploy(tmp_path, unified["engine_id"])
    assert result["result"] == "PASS" and "activate" in installer.calls
    status = engine.selected_identity(record=_record(tmp_path), base=_engine_base(tmp_path),
                                      require_root=False)
    assert status["selection"] == "READY" and status["engine_id"] == unified["engine_id"]
    assert status["adapter_khz"] == engine.DEFAULT_ADAPTER_KHZ
    selection = result["engine_selection"]
    assert selection["changed"] is True and selection["switched"] is True
    assert selection["previous_record_sha256"] is None
    assert selection["current_record_sha256"] == status["record_sha256"]
    entry = _engine_journal(tmp_path)
    assert entry["state"] == "committed" and entry["transaction_id"] == "tx-u2"
    assert entry["previous"] == {"existed": False, "content_b64": None, "sha256": None}
    # No Generic receipt is produced or needed.
    assert not (_paths(tmp_path).product_root / "install" / "openocd-runtime.json").exists()


# --------------------------------------------- C4 engine-only / runtime-only upgrades


def test_engine_upgrade_journals_the_full_previous_record_and_keeps_swclk(tmp_path,
                                                                         fake_engine_host):
    legacy = _device(tmp_path, legacy_khz=4000)
    previous = _record(tmp_path).read_bytes()
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    result, _ = _deploy(tmp_path, unified["engine_id"])
    current = engine.load_engine(_record(tmp_path), base=_engine_base(tmp_path),
                                 require_root=False)
    assert current.openocd_root.name == unified["engine_id"] and current.adapter_khz == 4000
    entry = _engine_journal(tmp_path)
    assert base64.b64decode(entry["previous"]["content_b64"]) == previous
    assert entry["previous"]["sha256"] == hashlib.sha256(previous).hexdigest()
    assert result["engine_selection"]["previous_record_sha256"] == entry["previous"]["sha256"]
    assert legacy["engine_id"] in previous.decode()
    # The previous engine directory is immutable and kept for rollback.
    assert (_engine_base(tmp_path) / legacy["engine_id"] / "bin" / "openocd").is_file()


def test_runtime_only_upgrade_and_same_release_redeploy_do_not_switch(tmp_path, fake_engine_host):
    _device(tmp_path)
    product = _paths(tmp_path).product_root
    unified = install_unified(tmp_path, product, "kit")
    _deploy(tmp_path, unified["engine_id"], tx="tx-first")
    selected = _record(tmp_path).read_bytes()
    stat_before = _record(tmp_path).stat()
    # Artifact reuse: the same engine is verified in place, nothing is rewritten.
    again = RUNTIME.install_artifact(Path(unified["artifact"]), product_root=product,
                                     require_unified=True)
    assert again["reused"] is True and again["engine_id"] == unified["engine_id"]
    result, installer = _deploy(tmp_path, unified["engine_id"], tx="tx-second")
    assert result["result"] == "PASS" and "activate" in installer.calls
    assert result["engine_selection"]["changed"] is False
    assert result["engine_selection"]["switched"] is False
    assert _record(tmp_path).read_bytes() == selected
    assert _record(tmp_path).stat().st_mtime_ns == stat_before.st_mtime_ns
    assert _engine_journal(tmp_path)["transaction_id"] == "tx-first"   # nothing journaled


def test_deploy_without_kit_engine_leaves_the_selection_alone(tmp_path):
    _device(tmp_path)
    before = _record(tmp_path).read_bytes()
    result, _ = _deploy(tmp_path, None)
    assert result["engine_selection"] == {"managed": False}
    assert _record(tmp_path).read_bytes() == before
    assert not _paths(tmp_path).engine_selection_journal.exists()


# ---------------------------------------------------------- C1/C2/C6 rejection


@pytest.mark.parametrize("case,code", [
    ("not-installed", "ENGINE_SELECTION_REFUSED:ENGINE_NOT_INSTALLED"),
    ("generic", "ENGINE_SELECTION_REFUSED:ENGINE_NOT_SITE_CAPABLE"),
    ("tampered-binary", "ENGINE_SELECTION_REFUSED:OPENOCD_SHA256_MISMATCH"),
    ("wrong-abi", "DRIVER_ABI_UNSUPPORTED"),
    ("bad-id", "ENGINE_SELECTION_REFUSED:RUNTIME_ID_INVALID"),
])
def test_invalid_kit_engine_is_refused_before_any_mutation(tmp_path, fake_engine_host, case, code):
    _device(tmp_path)
    paths = _paths(tmp_path)
    engine_id = "0.12.0+dev-5088db4c9154-0000000000000000"
    if case == "generic":
        engine_id = install_generic(_engine_base(tmp_path)).name
    elif case == "bad-id":
        engine_id = "../escape"
    elif case in ("tampered-binary", "wrong-abi"):
        unified = install_unified(tmp_path, paths.product_root, "kit")
        engine_id = unified["engine_id"]
        root = Path(unified["engine_root"])
        if case == "tampered-binary":
            (root / "bin" / "openocd").write_bytes(b"\x7fELF-swapped")
        else:
            manifest = json.loads((root / "plasma-runtime.json").read_text())
            manifest["driver_abi"] = 4
            (root / "plasma-runtime.json").write_text(json.dumps(manifest))
    before_record = _record(tmp_path).read_bytes()
    before_plane = _tree(paths.bootstrap_install_root)
    installer = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="verification failed") as raised:
        _deploy(tmp_path, engine_id, installer)
    assert code in str(raised.value)
    assert installer.calls == ["verify", "python"]
    assert _record(tmp_path).read_bytes() == before_record
    assert _tree(paths.bootstrap_install_root) == before_plane
    assert not paths.engine_selection_journal.exists()
    assert _journal(tmp_path)["state"] == "verify_failed"


def test_release_without_the_kit_engine_abi_is_refused(tmp_path, fake_engine_host, monkeypatch):
    _device(tmp_path)
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    installer = FullCopyInstaller()
    real = installer.verify_control_plane

    def plane_without_abi5(verified):
        plane = real(verified)
        plane.manifest["site_adapter"] = {**plane.manifest["site_adapter"],
                                          "driver_abi": {"plasma_swd": [6]}}
        return plane

    installer.verify_control_plane = plane_without_abi5
    with pytest.raises(deployment.DeploymentError, match="SITE_ADAPTER_ABI_INCOMPATIBLE"):
        _deploy(tmp_path, unified["engine_id"], installer)
    assert not _paths(tmp_path).engine_selection_journal.exists()


# ------------------------------------------- failure injection, rollback, recovery


def test_activation_rollback_restores_previous_selection_before_worker_restart(
        tmp_path, fake_engine_host, monkeypatch):
    _device(tmp_path)
    previous = _record(tmp_path).read_bytes()
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    seen: list[bytes] = []
    real_rollback = deployment.DeploymentCoordinator._rollback_control_plane

    def observe(self, snapshot):
        seen.append(_record(tmp_path).read_bytes())   # what the restarted Worker would load
        return real_rollback(self, snapshot)

    monkeypatch.setattr(deployment.DeploymentCoordinator, "_rollback_control_plane", observe)
    with pytest.raises(deployment.DeploymentError, match="restored"):
        _deploy(tmp_path, unified["engine_id"], FullCopyInstaller(fail_install=True))
    assert seen == [previous]
    assert _record(tmp_path).read_bytes() == previous
    entry = _engine_journal(tmp_path)
    assert entry["state"] == "restored" and entry["restored_reason"] == "activation_rolled_back"
    journal = _journal(tmp_path)
    assert journal["state"] == "rolled_back"
    assert journal["error_code"] == "activation_failed_rolled_back"


def test_control_plane_rollback_failure_still_restores_the_selection(tmp_path, fake_engine_host):
    _device(tmp_path)
    previous = _record(tmp_path).read_bytes()
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    with pytest.raises(deployment.DeploymentError, match="rollback also failed"):
        _deploy(tmp_path, unified["engine_id"],
                FullCopyInstaller(fail_install=True, tamper_snapshot=True))
    assert _record(tmp_path).read_bytes() == previous
    assert _journal(tmp_path)["state"] == "recovery_required"


def test_unexpected_activation_failure_restores_the_selection(tmp_path, fake_engine_host):
    _device(tmp_path)
    previous = _record(tmp_path).read_bytes()
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")

    class Crashing(FullCopyInstaller):
        def install_release(self, verified, **kwargs):
            self.calls.append("activate")
            raise OSError("synthetic disk failure before the installer's own rollback")

    with pytest.raises(deployment.DeploymentError, match="deployment failed"):
        _deploy(tmp_path, unified["engine_id"], Crashing())
    assert _record(tmp_path).read_bytes() == previous
    assert _engine_journal(tmp_path)["restored_reason"] == "deployment_failed"
    assert _journal(tmp_path)["state"] == "recovery_required"


def test_selection_write_failure_rolls_back_without_activation(tmp_path, fake_engine_host,
                                                              monkeypatch):
    _device(tmp_path)
    previous = _record(tmp_path).read_bytes()
    paths = _paths(tmp_path)
    old_plane = _tree(paths.bootstrap_install_root)
    unified = install_unified(tmp_path, paths.product_root, "kit")
    real_apply = deployment.DeploymentCoordinator._apply_engine_selection

    def apply_then_fail(self, tx, plan):
        real_apply(self, tx, plan)
        raise deployment._EngineSelectionFailed("injected after the selection write")

    monkeypatch.setattr(deployment.DeploymentCoordinator, "_apply_engine_selection",
                        apply_then_fail)
    installer = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="previous restored"):
        _deploy(tmp_path, unified["engine_id"], installer)
    assert "activate" not in installer.calls
    assert _record(tmp_path).read_bytes() == previous
    assert _tree(paths.bootstrap_install_root) == old_plane
    assert _journal(tmp_path)["state"] == "rolled_back"


def test_interrupted_deployment_restores_selection_and_is_never_resent(tmp_path,
                                                                     fake_engine_host):
    _device(tmp_path)
    previous = _record(tmp_path).read_bytes()
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")

    class PowerLoss(FullCopyInstaller):
        def install_release(self, verified, **kwargs):
            raise KeyboardInterrupt  # process killed mid-activation: no handler runs

    with pytest.raises(KeyboardInterrupt):
        _deploy(tmp_path, unified["engine_id"], PowerLoss(), tx="tx-killed")
    assert _journal(tmp_path)["state"] == "activating"
    assert _engine_journal(tmp_path)["state"] == "applied"
    assert _record(tmp_path).read_bytes() != previous     # the Kit engine was selected

    retry = FullCopyInstaller()
    with pytest.raises(deployment.DeploymentError, match="interrupted in state activating"):
        _deploy(tmp_path, unified["engine_id"], retry, tx="tx-retry")
    assert retry.calls == []                              # OUTCOME_UNKNOWN: no blind resend
    assert _record(tmp_path).read_bytes() == previous
    journal = _journal(tmp_path)
    assert journal["transaction_id"] == "tx-killed" and journal["state"] == "recovery_required"
    assert "previous engine selection restored" in journal["error_message"]
    assert _engine_journal(tmp_path)["restored_reason"] == "interrupted_transaction"


def test_interruption_before_the_selection_write_restores_idempotently(tmp_path):
    _device(tmp_path)
    paths = _paths(tmp_path)
    previous = _record(tmp_path).read_bytes()
    paths.journal.parent.mkdir(parents=True, exist_ok=True)
    paths.journal.write_text(json.dumps({
        "schema_version": 1, "transaction_id": "tx-crashed", "state": "control_plane_installing",
        "sequence": 5, "started_at_epoch_s": 1.0, "updated_at_epoch_s": 2.0,
        "release_artifact": "/x.tar.gz"}))
    paths.journal.chmod(0o600)
    paths.engine_selection_journal.write_text(json.dumps({
        "schema": deployment.ENGINE_SELECTION_JOURNAL_SCHEMA, "transaction_id": "tx-crashed",
        "state": "applying", "record_path": str(_record(tmp_path)), "engine_id": "x",
        "previous": {"existed": True, "content_b64": base64.b64encode(previous).decode(),
                     "sha256": hashlib.sha256(previous).hexdigest()},
        "selected": {"content_b64": "", "sha256": "0" * 64}}))
    with pytest.raises(deployment.DeploymentError, match="interrupted"):
        _deploy(tmp_path, None, FullCopyInstaller(), tx="tx-next")
    assert _record(tmp_path).read_bytes() == previous
    assert _engine_journal(tmp_path)["state"] == "restored"


def test_journal_schema_stays_readable_by_pre_u2_coordinators(tmp_path, fake_engine_host):
    """Pre-U2 coordinators build ``DeploymentRecord(**journal)``; a Runtime rollback
    to such a release must still read the journal, so no field is added to it."""
    _device(tmp_path)
    unified = install_unified(tmp_path, _paths(tmp_path).product_root, "kit")
    _deploy(tmp_path, unified["engine_id"])
    assert set(_journal(tmp_path)) == {
        "schema_version", "transaction_id", "state", "sequence", "started_at_epoch_s",
        "updated_at_epoch_s", "release_artifact", "release_id", "artifact_sha256",
        "previous_release", "error_code", "error_message", "kind", "module", "source_commit",
        "api_transaction_id", "package_kind", "asset_activation_previous",
        "asset_activation_fpga"}
    assert _paths(tmp_path).engine_selection_journal.stat().st_mode & 0o077 == 0


def test_ppu_install_refuses_a_generic_artifact_before_any_write(tmp_path, fake_engine_host,
                                                                 capsys, monkeypatch):
    """C1: the Kit must carry the Unified engine; a Generic (v2) artifact is a
    structured pre-install refusal (exit 3, mutation=false) and writes nothing."""
    from .test_openocd_runtime_artifact import BUILD_INPUTS, SOURCE_COMMIT, _fake_prefix

    monkeypatch.setattr(RUNTIME, "_probe_openocd",
                        lambda _p: ("0.12.0", "Open On-Chip Debugger 0.12.0"))
    generic = RUNTIME.build_artifact(prefix=_fake_prefix(tmp_path), output_dir=tmp_path / "g",
                                     version="0.12.0", source_commit=SOURCE_COMMIT,
                                     architecture="x86_64", build_inputs=BUILD_INPUTS)
    product = tmp_path / "product"
    code = RUNTIME.main(["install", str(generic["artifact"]), "--product-root", str(product),
                         "--require-unified"])
    assert code == RUNTIME.EXIT_PREINSTALL_REFUSED
    line = [x for x in capsys.readouterr().err.splitlines()
            if x.startswith(RUNTIME.PREINSTALL_REFUSAL_PREFIX)][-1]
    refusal = json.loads(line[len(RUNTIME.PREINSTALL_REFUSAL_PREFIX):])
    assert refusal == {**refusal, "component": "openocd-runtime",
                       "code": "OPENOCD_ENGINE_NOT_UNIFIED", "mutation": False}
    assert not product.exists()
