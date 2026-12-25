"""An FPGA image that changes before a Job's hardware access starts must refuse the Job.

The loader's and the admission's locks are the real ones (``RootZ2TargetPort``)
in a temporary directory. Only the FPGA, the Root census and OpenOCD are fake.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_ppu_bundle_v3_packages_contract import ROOT
from .test_ppu_stage_c3_site_worker import GOOD, PROBE2, FakeProc, Rig, abi5, worker

import ppu_site_adapter_iic as iic  # noqa: E402
import ppu_site_adapter_spi as spi  # noqa: E402
from pl.hil import fpga_image_guard as guard  # noqa: E402

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0,
                                reason="Linux SO_PEERCRED, non-root")
CODE = "FPGA_IDENTITY_CHANGED_BEFORE_HARDWARE"


def assert_refused(reply):
    """Refused, and stated by the Worker as never having touched hardware."""
    assert (reply["ok"], reply["error"]) == (False, "TRANSPORT_DENIED:" + CODE)
    assert reply["safety"]["class"] == "PRE_HARDWARE_DENIED"
    assert reply["safety"]["hardware_touched"] is False


class _RootOs:
    """``os`` as Root sees it: every file here counts as root-owned."""
    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def geteuid():
        return 0

    @staticmethod
    def fstat(fd):
        real = os.fstat(fd)
        return SimpleNamespace(st_uid=0, st_mode=real.st_mode, st_nlink=real.st_nlink)


class Bench:
    def __init__(self, tmp_path, monkeypatch):
        self.records = tmp_path / "rec"
        self.records.mkdir(mode=0o700)
        self.journal = tmp_path / "journal.json"
        monkeypatch.setattr(guard, "os", _RootOs())
        monkeypatch.setattr(guard, "protected", lambda *_a, **_k: None)
        monkeypatch.setattr(guard, "OWNER_DIR", self.records)
        monkeypatch.setattr(guard, "GLOBAL_LOCK", self.records / "supervisor.lock")
        monkeypatch.setattr(guard, "PPU_RELOAD_FENCE", tmp_path / "mmio.lock")
        self.write("IMAGE", "image-a", "s1")
        self.events, self.openocd = [], []
        self.log, self.hang_first = GOOD, False
        self.before_admission = self.after_admission = self.at_openocd = lambda: None
        scripts = tmp_path / "ocd/share/openocd/scripts/target"
        scripts.mkdir(parents=True)
        self.adapter = abi5.Abi5OpenocdAdapter(
            openocd_root=tmp_path / "ocd", python=Path(sys.executable), adapter_khz=500,
            journal=self.journal, record_dir=self.records, run=self.root_helper,
            popen=self.start_openocd, poll_s=0.01, evidence_dir=tmp_path / "evidence")
        self.rig = Rig(tmp_path, self.adapter)

    def write(self, status, image, session):
        temporary = self.journal.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "status": status, "image_id": image, "session_id": session,
            "boot_id": "boot", "firmware_sha256": image}))
        os.replace(temporary, self.journal)

    def load(self, image="image-b", session="s2", hold_s=0.0, locked=None):
        """The Root loader: every supported load writes the PL under this lock."""
        with guard.RootZ2TargetPort(release=object()).exclusive():
            if locked is not None:
                locked.set()
            self.write("DOWNLOAD_IN_FLIGHT", image, session)
            time.sleep(hold_s)
            self.write("IMAGE", image, session)
        self.events.append("loaded")

    def load_refused(self):
        with pytest.raises((guard.TargetSafetyDenied, BlockingIOError)) as refused:
            self.load()
        self.events.append(f"load refused: {refused.value}")

    def root_helper(self, argv, **_kwargs):
        action, site = argv[-2], int(argv[-1])
        record = self.records / f"swd-site{site}-admission"
        if action == "revoke":
            record.unlink(missing_ok=True)
            return subprocess.CompletedProcess(argv, 0, "revoked", "")
        self.before_admission()
        try:
            with guard.RootZ2TargetPort(release=object()).exclusive(site=site):
                assert json.loads(self.journal.read_text())["status"] == "IMAGE"
                record.write_text("record\n")
        except guard.TargetSafetyDenied as exc:
            body = json.dumps({"result": "DENIED", "code": str(exc)})
            return subprocess.CompletedProcess(argv, 1, f"PLASMA_SWD_SITE_ADMISSION={body}\n", "")
        self.after_admission()
        body = json.dumps({"result": "SITE_ADMISSION_RECORD_ISSUED",
                           "pin_router_base": "none", "swd_route": "none"})
        return subprocess.CompletedProcess(argv, 0, f"PLASMA_SWD_SITE_ADMISSION={body}\n", "")

    def start_openocd(self, argv, **_kwargs):
        self.openocd.append(argv)
        self.at_openocd()
        return FakeProc(self.log, hang=self.hang_first and len(self.openocd) == 1)

    def probe(self, repeat=1, runtime=30):
        child = self.rig.package(PROBE2 * repeat)
        self.session = self.rig.open(child, runtime=runtime)["session_id"]
        try:
            return self.rig.go(child)
        finally:
            self.rig.reap(child)

    def sealed(self):
        return self.rig.client.close_session(self.session)["sealed_sites"]


@pytest.fixture
def bench(tmp_path, monkeypatch):
    b = Bench(tmp_path, monkeypatch)
    yield b
    b.rig.close()


def test_unchanged_image_runs(bench):
    [reply] = bench.probe()
    assert reply["ok"] is True and reply["result"]["result"] == "PASS"
    assert len(bench.openocd) == 1 and bench.sealed() == []


def test_image_replaced_after_the_first_check_never_reaches_openocd(bench):
    bench.before_admission = bench.load
    replies = bench.probe(repeat=2)
    assert_refused(replies[0])
    # The same session stays refused: no retry reaches the new image.
    assert replies[1] == {"ok": False, "error": "SESSION_INVALIDATED_FPGA_IDENTITY_CHANGED"}
    assert bench.events == ["loaded"] and bench.openocd == []
    assert guard.site_admission_records() == set() and bench.sealed() == []


def test_admission_that_waited_for_a_running_load_never_reaches_openocd(bench):
    locked = threading.Event()
    loader = threading.Thread(target=bench.load, kwargs={"hold_s": 0.5, "locked": locked})

    def begin():
        # Session check has passed on image-a; the load then holds the locks.
        loader.start()
        assert locked.wait(5)
    bench.before_admission = begin
    [reply] = bench.probe()
    assert_refused(reply)
    loader.join()
    assert bench.events == ["loaded"] and bench.openocd == [] and bench.sealed() == []


def test_no_load_can_start_between_the_recheck_and_the_end_of_openocd(bench):
    bench.after_admission = bench.at_openocd = bench.load_refused
    [reply] = bench.probe()
    assert reply["result"]["result"] == "PASS"
    assert bench.events == ["load refused: SITE_ADMISSION_RECORD_PRESENT"] * 2
    # Released with the Job: the same load is accepted afterwards.
    bench.load()


def test_load_attempted_by_the_other_site_is_refused_too(bench):
    (bench.records / "iic-site1-admission").write_text("other Site\n")
    bench.load_refused()
    assert bench.events == ["load refused: SITE_ADMISSION_RECORD_PRESENT"]


@pytest.mark.parametrize("raw", [None, "not-json"])
def test_unreadable_image_state_after_admission_never_reaches_openocd(bench, raw):
    def damage():
        bench.journal.unlink() if raw is None else bench.journal.write_text(raw)
    bench.after_admission = damage
    [reply] = bench.probe()
    assert_refused(reply)
    assert bench.openocd == [] and guard.site_admission_records() == set()


def test_identity_reader_failure_is_a_refusal():
    def broken():
        raise RuntimeError("cannot observe")
    with pytest.raises(worker.ImageChangedBeforeHardware):
        worker.require_image_unchanged(broken, {"image_id": "a"})


def test_unproven_revoke_after_a_mismatch_seals_the_site(bench):
    bench.before_admission = bench.load
    helper = bench.adapter._run
    bench.adapter._run = lambda argv, **kw: (
        subprocess.CompletedProcess(argv, 1, "", "") if argv[-2] == "revoke"
        else helper(argv, **kw))
    [reply] = bench.probe()
    assert reply["error"] == "OUTCOME_UNKNOWN_SITE_SEALED:ADMISSION_REVOKE_FAILED"
    assert bench.openocd == [] and bench.sealed() == [2]


def test_cancel_while_the_image_is_replaced_never_reaches_openocd(bench):
    def replace_and_cancel():
        bench.load()
        session = bench.rig.core._sessions[bench.session]
        # close_session returns only after the running operation has ended.
        closing.append(threading.Thread(
            target=bench.rig.client.close_session, args=(bench.session,)))
        closing[0].start()
        assert session.cancel.wait(5)
    closing = []
    bench.before_admission = replace_and_cancel
    child = bench.rig.package(PROBE2)
    bench.session = bench.rig.open(child)["session_id"]
    [reply] = bench.rig.go(child)
    closing[0].join()
    bench.rig.reap(child)
    assert_refused(reply)
    assert bench.openocd == [] and guard.site_admission_records() == set()


def test_cleanup_session_is_not_started_on_a_replaced_image(bench):
    """After a killed OpenOCD the cleanup is admitted again: a second window."""
    bench.hang_first = True
    admissions = []

    def second_time():
        admissions.append(1)
        if len(admissions) == 2:
            bench.load()
    bench.before_admission = second_time
    [reply] = bench.probe(runtime=1)
    assert reply["error"].startswith("OUTCOME_UNKNOWN_SITE_SEALED:OPERATION_TIMEOUT:CLEANUP_UNVERIFIED")
    assert len(bench.openocd) == 1 and bench.sealed() == [2]


def test_worker_restart_with_a_live_admission_blocks_loads_and_jobs(bench):
    (bench.records / "swd-site2-admission").write_text("left by a crashed Worker\n")
    bench.rig.restart()
    bench.load_refused()
    child = bench.rig.package(PROBE2)
    with pytest.raises(Exception, match="SITE_SEALED|EXTERNAL|OWNER"):
        bench.rig.open(child)
    bench.rig.reap(child)
    assert bench.openocd == []


def test_restart_after_a_replacement_opens_only_on_the_new_image(bench):
    bench.before_admission = bench.load
    [reply] = bench.probe()
    assert_refused(reply)
    bench.before_admission = lambda: None
    bench.rig.restart()
    [reply] = bench.probe()
    assert reply["result"]["result"] == "PASS" and len(bench.openocd) == 1


def test_concurrent_requests_start_openocd_once(bench):
    entered, release = threading.Event(), threading.Event()

    def wait():
        entered.set()
        assert release.wait(10)
    bench.after_admission = wait
    first, second = bench.rig.package(PROBE2), None
    bench.session = bench.rig.open(first)["session_id"]
    replies = []
    thread = threading.Thread(target=lambda: replies.extend(bench.rig.go(first)))
    thread.start()
    try:
        assert entered.wait(10)
        with pytest.raises(worker.SiteWorkerDenied, match="SITE_BUSY"):
            bench.rig.core._execute(bench.rig.core._sessions[bench.session], 2, "probe")
    finally:
        release.set()
        thread.join()
        bench.rig.reap(first)
    assert [r["ok"] for r in replies] == [True] and len(bench.openocd) == 1


# --- native IIC / SPI sessions -----------------------------------------------------

@pytest.fixture(params=["iic", "spi"])
def native(request, tmp_path, monkeypatch):
    module = {"iic": iic, "spi": spi}[request.param]
    P, record = request.param.upper(), tmp_path / f"{request.param}-site1-admission"
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(module, "ADMISSION_DIR", tmp_path)
    opened = []

    class NoHardware:
        def __init__(self, *_a, **_k):
            opened.append(1)
            raise AssertionError("hardware opened")
    monkeypatch.setattr(module, "LinuxMMIO", NoHardware)
    if module is spi:
        monkeypatch.setattr(spi, "_verify_admission", lambda *_a: None)
        apertures = spi.site_apertures(1, programmable=True)
        route, extra = spi.SPI_ROUTE, {"requested_hz": 10_000_000}
        factory = spi.root_spi_job_session
    else:
        apertures, route, extra = iic.site_apertures(1), 0xDC0000, {}
        factory = iic.root_iic_job_session

    def admit(site):
        record.write_text("record\n")
        return {"result": "SITE_ADMISSION_RECORD_ISSUED", "site_id": site, "record": str(record),
                f"{request.param}_base": f"0x{apertures[0].base:08X}",
                "pin_router_base": f"0x{apertures[1].base:08X}",
                f"{request.param}_route": f"0x{route:012X}"}

    def revoke(site):
        record.unlink()
        return {"result": "SITE_ADMISSION_RECORD_REVOKED", "site_id": site, "existed": True}

    def session(*, revoke=revoke, confirm):
        with factory(1, admit=admit, revoke=revoke, router_library=None,
                     confirm_image=confirm, **extra):
            pytest.fail("session opened")
    return SimpleNamespace(session=session, record=record, opened=opened, name=P)


def _changed():
    worker.require_image_unchanged(lambda: {"image_id": "b"}, {"image_id": "a"})


def test_native_session_opens_no_hardware_on_a_replaced_image(native):
    def confirm():
        assert native.record.exists()      # inside the admission, not before it
        _changed()
    with pytest.raises(worker.ImageChangedBeforeHardware):
        native.session(confirm=confirm)
    assert native.opened == [] and not native.record.exists()


def test_native_unproven_revoke_is_unknown(native):
    with pytest.raises(worker.TransportUnknown, match=f"{native.name}_ADMISSION_REVOKE_UNPROVEN"):
        native.session(confirm=_changed, revoke=lambda _site: {"result": "NO"})
    assert native.opened == [] and native.record.exists()


def test_native_session_continues_to_hardware_on_the_same_image(native):
    with pytest.raises(AssertionError, match="hardware opened"):
        native.session(confirm=lambda: None)
    assert native.opened == [1]


# --- the proof depends on these facts about the source -------------------------------

def _calls(tree, name):
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and getattr(n.func, "attr", getattr(n.func, "id", None)) == name]


def test_every_supported_load_runs_under_the_exclusive_lock():
    tree = ast.parse((ROOT / "pl/hil/fpga_image_root.py").read_text())
    functions = {f.name: f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)}
    writers = [name for name, f in functions.items() if _calls(f, "manager_write")]
    assert writers == ["_run_locked"]
    locked = [call for block in ast.walk(tree) if isinstance(block, ast.With)
              and any(_calls(item.context_expr, "exclusive") for item in block.items)
              for statement in block.body for call in _calls(statement, "_run_locked")]
    assert len(locked) == len(_calls(tree, "_run_locked")) == 3
    # operator entry; Bundle download; Bundle identity test


def test_no_other_shipped_code_writes_the_fpga():
    """The only other writer is retired: its CLI and callback-free entry refuse."""
    writers = set()
    for folder in ("pl/hil", "ps", "scripts", "software/python"):
        for path in (ROOT / folder).rglob("*.py"):
            if "tests" in path.parts or path.name.startswith("test"):
                continue
            if "def manager_write(" in (text := path.read_text(errors="replace")) or \
                    "manager_write(" in text:
                writers.add(str(path.relative_to(ROOT)))
    assert writers == {"pl/hil/fpga_image_guard.py", "pl/hil/fpga_image_root.py",
                       "pl/hil/swd04/one_shot.py"}


def test_diagnostics_never_remove_an_admission_they_do_not_own():
    diagnose = (ROOT / "scripts/plasma_site2_admission_diagnose.py").read_text()
    assert 'if out["result"]=="ADMITTED" and record.exists():' in diagnose
    template = (ROOT / "scripts/z2/hil/abi5_openocd_dpidr/dpidr_tpl.py").read_text()
    assert template.index("if a.returncode==0:\n        r=") > template.index("finally:")
