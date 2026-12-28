"""UEL-01 acceptance: evidence integrity (CR08), idle flush (CR09) and
crash/tail recovery of a Run (CR10 FI-2) through the real workflow.

A crash is the log cut at a line (``crash_after``); a torn tail is that cut
plus a few missing bytes. Evidence damage is done the way a user can do it:
on the Host file system, to a closed (HISTORY) file.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import time

import pytest

from plasma_manager import machine_auth, production_log as pl
from plasma_manager.bootstrap import BootstrapCredentialError, BootstrapCredentialStore
from plasma_manager.network_commissioning import NetworkCommissioningRecord, NetworkCommissioningStore
from plasma_manager.poller import FleetPoller
from plasma_manager.registry import PPURegistryStore, RegistryStateError

from .event_log_fixture import crash_after, crash_history, event, lines, log_dir
from .test_bundle_programming_workflow import ALIAS, FakeGateway, image, make, run_once


def _acks(gateway, fail: list[bool]):
    """Record evidence-ACK bodies; the n-th ACK fails while ``fail[n]``."""
    relay, sent = gateway.relay, []

    def transport(method, path, **kwargs):
        if method == "POST" and path.endswith("/evidence-ack"):
            sent.append(json.loads(kwargs["body"]))
            if len(sent) <= len(fail) and fail[len(sent) - 1]:
                raise TimeoutError("ACK response lost")
        return relay(method, path, **kwargs)
    gateway.relay = transport
    return sent


def _count_reads(workflow) -> list[str]:
    log, reads = workflow.production_log, []
    original = log.read_record

    def read_record(name, offset, length):
        reads.append(name)
        return original(name, offset, length)
    log.read_record = read_record
    return reads


def _retry(workflow):
    workflow.retry_terminal_evidence_acks(workflow._record(ALIAS).endpoint)


def _evidence_line(workflow, run_id):
    return next(item for item in lines(workflow.journal_path)
                if item["event"] == "RUN.EVIDENCE" and item["data"]["key"] == run_id)


def _flip(path, offset, marker: bytes, within: bytes | None = None):
    """Change one hex character after ``marker`` in the line at ``offset``
    (same length: every other line keeps its place)."""
    data = bytearray(path.read_bytes())
    start = offset if within is None else data.index(within, offset)
    at = data.index(marker, start) + len(marker)
    data[at] = ord("0") if data[at] != ord("0") else ord("1")
    path.write_bytes(bytes(data))


# ------------------------------------------------------------------ CR08

def test_cr08_a_e_normal_ack_and_settled_runs_never_read_evidence(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    reads = _count_reads(workflow)
    sent = _acks(gateway, [])
    _, run = run_once(workflow)
    assert run["receipt"]["evidence_ack"] == "ACKNOWLEDGED"
    assert len(sent) == 1 and reads == []          # CR08-a: no re-read of fresh evidence
    for _ in range(5):                              # CR08-e: long running, nothing pending
        _retry(workflow)
    assert len(sent) == 1 and reads == []


def test_cr08_b_every_retried_ack_reads_and_verifies_without_cache(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    reads = _count_reads(workflow)
    sent = _acks(gateway, [True, True, True, False])
    _, run = run_once(workflow)
    assert reads == []                              # the first ACK used the written evidence
    for expected in (1, 2, 3):
        _retry(workflow)
        assert len(reads) == expected               # N retries = N reads, no cache
    assert len(sent) == 4 and len({json.dumps(body, sort_keys=True) for body in sent}) == 1
    assert workflow._runs[run["run_id"]].receipt["evidence_ack"] == "ACKNOWLEDGED"


def test_cr08_c_evidence_changed_after_a_verified_retry_is_never_acked(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    sent = _acks(gateway, [True, True])
    _, run = run_once(workflow)
    _retry(workflow)                                # verified once, ACK lost again
    assert len(sent) == 2
    line = _evidence_line(workflow, run["run_id"])
    workflow.production_log.rotate()                # the evidence file is now HISTORY
    _flip(log_dir(workflow.journal_path) / line["file"], line["offset"], b'"job_id":"',
          within=b'"evidence":')
    _retry(workflow)
    assert len(sent) == 2                           # no ACK: nothing was cached
    invalid = [item for item in lines(workflow.journal_path)
               if item["event"] == "RUN.EVIDENCE_INVALID"]
    assert [item["data"]["run_id"] for item in invalid] == [run["run_id"]]
    assert invalid[0]["severity"] == "ERROR"
    assert workflow._runs[run["run_id"]].receipt["evidence_ack_pending"] is True


@pytest.mark.parametrize("behaviour", [{}, {"job_final": "failed", "safe_off": False}],
                         ids=["pass", "unproven_fail"])
@pytest.mark.parametrize("damage", ["missing", "digest", "identity", "none"])
def test_cr08_d_evidence_across_rotation_and_restart(tmp_path, damage, behaviour):
    """After a rotation and a Manager restart the ACK reads the evidence
    from its HISTORY file; lost or altered evidence is never ACKed."""
    gateway = FakeGateway(image=image(), **behaviour)
    workflow, _, _ = make(tmp_path, gateway=gateway)
    sent = _acks(gateway, [True])
    _, run = run_once(workflow)
    line = _evidence_line(workflow, run["run_id"])
    workflow.production_log.rotate()
    path = log_dir(workflow.journal_path) / line["file"]
    if damage == "missing":
        path.unlink()
    elif damage == "digest":
        _flip(path, line["offset"], b'"evidence_sha256":"')
    elif damage == "identity":
        _flip(path, line["offset"], b'"run_id":"', within=b'"evidence":')
    restarted, _, _ = make(tmp_path, gateway=gateway)
    reads = _count_reads(restarted)
    _retry(restarted)
    after = restarted._runs[run["run_id"]].receipt
    assert reads == [line["file"]]
    if damage == "none":
        assert len(sent) == 2 and sent[0] == sent[1]
        assert after["evidence_ack"] == "ACKNOWLEDGED"
    else:
        assert len(sent) == 1
        assert after["evidence_ack_pending"] is True
        assert any(item["event"] == "RUN.EVIDENCE_INVALID"
                   for item in lines(restarted.journal_path))


# ------------------------------------------------------------------ CR09

def test_cr09_the_fleet_poller_round_flushes_pending_lines_even_when_refresh_fails(tmp_path):
    workflow, _, _ = make(tmp_path)
    log = workflow.production_log
    log.notice("SYS", "INFO", "LOG.NOTICE", "pending line")
    assert log.console()["durable_seq"] < log.console()["last_seq"]
    assert log.oldest_pending_age_s() is not None

    class Failing:
        def fleet_snapshot(self):
            raise RuntimeError("PPU unreachable")

    poller = FleetPoller(Failing(), 0.01)
    poller.after_poll.append(workflow.flush_log)
    poller.start(prime_cache=False)
    try:
        deadline = time.monotonic() + 5
        while log.console()["durable_seq"] < log.console()["last_seq"]:
            assert time.monotonic() < deadline, "the poller round never flushed"
            time.sleep(0.01)
    finally:
        poller.stop(timeout_s=2)
    assert log.oldest_pending_age_s() is None
    assert workflow.flush_log() is False            # nothing pending: no fsync


def test_cr09_flush_log_at_shutdown_leaves_no_pending_line(tmp_path):
    workflow, _, _ = make(tmp_path)
    log = workflow.production_log
    log.notice("SYS", "INFO", "LOG.NOTICE", "pending line")
    assert workflow.flush_log() is True
    page = log.console()
    assert page["durable_seq"] == page["last_seq"]


# ------------------------------------------------------------------ CR10 (FI-2)

def _restart_after(tmp_path, predicate, torn_bytes=0):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    _, run = run_once(workflow)
    crash_after(workflow.journal_path, predicate)
    if torn_bytes:
        directory = log_dir(workflow.journal_path)
        name = json.loads((directory / pl.HEAD_NAME).read_text())["file"]
        with open(directory / name, "r+b") as stream:
            stream.truncate(stream.seek(0, 2) - torn_bytes)
        crash_history(directory)
    posts = len(gateway.posts)
    sent = _acks(gateway, [])
    restarted, _, _ = make(tmp_path, gateway=gateway)
    _retry(restarted)
    return restarted._runs[run["run_id"]], gateway, posts, sent


def test_fi_2a_a_torn_intent_is_outcome_unknown_never_blocked_or_resent(tmp_path):
    run, gateway, posts, sent = _restart_after(tmp_path, event("RUN.INTENT"), torn_bytes=7)
    assert (run.outcome, run.reason) == ("OUTCOME_UNKNOWN", "RECOVERY_TAIL_UNCERTAIN")
    assert len(gateway.posts) == posts and sent == []


def test_fi_2d_a_result_without_its_evidence_is_never_applied_or_acked(tmp_path):
    """The RESULT+EVIDENCE group lost its second line: neither applies."""
    run, gateway, posts, sent = _restart_after(tmp_path, event("RUN.EVIDENCE"), torn_bytes=7)
    assert run.outcome == "OUTCOME_UNKNOWN" and run.evidence_ref is None
    assert len(gateway.posts) == posts and sent == []


def test_fi_2f_a_clean_end_before_the_intent_is_r3_blocked(tmp_path):
    run, gateway, posts, sent = _restart_after(tmp_path, event("START.CONSUMED"))
    assert (run.outcome, run.reason) == ("BLOCKED", "MANAGER_RESTARTED_BEFORE_SUBMISSION")
    assert len(gateway.posts) == posts and sent == []


def test_a_complete_result_group_recovers_and_acks_from_its_evidence(tmp_path):
    run, gateway, posts, sent = _restart_after(tmp_path, event("RUN.EVIDENCE"))
    assert run.outcome == "PASS" and run.evidence_ref is not None
    assert len(gateway.posts) == posts and len(sent) == 1
    assert sent[0]["debug_evidence_sha256"] == run.evidence_ref["sha256"]


# ------------------------------------------------------- MON-01 A1

def test_a_removed_ppu_keeps_its_pending_ack_and_never_fails_another_ppu(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _, _ = make(tmp_path, gateway=gateway)
    sent = _acks(gateway, [True])
    _, run = run_once(workflow)
    receipt = workflow._runs[run["run_id"]].receipt
    assert receipt["evidence_ack_pending"] is True and len(sent) == 1
    endpoint, lookup = workflow._record(ALIAS).endpoint, workflow.registry.record_by_alias
    workflow.registry.record_by_alias = lambda alias: None  # the PPU was removed

    gateway.endpoint = "http://192.0.2.99:18080"  # another PPU: both observation paths
    workflow.retry_terminal_evidence_acks(gateway.endpoint)
    assert workflow._gateway_get(gateway, "/api/status")
    assert receipt["evidence_ack_pending"] is True and len(sent) == 1
    with pytest.raises(Exception, match="not found"):
        workflow._record(ALIAS)  # a new Run for a removed PPU is still refused

    workflow.registry.record_by_alias = lookup  # registered again: the ACK is delivered
    workflow.retry_terminal_evidence_acks(endpoint)
    assert receipt["evidence_ack_pending"] is False and len(sent) == 2


# ------------------------------------------------ #1819: other Manager state
# Here because the Windows and macOS installer acceptance run this file.

def _registry(root):
    store = PPURegistryStore((), root / "registry.json")
    return store, lambda alias: store.add(alias=alias, endpoint=f"http://{alias}.test:18080"), (
        lambda: {item.alias for item in PPURegistryStore((), root / "registry.json").records()})


def _commissioning(root):
    path = root / "registry-network-commissioning.json"
    store = NetworkCommissioningStore(path)

    def put(alias):
        store.put(NetworkCommissioningRecord(
            "t", "k", "f", alias, "requested", "http://a.test:18080", None, None, None, None, 20,
            None, "2026-12-28T00:00:00+00:00", "2026-12-28T00:00:00+00:00"))
    return store, put, lambda: {item.alias for item in NetworkCommissioningStore(path).records()}


def _credentials(root):
    path = root / "bootstrap-credentials.json"
    store = BootstrapCredentialStore(path)
    return store, lambda alias: store.set(alias, "ppu-device-test-0001", "n" * 40), (
        lambda: {alias for alias in ("one", "two") if BootstrapCredentialStore(path).paired(alias)})


STORES = pytest.mark.parametrize("make_store, error", [
    (_registry, RegistryStateError), (_commissioning, RegistryStateError),
    (_credentials, BootstrapCredentialError)], ids=["registry", "commissioning", "credentials"])


def _trace(monkeypatch, fail=None):
    """Record sync and replace calls in order; the step ``fail`` raises EIO."""
    steps = []

    def wrap(owner, name, label):
        original = getattr(owner, name)

        def call(*args, **kwargs):
            step = label(*args)
            steps.append(step)
            if step == fail:
                raise OSError(errno.EIO, "injected")
            return original(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)
    wrap(os, "fsync", lambda fd: "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
    if sys.platform == "win32":
        from plasma_core import windows_state
        wrap(windows_state, "replace", lambda *_: "replace")
    else:
        wrap(os, "replace", lambda *_: "replace")
    return steps


@STORES
def test_manager_state_is_synced_in_order(tmp_path, monkeypatch, make_store, error):
    _, save, reload = make_store(tmp_path)
    steps = _trace(monkeypatch)
    save("one")
    # The Windows replacement is write-through; it has no directory sync.
    assert steps == ["file", "replace"] + ["directory"] * (sys.platform != "win32")
    monkeypatch.undo()
    assert reload() == {"one"}
    if sys.platform != "win32":
        assert {stat.S_IMODE(item.stat().st_mode) for item in tmp_path.iterdir()} == {0o600}


@pytest.mark.parametrize("fail", ["file", "replace", "directory"])
@STORES
def test_a_failed_manager_state_write_is_never_reported_as_saved(
        tmp_path, monkeypatch, make_store, error, fail):
    if fail == "directory" and sys.platform == "win32":
        pytest.skip("the Windows replacement is write-through")
    _, save, reload = make_store(tmp_path)
    save("one")
    before = sorted(item.name for item in tmp_path.iterdir())
    _trace(monkeypatch, fail)
    with pytest.raises(error, match="cannot persist"):
        save("two")
    monkeypatch.undo()
    assert sorted(item.name for item in tmp_path.iterdir()) == before  # no temporary file left
    # After the replacement the name already shows the new file: unconfirmed, never half.
    assert reload() == ({"one", "two"} if fail == "directory" else {"one"})
    save("two")  # the store kept its old state, so the same request can be repeated
    assert reload() == {"one", "two"}


@pytest.mark.skipif(sys.platform == "win32", reason="the Windows replacement is write-through")
def test_an_unconfirmed_revocation_is_refused_and_lets_no_machine_in(tmp_path, monkeypatch, capsys):
    config = tmp_path / "manager.yaml"
    config.write_text(f"manager:\n  registry_state_path: {tmp_path / 'registry.json'}\nppus: []\n")
    command = ["--config", str(config)]
    token = tmp_path / "token"
    assert machine_auth.main([*command, "issue", "line-1", "--token-file", str(token),
                              "--site", "one:1", "--action", "observe"]) == 0
    machines = machine_auth.MachineCredentials(tmp_path / "registry.json")
    bearer = "Bearer " + token.read_text().strip()
    assert machines.verify(bearer) is not None
    _trace(monkeypatch, "directory")
    assert machine_auth.main([*command, "revoke", "line-1"]) == 1
    assert "refused" in capsys.readouterr().err
    assert machines.verify(bearer) is None  # already in place, although not confirmed
    monkeypatch.undo()
    assert machine_auth.main([*command, "revoke", "line-1"]) == 0  # repeating it confirms it
