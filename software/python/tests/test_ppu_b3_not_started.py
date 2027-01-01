"""#2110: a Bundle installation that was refused before it began.

Host only. Real: the Bootstrap service code, B2 admission, owner authorization,
the Deployment Engine as a subprocess with its CLI, deployment.lock and journal.
Not real: HTTP, systemd, the services behind POST, hardware.
"""
from __future__ import annotations

import fcntl
import hashlib
import shutil
import time
from contextlib import contextmanager
from dataclasses import replace

import pytest

from . import ppu_operation_state
from .ppu_control_plane_fixture import staged_control_plane
from .test_ppu_fpga_static_qualification_gate1 import _b3_server, _commit, bootstrap
from .test_ppu_b3_fpga_load_gate1 import build_smoke
from .ppu_owner_authorization_fixture import admit_body, install_body


def sub(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


@pytest.fixture
def box(tmp_path):
    srv, paths, _ = _b3_server(tmp_path)
    plane = tmp_path / "plane"
    shutil.copytree(staged_control_plane(), plane)
    paths = replace(paths, deployment_engine_script=plane / "ppu-bootstrap-deployment.py",
                    z2_installer_script=plane / "ppu-z2-installer.py")
    srv.bootstrap_paths = paths
    del srv.bundle_install_runner          # the real subprocess runner
    (tmp_path / "product").mkdir(exist_ok=True)
    return srv, paths, tmp_path


def admit(srv, paths, tmp):
    archive, digest = build_smoke(tmp / f"b{time.monotonic_ns()}")
    upload = _commit(paths, archive.read_bytes())
    return srv.start_deployment(admit_body(paths, "bundle", upload))


def install(srv, paths, b2, mode="stage_only"):
    """One authorized installation on a PPU whose gate admits it."""
    srv.start_deployment(install_body(paths, b2, fpga_load=False, mode=mode))
    srv.deployment_thread.join(timeout=60)
    return bootstrap._deployment_api_record(paths)


def tree(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


@contextmanager
def held(paths, mode=fcntl.LOCK_EX):
    with paths.coordinator_lock.open("a+b") as stream:
        fcntl.flock(stream, mode)
        yield


def post(srv):
    """The real POST check of stored transactions; what it blocks keeps RECOVERY."""
    checks = []
    srv._post_transactions(checks, None)
    return [(c["check"], c["detail"]) for c in bootstrap._post_blockers(checks)]


def healthy(srv, paths, tmp):
    ppu_operation_state.idle(srv)          # what a passed POST does on a PPU
    r = install(srv, paths, admit(srv, paths, tmp))
    assert r["state"] == "succeeded", r
    return r


def change_engine(paths, old, new):
    """Alter the staged copy of this test only."""
    script = paths.deployment_engine_script
    script.write_text(sub(script.read_text(), old, new))


DIE = "import os as _o, signal as _s; _o.kill(_o.getpid(), _s.SIGKILL)\n"
POINTS = {
    "before-lock": ('        with self._deployment_lock(recover_assets=request.mode == "activate", live_api_transaction=live):\n',
                    "        " + DIE + '        with self._deployment_lock(recover_assets=request.mode == "activate", live_api_transaction=live):\n'),
    "after-received": ('            self.journal.write(record, "received")\n            try:\n                self.journal.write(record, "verifying")\n                bundle = contract',
                       '            self.journal.write(record, "received")\n            ' + DIE + '            try:\n                self.journal.write(record, "verifying")\n                bundle = contract'),
    "staged-not-journaled": ('            self.journal.write(record, "bundle_installed")\n            fpga_load: dict',
                             "            " + DIE + '            self.journal.write(record, "bundle_installed")\n            fpga_load: dict'),
}


@pytest.mark.parametrize("earlier", [False, True], ids=["no-journal", "earlier-bundle"])
@pytest.mark.parametrize("mode", ["stage_only", "activate"])
@pytest.mark.parametrize("lock", [fcntl.LOCK_EX, fcntl.LOCK_SH], ids=["exclusive", "shared"])
def test_a_busy_lock_ends_as_not_started_and_a_new_action_works(box, earlier, mode, lock):
    srv, paths, tmp = box
    if earlier:
        healthy(srv, paths, tmp)
    ppu_operation_state.idle(srv)
    b2 = admit(srv, paths, tmp)
    product, journal = tree(paths.product_root), bootstrap._file_sha256(paths.coordinator_journal)
    with held(paths, lock):
        record = install(srv, paths, b2, mode)
    assert (record["state"], record["error_code"], record["error"], record["result"]) == (
        "failed", "b3_install_not_started", "DEPLOYMENT_LOCK_BUSY", None)
    assert tree(paths.product_root) == product
    assert bootstrap._file_sha256(paths.coordinator_journal) == journal
    # Still a failure: the gate goes through RECOVERY and only POST ends it.
    assert srv.operation_gate.read()["operation_state"] == "RECOVERY"
    assert post(srv) == []
    # A restart changes nothing, and the used authorization starts nothing.
    assert bootstrap._recover_interrupted_api_deployment(paths, "another-boot") == record
    ppu_operation_state.idle(srv)
    with pytest.raises(bootstrap.BootstrapServiceError, match="B3_MATCHING_B2_ADMISSION_REQUIRED"):
        install(srv, paths, b2)
    done = healthy(srv, paths, tmp)
    assert done["transaction_id"] != record["transaction_id"]


@pytest.mark.parametrize("point", POINTS)
def test_an_engine_that_disappears_stays_unknown(box, point):
    srv, paths, tmp = box
    b2 = admit(srv, paths, tmp)
    before = bootstrap._file_sha256(paths.coordinator_journal)
    change_engine(paths, *POINTS[point])
    record = install(srv, paths, b2)
    # "before-lock" leaves no journal record either: its absence proves nothing.
    assert (bootstrap._file_sha256(paths.coordinator_journal) == before) is (point == "before-lock")
    assert (record["state"], record["error_code"]) == ("recovery_required", "b3_install_outcome_unreconciled")
    assert post(srv)
    for boot in (None, "another-boot"):
        assert bootstrap._recover_interrupted_api_deployment(paths, boot)["state"] == "recovery_required"


REFUSED = "            return EXIT_PREINSTALL_REFUSED\n"


@pytest.mark.parametrize("lie", ["other-transaction", "twice", "not-json", "exit-2", "killed", "journal", "active"])
def test_a_refusal_that_does_not_fit_stays_unknown(box, lie):
    srv, paths, tmp = box
    b2 = admit(srv, paths, tmp)
    def write(path):
        return (f"            Path({str(path)!r}).parent.mkdir(exist_ok=True)\n"
                f"            Path({str(path)!r}).write_text('{{}}')\n" + REFUSED)
    old, new = {
        "other-transaction": ('"mutation": False, "api_transaction_id": args.api_transaction_id',
                              '"mutation": False, "api_transaction_id": "f" * 32'),
        "twice": (REFUSED, '            print(PREINSTALL_REFUSAL_PREFIX + "{}")\n' + REFUSED),
        "not-json": ("print(PREINSTALL_REFUSAL_PREFIX + json.dumps(", 'print(PREINSTALL_REFUSAL_PREFIX + "{" + json.dumps('),
        "exit-2": (REFUSED, "            return 2\n"),
        "killed": (REFUSED, "            sys.stdout.flush()\n            " + DIE),
        "journal": (REFUSED, write(paths.coordinator_journal)),
        "active": (REFUSED, write(paths.product_root / "assets/active.json")),
    }[lie]
    change_engine(paths, old, new)
    with held(paths):
        record = install(srv, paths, b2)
    assert (record["state"], record["error_code"]) == ("recovery_required", "b3_install_outcome_unreconciled")


def test_a_bootstrap_lost_before_its_record_stays_unknown(box):
    srv, paths, tmp = box
    b2 = admit(srv, paths, tmp)
    with held(paths):
        record = install(srv, paths, b2)
    # The same transaction, but the refusal was never recorded.
    bootstrap._atomic_json(paths.deployment_record, {
        **record, "state": "running", "error_code": None, "error": None})
    lost = bootstrap._recover_interrupted_api_deployment(paths, "another-boot")
    assert (lost["state"], lost["error_code"]) == ("recovery_required", "interrupted_service_restart")
