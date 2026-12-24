"""ISO-01 F2: an unreadable Runtime PID is neither "restarted" nor "healthy".

A running operation goes on; nothing new starts; a STOP still takes effect;
a stopped or replaced Runtime still loses its operations. Host-only.
"""
from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace

import pytest

from .test_ppu_stage_c3_site_worker import MockAdapter, worker
import ppu_package_unit_helper as helper  # noqa: E402  (path set by the import above)

RUNTIME = 4242
PEER = (RUNTIME, 1000, 1000)
CANCELLED = "OPERATION_FAILED_SAFE:CANCELLED"
DENIED = "CONTROL_PEER_DENIED"


class Adapter(MockAdapter):
    """Holds both Sites until released; a cancel ends with proven SAFE_OFF."""

    def __init__(self):
        super().__init__()
        self.on = {1: threading.Event(), 2: threading.Event()}
        self.finish = threading.Event()
        self.unproven = False

    def run(self, site, operation, *, deadline, cancel, **_kwargs):
        self.on[site].set()
        while not self.finish.wait(0.005):
            if cancel.is_set():
                raise (worker.TransportUnknown if self.unproven else worker.TransportFailed)("CANCELLED")
        return {"result": "PASS", "safe_off": True}


class Bench:
    def __init__(self, tmp_path):
        self.adapter, self.pid, self.reads = Adapter(), RUNTIME, []
        self.core = worker.SiteWorkerCore(
            self.adapter, runtime_pid=self.read, lease_verifier=lambda job, kind: True,
            seal_dir=tmp_path / "seals", peer_groups=lambda pid: (pid, pid))
        self.out, self.threads = {}, []

    def read(self):
        return self.reads.pop(0) if self.reads else self.pid

    def raw(self, op, peer=PEER, role="control", **fields):
        return self.core.handle({"protocol": worker.PROTOCOL, "op": op, **fields}, peer, role)

    def call(self, op, **fields):
        reply = self.raw(op, **fields)
        return "OK" if reply["ok"] else reply["error"]

    def job(self, site, job="job"):
        return self.raw("open_job_session", job_id=f"{job}-{site}", sites=[site],
                        max_runtime_s=30)["result"]["session_id"]

    def open_again(self, site):
        return self.call("open_job_session", job_id=f"next-{site}", sites=[site], max_runtime_s=30)

    def running(self, *sites):
        ids = {site: self.job(site) for site in sites}
        for site in sites:
            self.threads.append(threading.Thread(target=lambda site=site: self.out.__setitem__(
                site, self.call("run", session_id=ids[site], site=site, operation="probe"))))
            self.threads[-1].start()
            assert self.adapter.on[site].wait(5)
        return ids

    def end(self):
        self.adapter.finish.set()
        for thread in self.threads:
            thread.join(5)
            assert not thread.is_alive()
        return self.out


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path)
    yield bench
    bench.end()


def test_unknown_pid_keeps_running_operations_and_admits_nothing(bench):
    bench.running(1)
    bench.pid = None
    assert bench.call("status") == DENIED
    assert bench.open_again(2) == DENIED
    bench.pid = RUNTIME
    assert bench.end() == {1: "OK"}
    assert not bench.adapter.on[2].is_set()


@pytest.mark.parametrize("pid", [0, 1, RUNTIME + 1])
def test_stopped_or_replaced_runtime_still_loses_its_operations(bench, pid):
    bench.running(1, 2)
    bench.pid = pid
    assert bench.call("status") == DENIED
    for thread in bench.threads:
        thread.join(5)
    assert bench.out == {1: CANCELLED, 2: CANCELLED}


@pytest.mark.parametrize("pid", [None, 0])
def test_package_cannot_start_an_operation_without_a_known_runtime(bench, pid):
    bench.adapter.finish.set()
    assert bench.call("open_session", job_id="pkg", sites=[1], pgid=77, uid=2000,
                      max_runtime_s=30) == "OK"
    bench.pid = pid
    assert bench.call("probe", peer=(77, 2000, 2000), role="transport",
                      site=1) == "NO_SESSION_FOR_PEER"
    assert not bench.adapter.on[1].is_set()


def test_stop_while_unknown_ends_only_its_own_site_and_frees_it(bench):
    ids = bench.running(1, 2)
    bench.pid = None
    assert bench.call("close_session", session_id=ids[1]) == DENIED  # the caller sees UNKNOWN
    bench.threads[0].join(5)
    assert bench.out == {1: CANCELLED}
    bench.pid = RUNTIME
    assert bench.open_again(1) == "OK"  # the lost close is not repeated by the Runtime
    assert bench.open_again(2) == "SITE_BUSY"
    assert bench.end()[2] == "OK"


def test_stop_while_unknown_without_safe_off_keeps_the_seal(bench):
    bench.adapter.unproven = True
    ids = bench.running(1)
    bench.pid = None
    bench.call("close_session", session_id=ids[1])
    bench.threads[0].join(5)
    bench.pid = RUNTIME
    assert bench.out[1].startswith("OUTCOME_UNKNOWN_SITE_SEALED")
    assert bench.open_again(1) == "SITE_SEALED"
    assert bench.call("close_session", session_id=ids[1]) == "SESSION_UNKNOWN"


def test_idle_session_whose_close_was_refused_does_not_block_the_site(bench):
    session = bench.job(1)
    bench.pid = None
    assert bench.call("close_session", session_id=session) == DENIED
    bench.pid = RUNTIME
    assert bench.open_again(1) == "OK"


def test_one_request_uses_one_pid_reading(bench):
    session = bench.job(1)
    bench.reads = [RUNTIME, None]  # a second reading would lose this close
    assert bench.call("close_session", session_id=session) == "OK"
    assert bench.reads == [None]


@pytest.mark.parametrize("pid", [None, 0, 1])
def test_pid_of_another_namespace_is_never_the_runtime(tmp_path, bench, pid):
    """SO_PEERCRED reads 0 for a peer outside this PID namespace."""
    bench.pid = pid
    assert bench.call("status", peer=(pid or 0, 0, 0)) == DENIED
    unit = helper.PackageUnitHelper(runtime_pid=lambda: pid, runtime_uid=1000, spec_dir=tmp_path,
                                    systemctl=lambda *a: pytest.fail("systemctl must not run"))
    assert unit.handle({"protocol": helper.PROTOCOL, "op": "list"},
                       (pid or 0, 1000, 1000))["error"] == "PEER_NOT_TRUSTED_RUNTIME"


@pytest.mark.parametrize("answer,expected", [
    (("4242\n", 0), 4242), (("0\n", 0), 0), (("", 0), None), (("0\n", 1), None), (("[not set]\n", 0), None),
    (subprocess.TimeoutExpired("systemctl", 5), None), (FileNotFoundError(), None)])
def test_main_pid_provider_separates_stopped_from_unknown(monkeypatch, answer, expected):
    def run(*_args, **_kwargs):
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stdout=answer[0], returncode=answer[1])
    monkeypatch.setattr(worker.subprocess, "run", run)
    assert worker.systemd_main_pid()() == expected
